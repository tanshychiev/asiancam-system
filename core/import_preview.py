"""Mandatory, company-scoped two-stage import review.

Legacy import handlers run in a rollback-only transaction to calculate the exact
records and journal effects. Confirmation replays the same server-held input and
commits only if the resulting record set still matches the reviewed version.
"""
import base64
import hashlib
import json
import time
import uuid
from contextvars import ContextVar
from functools import wraps
from io import BytesIO

from django.contrib import messages
from django.contrib.messages.storage.base import Message
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models.signals import pre_save, post_save
from django.http import QueryDict
from django.shortcuts import render
from django.utils.datastructures import MultiValueDict
from openpyxl import load_workbook

_capture = ContextVar("accounting_import_capture", default=None)
TTL = 1800
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000


class CapturedMessages(list):
    def add(self, level, message, extra_tags=""):
        self.append(Message(level, str(message), extra_tags))
    def update(self, response):
        return None


def fields(obj):
    result = {}
    for field in obj._meta.concrete_fields:
        if field.primary_key or field.name in ("created_at", "updated_at", "created_by", "uploaded_by"):
            continue
        value = getattr(obj, field.attname)
        if field.is_relation and value is not None:
            related = getattr(obj, field.name)
            value = str(related)
        if field.choices and value is not None:
            value = getattr(obj, f"get_{field.name}_display")()
        result[str(field.verbose_name).capitalize()] = "" if value is None else str(value)
    if obj._meta.label_lower == "vendors.purchasebillexpenseline":
        result["Subtotal (excl. VAT)"] = str(obj.net_amount)
        result["Grand total (incl. VAT)"] = str(obj.gross_amount)
    elif obj._meta.label_lower == "vendors.purchasebillitemline":
        result["Grand total (incl. VAT)"] = str(obj.line_amount + obj.vat_amount)
    return result


def simulate(request, view, args, kwargs, commit=False, expected=None):
    captured = {}
    marker = object()
    context = _capture.set(marker)
    old_messages = request._messages
    request._messages = CapturedMessages()
    request.import_errors = []
    uid = uuid.uuid4().hex

    def before(sender, instance, **kw):
        if _capture.get() is not marker or sender._meta.app_label not in ("accounting", "vendors", "customers", "stock"):
            return
        if sender._meta.model_name == "bulkimportlog":
            return
        if instance.pk:
            key = (sender, instance.pk)
            if key not in captured:
                saved = sender.objects.filter(pk=instance.pk).first()
                if saved is not None:
                    captured[key] = fields(saved)

    def after(sender, instance, created, **kw):
        if _capture.get() is marker and sender._meta.app_label in ("accounting", "vendors", "customers", "stock") and sender._meta.model_name != "bulkimportlog":
            captured.setdefault((sender, instance.pk), None)

    pre_save.connect(before, weak=False, dispatch_uid=uid)
    post_save.connect(after, weak=False, dispatch_uid=uid)
    entries = []
    response = None
    errors = []
    notices = []
    try:
        with transaction.atomic():
            from core.models import Company
            Company.objects.select_for_update().get(pk=request.session["selected_company_id"])
            response = view(request, *args, **kwargs)
            notices = list(request._messages)
            errors = list(request.import_errors) + [str(m) for m in notices if m.level >= messages.WARNING]
            for (model, pk), previous in captured.items():
                obj = model.objects.filter(pk=pk).first()
                if obj is None:
                    continue
                current = fields(obj)
                entries.append({
                    "model": str(model._meta.verbose_name).title(),
                    "record": str(obj),
                    "operation": "Create" if previous is None else "Update" if previous != current else "Unchanged",
                    "values": [{"field": key, "before": (previous or {}).get(key, ""), "after": value,
                                "changed": previous is not None and previous.get(key, "") != value}
                               for key, value in current.items()]
                })
            if not entries and not errors:
                errors.append("No records to import or update.")
            digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
            if commit and digest != expected:
                errors.append("Records changed since preview. Upload the file again to review the latest values before confirming.")
            if not commit or errors:
                transaction.set_rollback(True)
    except Exception as exc:
        errors.append(str(exc))
        digest = ""
    finally:
        pre_save.disconnect(dispatch_uid=uid)
        post_save.disconnect(dispatch_uid=uid)
        _capture.reset(context)
        request._messages = old_messages
    if commit and not errors:
        for msg in notices:
            messages.add_message(request, msg.level, str(msg), extra_tags=msg.extra_tags)
    return response, entries, errors, digest


