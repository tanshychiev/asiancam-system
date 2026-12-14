from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook

from accounting.bulk_import import CONFIG
from accounting.models import ChartOfAccount, JournalEntry
from core.models import Company
from vendors.defaults import next_payment_number
from vendors.forms import VendorPaymentForm, PurchaseBillForm, VendorPaymentOtherChargeForm, VendorPaymentOtherChargeFormSet
from vendors.models import Vendor, PurchaseBill, VendorPayment, VendorPaymentOtherCharge
from stock.models import Item
from customers.models import Customer


class UpdateRequirementsTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name="Review Co")
        self.user = User.objects.create_superuser(username="reviewer", password="test")
        self.client.force_login(self.user)
        session = self.client.session
        session["selected_company_id"] = self.company.pk
        session.save()
        self.ap = self.account("2110", "Accounts Payable", "liability")
        self.vat = self.account("1150", "Input VAT", "asset")
        self.exp = self.account("6100", "Office Expense", "expense")
        self.cash = self.account("1110", "Cash", "asset")

    def account(self, code, name, kind):
        return ChartOfAccount.objects.create(company=self.company, code=code, name=name, account_type=kind, report_type="balance_sheet")

    def upload(self, url, headers, rows, field="file", **data):
        wb = Workbook(); wb.active.append(headers)
        for row in rows: wb.active.append(row)
        content = BytesIO(); wb.save(content)
        return self.client.post(url, {field: SimpleUploadedFile("test.xlsx", content.getvalue()), **data})

    def confirm(self, url, response):
        self.assertTrue(response.context["can_confirm"], response.context.get("errors"))
        return self.client.post(url, {"review_stage": "confirm", "review_token": response.context["token"]})

    def test_coa_preview_update_and_stale(self):
        u = reverse("coa_import")
        result = self.upload(u, ["code","name","account_type"], [["6100","Office Supplies","expense"], ["6200","Rent Expense","expense"]])
        self.assertContains(result, "Office Expense")
        self.assertContains(result, "Office Supplies")
        self.assertEqual(ChartOfAccount.objects.count(), 4)
        self.exp.refresh_from_db()
        self.assertEqual(self.exp.name, "Office Expense")
        self.confirm(u, result)
        self.exp.refresh_from_db()
        self.assertEqual(self.exp.name, "Office Supplies")
        self.assertTrue(ChartOfAccount.objects.filter(company=self.company,code="6200").exists())
        result = self.upload(u, ["code","name","account_type"], [["6100","New Name","expense"]])
        self.exp.name = "Changed elsewhere"; self.exp.save()
        response = self.confirm(u, result)
        self.assertContains(response, "Records changed since preview")
        self.exp.refresh_from_db()
        self.assertEqual(self.exp.name, "Changed elsewhere")

    def test_purchase_vat_recalculation_and_general_vendor(self):
        u = reverse("bulk_import_document", args=["purchase-bills"])
        row = ["PB-77","2026-12-01","","","","","","","Office supplies","","","6100","NA",100]
        result = self.upload(u, CONFIG["purchase-bills"][2], [row], action="import", vat_override="VAT0")
        self.assertTrue(result.context["can_confirm"], result.context.get("errors"))
        self.assertEqual(Vendor.objects.count(),0)
        self.assertEqual(PurchaseBill.objects.count(),0)
        for code, expected in [("VAT10","110.00"),("NA","100.00"),("VAT10","110.00")]:
            result = self.client.post(u, {"review_stage":"recalculate", "review_token":result.context["token"], "vat_override":code})
            self.assertTrue(result.context["can_confirm"], result.context.get("errors"))
            self.assertContains(result, expected)
            self.assertEqual(PurchaseBill.objects.count(),0)
        self.confirm(u,result)
        bill=PurchaseBill.objects.get()
        self.assertEqual(bill.vendor.name,"General Vendor")
        self.assertEqual(bill.subtotal,Decimal("100.00"))
        self.assertEqual(bill.vat_total,Decimal("10.00"))
        self.assertEqual(bill.total_amount,Decimal("110.00"))
        self.assertTrue(bill.journal_entry.is_balanced)
        self.assertEqual(Vendor.objects.count(),1)

    def test_vendor_and_customer_existing_data_preview(self):
        vendor=Vendor.objects.create(company=self.company,code="V1",name="Existing Vendor",phone="123")
        u=reverse("vendor_import_excel")
        r=self.upload(u,["Vendor Code","Vendor Name","Phone"],[["V1","Existing Vendor","456"]],field="excel_file")
        self.assertContains(r,"123")
        self.assertContains(r,"456")
        vendor.refresh_from_db(); self.assertEqual(vendor.phone,"123")
        self.confirm(u,r)
        vendor.refresh_from_db(); self.assertEqual(vendor.phone,"456")
        customer=Customer.objects.create(company=self.company,code="C1",name="Client",phone="123")
        u=reverse("customer_import_excel")
        r=self.upload(u,["Customer ID","Customer Name","Phone"],[["C1","Client","987"]])
        self.assertContains(r,"987")
        customer.refresh_from_db(); self.assertEqual(customer.phone,"123")
        self.confirm(u,r)
        customer.refresh_from_db(); self.assertEqual(customer.phone,"987")

    def test_stock_bulk_review(self):
        item=Item.objects.create(company=self.company,code="I1",name="Item",sale_price=Decimal("5"))
        url=reverse("stock_item_list")
        response=self.client.post(url,{"action":"bulk_update","selected":[item.pk],"bulk_field":"sale_price","bulk_value":"8"})
        self.assertTrue(response.context["can_confirm"],response.context.get("errors"))
        item.refresh_from_db(); self.assertEqual(item.sale_price,Decimal("5"))
        self.confirm(url,response)
        item.refresh_from_db(); self.assertEqual(item.sale_price,Decimal("8"))

    def test_payment_defaults_and_vat_rounding(self):
        f=VendorPaymentForm(company=self.company)
        self.assertEqual(f.fields["payment_account"].initial,self.ap.pk)
        self.assertEqual(f.fields["accounts_payable_account"].initial,self.ap.pk)
        self.assertFalse(f.fields["vendor"].required)
        self.assertFalse(PurchaseBillForm(company=self.company).fields["vendor"].required)
        vendor=Vendor.objects.create(company=self.company,name="Vendor")
        pay=VendorPayment.objects.create(company=self.company,vendor=vendor,payment_account=self.cash,accounts_payable_account=self.ap,number="P0009")
        self.assertEqual(next_payment_number(self.company),"P0010")
        charge=VendorPaymentOtherCharge(payment=pay,account=self.exp,memo="Expense",amount=Decimal("10.05"),tax_code="VAT10")
        self.assertEqual(charge.tax_amount,Decimal("1.01"))
        charge.save()
        pay.recalculate_total()
        self.assertEqual(pay.total_amount,Decimal("11.06"))
        from vendors.views import create_vendor_payment_journal
        self.assertTrue(create_vendor_payment_journal(pay,self.user).is_balanced)

    def test_report_edit_and_missing_token(self):
        entry=JournalEntry.objects.create(company=self.company,entry_date="2026-12-01",description="Manual")
        entry.lines.create(account=self.exp,debit=100,credit=0)
        entry.lines.create(account=self.cash,debit=0,credit=100)
        for name in ["report_journal_report","report_general_ledger"]:
            r=self.client.get(reverse(name),{"date_from":"2026-12-01","date_to":"2026-12-31"})
            self.assertContains(r,reverse("journal_edit",args=[entry.pk]))
            self.assertContains(r,">Edit</a>")
            if name=="report_journal_report": self.assertNotContains(r,">Journal No</th>")
        response=self.client.post(reverse("coa_import"),{"review_stage":"confirm","review_token":"nonexistent"})
        self.assertContains(response,"Preview expired")

    def test_manual_payment_blank_vendor_serial(self):
        url=reverse("vendor_payment_create")
        response=self.client.get(url)
        self.assertContains(response,"PAY-00001")
        data={
            "payment_date":"2026-12-01", "vendor":"", "number":"PAY-00001", "initial_serial":"PAY-00001",
            "payment_account":self.ap.pk,"accounts_payable_account":self.ap.pk,"currency":"USD","payment_method":"Cash",
            "transaction_mode":"expense","save_action":"post",
            "alloc-TOTAL_FORMS":"0","alloc-INITIAL_FORMS":"0","alloc-MIN_NUM_FORMS":"0","alloc-MAX_NUM_FORMS":"1000",
            "charge-TOTAL_FORMS":"1","charge-INITIAL_FORMS":"0","charge-MIN_NUM_FORMS":"0","charge-MAX_NUM_FORMS":"1000",
            "charge-0-memo":"Expense","charge-0-amount":"100.00","charge-0-account":self.exp.pk,"charge-0-tax_code":"VAT10"
        }
        response=self.client.post(url,data)
        self.assertEqual(response.status_code,302, response.context["form"].errors if response.context else "")
        pay=VendorPayment.objects.get()
        self.assertEqual(pay.vendor.name,"General Vendor")
        self.assertEqual(pay.number,"PAY-00001")
        self.assertEqual(pay.total_amount,Decimal("110.00"))
        self.assertTrue(pay.journal_entry.is_balanced)
        self.assertRedirects(self.client.get(reverse("journal_edit",args=[pay.journal_entry_id])),reverse("vendor_payment_edit",args=[pay.pk]),fetch_redirect_response=False)
        self.assertContains(self.client.get(url),"PAY-00002")

    def test_stock_import_and_vendor_bulk_status(self):
        url=reverse("stock_item_import_excel")
        r=self.upload(url,["ITEM_CODE","ITEM_NAME","COST_PRICE","SALE_PRICE"],[["IT1","Import Item",4,7]])
        self.assertTrue(r.context["can_confirm"],r.context.get("errors"))
        self.assertFalse(Item.objects.filter(code="IT1").exists())
        self.confirm(url,r)
        self.assertEqual(Item.objects.get(code="IT1").sale_price,Decimal("7"))
        vendor=Vendor.objects.create(company=self.company,name="Active")
        url=reverse("vendor_center")
        r=self.client.post(url,{"action":"deactivate","selected":[vendor.pk]})
        self.assertTrue(r.context["can_confirm"],r.context.get("errors"))
        vendor.refresh_from_db();self.assertTrue(vendor.is_active)
        self.confirm(url,r)
        vendor.refresh_from_db();self.assertFalse(vendor.is_active)

    def test_journal_preview(self):
        url=reverse("accounting_import_excel")
        headers=["Date","Reference","Account","Description","Debit","Credit","Entry description"]
        r=self.upload(url,headers,[["2026-12-01","JR1","6100","Test",100,0,"Test"],["2026-12-01","JR1","1110","Test",0,100,"Test"]])
        self.assertTrue(r.context["can_confirm"],r.context.get("errors"))
        self.assertEqual(JournalEntry.objects.count(),0)
        self.confirm(url,r)
        self.assertTrue(JournalEntry.objects.get().is_balanced)

    def test_inclusive_purchase_import_preview_and_confirm(self):
        url = reverse("bulk_import_document", args=["purchase-bills"])
        item = Item.objects.create(company=self.company, code="I1", name="Goods", inventory_account=self.exp)
        row1 = ["PB-Incl","2026-12-01","","","","","","","Office supplies","","","6100","VAT10_INCL",100]
        row2 = ["PB-Incl","2026-12-01","","","","","",item.code,"Goods",3,33.33,"6100","VAT10_INCL",99.99]
        result = self.upload(url, CONFIG["purchase-bills"][2], [row1,row2], action="import")
        self.assertTrue(result.context["can_confirm"], result.context.get("errors"))
        self.assertContains(result,"VAT 10% Inclusive")
        self.assertContains(result,"181.81")
        self.assertContains(result,"18.18")
        self.assertContains(result,"199.99")
        self.assertFalse(PurchaseBill.objects.exists())
        for mode, expected in [("VAT10", "219.99"), ("VAT0", "199.99"), ("NA", "199.99"), ("VAT10_INCL", "199.99")]:
            result = self.client.post(url, {"review_stage":"recalculate", "review_token":result.context["token"], "vat_override":mode})
            self.assertTrue(result.context["can_confirm"],result.context.get("errors"))
            self.assertContains(result,expected)
            self.assertFalse(PurchaseBill.objects.exists())
        # Confirmation must use reviewed VAT selection, not an unreviewed POST override.
        response = self.client.post(url, {"review_stage":"confirm","review_token":result.context["token"], "vat_override":"VAT10"})
        self.assertTrue(response.context["imported"])
        bill=PurchaseBill.objects.get()
        self.assertEqual(bill.subtotal,Decimal("181.81"))
        self.assertEqual(bill.vat_total,Decimal("18.18"))
        self.assertEqual(bill.total_amount,Decimal("199.99"))
        self.assertEqual(bill.expense_lines.get().net_amount, Decimal("90.91"))
        self.assertEqual(bill.item_lines.get().line_amount, Decimal("90.90"))
        self.assertTrue(bill.journal_entry.is_balanced)
        self.assertEqual(bill.journal_entry.lines.get(account=self.vat).debit,Decimal("18.18"))
        self.assertEqual(bill.journal_entry.lines.get(account=self.ap).credit,Decimal("199.99"))
        self.assertContains(self.client.get(reverse("purchase_bill_edit",args=[bill.pk])),"VAT 10% Inclusive")

    def test_manual_inclusive_purchase_bill(self):
        url = reverse("purchase_bill_create")
        self.assertContains(self.client.get(url),"VAT 10% Inclusive")
        vendor=Vendor.objects.create(company=self.company,name="Supplier")
        data={
            "vendor":vendor.pk, "bill_date":"2026-12-01", "number":"PB-MANUAL",
            "accounts_payable_account":self.ap.pk, "input_vat_account":self.vat.pk,
            "save_action":"post",
            "items-TOTAL_FORMS":"0","items-INITIAL_FORMS":"0","items-MIN_NUM_FORMS":"0","items-MAX_NUM_FORMS":"1000",
            "expenses-TOTAL_FORMS":"1","expenses-INITIAL_FORMS":"0","expenses-MIN_NUM_FORMS":"0","expenses-MAX_NUM_FORMS":"1000",
            "expenses-0-description":"Inclusive expense","expenses-0-amount":"110.00","expenses-0-account":self.exp.pk,"expenses-0-tax_code":"VAT10_INCL",
        }
        result=self.client.post(url,data)
        self.assertEqual(result.status_code,302, result.context["form"].errors if result.context else "")
        bill=PurchaseBill.objects.get()
        self.assertEqual(bill.subtotal,Decimal("100.00"))
        self.assertEqual(bill.vat_total,Decimal("10.00"))
        self.assertEqual(bill.total_amount,Decimal("110.00"))
        self.assertTrue(bill.journal_entry.is_balanced)
        self.assertContains(self.client.get(reverse("purchase_bill_detail",args=[bill.pk])),"VAT 10% Inclusive")

    def test_manual_inclusive_payment_and_print(self):
        url=reverse("vendor_payment_create")
        self.assertContains(self.client.get(url),"VAT 10% Inclusive")
        data={
            "payment_date":"2026-12-01", "vendor":"", "number":"PAY-00001", "initial_serial":"PAY-00001",
            "payment_account":self.cash.pk,"accounts_payable_account":self.ap.pk,"currency":"USD","payment_method":"Cash",
            "transaction_mode":"expense","save_action":"post",
            "alloc-TOTAL_FORMS":"0","alloc-INITIAL_FORMS":"0","alloc-MIN_NUM_FORMS":"0","alloc-MAX_NUM_FORMS":"1000",
            "charge-TOTAL_FORMS":"1","charge-INITIAL_FORMS":"0","charge-MIN_NUM_FORMS":"0","charge-MAX_NUM_FORMS":"1000",
            "charge-0-memo":"Expense","charge-0-amount":"100.00","charge-0-account":self.exp.pk,"charge-0-tax_code":"VAT10_INCL"
        }
        result=self.client.post(url,data)
        self.assertEqual(result.status_code,302, result.context["form"].errors if result.context else "")
        pay=VendorPayment.objects.get()
        self.assertEqual(pay.total_amount,Decimal("100.00"))
        charge=pay.other_charges.get()
        self.assertEqual(charge.net_amount,Decimal("90.91"))
        self.assertEqual(charge.tax_amount,Decimal("9.09"))
        self.assertTrue(pay.journal_entry.is_balanced)
        self.assertEqual(pay.journal_entry.lines.get(account=self.exp).debit,Decimal("90.91"))
        self.assertEqual(pay.journal_entry.lines.get(account=self.vat).debit,Decimal("9.09"))
        result=self.client.get(reverse("vendor_payment_print",args=[pay.pk]))
        self.assertContains(result,"90.91")
        self.assertContains(result,"9.09")
        self.assertContains(result,"VAT 10% Inclusive")

    def test_inclusive_rounding_preserves_gross(self):
        from vendors.tax import split_vat
        for cents in range(1, 301):
            gross = Decimal(cents) / 100
            net,vat,total = split_vat(gross,"VAT10_INCL")
            self.assertEqual(net+vat,gross)
            self.assertEqual(total,gross)
        self.assertEqual(split_vat(Decimal("100"),"VAT10_INCL"),(Decimal("90.91"),Decimal("9.09"),Decimal("100.00")))
        self.assertEqual(split_vat(Decimal("110"),"VAT10_INCL"),(Decimal("100.00"),Decimal("10.00"),Decimal("110.00")))
        self.assertEqual(split_vat(Decimal("100"),"VAT10"),(Decimal("100.00"),Decimal("10.00"),Decimal("110.00")))
        self.assertEqual(split_vat(Decimal("100"),"VAT0"),(Decimal("100.00"),Decimal("0.00"),Decimal("100.00")))
        self.assertEqual(split_vat(Decimal("100"),"NA"),(Decimal("100.00"),Decimal("0.00"),Decimal("100.00")))

    def test_new_payment_charge_defaults_to_vat10(self):
        form = VendorPaymentOtherChargeForm(company=self.company)
        self.assertEqual(form['tax_code'].value(), 'VAT10')
        forms = VendorPaymentOtherChargeFormSet(form_kwargs={'company': self.company})
        self.assertEqual(forms.empty_form['tax_code'].value(), 'VAT10')
        bound = VendorPaymentOtherChargeFormSet(data={
            'other_charges-TOTAL_FORMS': '1', 'other_charges-INITIAL_FORMS': '0',
            'other_charges-0-memo': '', 'other_charges-0-amount': '0',
            'other_charges-0-account': '', 'other_charges-0-tax_code': 'VAT10',
        }, form_kwargs={'company': self.company})
        self.assertFalse(bound.forms[0].has_changed())
        self.assertTrue(bound.is_valid(), bound.errors)
        old = VendorPaymentOtherCharge(tax_code='NA')
        self.assertEqual(VendorPaymentOtherChargeForm(instance=old, company=self.company)['tax_code'].value(), 'NA')

    def test_chart_import_button_and_same_origin_tabs(self):
        response = self.client.get(reverse('chart_of_accounts'))
        self.assertContains(response, reverse('coa_import'))
        self.assertContains(response, 'Import Excel')
        self.assertContains(response, 'asian_tabs.js')
        self.assertEqual(response.headers['X-Frame-Options'], 'SAMEORIGIN')
        self.assertEqual(self.client.get(reverse('coa_import_sample')).status_code, 200)

    def test_tab_rejects_stale_company_submission(self):
        response = self.client.post(reverse('coa_import'), {'ac_tab_company': '999999'})
        self.assertEqual(response.status_code, 409)
