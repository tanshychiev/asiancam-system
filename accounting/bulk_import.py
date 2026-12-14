from core.import_preview import review_import
"""Company-scoped Excel import for accounting documents (one row per line)."""
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Sum
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import render
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from core.models import Company
from accounting.models import ChartOfAccount
from accounting.views import require_company_access
from vendors.defaults import general_vendor
from vendors.forms import find_default_ap_account, find_default_input_vat_account
from vendors.models import (Vendor, PurchaseBill, PurchaseBillItemLine,
    PurchaseBillExpenseLine, VendorPayment, VendorPaymentAllocation)
from customers.models import (Customer, SalesInvoice, SalesInvoiceLine,
    CustomerReceipt, CustomerReceiptAllocation)
from stock.models import Item

CONFIG = {
    "purchase-bills": ("Purchase Bills", PurchaseBill,
        ["number","date","vendor_code","ap_account","vat_account","due_date","memo","item_code","description","quantity","unit_price","line_account","tax_code","total_amount"],
        ["PB-001","2026-01-01","V001","AP_CODE","","2026-01-31","", "ITEM001","Example item",2,10,"","NA",20]),
    "sales-invoices": ("Sales Invoices", SalesInvoice,
        ["number","date","customer_code","ar_account","due_date","memo","item_code","description","quantity","unit_price","revenue_account","tax_rate","discount_amount"],
        ["INV-001","2026-01-01","C001","AR_CODE","2026-01-31","","ITEM001","Example sale",2,15,"",0,0]),
    "vendor-payments": ("Vendor Payments", VendorPayment,
        ["number","date","vendor_code","payment_account","ap_account","payment_method","memo","bill_number","amount","discount"],
        ["PAY-001","2026-01-02","V001","BANK_CODE","AP_CODE","Bank","","PB-001",20,0]),
    "customer-receipts": ("Customer Receipts", CustomerReceipt,
        ["number","date","customer_code","deposit_account","payment_method","memo","invoice_number","amount","discount"],
        ["REC-001","2026-01-02","C001","BANK_CODE","Bank","","INV-001",30,0]),
}

def txt(value):
    return "" if value is None else str(value).strip()

def required(row, key):
    value = txt(row.get(key))
    if not value:
        raise ValueError(f"{key} is required")
    return value

def money(row, key, default=None):
    value = txt(row.get(key))
    if not value:
        if default is not None:
            return Decimal(default)
        raise ValueError(f"{key} is required")
    try:
        d = Decimal(value)
        if not d.is_finite() or d < 0 or d != d.quantize(Decimal("0.01")) or d >= Decimal("1000000000000"):
            raise ValueError()
        return d
    except (InvalidOperation, ValueError):
        raise ValueError(f"{key} must be a non-negative number with at most 2 decimal places")

def day(row, key, optional=False):
    v = row.get(key)
    if not txt(v) and optional:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(required(row,key))
    except ValueError:
        raise ValueError(f"{key} must be YYYY-MM-DD or an Excel date")

def lookup(model, company, code, **filters):
    try:
        return model.objects.get(company=company, code__iexact=code, **filters)
    except model.DoesNotExist:
        raise ValueError(f"{model.__name__} code {code!r} not found or inactive")
    except model.MultipleObjectsReturned:
        raise ValueError(f"{model.__name__} code {code!r} is ambiguous")

def account(company, code, fallback=None):
    if not code and fallback:
        code = fallback.code
    if not code:
        raise ValueError("Account code is required")
    return lookup(ChartOfAccount, company, code, is_active=True, is_group=False)

def save(obj):
    obj.full_clean()
    obj.save()
    return obj