def workbook_rows(files):
    tables = []
    for key, file in files.items():
        if not file.name.lower().endswith(".xlsx") or file.size > MAX_BYTES:
            raise ValueError("Select an .xlsx file no larger than 5 MB.")
        book = load_workbook(file, read_only=True, data_only=True)
        try:
            for sheet in book:
                if sheet.title.lower() in {"instructions", "readme"}:
                    continue
                if (sheet.max_row or 0) > MAX_ROWS + 1 or (sheet.max_column or 0) > 100:
                    raise ValueError("Maximum 2,000 data rows and 100 columns per sheet.")
                rows = []
                for i, row in enumerate(sheet.values, 1):
                    if i > MAX_ROWS + 1:
                        raise ValueError("Maximum 2,000 data rows per sheet.")
                    if any(v is not None and v != "" for v in row):
                        rows.append([str(v) if v is not None else "" for v in row])
                if rows:
                    tables.append({"name": sheet.title, "headers": rows[0], "rows": rows[1:]})
        finally:
            book.close()
            file.seek(0)
    return tables


def review_import(*, bulk_only=False, bulk_actions=None, document=False):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method != "POST":
                return view(request, *args, **kwargs)
            stage = request.POST.get("review_stage")
            if bulk_only and not stage and request.POST.get("action") not in (bulk_actions or {"bulk_update"}):
                return view(request, *args, **kwargs)
            from accounting.bulk_import import require_import_access
            company, response = require_import_access(request)
            if response:
                return response
            purchase = document and kwargs.get("kind") == "purchase-bills"
            # Django resolves named URL converters as keyword arguments.
            token = request.POST.get("review_token", "")
            session_key = "import_review_" + token
            stored = request.session.get(session_key) if token else None
            errors = []
            if stage in ("confirm", "recalculate"):
                if (not stored or stored["path"] != request.path or stored["company"] != company.pk
                    or stored["user"] != request.user.pk or time.time() - stored["time"] > TTL):
                    return render(request, "accounting/import_preview.html", {"errors": ["Preview expired or belongs to a different company. Upload again."], "start_url": request.path})
                post = QueryDict("", mutable=True)
                for key, values in stored["post"]:
                    post.setlist(key, values)
                files = MultiValueDict({key: [SimpleUploadedFile(name, base64.b64decode(data))] for key, name, data in stored["files"]})
                if stage == "recalculate" and purchase:
                    post["vat_override"] = request.POST.get("vat_override", "")
            else:
                post = request.POST.copy()
                files = request.FILES
                token = uuid.uuid4().hex
                session_key = "import_review_" + token
            for key in ("csrfmiddlewaretoken", "review_token", "review_stage"):
                post.pop(key, None)
            if document:
                post["action"] = "import"
            if purchase and post.get("vat_override", "") not in ("", "VAT10", "VAT10_INCL", "VAT0", "NA"):
                errors.append("Invalid VAT type.")
            if not files and not bulk_only:
                errors.append("Choose an Excel file first.")
            try:
                tables = workbook_rows(files)
            except Exception as exc:
                tables = []
                errors.append(str(exc))
            if errors:
                return render(request, "accounting/import_preview.html", {"company": company, "errors": errors, "start_url": request.path})
            # Preserve the original exact input, not client-editable preview values.
            file_payload = [[key, f.name, base64.b64encode(f.read()).decode()] for key, f in files.items()]
            for f in files.values():
                f.seek(0)
            request._post = post
            request._files = files
            response, entries, errors, digest = simulate(request, view, args, kwargs, commit=stage == "confirm", expected=stored["digest"] if stage == "confirm" else None)
            if stage == "confirm" and not errors:
                request.session.pop(session_key, None)
                return response
            # Keep a separate preview per browser tab and expire old previews.
            for key in list(request.session.keys()):
                if key.startswith("import_review_") and time.time() - request.session[key]["time"] > TTL:
                    del request.session[key]
            if not errors or purchase:
                request.session[session_key] = {"path": request.path, "company": company.pk, "user": request.user.pk,
                    "time": time.time(), "post": list(post.lists()), "files": file_payload, "digest": digest if not errors else ""}
            # Extract a compact document-level totals table from the same
            # calculated purchase records used to validate the confirmation.
            totals = []
            if purchase:
                for entry in entries:
                    if entry["model"] == "Purchase Bill":
                        vals = {value["field"]: value["after"] for value in entry["values"]}
                        totals.append({"number": vals.get("Number"), "vendor": vals.get("Vendor"),
                                       "subtotal": vals.get("Subtotal"), "vat": vals.get("Vat total"),
                                       "total": vals.get("Total amount")})
            return render(request, "accounting/import_preview.html", {
                "company": company, "entries": entries, "purchase_totals": totals, "tables": tables, "errors": errors,
                "token": token, "can_confirm": bool(entries and not errors), "purchase": purchase,
                "vat_override": post.get("vat_override", ""), "start_url": request.path,
                "count": len(entries), "validated": bool(entries and not errors),
            })
        return wrapped
    return decorator
