from io import BytesIO
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from core.models import Company
from accounting.models import ChartOfAccount, JournalEntry
from accounting.bulk_import import CONFIG
from vendors.models import Vendor, PurchaseBill, VendorPayment
from customers.models import Customer, SalesInvoice, CustomerReceipt

class BulkImportTests(TestCase):
    def setUp(self):
        self.company=Company.objects.create(name="Test company")
        user=User.objects.create_superuser(username="importer",password="test")
        self.client.force_login(user)
        session=self.client.session
        session["selected_company_id"]=self.company.pk
        session.save()
        for code,kind in [("AP_CODE","liability"),("AR_CODE","asset"),("BANK_CODE","asset"),("EXP","expense"),("REV","revenue")]:
            ChartOfAccount.objects.create(company=self.company, code=code,name=code,account_type=kind,report_type="balance_sheet")
        Vendor.objects.create(company=self.company,code="V001",name="Vendor")
        Customer.objects.create(company=self.company,code="C001",name="Customer")

    def upload(self,kind,rows,action="import"):
        wb=Workbook()
        wb.active.append(CONFIG[kind][2])
        for row in rows: wb.active.append(row)
        out=BytesIO(); wb.save(out)
        response = self.client.post(reverse("bulk_import_document",args=[kind]),{
            "action":action,
            "file":SimpleUploadedFile("import.xlsx",out.getvalue(),content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        })
        if action == "import" and response.context.get("can_confirm"):
            return self.client.post(reverse("bulk_import_document",args=[kind]),{
                "review_stage": "confirm", "review_token": response.context["token"],
            })
        return response

    def test_import_all_and_rollback(self):
        bill=["PB-001","2026-01-01","V001","AP_CODE","","","", "", "Expense",2,10,"EXP","NA"]
        sale=["INV-001","2026-01-01","C001","AR_CODE","","","","Service",2,15,"REV",0,0]
        payment=CONFIG["vendor-payments"][3]
        receipt=CONFIG["customer-receipts"][3]
        response=self.upload("purchase-bills",[bill],"validate")
        self.assertTrue(response.context["can_confirm"],response.context["errors"])
        self.assertEqual(PurchaseBill.objects.count(),0)
        bad=bill.copy(); bad[0]="PB-002"; bad[2]="BAD"
        response=self.upload("purchase-bills",[bill,bad])
        self.assertTrue(response.context["errors"])
        self.assertEqual(PurchaseBill.objects.count(),0)
        for kind,row,model in [("purchase-bills",bill,PurchaseBill),("sales-invoices",sale,SalesInvoice),("vendor-payments",payment,VendorPayment),("customer-receipts",receipt,CustomerReceipt)]:
            response=self.upload(kind,[row])
            self.assertTrue(response.context["imported"],response.context["errors"])
            self.assertEqual(model.objects.filter(company=self.company).count(),1)
            response=self.upload(kind,[row])
            self.assertTrue(response.context["errors"])
            self.assertEqual(model.objects.filter(company=self.company).count(),1)
        self.assertEqual(JournalEntry.objects.filter(company=self.company).count(),4)
        self.assertTrue(all(j.is_balanced for j in JournalEntry.objects.filter(company=self.company)))
        self.assertEqual(PurchaseBill.objects.get().open_balance,0)
        self.assertEqual(SalesInvoice.objects.get().open_balance,0)

    def test_menu_and_sample(self):
        self.assertContains(self.client.get(reverse("bulk_import_home")),"Bulk Import")
        for kind,config in CONFIG.items():
            response=self.client.get(reverse("bulk_import_sample",args=[kind]))
            self.assertEqual(response.status_code,200)
            self.assertEqual(list(next(load_workbook(BytesIO(response.content)).active.values)),config[2])

    def test_payment_over_balance_and_wrong_company(self):
        bill=["PB-001","2026-01-01","V001","AP_CODE","","","","","Expense",2,10,"EXP","NA"]
        response=self.upload("purchase-bills",[bill])
        self.assertTrue(response.context["imported"],response.context["errors"])
        pay=CONFIG["vendor-payments"][3].copy()
        pay[-2]=21
        response=self.upload("vendor-payments",[pay])
        self.assertTrue(response.context["errors"])
        self.assertEqual(VendorPayment.objects.count(),0)
        self.assertEqual(PurchaseBill.objects.get().open_balance,20)
        other=Company.objects.create(name="Other company")
        Vendor.objects.create(company=other,code="OUTSIDE",name="Other vendor")
        bill[0]="PB-002"; bill[2]="OUTSIDE"
        response=self.upload("purchase-bills",[bill])
        self.assertTrue(response.context["errors"])
        self.assertEqual(PurchaseBill.objects.count(),1)

    def test_multiple_lines_one_document(self):
        row=["PB-003","2026-01-01","V001","AP_CODE","","","","","Expense",2,10,"EXP","NA"]
        row2=row.copy();row2[8]="Second expense";row2[10]=5
        response=self.upload("purchase-bills",[row,row2])
        self.assertTrue(response.context["imported"],response.context["errors"])
        doc=PurchaseBill.objects.get()
        self.assertEqual(doc.expense_lines.count(),2)
        self.assertEqual(doc.total_amount,30)
        self.assertTrue(doc.journal_entry.is_balanced)