def groups(file, columns):
    if not file.name.lower().endswith(".xlsx") or file.size > 5*1024*1024:
        raise ValueError("Choose an .xlsx file no larger than 5 MB")
    wb = load_workbook(file, read_only=True, data_only=True)
    try:
        sheet = wb.active
        if (sheet.max_row and sheet.max_row > 2001) or (sheet.max_column and sheet.max_column > 60):
            raise ValueError("Maximum 2,000 data rows and 60 columns")
        rows = iter(sheet.values)
        headers = [txt(v).lower() for v in next(rows, ())]
        if len(headers) != len(set(headers)) or (set(headers) != set(columns) and not ("total_amount" in columns and set(headers) == set(columns) - {"total_amount"})):
            raise ValueError("Excel headers must match the downloaded sample exactly (order may vary)")
        result = OrderedDict()
        for i, vals in enumerate(rows, 2):
            if i > 2001:
                raise ValueError("Maximum 2,000 data rows")
            if not any(txt(v) for v in vals):
                continue
            row = dict(zip(headers, vals))
            try:
                number = required(row, "number")
                if len(number) > 80:
                    raise ValueError("number exceeds 80 characters")
            except ValueError as exc:
                raise ValueError(f"Row {i}: {exc}")
            result.setdefault(number.casefold(), []).append((i,row))
        if not result:
            raise ValueError("No data rows found")
        return result
    finally:
        wb.close()

def consistent(rows, keys):
    first = rows[0][1]
    for i, row in rows[1:]:
        for key in keys:
            if txt(row.get(key)) != txt(first.get(key)):
                raise ValueError(f"Row {i}: repeat the same {key} for every line of a document")
    return first

