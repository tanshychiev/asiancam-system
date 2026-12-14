from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.shortcuts import render, redirect
from openpyxl import Workbook, load_workbook
from django.http import HttpResponse
from django.db import transaction
from accounting.models import ChartOfAccount
from accounting.bulk_import import require_import_access, txt
from core.import_preview import review_import

COLUMNS = ["code", "name", "account_type", "report_type", "normal_balance", "local_name",
           "report_section", "parent_code", "is_group", "is_active", "description"]


def choice(value, options, label, default=None):
    value = txt(value).lower()
    if not value and default is not None:
        return default
    for key, display in options:
        if value in (key.lower(), display.lower()):
            return key
    raise ValueError(f"Invalid {label}: {value}")


def flag(value, default=False):
    value = txt(value).lower()
    if not value:
        return default
    if value in ("yes", "true", "1"): return True
    if value in ("no", "false", "0"): return False
    raise ValueError(f"Invalid Yes/No value: {value}")


@login_required
@review_import()
def coa_import(request):
    company, response = require_import_access(request)
    if response: return response
    if request.method == "POST":
        try:
            wb = load_workbook(request.FILES["file"], read_only=True, data_only=True)
            try:
                rows = list(wb.active.values)
            finally:
                wb.close()
            headers = [txt(v).lower() for v in rows[0]]
            if len(headers) != len(set(headers)) or not {"code", "name", "account_type"}.issubset(headers) or not set(headers).issubset(COLUMNS):
                raise ValueError("Use the sample headers (code, name and account_type are required).")
            seen = set()
            pending = []
            with transaction.atomic():
                for row_no, values in enumerate(rows[1:], 2):
                    if not any(txt(v) for v in values): continue
                    r = dict(zip(headers, values))
                    try:
                        code, name = txt(r.get("code")), txt(r.get("name"))
                        if not code or not name: raise ValueError("code and name are required")
                        if code.casefold() in seen: raise ValueError("Duplicate account code in file")
                        seen.add(code.casefold())
                        obj = ChartOfAccount.objects.filter(company=company, code__iexact=code).first()
                        new = obj is None
                        if new: obj = ChartOfAccount(company=company, code=code)
                        obj.name = name
                        obj.account_type = choice(r.get("account_type"), ChartOfAccount.ACCOUNT_TYPE_CHOICES, "account type")
                        balance = obj.account_type in ("asset", "expense", "cogs", "other_expense")
                        report = "balance_sheet" if obj.account_type in ("asset", "liability", "equity") else "profit_loss"
                        obj.report_type = choice(r.get("report_type"), ChartOfAccount.REPORT_TYPE_CHOICES, "report type", report)
                        obj.normal_balance = choice(r.get("normal_balance"), ChartOfAccount.NORMAL_BALANCE_CHOICES, "normal balance", "debit" if balance else "credit")
                        for field in ("local_name", "report_section", "description"):
                            if field in headers: setattr(obj, field, txt(r.get(field)))
                        if "is_group" in headers: obj.is_group = flag(r.get("is_group"), obj.is_group)
                        if "is_active" in headers: obj.is_active = flag(r.get("is_active"), obj.is_active)
                        obj.full_clean()
                        obj.save()
                        if "parent_code" in headers: pending.append((obj, txt(r.get("parent_code"))))
                    except Exception as exc:
                        raise ValueError(f"Row {row_no}: {exc}")
                for obj, parent_code in pending:
                    parent = ChartOfAccount.objects.filter(company=company, code__iexact=parent_code).first() if parent_code else None
                    if parent_code and (not parent or not parent.is_group):
                        raise ValueError(f"{obj.code}: parent must be an existing group account")
                    obj.parent = parent
                    obj.save(update_fields=["parent"])
                for obj, _ in pending:
                    parents = {obj.pk}
                    parent = obj.parent
                    while parent:
                        if parent.pk in parents: raise ValueError(f"{obj.code}: circular parent hierarchy")
                        parents.add(parent.pk)
                        parent = parent.parent
            messages.success(request, f"Imported {len(seen)} chart of accounts records.")
            return redirect("chart_of_accounts")
        except Exception as exc:
            messages.error(request, str(exc))
    return render(request, "accounting/coa_import.html", {"company": company, "columns": COLUMNS})


@login_required
def coa_import_sample(request):
    company, response = require_import_access(request)
    if response: return response
    wb = Workbook()
    ws = wb.active
    ws.title = "Chart of Accounts"
    ws.append(COLUMNS)
    ws.append(["61000", "Office Expense", "expense", "profit_loss", "debit", "", "Expenses", "", "No", "Yes", ""])
    ws.freeze_panes = "A2"
    for cell in ws[1]:
        ws.column_dimensions[cell.column_letter].width = max(20, len(cell.value) + 3)
    res = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    res["Content-Disposition"] = 'attachment; filename="Chart_of_Accounts_Import_Sample.xlsx"'
    wb.save(res)
    return res