def create_document(kind, company, user, rows, vat_override=""):
    from vendors.views import create_purchase_bill_journal, create_vendor_payment_journal
    from customers.views import create_sales_invoice_journal, create_customer_receipt_journal
    headers = {
        "purchase-bills": ["vendor_code","ap_account","vat_account","due_date"],
        "sales-invoices": ["customer_code","ar_account","due_date"],
        "vendor-payments": ["vendor_code","payment_account","ap_account","payment_method"],
        "customer-receipts": ["customer_code","deposit_account","payment_method"],
    }
    r = consistent(rows, ["number","date","memo"]+headers[kind])
    number = required(r,"number")
    model = CONFIG[kind][1]
    if model.objects.filter(company=company,number__iexact=number).exists():
        raise ValueError(f"Document {number} already exists; no records overwritten")
    common = dict(company=company,number=number,created_by=user,status="posted",memo=txt(r.get("memo")))
    if kind == "purchase-bills":
        doc = save(PurchaseBill(**common, vendor=lookup(Vendor,company,txt(r.get("vendor_code")),is_active=True) if txt(r.get("vendor_code")) else general_vendor(company,user,create=True),
            bill_date=day(r,"date"),due_date=day(r,"due_date",True),
            accounts_payable_account=account(company,txt(r.get("ap_account")),find_default_ap_account(company)),
            input_vat_account=account(company,txt(r.get("vat_account"))) if txt(r.get("vat_account")) else find_default_input_vat_account(company)))
        for i, line in rows:
            try:
                tax = vat_override or txt(line.get("tax_code")).upper() or "NA"
                if tax == "VAT10_EXCL": tax = "VAT10"
                if tax not in {"NA","VAT0","VAT10","VAT10_INCL"}:
                    raise ValueError("tax_code must be NA, VAT0, VAT10 (exclusive) or VAT10_INCL (inclusive)")
                description = txt(line.get("description"))
                total = money(line,"total_amount") if txt(line.get("total_amount")) else None
                item_code = txt(line.get("item_code"))
                # total_amount is the input line value: gross for inclusive,
                # net for exclusive. For items it must equal quantity × price.
                if total is not None and not item_code and not txt(line.get("quantity")) and not txt(line.get("unit_price")):
                    qty, price = Decimal("1"), total
                else:
                    qty, price = money(line,"quantity"), money(line,"unit_price")
                base = (qty * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if qty <= 0 or price <= 0 or base <= 0:
                    raise ValueError("quantity, unit_price and total must be positive")
                if total is not None and total != base:
                    raise ValueError("total_amount must equal quantity × unit_price in the selected VAT mode")
                if tax in {"VAT10", "VAT10_INCL"} and not doc.input_vat_account_id:
                    raise ValueError("vat_account is required for VAT10")
                if txt(line.get("item_code")):
                    item = lookup(Item,company,required(line,"item_code"),is_active=True)
                    save(PurchaseBillItemLine(bill=doc,item=item,description=description,qty=qty,unit_cost=price,
                        account=account(company,txt(line.get("line_account")),item.inventory_account),tax_code=tax))
                else:
                    save(PurchaseBillExpenseLine(bill=doc,description=required(line,"description"),amount=base,
                        account=account(company,required(line,"line_account")),tax_code=tax))
            except Exception as exc:
                raise ValueError(f"Row {i}: {exc}")
        doc.recalculate_totals()
        entry = create_purchase_bill_journal(doc,user)
    elif kind == "sales-invoices":
        doc = save(SalesInvoice(**common,document_type=SalesInvoice.TYPE_INVOICE,
            customer=lookup(Customer,company,required(r,"customer_code"),is_active=True),
            invoice_date=day(r,"date"),due_date=day(r,"due_date",True),
            accounts_receivable_account=account(company,required(r,"ar_account"))))
        for i,line in rows:
            try:
                item = lookup(Item,company,required(line,"item_code"),is_active=True) if txt(line.get("item_code")) else None
                qty,price = money(line,"quantity"),money(line,"unit_price")
                tax,discount = money(line,"tax_rate","0"),money(line,"discount_amount","0")
                if qty<=0 or price<=0 or tax not in (0,10) or discount>qty*price:
                    raise ValueError("Positive quantity/price, tax_rate 0 or 10, and discount <= line amount required")
                save(SalesInvoiceLine(invoice=doc,item=item,description=txt(line.get("description")) if item else required(line,"description"),
                    qty=qty,unit_price=price,revenue_account=account(company,txt(line.get("revenue_account")),item.revenue_account if item else None),
                    tax_rate=tax,discount_value=discount))
            except Exception as exc:
                raise ValueError(f"Row {i}: {exc}")
        doc.recalculate_totals()
        entry = create_sales_invoice_journal(doc,user)
    else:
        vendor = kind == "vendor-payments"
        if vendor:
            party=lookup(Vendor,company,txt(r.get("vendor_code")),is_active=True) if txt(r.get("vendor_code")) else general_vendor(company,user,create=True)
            doc=save(VendorPayment(**common,vendor=party,payment_date=day(r,"date"),
                payment_account=account(company,required(r,"payment_account")),
                accounts_payable_account=account(company,txt(r.get("ap_account")),find_default_ap_account(company)),
                payment_method=txt(r.get("payment_method")) or "Cash"))
        else:
            party=lookup(Customer,company,required(r,"customer_code"),is_active=True)
            doc=save(CustomerReceipt(**common,customer=party,receipt_date=day(r,"date"),
                deposit_account=account(company,required(r,"deposit_account")),
                payment_method=txt(r.get("payment_method")) or "Cash"))
        seen = set()
        for i,line in rows:
            try:
                target_number=required(line,"bill_number" if vendor else "invoice_number")
                if vendor:
                    target=PurchaseBill.objects.select_for_update().get(company=company,vendor=party,number__iexact=target_number,status="posted")
                    if target.accounts_payable_account_id != doc.accounts_payable_account_id:
                        raise ValueError("AP account must match the bill")
                else:
                    target=SalesInvoice.objects.select_for_update().get(company=company,customer=party,number__iexact=target_number,status="posted",document_type="invoice")
                if not vendor and (target.currency.upper() != "USD" or target.exchange_rate != Decimal("1")):
                    raise ValueError("Only USD invoices with exchange rate 1 are supported")
                if target.pk in seen:
                    raise ValueError("Repeat allocation to the same document is not allowed")
                seen.add(target.pk)
                amount,discount=money(line,"amount"),money(line,"discount","0")
                if amount<=0 or amount+discount>target.open_balance:
                    raise ValueError(f"Amount plus discount exceeds open balance ({target.open_balance}) or is not positive")
                if vendor:
                    save(VendorPaymentAllocation(payment=doc,bill=target,amount=amount,discount=discount))
                else:
                    save(CustomerReceiptAllocation(receipt=doc,invoice=target,amount=amount,discount=discount))
            except Exception as exc:
                raise ValueError(f"Row {i}: {exc}")
        doc.recalculate_total()
        if vendor and doc.payment_account_id == doc.accounts_payable_account_id:
            raise ValueError("Payment and A/P accounts must be different for invoice payments")
        entry=create_vendor_payment_journal(doc,user) if vendor else create_customer_receipt_journal(doc,user)
    if not entry or doc.total_amount <= 0:
        raise ValueError("Document must have a positive total and a journal")
    totals=entry.lines.aggregate(debit=Sum("debit"),credit=Sum("credit"))
    if totals["debit"] != totals["credit"]:
        raise ValueError("Journal debit and credit do not balance")
    return doc

def require_import_access(request):
    if not request.user.is_superuser and getattr(getattr(request.user, "profile", None), "user_type", None) == "client":
        return None, HttpResponseForbidden("Client users cannot import accounting records.")
    return require_company_access(request)


@login_required
def bulk_import_home(request):
    company,response=require_import_access(request)
    if response: return response
    return render(request,"accounting/bulk_import_home.html",{"company":company,"types": [(k,v[0]) for k,v in CONFIG.items()]})

@login_required
@review_import(document=True)
def bulk_import_document(request,kind):
    company,response=require_import_access(request)
    if response: return response
    if kind not in CONFIG: raise Http404()
    title,_,columns,example=CONFIG[kind]
    errors=[]; count=0; validated=False; imported=False
    if request.method=="POST":
        try:
            file=request.FILES.get("file")
            if not file: raise ValueError("Choose an Excel file")
            data=groups(file,columns)
            mode=request.POST.get("action")
            if mode not in ("validate","import"): raise ValueError("Select Validate or Import")
            with transaction.atomic():
                # Serialize imports for a company on databases supporting row locks.
                Company.objects.select_for_update().get(pk=company.pk)
                for rows in data.values():
                    try:
                        with transaction.atomic():
                            create_document(kind,company,request.user,rows,request.POST.get("vat_override", ""))
                        count+=1
                    except Exception as exc:
                        errors.append(f"Document {rows[0][1].get('number')} (row {rows[0][0]}): {exc}")
                if errors or mode=="validate":
                    transaction.set_rollback(True)
                validated=not errors and mode=="validate"
                imported=not errors and mode=="import"
        except Exception as exc:
            errors.append(str(exc))
    request.import_errors = errors
    return render(request,"accounting/bulk_import_document.html",dict(company=company,kind=kind,title=title,columns=columns,errors=errors,count=count,validated=validated,imported=imported))

@login_required
def bulk_import_sample(request,kind):
    company,response=require_import_access(request)
    if response: return response
    if kind not in CONFIG: raise Http404()
    title,_,columns,example=CONFIG[kind]
    wb=Workbook(); ws=wb.active; ws.title="Import"
    ws.append(columns); ws.append(example)
    ws.freeze_panes="A2"
    for cell in ws[1]:
        cell.font=Font(bold=True,color="FFFFFF")
        cell.fill=PatternFill("solid",fgColor="0B759C")
        ws.column_dimensions[cell.column_letter].width=max(18,len(cell.value)+2)
    instructions=wb.create_sheet("Instructions")
    for line in [
        title, "Replace the example row with your real data. Do not import the example.",
        "Use existing codes from the selected company. Use text format for codes and numbers with leading zeroes.",
        "One row per line or allocation. Repeat identical header values for the same document number.",
        "Use unique document numbers. Existing documents are rejected; they are never overwritten.",
        "Date format YYYY-MM-DD; amounts in USD; max two decimals. Validate first.",
        "Purchase bills: tax_code VAT10 = VAT 10% exclusive (net input); VAT10_INCL = VAT 10% inclusive (gross input); VAT0 = 0%; NA = non-VAT. total_amount equals quantity × unit_price in the selected mode. Expense rows may enter total_amount only. Blank vendor uses General Vendor.",
        "Sales invoices: leave item_code blank for services and specify revenue_account; tax_rate 0 or 10.",
        "Payments/receipts: allocate to existing posted bills/invoices using their numbers; no overpayments.",
        "Any error rolls back the whole file. Import posts documents and journals."
    ]:
        instructions.append([line])
    instructions.column_dimensions["A"].width=115
    out=BytesIO(); wb.save(out)
    response=HttpResponse(out.getvalue(),content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"]=f'attachment; filename="{kind}_import_sample.xlsx"'
    return response
