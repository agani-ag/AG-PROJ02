import datetime
import io
import json
import os
import urllib.error
from datetime import date, timedelta
from unittest import mock

from django.test import TestCase, override_settings, TransactionTestCase, Client
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.models import User

from . import appusers, syncup_client
from .models import (AppUser as AppUserModel, Customer, Book, BookLog, Employee,
                     Invoice, ChequeLeaf)


class ProductsListTests(TestCase):
    """The migrated (server-paginated) Products list + CSV export."""
    def setUp(self):
        from .models import Product, ProductCategory
        self.user = User.objects.create_user("prodowner", password="pw12345!")
        self.client.force_login(self.user)
        self.cat = ProductCategory.objects.create(user=self.user, category_name="Cement")
        for i in range(30):
            Product.objects.create(user=self.user, model_no=f"MDL-{i:03d}",
                                   product_name=f"Widget {i}", product_category=self.cat,
                                   product_rate_with_gst=100 + i)
        Product.objects.create(user=self.user, model_no="SPECIAL-1", product_name="Findable Gadget")

    def test_list_paginates(self):
        r = self.client.get(reverse("products"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'class="gs"')          # new design system in use
        self.assertContains(r, "31 products")          # total count shown
        # 25 per page → only 25 rows rendered, not all 31
        self.assertEqual(r.content.decode().count('class="prim"'), 25)
        r2 = self.client.get(reverse("products"), {"page": 2})
        self.assertEqual(r2.content.decode().count('class="prim"'), 6)

    def test_search_filters(self):
        # icontains search (case-insensitive); model uppercases product_name on save.
        r = self.client.get(reverse("products"), {"q": "Findable"})
        self.assertContains(r, "SPECIAL-1")
        self.assertNotContains(r, "MDL-000")

    def test_category_filter(self):
        r = self.client.get(reverse("products"), {"cat": self.cat.id})
        self.assertContains(r, "30 products")

    def test_csv_export_all_rows(self):
        r = self.client.get(reverse("products_export"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/csv")
        body = r.content.decode()
        self.assertIn("Model No,Product Name,Category", body)
        # header + 31 rows
        self.assertEqual(len([ln for ln in body.splitlines() if ln.strip()]), 32)

    def test_export_respects_search(self):
        r = self.client.get(reverse("products_export"), {"q": "Findable"})
        lines = [ln for ln in r.content.decode().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)  # header + 1 match

    def _form_post(self, model_no):
        return {
            'model_no': model_no, 'product_name': 'New One', 'product_hsn': '1234',
            'product_gst_percentage': 18, 'product_purchase_rate': 100,
            'product_rate_with_gst': 150, 'product_discount': 5,
            'product_division_category': '', 'product_model_category': '',
            'product_colour': '', 'product_image_url': '', 'product_category': '',
        }

    def test_add_product_via_form(self):
        from .models import Product
        r = self.client.post(reverse("product_add"), self._form_post("NEWPROD-1"))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Product.objects.filter(user=self.user, model_no="NEWPROD-1").exists())

    def test_edit_product_via_form(self):
        from .models import Product
        p = Product.objects.create(user=self.user, model_no="EDIT-ME", product_name="Old")
        data = self._form_post("EDIT-ME"); data['product_name'] = "Renamed"
        r = self.client.post(reverse("product_edit", args=[p.id]), data)
        self.assertEqual(r.status_code, 302)
        p.refresh_from_db()
        self.assertEqual(p.product_name, "RENAMED")  # model uppercases on save


class LoginRememberMeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("shopowner", password="pw12345!")

    def test_remember_me_persists_session(self):
        # Checked → session keeps its cookie age, so it survives a browser close.
        r = self.client.post(reverse("login_view"),
                             {"username": "shopowner", "password": "pw12345!", "remember": "1"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(self.client.session.get_expire_at_browser_close())

    def test_no_remember_expires_at_browser_close(self):
        # Unchecked → a browser-session cookie that clears on close (shared machine).
        r = self.client.post(reverse("login_view"),
                             {"username": "shopowner", "password": "pw12345!"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.client.session.get_expire_at_browser_close())


class CustomerInsightsTests(TestCase):
    """Point-of-billing 'know your customer' endpoint (Group A + price history)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='shop', password='x')
        cls.customer = Customer.objects.create(
            user=cls.user, customer_name='Acme Traders',
            customer_phone='9876543210', credit_limit=2000,
        )
        cls.book = Book.objects.create(user=cls.user, customer=cls.customer, current_balance=-700)

        # A ₹1000 purchase 40 days ago; a ₹300 payment today. Outstanding = 700.
        BookLog.objects.create(
            parent_book=cls.book, change_type=1, change=1000,
            date=timezone.now() - timedelta(days=40),
        )
        BookLog.objects.create(parent_book=cls.book, change_type=0, change=300, date=timezone.now())

        # One recent order with a single line item.
        cls.invoice = Invoice.objects.create(
            user=cls.user, invoice_number=1, invoice_date=date.today(),
            invoice_customer=cls.customer, is_gst=True,
            invoice_json=json.dumps({
                'invoice_total_amt_with_gst': 500,
                'invoice_total_amt_sgst': 45, 'invoice_total_amt_cgst': 45,
                'items': [{
                    'invoice_model_no': 'M1', 'invoice_product': 'Widget',
                    'invoice_qty': 2, 'invoice_rate_with_gst': 250,
                }],
            }),
        )

        ChequeLeaf.objects.create(
            user=cls.user, cheque_number='CHQ-BOUNCE-1',
            status='BOUNCED', payee_name='Acme Traders',
        )

    def setUp(self):
        self.client.force_login(self.user)

    def _get(self):
        resp = self.client.get(reverse('customer_insights'), {'customer': self.customer.id})
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    def test_outstanding_and_status(self):
        data = self._get()
        self.assertTrue(data['ok'])
        self.assertEqual(data['status'], 'owes')
        self.assertAlmostEqual(data['outstanding'], 700.0)

    def test_aging_uses_oldest_open_purchase(self):
        # 1000 purchased, only 300 settled → oldest purchase (~40d) is still open.
        # Allow 40/41 for the UTC/local date boundary at run time.
        self.assertIn(self._get()['oldest_unpaid_days'], (40, 41))

    def test_last_payment(self):
        self.assertAlmostEqual(self._get()['last_payment']['amount'], 300.0)

    def test_last_order(self):
        lo = self._get()['last_order']
        self.assertAlmostEqual(lo['amount'], 500.0)
        self.assertEqual(lo['days_ago'], 0)

    def test_bounced_cheque_flag(self):
        self.assertEqual(self._get()['bounced_cheques'], 1)

    def test_credit_headroom(self):
        data = self._get()
        self.assertAlmostEqual(data['credit_limit'], 2000.0)
        self.assertAlmostEqual(data['credit_available'], 1300.0)  # 2000 - 700

    def test_price_history_and_usual_items(self):
        data = self._get()
        self.assertAlmostEqual(data['product_last_prices']['M1'], 250.0)
        self.assertTrue(any(i['model_no'] == 'M1' for i in data['usual_items']))

    def test_scoped_to_user(self):
        other = User.objects.create_user(username='other', password='x')
        self.client.force_login(other)
        resp = self.client.get(reverse('customer_insights'), {'customer': self.customer.id})
        self.assertEqual(resp.status_code, 404)

    def test_bad_request_without_customer(self):
        self.assertEqual(self.client.get(reverse('customer_insights')).status_code, 400)


class CustomerSyncUpMarkerTests(TestCase):
    """The Customers list shows who is actually on SyncUp: a green tick for a customer who has
    opened the app, a grey dot for a live login not opened yet, nothing otherwise."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="shop", password="x")

    def setUp(self):
        self.client.force_login(self.user)

    def _cust(self, name, phone, **state):
        # A customer with a number gets an AppUser from identity; set its login state directly.
        c = Customer.objects.create(user=self.user, customer_name=name, customer_phone=phone)
        person = _person_of(c)
        if state:
            AppUserModel.objects.filter(pk=person.pk).update(**state)
        return c

    def test_syncup_state_property(self):
        A = AppUserModel.LOGIN_ACTIVE
        self.assertEqual(AppUserModel(login_status=A, connection="enabled", app_opens=2)
                         .syncup_state, "using")
        self.assertEqual(AppUserModel(login_status=A, connection="", app_opens=0)
                         .syncup_state, "connected")
        self.assertEqual(AppUserModel(login_status=A, connection="disabled", app_opens=5)
                         .syncup_state, "")                      # they switched us off
        self.assertEqual(AppUserModel(login_status=AppUserModel.LOGIN_NONE).syncup_state, "")

    def test_the_list_marks_using_and_connected(self):
        self._cust("USING CO", "9000000001", login_status=AppUserModel.LOGIN_ACTIVE,
                   connection="enabled", app_opens=4)
        self._cust("CONNECTED CO", "9000000002", login_status=AppUserModel.LOGIN_ACTIVE,
                   connection="", app_opens=0)
        self._cust("OFFLINE CO", "9000000003")                   # a login was never issued
        html = self.client.get(reverse("customers")).content.decode()
        self.assertEqual(html.count('class="su-m using"'), 1)
        self.assertEqual(html.count('class="su-m conn"'), 1)
        self.assertEqual(html.count('su-m'), 2)                   # the third customer has none


class TodaySummaryTests(TestCase):
    """Running tally + GST set-aside meter (Group C)."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username='shop2', password='x')
        cls.customer = Customer.objects.create(user=cls.user, customer_name='Beta')
        Invoice.objects.create(
            user=cls.user, invoice_number=1, invoice_date=date.today(),
            invoice_customer=cls.customer, is_gst=True,
            invoice_json=json.dumps({
                'invoice_total_amt_with_gst': 500,
                'invoice_total_amt_sgst': 45, 'invoice_total_amt_cgst': 45,
            }),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_today_sales_and_gst(self):
        data = self.client.get(reverse('today_summary')).json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['invoice_count'], 1)
        self.assertAlmostEqual(data['sales_total'], 500.0)
        self.assertAlmostEqual(data['gst_month'], 90.0)  # 45 + 45


class MobileAuthTests(TestCase):
    """Signed-token auth for the /m/ mobile web pages (Phase 1 foundation)."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, Employee
        cls.owner = User.objects.create_user(username="owner", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Acme Distributors")
        cls.customer = Customer.objects.create(
            user=cls.owner, customer_name="Beta Store", customer_phone="9876543210",
            is_mobile_user=True,
        )
        book = Book.objects.create(user=cls.owner, customer=cls.customer, current_balance=-1500)
        BookLog.objects.create(parent_book=book, change_type=1, change=1500)   # ₹1500 purchase → owes 1500
        cls.emp = Employee.objects.create(business=cls.owner, name="Rep One", email="rep1@syncup.local")

    def test_customer_token_grants_access_and_shows_dues(self):
        token = _app_token(self.customer)
        resp = self.client.get("/m/customer/", {"t": token})           # token → session
        self.assertEqual(resp.status_code, 302)                        # redirects to clean URL
        resp2 = self.client.get("/m/customer/")                        # rides the session
        self.assertEqual(resp2.status_code, 200)
        self.assertContains(resp2, "BETA STORE")                       # name (upper-cased on save)
        self.assertContains(resp2, "1,500")                            # outstanding shown (Indian format)

    def test_auth_survives_session_wipe(self):
        # The magic-link identity lives in its own m_auth cookie, so a desktop logout
        # (which flushes the shared Django session) must NOT sign the phone out.
        from .mobile_auth import _COOKIE
        self.client.get("/m/customer/", {"t": _app_token(self.customer)})
        self.assertIn(_COOKIE, self.client.cookies)                    # durable cookie set
        s = self.client.session
        s.flush()                                                      # simulate desktop logout
        resp = self.client.get("/m/customer/")                         # rides the m_auth cookie
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "BETA STORE")

    def test_invalid_token_denied(self):
        resp = self.client.get("/m/customer/", {"t": "tampered.token.value"})
        self.assertEqual(resp.status_code, 403)

    def test_no_token_no_session_denied(self):
        self.assertEqual(self.client.get("/m/customer/").status_code, 403)

    def test_customer_cannot_reach_employee_pages(self):
        self.client.get("/m/customer/", {"t": _app_token(self.customer)})  # customer session
        self.assertEqual(self.client.get("/m/employee/").status_code, 403)          # role-gated

    def test_employee_token_grants_access(self):
        token = _app_token(self.emp)
        self.client.get("/m/employee/", {"t": token})
        resp = self.client.get("/m/employee/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "ACME DISTRIBUTORS")

    def test_token_tamper_fails_verification(self):
        from .mobile_auth import verify_mobile_token
        token = _app_token(self.customer)
        self.assertIsNotNone(verify_mobile_token(token))
        self.assertIsNone(verify_mobile_token(token + "x"))


class MobileScreensTests(TestCase):
    """Customer + employee mobile screens render and behave (Phase 2/3)."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, Quotation, Employee
        cls.owner = User.objects.create_user("own2", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Shop", business_phone="9999999999")
        cls.emp = Employee.objects.create(business=cls.owner, name="Field Staff", email="fs1@syncup.local")
        cls.cust = Customer.objects.create(
            user=cls.owner, customer_name="Cust One", customer_phone="9876543210",
            collection_day=1, is_mobile_user=True,
        )
        cls.book = Book.objects.create(user=cls.owner, customer=cls.cust, current_balance=-500)
        BookLog.objects.create(parent_book=cls.book, change_type=1, change=500)
        cls.inv = Invoice.objects.create(
            user=cls.owner, invoice_number=1, invoice_date=date.today(), invoice_customer=cls.cust,
            is_gst=True, invoice_json=json.dumps({
                "invoice_total_amt_with_gst": 500, "invoice_total_amt_without_gst": 424,
                "invoice_total_amt_cgst": 38, "invoice_total_amt_sgst": 38,
                "items": [{"invoice_model_no": "M1", "invoice_product": "Widget",
                           "invoice_qty": 2, "invoice_amt_with_gst": 500}],
            }),
        )
        Quotation.objects.create(user=cls.owner, quotation_number=1, quotation_date=date.today(),
                                 quotation_customer=cls.cust, quotation_json="{}", status="DRAFT")

    def _cust(self):
        self.client.get("/m/customer/", {"t": _app_token(self.cust)})

    def _emp(self):
        self.client.get("/m/employee/", {"t": _app_token(self.emp)})

    def test_customer_screens_render(self):
        self._cust()
        for name, args in [("m_customer_home", []), ("m_customer_books", []),
                           ("m_customer_invoices", []), ("m_customer_invoice", [self.inv.id]),
                           ("m_customer_orders", []), ("m_customer_profile", [])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)

    def test_customer_cannot_open_foreign_invoice(self):
        other = Customer.objects.create(user=self.owner, customer_name="Other",
                                        customer_phone="9876500051", is_mobile_user=True)
        self.client.get("/m/customer/", {"t": _app_token(other)})
        self.assertEqual(self.client.get(reverse("m_customer_invoice", args=[self.inv.id])).status_code, 404)

    def test_employee_screens_render(self):
        self._emp()
        for name, args in [("m_employee_home", []), ("m_employee_customers", []),
                           ("m_employee_customer", [self.cust.id]), ("m_employee_invoices", []),
                           ("m_employee_collections", []), ("m_employee_orders", [])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)

    def test_mobile_list_and_detail_show_the_syncup_marker(self):
        person = _person_of(self.cust)
        AppUserModel.objects.filter(pk=person.pk).update(
            login_status=AppUserModel.LOGIN_ACTIVE, connection="enabled", app_opens=3)
        self._emp()
        self.assertIn("su su-on", self.client.get(reverse("m_employee_customers")).content.decode())
        self.assertIn("su su-on", self.client.get(
            reverse("m_employee_customer", args=[self.cust.id])).content.decode())

    def _pay(self, amount=200):
        return self.client.post(reverse("m_employee_record_payment", args=[self.cust.id]),
                                data=json.dumps({"amount": amount, "note": "part"}),
                                content_type="application/json")

    def test_employee_payment_is_pending(self):
        # A regular employee's payment is held pending — balance does NOT move.
        self._emp()
        r = self._pay(200)
        self.assertTrue(r.json()["pending"])
        self.book.refresh_from_db()
        self.assertAlmostEqual(self.book.current_balance, -500.0)   # unchanged until approved

    def test_admin_payment_posts_immediately(self):
        self.emp.postings.filter(is_home=True).update(is_admin=True)
        self._emp()
        r = self._pay(200)
        self.assertFalse(r.json()["pending"])
        self.book.refresh_from_db()
        self.assertAlmostEqual(self.book.current_balance, -300.0)   # applied at once

    def test_admin_approves_pending_payment(self):
        from .models import BookLog
        # Employee records a pending payment...
        self._emp()
        self._pay(200)
        pending = BookLog.objects.get(parent_book=self.book, is_active=False, change_type=0)
        self.book.refresh_from_db()
        self.assertAlmostEqual(self.book.current_balance, -500.0)
        # ...then an admin approves it → it posts to the ledger.
        self.emp.postings.filter(is_home=True).update(is_admin=True)
        self._emp()
        r = self.client.post(reverse("m_employee_approval_act", args=[pending.id]),
                             data=json.dumps({"action": "approve"}), content_type="application/json")
        self.assertTrue(r.json()["approved"])
        self.book.refresh_from_db()
        self.assertAlmostEqual(self.book.current_balance, -300.0)

    def test_regular_employee_cannot_open_approvals(self):
        self._emp()
        self.assertEqual(self.client.get(reverse("m_employee_approvals")).status_code, 403)

    def test_employee_customer_scoped(self):
        # employee of one business can't open another business's customer
        stranger = User.objects.create_user("own3", password="x")
        foreign = Customer.objects.create(user=stranger, customer_name="Foreign")
        self._emp()
        self.assertEqual(self.client.get(reverse("m_employee_customer", args=[foreign.id])).status_code, 404)

    def test_admin_sees_dashboard_regular_does_not(self):
        # Regular employee: today's tally + payment-collection progress, but not
        # the full-business financial summary.
        self._emp()
        r = self.client.get(reverse("m_employee_home"))
        self.assertNotContains(r, "Overall Summary")
        self.assertContains(r, "Payment Collection")
        # Promote to admin → full dashboard appears.
        self.emp.postings.filter(is_home=True).update(is_admin=True)
        r2 = self.client.get(reverse("m_employee_home"))
        self.assertContains(r2, "Overall Summary")
        self.assertContains(r2, "Payment Collection")

    def test_my_sales_filter(self):
        self.inv.assigned_employee = self.emp
        self.inv.save(update_fields=["assigned_employee"])
        self._emp()
        # "My sales" filters to invoices credited to this employee, with a total.
        r = self.client.get(reverse("m_employee_invoices"), {"mine": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.context["mine"])
        self.assertEqual(len(r.context["rows"]), 1)          # only the related invoice
        self.assertAlmostEqual(r.context["rows"][0]["amount"], 500.0)
        # "All" view still shows it, flagged as mine.
        r2 = self.client.get(reverse("m_employee_invoices"))
        self.assertTrue(r2.context["rows"][0]["mine"])


class MobileOrderTests(TestCase):
    """Mobile order flow (/m/order): customer self-order + employee order-for-customer."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, Employee, Product, Quotation
        cls.Quotation = Quotation
        cls.owner = User.objects.create_user("mo_owner", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Mobile Shop", business_phone="9000000000")
        cls.emp = Employee.objects.create(business=cls.owner, name="Rep", email="rep@x.local")
        cls.cust = Customer.objects.create(user=cls.owner, customer_name="Buyer One", customer_phone="9111111111", is_mobile_user=True)
        cls.p1 = Product.objects.create(user=cls.owner, model_no="M1", product_name="Widget",
                                        product_rate_with_gst=118, product_gst_percentage=18, product_discount=0)
        cls.p2 = Product.objects.create(user=cls.owner, model_no="M2", product_name="Gadget",
                                        product_rate_with_gst=236, product_gst_percentage=18, product_discount=0)

    def _cust_session(self):
        self.client.get("/m/customer/", {"t": _app_token(self.cust)})

    def _emp_session(self):
        self.client.get("/m/employee/", {"t": _app_token(self.emp)})

    def test_order_screen_renders_for_customer(self):
        self._cust_session()
        r = self.client.get(reverse("m_order"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "WIDGET")             # product name upper-cased on save

    def test_customer_has_place_order_entry(self):
        # The customer starts an order from the Orders tab.
        self._cust_session()
        r = self.client.get(reverse("m_customer_orders"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, reverse("m_order"))        # "Place a new order" link present

    def test_employee_without_customer_sees_picker(self):
        self._emp_session()
        r = self.client.get(reverse("m_order"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "BUYER ONE")          # customer picker (name upper-cased on save)

    def test_customer_checkout_creates_draft(self):
        self._cust_session()
        r = self.client.post(reverse("m_order_checkout"),
                             data=json.dumps({"items": [{"id": self.p1.id, "qty": 2}], "is_gst": False}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d["ok"])
        q = self.Quotation.objects.get(id=d["quotation_id"])
        # A fresh mobile order is a DRAFT the buyer is still building — not yet submitted.
        self.assertEqual(q.status, "DRAFT")
        self.assertTrue(q.created_by_customer)
        self.assertEqual(q.quotation_customer_id, self.cust.id)

    def test_confirm_moves_draft_to_pending_and_locks_editing(self):
        q = self._draft_order()
        self.assertEqual(q.status, "DRAFT")
        r = self.client.post(reverse("m_order_confirm", args=[q.id]))
        self.assertTrue(r.json()["ok"])
        q.refresh_from_db()
        self.assertEqual(q.status, "PENDING")            # confirmed → awaiting approval
        # A confirmed order is no longer editable from mobile.
        r = self.client.post(reverse("m_order_update", args=[q.id]),
                             data=json.dumps({"items": [{"id": self.p1.id, "qty": 5}]}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_draft_hidden_from_desktop_list_until_confirmed(self):
        q = self._draft_order()
        self.client.force_login(self.owner)
        rows = self.client.get(reverse("quotations_ajax"), {"draw": 1, "start": 0, "length": 50}).json()["data"]
        self.assertNotIn(q.id, [self._row_id(x) for x in rows])   # draft cart is private to mobile
        self.client.logout()
        self._cust_session()
        self.client.post(reverse("m_order_confirm", args=[q.id]))
        self.client.force_login(self.owner)
        rows = self.client.get(reverse("quotations_ajax"), {"draw": 1, "start": 0, "length": 50}).json()["data"]
        self.assertIn(q.id, [self._row_id(x) for x in rows])      # visible once confirmed (PENDING)

    @staticmethod
    def _row_id(row):
        import re
        m = re.search(r"/quotation/(\d+)", row.get("actions", ""))
        return int(m.group(1)) if m else None

    def _total(self, q):
        return json.loads(q.quotation_json)["invoice_total_amt_with_gst"]

    def test_mobile_view_auto_syncs_price(self):
        q = self._draft_order()
        before = self._total(q)
        self.p1.product_rate_with_gst = float(self.p1.product_rate_with_gst) + 50
        self.p1.save()
        self._cust_session()
        self.client.get(reverse("m_order_detail", args=[q.id]))   # opening re-prices it
        q.refresh_from_db()
        self.assertGreater(self._total(q), before)

    def test_desktop_list_reprices_mobile_order(self):
        q = self._pending_order()          # mobile order visible on the desktop list
        before = self._total(q)
        self.p1.product_rate_with_gst = float(self.p1.product_rate_with_gst) + 30
        self.p1.save()
        self.client.force_login(self.owner)
        self.client.get(reverse("quotations_ajax"), {"draw": 1, "start": 0, "length": 50})
        q.refresh_from_db()
        self.assertGreater(self._total(q), before)   # list load re-priced it to today's rate

    def test_desktop_viewer_auto_syncs_mobile_order(self):
        q = self._pending_order()          # mobile order (created_from_cart=True)
        before = self._total(q)
        self.p1.product_rate_with_gst = float(self.p1.product_rate_with_gst) + 40
        self.p1.save()
        self.client.force_login(self.owner)
        r = self.client.get(reverse("quotation_viewer", args=[q.id]))   # opening re-prices it
        self.assertEqual(r.status_code, 200)
        q.refresh_from_db()
        self.assertGreater(self._total(q), before)

    def test_desktop_sync_and_freeze_after_invoice(self):
        from .utils import resync_quotation_prices
        q = self._draft_order()
        before = self._total(q)
        self.p1.product_rate_with_gst = float(self.p1.product_rate_with_gst) + 100
        self.p1.save()
        # Desktop Sync button re-prices and reports the change.
        self.client.force_login(self.owner)
        d = self.client.post(reverse("quotation_resync_prices", args=[q.id])).json()
        self.assertTrue(d["success"])
        self.assertTrue(d["changed"])
        q.refresh_from_db()
        self.assertGreater(self._total(q), before)
        # Once invoiced, prices are frozen — a later catalog change doesn't move it.
        q.status = "CONVERTED"
        q.save(update_fields=["status"])
        locked = self._total(q)
        self.p1.product_rate_with_gst = float(self.p1.product_rate_with_gst) + 100
        self.p1.save()
        self.assertFalse(resync_quotation_prices(q)["changed"])
        q.refresh_from_db()
        self.assertEqual(self._total(q), locked)

    def test_employee_checkout_for_customer(self):
        self._emp_session()
        r = self.client.post(reverse("m_order_checkout"),
                             data=json.dumps({"items": [{"id": self.p2.id, "qty": 1}],
                                              "is_gst": False, "customer": self.cust.id}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertTrue(d["ok"])
        q = self.Quotation.objects.get(id=d["quotation_id"])
        self.assertFalse(q.created_by_customer)
        self.assertEqual(q.quotation_customer_id, self.cust.id)
        self.assertEqual(q.order_employee_id, self.emp.id)   # order credited to the field-staff

    def test_price_is_recomputed_server_side(self):
        # A tampered qty of 0 is rejected; prices never come from the client.
        self._cust_session()
        r = self.client.post(reverse("m_order_checkout"),
                             data=json.dumps({"items": [{"id": self.p1.id, "qty": 0}]}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()["ok"])

    def test_employee_cannot_order_for_foreign_customer(self):
        stranger = User.objects.create_user("mo_stranger", password="x")
        foreign = Customer.objects.create(user=stranger, customer_name="Foreign")
        self._emp_session()
        r = self.client.post(reverse("m_order_checkout"),
                             data=json.dumps({"items": [{"id": self.p1.id, "qty": 1}],
                                              "customer": foreign.id}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def _draft_order(self):
        self._cust_session()
        r = self.client.post(reverse("m_order_checkout"),
                             data=json.dumps({"items": [{"id": self.p1.id, "qty": 1}], "is_gst": False}),
                             content_type="application/json")
        return self.Quotation.objects.get(id=r.json()["quotation_id"])

    def _pending_order(self):
        q = self._draft_order()
        self.client.post(reverse("m_order_confirm", args=[q.id]))   # buyer confirms → PENDING
        q.refresh_from_db()
        return q

    def test_pending_order_cannot_be_converted_until_approved(self):
        q = self._pending_order()
        self.assertTrue(q.needs_approval)
        self.assertFalse(q.can_be_converted())      # PENDING blocks conversion
        self.client.force_login(self.owner)
        r = self.client.post(reverse("quotation_convert_to_invoice", args=[q.id]))
        self.assertEqual(r.status_code, 400)         # can_be_converted() gate rejects it

    def test_approve_opens_conversion(self):
        q = self._pending_order()
        self.assertFalse(q.can_be_converted())       # blocked while PENDING
        self.client.force_login(self.owner)
        r = self.client.post(reverse("quotation_approve", args=[q.id]))
        self.assertTrue(r.json()["success"])
        q.refresh_from_db()
        self.assertEqual(q.status, "APPROVED")
        self.assertTrue(q.can_be_converted())        # now convertible


class InvoiceAssignEmployeeTests(TestCase):
    """Native invoice → employee attribution (replaces the old external proxy)."""

    def setUp(self):
        from .models import Employee, UserProfile
        self.owner = User.objects.create_user("ia_owner", password="x")
        UserProfile.objects.create(user=self.owner, business_title="Shop")
        self.emp = Employee.objects.create(business=self.owner, name="Ravi")
        self.cust = Customer.objects.create(user=self.owner, customer_name="C")
        self.inv = Invoice.objects.create(
            user=self.owner, invoice_number=1, invoice_date=date.today(),
            invoice_customer=self.cust, is_gst=False,
            invoice_json=json.dumps({"invoice_total_amt_with_gst": 100, "items": []}),
        )
        self.client.force_login(self.owner)

    def _url(self):
        return reverse("invoice_assign_employee", args=[self.inv.id])

    def test_get_lists_employees(self):
        d = self.client.get(self._url()).json()
        self.assertEqual(len(d["employees"]), 1)
        self.assertIsNone(d["current"])

    def test_assign_then_clear(self):
        r = self.client.post(self._url(), data=json.dumps({"employee_id": self.emp.id}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.assigned_employee_id, self.emp.id)
        self.assertIsNotNone(self.inv.assigned_employee_at)
        # Blank clears it.
        r2 = self.client.post(self._url(), data=json.dumps({"employee_id": ""}),
                              content_type="application/json")
        self.assertTrue(r2.json()["cleared"])
        self.inv.refresh_from_db()
        self.assertIsNone(self.inv.assigned_employee_id)

    def test_bulk_map_and_unmap(self):
        posting = self.emp.postings.get(is_home=True)
        inv2 = Invoice.objects.create(user=self.owner, invoice_number=2, invoice_date=date.today(),
            invoice_customer=self.cust, is_gst=False,
            invoice_json=json.dumps({"invoice_total_amt_with_gst": 50, "items": []}))
        # Bulk map both invoices to the employee.
        r = self.client.post(reverse("employee_assign_bulk", args=[posting.id]),
            data=json.dumps({"map": [self.inv.id, inv2.id], "unmap": []}), content_type="application/json")
        d = r.json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["mapped"], 2)
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.assigned_employee_id, self.emp.id)
        # Bulk unmap one; only invoices currently credited to this employee are cleared.
        r = self.client.post(reverse("employee_assign_bulk", args=[posting.id]),
            data=json.dumps({"map": [], "unmap": [self.inv.id]}), content_type="application/json")
        self.assertEqual(r.json()["unmapped"], 1)
        self.inv.refresh_from_db()
        self.assertIsNone(self.inv.assigned_employee_id)

    def test_pick_shows_current_assignment(self):
        posting = self.emp.postings.get(is_home=True)
        self.inv.assigned_employee = self.emp
        self.inv.save()
        d = self.client.get(reverse("employee_invoices_pick", args=[posting.id])).json()
        row = next(x for x in d["rows"] if x["id"] == self.inv.id)
        self.assertTrue(row["mine"])
        self.assertEqual(row["assigned"], "RAVI")   # employee name upper-cased on save

    def test_cannot_assign_foreign_employee(self):
        from .models import Employee
        other = User.objects.create_user("ia_other", password="x")
        foreign = Employee.objects.create(business=other, name="X")
        r = self.client.post(self._url(), data=json.dumps({"employee_id": foreign.id}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_foreign_invoice_404(self):
        other = User.objects.create_user("ia_stranger", password="x")
        foreign_inv = Invoice.objects.create(
            user=other, invoice_number=1, invoice_date=date.today(), is_gst=False,
            invoice_json=json.dumps({"invoice_total_amt_with_gst": 1, "items": []}),
        )
        r = self.client.get(reverse("invoice_assign_employee", args=[foreign_inv.id]))
        self.assertEqual(r.status_code, 404)

    def test_employee_statement_lists_assigned_with_total(self):
        self.inv.assigned_employee = self.emp
        self.inv.save(update_fields=["assigned_employee"])
        r = self.client.get(reverse("employee_invoices", args=[self.emp.id]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["record_count"], 1)
        self.assertAlmostEqual(r.context["grand_total"], 100.0)   # from invoice_json
        self.assertContains(r, "RAVI")                            # employee name (upper-cased)

    def test_statement_scoped_to_business(self):
        other = User.objects.create_user("ia_boss2", password="x")
        from .models import Employee
        foreign_emp = Employee.objects.create(business=other, name="Z")
        r = self.client.get(reverse("employee_invoices", args=[foreign_emp.id]))
        self.assertEqual(r.status_code, 404)


class EmployeeManagementTests(TestCase):
    """Desktop management of a business's mobile employees."""

    def setUp(self):
        self.owner = User.objects.create_user("boss", password="x")
        self.client.force_login(self.owner)

    def test_add_employee(self):
        from .models import Employee
        r = self.client.post(reverse("employee_add"), {
            "name": "Ravi", "email": "Ravi@X.com", "phone": "9876543210",
            "address": "Main St", "is_active": "on",
        })
        self.assertEqual(r.status_code, 302)
        emp = Employee.objects.get(business=self.owner, name="RAVI")   # name upper-cased on save
        self.assertEqual(emp.email, "ravi@x.com")                     # email lower-cased on save

    def test_employee_scoped_to_business(self):
        from .models import Employee
        other = User.objects.create_user("other", password="x")
        emp = Employee.objects.create(business=other, name="X")
        self.assertEqual(self.client.get(reverse("employee_edit", args=[emp.id])).status_code, 404)

    def test_mobile_link_endpoints(self):
        # The old link endpoints are gone: customer logins come from the console, and the
        # employee edit page copies the employee's link directly (no endpoint).
        from django.urls import NoReverseMatch
        for name in ("customer_mobile_link", "employee_mobile_link", "employee_revoke"):
            with self.assertRaises(NoReverseMatch):
                reverse(name, args=[1])

    def test_employee_share_and_add(self):
        from .models import Employee, EmployeePosting, UserProfile
        other = User.objects.create_user("otherboss", password="x")
        UserProfile.objects.create(user=other, business_title="Other Co")
        emp = Employee.objects.create(business=self.owner, name="Rep")   # home posting auto-created

        # The other business pulls the person in with their employee share code.
        self.client.force_login(other)
        d = self.client.get(reverse("employee_share_lookup"), {"code": emp.share_code}).json()
        self.assertTrue(d["ok"]); self.assertEqual(d["name"], "REP")
        self.client.post(reverse("employee_add_shared"), {"share_code": emp.share_code})
        self.assertTrue(EmployeePosting.objects.filter(employee=emp, business=other, is_home=False).exists())

        # covered_businesses = home + shared.
        covered = set(emp.covered_businesses().values_list("id", flat=True))
        self.assertEqual(covered, {self.owner.id, other.id})

    def test_own_employee_not_shareable_to_self(self):
        from .models import Employee
        emp = Employee.objects.create(business=self.owner, name="Rep")
        d = self.client.get(reverse("employee_share_lookup"), {"code": emp.share_code}).json()
        self.assertFalse(d["ok"])   # your own employee

    def test_edit_page_copies_the_employee_app_link(self):
        """The home business can copy the person's GSTSync /m/ quick-login link, and it really
        opens — as a browser sign-in with no SyncUp needed, and also once SyncUp is on."""
        from .models import Employee, UserProfile
        UserProfile.objects.create(user=self.owner, business_title="Boss Co")
        emp = Employee.objects.create(business=self.owner, name="Ravi", phone="9876500061",
                                      is_mobile_user=True)
        url = reverse("employee_edit", args=[emp.postings.get(is_home=True).id])
        # No SyncUp login needed — the GSTSync-native web quick-login link is there at once.
        r = self.client.get(url)
        self.assertContains(r, "Copy app link")
        link = r.context["app_link"]
        self.assertIn("/m/?t=", link)
        # It really opens for a fresh browser (the token is dropped → a redirect).
        self.client.logout()
        self.assertEqual(self.client.get(link.split("testserver", 1)[1]).status_code, 302)
        # A SyncUp login plus a public https address then serves the same button over https.
        self.client.force_login(self.owner)
        _live_person(emp)
        _syncup_on()
        self.assertTrue(self.client.get(url).context["app_link"].startswith(
            "https://gstsync.test/m/?t="))

    def test_no_app_link_while_switched_off_or_for_a_shared_employee(self):
        from .models import Employee, EmployeePosting, UserProfile
        UserProfile.objects.create(user=self.owner, business_title="Boss Co")
        emp = Employee.objects.create(business=self.owner, name="Ravi")
        other = User.objects.create_user("sharer", password="x")
        UserProfile.objects.create(user=other, business_title="Other Co")
        shared = EmployeePosting.objects.create(employee=emp, business=other, is_home=False)
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse("employee_edit", args=[shared.id])),
                               "Copy app link")
        Employee.objects.filter(pk=emp.pk).update(is_active=False)
        self.client.force_login(self.owner)
        home = emp.postings.get(is_home=True)
        self.assertNotContains(self.client.get(reverse("employee_edit", args=[home.id])),
                               "Copy app link")


class MultiBusinessTests(TestCase):
    """Multi-business: customer consolidation by phone, employee explicit coverage + switcher."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, Employee
        gst = "33ABCDE1234F1Z5"
        cls.a = User.objects.create_user("bizA", password="x")
        UserProfile.objects.create(user=cls.a, business_title="Shop A", business_gst=gst)
        cls.b = User.objects.create_user("bizB", password="x")
        UserProfile.objects.create(user=cls.b, business_title="Shop B", business_gst=gst)
        # Same real customer at two shops — the same mobile number IS the link.
        cls.ca = Customer.objects.create(user=cls.a, customer_name="Ram", customer_phone="9876500001",
                                         customer_gst="29ABCDE1234F1Z5", is_mobile_user=True)
        cls.cb = Customer.objects.create(user=cls.b, customer_name="Ram", customer_phone="9876500001",
                                         customer_gst="29ABCDE1234F1Z5", is_mobile_user=True)
        Book.objects.create(user=cls.a, customer=cls.ca, current_balance=-100)
        Book.objects.create(user=cls.b, customer=cls.cb, current_balance=-250)
        from .models import EmployeePosting
        cls.emp = Employee.objects.create(business=cls.a, name="Rep", phone="9876500002")
        EmployeePosting.objects.create(employee=cls.emp, business=cls.b, is_active=True)  # shared @ B

    def test_customer_consolidated_total(self):
        self.client.get("/m/customer/", {"t": _app_token(_person_of(self.ca))})
        r = self.client.get("/m/customer/")
        self.assertContains(r, "350")            # 100 + 250 across the group
        self.assertContains(r, "SHOP A")         # business titles upper-cased on save
        self.assertContains(r, "SHOP B")

    def test_customer_switch_scopes_ledger(self):
        self.client.get("/m/customer/", {"t": _app_token(_person_of(self.ca))})
        r = self.client.get("/m/customer/books", {"biz": self.b.id})   # switch to Shop B
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "250")            # B's due

    def test_employee_coverage_and_switch(self):
        self.client.get("/m/employee/", {"t": _app_token(self.emp)})
        self.assertEqual(self.client.get("/m/employee/customers", {"biz": self.b.id}).status_code, 200)

    def test_employee_invalid_biz_falls_back(self):
        stranger = User.objects.create_user("bizC", password="x")
        from .models import UserProfile
        UserProfile.objects.create(user=stranger, business_title="Shop C", business_gst="OTHERGST")
        self.client.get("/m/employee/", {"t": _app_token(self.emp)})
        # not in coverage → ignored, stays valid (no crash / no 403)
        self.assertEqual(self.client.get("/m/employee/customers", {"biz": stranger.id}).status_code, 200)


class BankDetailsScopingTests(TestCase):
    """A business must only ever see/select its OWN bank accounts (per-business isolation)."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, BankDetails
        cls.BankDetails = BankDetails
        cls.a = User.objects.create_user("bank_a", password="x")
        cls.b = User.objects.create_user("bank_b", password="x")
        pa = UserProfile.objects.create(user=cls.a, business_title="A")
        pb = UserProfile.objects.create(user=cls.b, business_title="B")
        cls.bank_a = BankDetails.objects.create(user=cls.a, account_name="A ACC", account_number="1",
                                                bank_name="BANK", whom_account=0, business_account=pa)
        cls.bank_b = BankDetails.objects.create(user=cls.b, account_name="B ACC", account_number="2",
                                                bank_name="BANK", whom_account=0, business_account=pb)

    def test_profile_form_scopes_bank_choices_to_own_business(self):
        from .forms import UserProfileForm
        ids = set(UserProfileForm(user=self.a).fields['bankdetails'].queryset.values_list('id', flat=True))
        self.assertIn(self.bank_a.id, ids)
        self.assertNotIn(self.bank_b.id, ids)       # B's bank must never be selectable by A

    def test_customer_form_scopes_customer_banks(self):
        from .forms import CustomerForm
        ca = self.BankDetails.objects.create(user=self.a, account_name="CA", account_number="3",
                                             bank_name="B", whom_account=1)
        cb = self.BankDetails.objects.create(user=self.b, account_name="CB", account_number="4",
                                             bank_name="B", whom_account=1)
        ids = set(CustomerForm(user=self.a).fields['bankdetails'].queryset.values_list('id', flat=True))
        self.assertIn(ca.id, ids)
        self.assertNotIn(cb.id, ids)

    def test_bank_edit_denies_other_business(self):
        self.client.force_login(self.a)
        # A cannot open B's bank record — the view is scoped by user, so it 404s.
        self.assertEqual(self.client.get(reverse("bank_details_edit", args=[self.bank_b.id])).status_code, 404)
        self.assertEqual(self.client.get(reverse("bank_details_edit", args=[self.bank_a.id])).status_code, 200)


class MobileToggleTests(TestCase):
    """The customer 'Mobile User' toggle gates app access — and it's per business."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.owner = User.objects.create_user("tog_owner", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Tog Shop")

    def _open(self, cust):
        return self.client.get("/m/customer/", {"t": _app_token(cust)})

    def test_toggle_off_denies_access(self):
        c = Customer.objects.create(user=self.owner, customer_name="Off",
                                    customer_phone="9876500023", is_mobile_user=False)
        r = self._open(c)
        self.assertEqual(r.status_code, 403)                 # inactive for mobile → denied
        self.assertContains(r, "Mobile access turned off", status_code=403)   # deactivation message
        self.assertContains(r, "contact the business owner", status_code=403)

    def test_invalid_token_shows_session_expired(self):
        r = self.client.get("/m/customer/", {"t": "not.a.valid.token"})
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "Session expired", status_code=403)   # not the deactivation message

    def test_toggle_on_grants_access(self):
        c = Customer.objects.create(user=self.owner, customer_name="On",
                                    customer_phone="9876500021", is_mobile_user=True)
        self.assertEqual(self._open(c).status_code, 302)     # token accepted → redirect to clean URL

    def test_toggle_is_per_business(self):
        from .models import UserProfile
        from .appusers import visible_rows
        b = User.objects.create_user("tog_b", password="x")
        UserProfile.objects.create(user=b, business_title="Tog B")
        # Same person at two shops (same number): shown here, hidden at B.
        ca = Customer.objects.create(user=self.owner, customer_name="Ram",
                                     customer_phone="9876500011", is_mobile_user=True)
        cb = Customer.objects.create(user=b, customer_name="Ram",
                                     customer_phone="9876500011", is_mobile_user=False)
        person = _person_of(ca)
        ids = [r.user_id for r in visible_rows(person)]
        self.assertIn(self.owner.id, ids)        # shown here
        self.assertNotIn(b.id, ids)              # the business with the toggle off is dropped


class MobileManageTests(TestCase):
    """Admin-only mobile manage hub: team/attendance/salary/incentives, expenses,
    cheques, banks, inventory, products, reports — render, gating, and actions."""

    @classmethod
    def setUpTestData(cls):
        from .models import (UserProfile, Employee, Product, Inventory, ExpenseTracker)
        cls.owner = User.objects.create_user("mg_owner", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Manage Shop", business_phone="9000000000")
        cls.emp = Employee.objects.create(business=cls.owner, name="Boss", email="boss@x.local")
        # Make the home posting an admin on payroll.
        cls.emp.postings.filter(is_home=True).update(is_admin=True, attendance_eligible=True, salary=25000)
        cls.posting = cls.emp.postings.get(is_home=True)
        # A non-admin staffer at the same business.
        cls.emp2 = Employee.objects.create(business=cls.owner, name="Junior", email="jr@x.local")
        cls.cust = Customer.objects.create(user=cls.owner, customer_name="Owing Cust", customer_phone="9111111111")
        book = Book.objects.create(user=cls.owner, customer=cls.cust, current_balance=-1200)
        BookLog.objects.create(parent_book=book, change_type=1, change=1200)
        p = Product.objects.create(user=cls.owner, model_no="M1", product_name="Widget",
                                   product_rate_with_gst=118, product_gst_percentage=18,
                                   product_purchase_rate=80)
        Inventory.objects.create(user=cls.owner, product=p, current_stock=2, alert_level=5)  # low
        ExpenseTracker.objects.create(user=cls.owner, amount=500, category="FUEL", reference="FUEL")

    def _admin(self):
        self.client.get("/m/employee/", {"t": _app_token(self.emp)})

    def _staff(self):
        self.client.get("/m/employee/", {"t": _app_token(self.emp2)})

    def test_all_manage_screens_render_for_admin(self):
        self._admin()
        for name, args in [
            ("m_manage", []), ("m_manage_team", []), ("m_manage_team_member", [self.posting.id]),
            ("m_manage_expenses", []), ("m_manage_cheques", []), ("m_manage_banks", []),
            ("m_manage_inventory", []), ("m_manage_products", []), ("m_manage_reports", []),
        ]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)

    def test_manage_is_admin_only(self):
        self._staff()
        for name, args in [("m_manage", []), ("m_manage_team", []),
                           ("m_manage_expenses", []), ("m_manage_inventory", []),
                           ("m_manage_reports", [])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403, name)

    def test_low_stock_filter(self):
        self._admin()
        r = self.client.get(reverse("m_manage_inventory"), {"low": "1"})
        self.assertContains(r, "M1")            # the low item shows under the low filter
        self.assertContains(r, "Low")

    def test_admin_marks_attendance(self):
        from .models import AttendanceLog
        self._admin()
        r = self.client.post(reverse("m_manage_attendance_mark", args=[self.posting.id]),
                             data=json.dumps({"date": date.today().isoformat(), "status": 0}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(AttendanceLog.objects.filter(posting=self.posting, status=0).exists())

    def test_staff_cannot_mark_attendance(self):
        self._staff()
        r = self.client.post(reverse("m_manage_attendance_mark", args=[self.posting.id]),
                             data=json.dumps({"date": date.today().isoformat(), "status": 0}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 403)

    def test_admin_adds_expense_and_incentive(self):
        from .models import ExpenseTracker, EmployeeIncentive
        self._admin()
        r = self.client.post(reverse("m_manage_expense_add"),
                             data=json.dumps({"amount": 250, "category": "TEA"}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(ExpenseTracker.objects.filter(user=self.owner, category="TEA").exists())
        r = self.client.post(reverse("m_manage_incentive_add", args=[self.posting.id]),
                             data=json.dumps({"amount": 300, "description": "Bonus"}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(EmployeeIncentive.objects.filter(posting=self.posting, amount=300).exists())

    def test_not_eligible_member_shows_real_incentives(self):
        from .models import Employee, EmployeeIncentive
        emp3 = Employee.objects.create(business=self.owner, name="Casual", email="cz@x.local")
        posting3 = emp3.postings.get(is_home=True)     # attendance_eligible defaults False
        EmployeeIncentive.objects.create(posting=posting3, amount=5000, is_paid=True, description="Diwali")
        self._admin()
        r = self.client.get(reverse("m_manage_team_member", args=[posting3.id]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Not on payroll")       # not eligible → notice
        # Real incentive shown (the old bug looped the ctx dict's keys → no amount/desc).
        self.assertContains(r, "5,000")
        self.assertContains(r, "Diwali")

    def test_manage_switcher_shows_only_admin_businesses(self):
        from .models import UserProfile, EmployeePosting
        b2 = User.objects.create_user("mg_b2", password="x")
        UserProfile.objects.create(user=b2, business_title="Admin Two")
        b3 = User.objects.create_user("mg_b3", password="x")
        UserProfile.objects.create(user=b3, business_title="Staff Only")
        EmployeePosting.objects.create(employee=self.emp, business=b2, is_active=True, is_admin=True)
        EmployeePosting.objects.create(employee=self.emp, business=b3, is_active=True, is_admin=False)
        self._admin()
        r = self.client.get(reverse("m_manage"))
        self.assertContains(r, "ADMIN TWO")       # admin business appears in the switcher
        self.assertNotContains(r, "STAFF ONLY")   # staff-only business is hidden

    def test_products_screen_has_filter_and_sort(self):
        self._admin()
        r = self.client.get(reverse("m_manage_products"))
        self.assertContains(r, "M1")              # product data embedded (products_json)
        self.assertContains(r, 'id="chips"')      # category filter chips
        self.assertContains(r, 'id="sortchips"')  # sort control

    def test_products_screen_includes_cost_for_admin(self):
        # Admin-only: the cost price (purchase rate) is embedded so the page can show margin.
        self._admin()
        r = self.client.get(reverse("m_manage_products"))
        self.assertContains(r, "product_purchase_rate")   # cost field present in payload
        self.assertContains(r, "80")                      # the purchase rate value

    def test_my_pay_shows_attendance_and_salary(self):
        from .models import AttendanceLog
        AttendanceLog.objects.create(posting=self.posting, date=date.today(), status=0)  # present
        self._admin()                                   # this employee is on payroll
        r = self.client.get(reverse("m_employee_pay"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Attendance")            # read-only attendance calendar section
        self.assertContains(r, "Net pay")               # salary breakdown
        self.assertContains(r, "days paid")

    def test_employee_catalog_has_no_cost(self):
        self._staff()                                    # a NON-admin employee
        r = self.client.get(reverse("m_employee_catalog"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "M1")                     # products are browsable
        self.assertContains(r, "SHOW_COST = false")      # cost/profit hidden
        self.assertNotContains(r, '"product_purchase_rate"')   # cost never in the JSON payload

    def test_admin_home_shows_inventory_tile(self):
        self._admin()
        r = self.client.get(reverse("m_employee_home"))
        self.assertContains(r, "Inventory")
        self.assertContains(r, "1 low")            # M1: stock 2 ≤ alert 5 → one low item

    def test_staff_home_has_no_inventory_tile(self):
        self._staff()                              # non-admin
        r = self.client.get(reverse("m_employee_home"))
        self.assertNotContains(r, "Inventory")     # admin-only tile
        self.assertContains(r, "Products")         # but the catalogue tile is for everyone

    def test_vendor_and_purchase_screens(self):
        from .models import VendorPurchase, PurchaseLog
        v = VendorPurchase.objects.create(user=self.owner, vendor_name="Acme Supply", vendor_phone="9000000001")
        PurchaseLog.objects.create(user=self.owner, vendor=v, change_type=1, change=5000)  # purchase
        PurchaseLog.objects.create(user=self.owner, vendor=v, change_type=0, change=2000)  # paid
        self._admin()
        for name, args in [("m_manage_vendors", []), ("m_manage_vendor", [v.id]), ("m_manage_purchases", [])]:
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200, name)
        r = self.client.get(reverse("m_manage_vendor", args=[v.id]))
        self.assertContains(r, "ACME SUPPLY")     # vendor name (upper-cased on save)
        self.assertContains(r, "3,000")           # balance = 5000 purchased − 2000 paid

    def test_vendor_screens_are_admin_only(self):
        self._staff()
        self.assertEqual(self.client.get(reverse("m_manage_vendors")).status_code, 403)
        self.assertEqual(self.client.get(reverse("m_manage_purchases")).status_code, 403)

    def test_purchase_logs_pagination_and_filter(self):
        from .models import VendorPurchase, PurchaseLog
        v = VendorPurchase.objects.create(user=self.owner, vendor_name="Bulk Vendor")
        for _ in range(35):
            PurchaseLog.objects.create(user=self.owner, vendor=v, change_type=1, change=100)
        PurchaseLog.objects.create(user=self.owner, vendor=v, change_type=0, change=500)  # one Paid
        self._admin()
        d = self.client.get(reverse("m_manage_purchases_data"), {"offset": 0, "type": "all"}).json()
        self.assertEqual(d["added"], 30)          # one page
        self.assertTrue(d["has_more"])            # 36 total > 30
        d = self.client.get(reverse("m_manage_purchases_data"), {"offset": 0, "type": "0"}).json()
        self.assertEqual(d["added"], 1)           # only the Paid entry
        self.assertIsNotNone(d["total"])          # frozen total for the filtered type

    def test_admin_add_bank_cheque_purchase_and_settings(self):
        from .models import BankDetails, ChequeLeaf, PurchaseLog, VendorPurchase, UserProfile
        self._admin()
        # Forms render
        for name in ("m_manage_bank_new", "m_manage_cheque_new", "m_manage_purchase_new", "m_manage_settings"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        # Add a bank (with UPI)
        r = self.client.post(reverse("m_manage_bank_save"),
                             data=json.dumps({"bank_name": "HDFC", "account_number": "123", "upi_id": "shop@hdfc"}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(BankDetails.objects.filter(user=self.owner, whom_account=0, upi_id="shop@hdfc").exists())
        # Add a cheque
        r = self.client.post(reverse("m_manage_cheque_save"),
                             data=json.dumps({"cheque_number": "CHQ-1", "amount": "5000", "payee_name": "Ram"}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(ChequeLeaf.objects.filter(user=self.owner, cheque_number="CHQ-1").exists())
        # Add a purchase log against a vendor
        v = VendorPurchase.objects.create(user=self.owner, vendor_name="Supply Co")
        r = self.client.post(reverse("m_manage_purchase_save"),
                             data=json.dumps({"vendor": v.id, "change_type": 1, "amount": "2500"}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(PurchaseLog.objects.filter(user=self.owner, vendor=v, change_type=1).exists())
        # Save business profile
        r = self.client.post(reverse("m_manage_settings_save"),
                             data=json.dumps({"business_title": "My Shop", "business_gst": "27ABC"}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(UserProfile.objects.get(user=self.owner).business_title, "MY SHOP")

    def test_add_forms_are_admin_only(self):
        self._staff()
        for name in ("m_manage_bank_new", "m_manage_cheque_new", "m_manage_settings"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403, name)
        r = self.client.post(reverse("m_manage_bank_save"),
                             data=json.dumps({"upi_id": "x@y"}), content_type="application/json")
        self.assertEqual(r.status_code, 403)

    def test_cheques_past_future_default(self):
        from .models import ChequeLeaf
        from datetime import timedelta
        today = date.today()
        # A future (post-dated) cheque and a past one.
        ChequeLeaf.objects.create(user=self.owner, cheque_number="FUT-1", status="ISSUED",
                                  clearance_date=today + timedelta(days=10))
        ChequeLeaf.objects.create(user=self.owner, cheque_number="PAST-1", status="CLEARED",
                                  clearance_date=today - timedelta(days=10))
        self._admin()
        # Default → Future (there is one upcoming): shows FUT-1, not PAST-1.
        r = self.client.get(reverse("m_manage_cheques"))
        self.assertEqual(r.context["when"], "future")
        self.assertContains(r, "FUT-1")
        self.assertNotContains(r, "PAST-1")
        # Explicit Past filter shows the past one.
        r = self.client.get(reverse("m_manage_cheques"), {"when": "past"})
        self.assertContains(r, "PAST-1")
        self.assertNotContains(r, "FUT-1")

    def test_cheques_default_past_when_no_future(self):
        from .models import ChequeLeaf
        from datetime import timedelta
        ChequeLeaf.objects.create(user=self.owner, cheque_number="OLD-1", status="CLEARED",
                                  clearance_date=date.today() - timedelta(days=5))
        self._admin()
        r = self.client.get(reverse("m_manage_cheques"))
        self.assertEqual(r.context["when"], "past")   # no upcoming → default Past
        self.assertContains(r, "OLD-1")

    def test_purchase_log_without_vendor_is_business_brand(self):
        from .models import PurchaseLog
        self._admin()
        r = self.client.post(reverse("m_manage_purchase_save"),
                             data=json.dumps({"change_type": 1, "amount": "1000"}),  # no vendor
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(PurchaseLog.objects.filter(user=self.owner, vendor__isnull=True, change=1000).exists())
        # Shows under the business brand in the feed (owner's business_title, upper-cased).
        r = self.client.get(reverse("m_manage_purchases"))
        self.assertContains(r, "MANAGE SHOP")

    def test_inventory_excludes_orphans_and_flags_low(self):
        from .models import Inventory
        # An orphaned stock row (product deleted → SET_NULL) must be hidden, not shown as "—".
        Inventory.objects.create(user=self.owner, product=None, current_stock=-10, alert_level=0)
        self._admin()
        r = self.client.get(reverse("m_manage_inventory"))
        self.assertEqual(r.context["count"], 1)          # only M1's stock; orphan excluded
        self.assertEqual(r.context["low_count"], 1)      # M1 (stock 2 ≤ alert 5) is low
        self.assertContains(r, "M1")                     # product embedded in items_json
        self.assertNotContains(r, "\\u2014")             # no "—" orphan rows

    def test_team_member_shows_contact_and_actions(self):
        self.emp.phone = "9876500000"
        self.emp.save()
        self._admin()
        r = self.client.get(reverse("m_manage_team_member", args=[self.posting.id]))
        self.assertContains(r, "tel:9876500000")   # click-to-call
        self.assertContains(r, "M.wa(")            # click-to-message (WhatsApp)
        self.assertContains(r, "boss@x.local")     # email on record

    def test_blank_counts_as_absent(self):
        from .models import AttendanceLog
        from .utils import calculate_employee_salary
        import datetime as dt
        y, m = 2026, 4                     # April = 30 days
        for d in range(1, 21):             # 20 present, remaining 10 days blank
            AttendanceLog.objects.create(posting=self.posting, date=dt.date(y, m, d), status=0)
        rec = calculate_employee_salary(self.posting, y, m)
        self.assertEqual(rec.total_days, 30)          # working days = all 30 (no leave); blanks count
        self.assertEqual(float(rec.paid_units), 20.0)
        self.assertAlmostEqual(float(rec.calculated_salary), round(25000 * 20 / 30, 2), places=2)

    def test_leave_excluded_from_working_days(self):
        from .models import AttendanceLog
        from .utils import calculate_employee_salary
        import datetime as dt
        y, m = 2026, 4
        for d in range(1, 21):             # 20 present
            AttendanceLog.objects.create(posting=self.posting, date=dt.date(y, m, d), status=0)
        for d in range(21, 31):            # 10 leave (weekly-offs / holidays)
            AttendanceLog.objects.create(posting=self.posting, date=dt.date(y, m, d), status=3)
        rec = calculate_employee_salary(self.posting, y, m)
        self.assertEqual(rec.total_days, 20)          # 30 − 10 leave = 20 working days
        self.assertEqual(float(rec.calculated_salary), 25000.0)   # 20 present of 20 working = full pay

    def test_bulk_attendance_mark(self):
        from .models import AttendanceLog
        self._admin()
        dates = ["2026-05-01", "2026-05-02", "2026-05-03"]
        r = self.client.post(reverse("m_manage_attendance_bulk", args=[self.posting.id]),
            data=json.dumps({"dates": dates, "status": 0}), content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(r.json()["count"], 3)
        self.assertEqual(AttendanceLog.objects.filter(posting=self.posting, status=0).count(), 3)
        # Bulk clear removes them.
        r = self.client.post(reverse("m_manage_attendance_bulk", args=[self.posting.id]),
            data=json.dumps({"dates": dates, "status": -1}), content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(AttendanceLog.objects.filter(posting=self.posting).count(), 0)

    def test_desktop_bulk_attendance(self):
        # Desktop attendance multi-select parity: bulk-mark several days, then bulk-clear.
        self.client.force_login(self.owner)
        from .models import AttendanceLog
        dates = ["2026-06-01", "2026-06-02", "2026-06-08"]
        r = self.client.post(reverse("attendance_mark_bulk", args=[self.posting.id]),
            data=json.dumps({"dates": dates, "status": 3}), content_type="application/json")  # Leave
        self.assertTrue(r.json()["ok"])
        self.assertEqual(AttendanceLog.objects.filter(posting=self.posting, status=3).count(), 3)
        r = self.client.post(reverse("attendance_mark_bulk", args=[self.posting.id]),
            data=json.dumps({"dates": dates, "status": -1}), content_type="application/json")
        self.assertEqual(AttendanceLog.objects.filter(posting=self.posting).count(), 0)

    def test_salary_history_frozen_when_salary_changes(self):
        from .utils import calculate_employee_salary
        from .models import AttendanceLog
        import datetime as dt
        today = dt.date.today()
        py, pm = today.year, today.month - 3          # a month safely in the past
        while pm < 1:
            pm += 12; py -= 1
        AttendanceLog.objects.create(posting=self.posting, date=dt.date(py, pm, 1), status=0)
        rec = calculate_employee_salary(self.posting, py, pm)
        self.assertEqual(float(rec.base_salary), 25000.0)     # computed at the original salary
        # Raise the salary.
        self.posting.salary = 40000
        self.posting.save()
        # Re-opening / recomputing the PAST month must NOT rewrite it.
        rec2 = calculate_employee_salary(self.posting, py, pm)
        self.assertEqual(float(rec2.base_salary), 25000.0)    # frozen — history intact
        # The current month picks up the new salary.
        rec3 = calculate_employee_salary(self.posting, today.year, today.month)
        self.assertEqual(float(rec3.base_salary), 40000.0)

    def test_per_month_base_salary_override(self):
        from .utils import calculate_employee_salary
        from .models import AttendanceLog
        import datetime as dt
        y, m = 2026, 4
        for d in range(1, 21):            # 20 present
            AttendanceLog.objects.create(posting=self.posting, date=dt.date(y, m, d), status=0)
        for d in range(21, 31):           # 10 leave → 20 working days
            AttendanceLog.objects.create(posting=self.posting, date=dt.date(y, m, d), status=3)
        # Compute this month at an explicit base of ₹15,000 (profile salary is ₹25,000).
        rec = calculate_employee_salary(self.posting, y, m, base=15000)
        self.assertEqual(float(rec.base_salary), 15000.0)
        self.assertEqual(float(rec.calculated_salary), 15000.0)   # full pay of 20/20 working
        # Later attendance edits keep the month's chosen base — not the profile's ₹25,000.
        calculate_employee_salary(self.posting, y, m)
        rec.refresh_from_db()
        self.assertEqual(float(rec.base_salary), 15000.0)

    def test_mobile_salary_save_sets_base(self):
        from .models import SalaryRecord
        self._admin()
        url = reverse("m_manage_salary_save", args=[self.posting.id]) + "?year=2026&month=7"
        r = self.client.post(url, data=json.dumps({"base": 18000, "advances": 0, "bonus": 0}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.assertEqual(float(SalaryRecord.objects.get(posting=self.posting, year=2026, month=7).base_salary), 18000.0)


class _CronTestBase(object):
    """Shared fixture for the /cron/ tests: a throwaway backup dir and a settings helper."""

    key = "test-cron-key"

    def setUp(self):
        import tempfile
        super().setUp()
        self.backup_dir = tempfile.mkdtemp(prefix="agproj02-backups-")

    def tearDown(self):
        import glob, os, shutil
        from django.conf import settings
        shutil.rmtree(self.backup_dir, ignore_errors=True)
        # Locks live next to the DB; clear any a failed run left behind.
        for f in glob.glob(os.path.join(settings.BASE_DIR, ".cron-*")):
            try:
                os.unlink(f)
            except OSError:
                pass
        super().tearDown()

    def _settings(self, **extra):
        # DB_VACUUM_MIN_RECLAIM_MB=0 by default: a fresh test DB has almost nothing free,
        # so the real floor would short-circuit every vacuum test before the guard under
        # test. The threshold itself is covered by its own case below.
        opts = {"CRON_KEY": self.key, "DB_BACKUP_DIR": self.backup_dir,
                "DB_BACKUP_KEEP": 7, "DB_VACUUM_MIN_RECLAIM_MB": 0}
        opts.update(extra)
        return self.settings(**opts)

    def _get(self, name, qs=""):
        return self.client.get(reverse(name) + "?key=" + self.key + qs)


class CronMaintenanceTests(_CronTestBase, TestCase):
    """The /cron/ endpoints: secret gate, session purge, single-flight, health.

    These URLs are public, so the gate matters as much as the work: an unset or wrong key
    must look like nothing is there at all."""

    # ---------------- the secret gate ----------------
    def test_no_key_configured_closes_the_endpoints(self):
        # An unset CRON_KEY must CLOSE the endpoints, never leave them open.
        with self.settings(CRON_KEY=None):
            self.assertEqual(self.client.get(reverse("cron_health")).status_code, 404)
            self.assertEqual(self.client.get(reverse("cron_cleanup")).status_code, 404)
            self.assertEqual(self.client.get(reverse("cron_backup")).status_code, 404)

    def test_wrong_key_is_404_not_403(self):
        # 404 so a scanner can't confirm the endpoint exists.
        with self._settings():
            self.assertEqual(self.client.get(reverse("cron_health") + "?key=nope").status_code, 404)
            self.assertEqual(self.client.get(reverse("cron_health")).status_code, 404)

    def test_key_accepted_via_query_or_header(self):
        with self._settings():
            self.assertEqual(self._get("cron_health").status_code, 200)
            self.assertEqual(
                self.client.get(reverse("cron_health"), HTTP_X_CRON_KEY=self.key).status_code, 200)

    def test_post_is_allowed_and_needs_no_csrf(self):
        # Cron services issue GET or POST and never carry a CSRF token.
        from django.test import Client
        c = Client(enforce_csrf_checks=True)
        with self._settings():
            self.assertEqual(c.post(reverse("cron_health") + "?key=" + self.key).status_code, 200)

    # ---------------- cleanup ----------------
    def test_cleanup_deletes_only_expired_sessions(self):
        from django.contrib.sessions.models import Session
        now = timezone.now()
        Session.objects.create(session_key="expired1", session_data="x",
                               expire_date=now - timedelta(days=3))
        Session.objects.create(session_key="expired2", session_data="x",
                               expire_date=now - timedelta(minutes=1))
        Session.objects.create(session_key="live1", session_data="x",
                               expire_date=now + timedelta(days=3))
        with self._settings():
            r = self._get("cron_cleanup")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["expired_sessions"], 2)
        self.assertEqual(set(Session.objects.values_list("session_key", flat=True)), {"live1"})

    def test_cleanup_never_touches_business_data(self):
        # The whole point: maintenance must not delete invoices/ledger/stock.
        from .models import UserProfile
        u = User.objects.create_user("cron_biz", password="x")
        UserProfile.objects.create(user=u, business_title="Shop")
        cust = Customer.objects.create(user=u, customer_name="ACME")
        inv = Invoice.objects.create(user=u, invoice_number=1, invoice_date=date(2026, 1, 1),
                                     invoice_customer=cust, invoice_json="{}")
        book = Book.objects.create(user=u, customer=cust, current_balance=0)
        log = BookLog.objects.create(parent_book=book, change=100, change_type=0,
                                     date=timezone.now())
        with self._settings():
            r = self._get("cron_cleanup")
        self.assertTrue(r.json()["ok"])
        self.assertTrue(Invoice.objects.filter(pk=inv.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=cust.pk).exists())
        self.assertTrue(Book.objects.filter(pk=book.pk).exists())
        self.assertTrue(BookLog.objects.filter(pk=log.pk).exists())

    def test_cleanup_is_idempotent(self):
        from django.contrib.sessions.models import Session
        Session.objects.create(session_key="e", session_data="x",
                               expire_date=timezone.now() - timedelta(days=1))
        with self._settings():
            first = self._get("cron_cleanup").json()
            second = self._get("cron_cleanup").json()
        self.assertEqual(first["expired_sessions"], 1)
        self.assertEqual(second["expired_sessions"], 0)   # nothing left to do

    # ---------------- single-flight ----------------
    def test_overlapping_run_is_skipped_with_200_not_500(self):
        # A cron service retries on timeout; an overlap is normal and must not alert.
        from .cleanup import job_lock
        with self._settings():
            with job_lock("cleanup"):
                r = self._get("cron_cleanup")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["skipped"], "locked")

    def test_stale_lock_is_stolen(self):
        from .cleanup import job_lock, LockBusy
        with job_lock("cleanup"):
            # A lock inside its TTL is respected...
            with self.assertRaises(LockBusy):
                with job_lock("cleanup"):
                    pass
            # ...but one past its TTL belongs to a dead run and is taken over.
            with job_lock("cleanup", ttl_seconds=0):
                pass

    # ---------------- health ----------------
    def test_health_reports_sizes_and_is_read_only(self):
        from django.contrib.sessions.models import Session
        Session.objects.create(session_key="e", session_data="x",
                               expire_date=timezone.now() - timedelta(days=1))
        with self._settings():
            body = self._get("cron_health").json()
        self.assertTrue(body["ok"])
        for field in ("db_mb", "free_pages", "sessions_expired", "sessions_live", "free_disk_mb"):
            self.assertIn(field, body)
        self.assertEqual(body["sessions_expired"], 1)
        self.assertEqual(Session.objects.count(), 1)   # health must not have purged it


class CronOutboxCleanupTests(_CronTestBase, TestCase):
    """The daily cleanup prunes the SyncUp / Telegram outbox: a Telegram report carries its
    whole text, so it goes sooner than a one-line push."""

    def _msg(self, kind, age_days, dedupe, event="x"):
        from .models import SyncUpMessage
        m = SyncUpMessage.objects.create(kind=kind, event=event, external_id="-100", title="t",
                                         text="report" if kind == "telegram" else "",
                                         dedupe_key=dedupe, sent_at=timezone.now())
        SyncUpMessage.objects.filter(pk=m.pk).update(
            created_at=timezone.now() - timedelta(days=age_days))
        return m

    def test_each_kind_is_kept_for_its_own_window(self):
        from .cleanup import purge_outbox
        from .models import SyncUpMessage
        self._msg("telegram", 3, "tg-fresh")
        self._msg("telegram", 9, "tg-old")
        self._msg("notify", 9, "push-fresh")                   # older than a Telegram window…
        self._msg("notify", 20, "push-old")
        self._msg("telegram", 1, "login-fresh", event="login")
        self._msg("telegram", 4, "login-old", event="login")    # logins go soonest of all
        out = purge_outbox()
        self.assertEqual((out["logins"], out["telegram"], out["messages"]), (1, 1, 1))
        left = set(SyncUpMessage.objects.values_list("dedupe_key", flat=True))
        self.assertEqual(left, {"tg-fresh", "push-fresh", "login-fresh"})
        self.assertEqual(out["rows"], 3)                       # …a push is kept a fortnight

    def test_a_message_stuck_unsent_past_its_window_is_dropped_too(self):
        from .cleanup import purge_outbox
        from .models import SyncUpMessage
        m = self._msg("telegram", 9, "stuck")
        SyncUpMessage.objects.filter(pk=m.pk).update(sent_at=None)
        self.assertEqual(purge_outbox()["telegram"], 1)

    def test_the_cleanup_cron_reports_what_it_pruned(self):
        from .models import SyncUpMessage
        self._msg("telegram", 9, "tg-old")
        waiting = SyncUpMessage.objects.create(kind="telegram", event="x", external_id="-100",
                                               title="t", text="soon", dedupe_key="tg-waiting")
        with self._settings():
            body = self._get("cron_cleanup").json()
        self.assertEqual(body["outbox"], {"logins": 0, "telegram": 1, "messages": 0,
                                          "waiting": 1, "rows": 1})
        self.assertTrue(SyncUpMessage.objects.filter(pk=waiting.pk).exists())


class CronBackupVacuumTests(_CronTestBase, TransactionTestCase):
    """Backup and in-place VACUUM.

    TransactionTestCase, not TestCase: SQLite refuses to VACUUM inside a transaction, and
    TestCase wraps every test in one. Production runs these in autocommit (ATOMIC_REQUESTS
    is off), so this is the harness matching reality rather than a workaround."""

    def test_backup_writes_a_readable_copy(self):
        import os, sqlite3
        with self._settings():
            body = self._get("cron_backup").json()
        self.assertTrue(body["ok"], body)
        path = os.path.join(self.backup_dir, body["backup"])
        self.assertTrue(os.path.exists(path))
        # It must be a real, openable SQLite database - not a truncated file.
        con = sqlite3.connect(path)
        try:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            con.close()

    def test_backup_prunes_to_keep(self):
        import os
        # Seed more stale backups than we retain.
        for d in range(1, 6):
            open(os.path.join(self.backup_dir, "gstbillingdb-2026-01-0%d.sqlite3" % d), "w").close()
        with self._settings(DB_BACKUP_KEEP=3):
            self.assertTrue(self._get("cron_backup").json()["ok"])
        left = [f for f in os.listdir(self.backup_dir) if f.endswith(".sqlite3")]
        self.assertEqual(len(left), 3)

    def test_backup_rerun_same_day_overwrites(self):
        import os
        with self._settings():
            a = self._get("cron_backup").json()
            b = self._get("cron_backup").json()
        self.assertEqual(a["backup"], b["backup"])
        self.assertEqual(len([f for f in os.listdir(self.backup_dir) if f.endswith(".sqlite3")]), 1)

    def test_backup_skips_on_low_disk_without_erroring(self):
        # A backup must never be the thing that fills the server.
        from unittest import mock
        with self._settings():
            with mock.patch("gstbillingapp.cleanup.free_disk_bytes", return_value=1024):
                body = self._get("cron_backup").json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["skipped"], "low_disk")

    def test_vacuum_refuses_without_a_recent_backup(self):
        with self._settings():
            body = self._get("cron_cleanup", "&vacuum=1").json()
        self.assertEqual(body["vacuum"], "skipped")
        self.assertEqual(body["vacuum_reason"], "no_recent_backup")

    def test_vacuum_runs_after_a_backup(self):
        with self._settings():
            self.assertTrue(self._get("cron_backup").json()["ok"])
            body = self._get("cron_cleanup", "&vacuum=1").json()
        self.assertEqual(body["vacuum"], "done")

    # ---------------- single-job mode ----------------
    def test_one_call_does_backup_purge_and_vacuum(self):
        """`?backup=1&vacuum=1` is the whole schedule in one request, for a cron service
        that only allows a single entry."""
        from django.contrib.sessions.models import Session
        Session.objects.create(session_key="e", session_data="x",
                               expire_date=timezone.now() - timedelta(days=1))
        with self._settings():
            body = self._get("cron_cleanup", "&backup=1&vacuum=1").json()
        self.assertTrue(body["ok"], body)
        self.assertTrue(body["backup_run"]["ok"])          # backed up...
        self.assertEqual(body["expired_sessions"], 1)      # ...purged...
        self.assertEqual(body["vacuum"], "done")           # ...and compacted

    def test_one_call_backup_satisfies_the_vacuum_guard(self):
        """The backup taken by this same call is what unblocks the vacuum — order matters."""
        import os
        # No backup exists at all beforehand.
        self.assertEqual([f for f in os.listdir(self.backup_dir) if f.endswith(".sqlite3")], [])
        with self._settings():
            body = self._get("cron_cleanup", "&backup=1&vacuum=1").json()
        self.assertEqual(body["vacuum"], "done")

    def test_vacuum_alone_stops_compacting_once_the_backup_ages_out(self):
        """Regression guard for the trap: scheduling ONLY `cleanup?vacuum=1` looks healthy
        (HTTP 200, ok:true) but silently stops compacting after 48h with nothing writing
        backups."""
        import os, glob
        with self._settings():
            self.assertTrue(self._get("cron_backup").json()["ok"])
            # Night 1-2: the backup is still fresh, so it works.
            self.assertEqual(self._get("cron_cleanup", "&vacuum=1").json()["vacuum"], "done")

            # Age that backup past the 48h guard, as it would with no backup job scheduled.
            f = glob.glob(os.path.join(self.backup_dir, "*.sqlite3"))[0]
            old = os.path.getmtime(f) - 3 * 86400
            os.utime(f, (old, old))

            body = self._get("cron_cleanup", "&vacuum=1").json()
        self.assertTrue(body["ok"])                        # still reports success...
        self.assertEqual(body["vacuum"], "skipped")        # ...while doing half the job
        self.assertEqual(body["vacuum_reason"], "no_recent_backup")

    def test_vacuum_skips_when_there_is_nothing_worth_reclaiming(self):
        """A daily vacuum must not rewrite the whole file to win back a few kilobytes."""
        # Threshold far above anything this test DB could have freed.
        with self._settings(DB_VACUUM_MIN_RECLAIM_MB=9999):
            self.assertTrue(self._get("cron_backup").json()["ok"])
            body = self._get("cron_cleanup", "&vacuum=1").json()
        self.assertEqual(body["vacuum"], "skipped")
        self.assertEqual(body["vacuum_reason"], "nothing_to_reclaim")
        self.assertIn("reclaimable_mb", body)

    def test_backup_param_off_by_default(self):
        """Existing schedules must be unaffected — no backup unless asked for."""
        import os
        with self._settings():
            body = self._get("cron_cleanup").json()
        self.assertNotIn("backup_run", body)
        self.assertEqual([f for f in os.listdir(self.backup_dir) if f.endswith(".sqlite3")], [])


class CompactJsonStorageTests(TestCase):
    """Stored invoice/quotation JSON carries no whitespace padding, and the one-time
    backfill is lossless."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.u = User.objects.create_user("json_biz", password="x")
        UserProfile.objects.create(user=cls.u, business_title="Shop", business_gst="33AAAAA0000A1Z5")
        cls.cust = Customer.objects.create(user=cls.u, customer_name="ACME")

    def test_json_compact_has_no_padding_and_round_trips(self):
        from .utils import json_compact
        data = {"items": [{"name": "TAP", "qty": 2, "rate": 12.5}], "total": 25.0}
        out = json_compact(data)
        self.assertNotIn(", ", out)
        self.assertNotIn(": ", out)
        self.assertEqual(json.loads(out), data)

    def test_json_compact_keeps_unicode_readable(self):
        from .utils import json_compact
        # ensure_ascii=False keeps the rupee sign as one character, not an escape.
        self.assertIn("\u20b9", json_compact({"sym": "\u20b9"}))

    def test_backfill_is_lossless_and_shrinks(self):
        from django.core.management import call_command
        from io import StringIO
        data = {"customer_name": "ACME", "items": [{"invoice_product": "TAP", "invoice_qty": 2}]}
        padded = json.dumps(data)                     # the old, space-padded form
        inv = Invoice.objects.create(user=self.u, invoice_number=1, invoice_date=date(2026, 1, 1),
                                     invoice_customer=self.cust, invoice_json=padded)
        call_command("minify_invoice_json", "--commit", stdout=StringIO())
        inv.refresh_from_db()
        self.assertLess(len(inv.invoice_json), len(padded))       # actually smaller
        self.assertEqual(json.loads(inv.invoice_json), data)      # and identical data

    def test_backfill_dry_run_writes_nothing(self):
        from django.core.management import call_command
        from io import StringIO
        padded = json.dumps({"a": 1, "b": 2})
        inv = Invoice.objects.create(user=self.u, invoice_number=2, invoice_date=date(2026, 1, 1),
                                     invoice_customer=self.cust, invoice_json=padded)
        call_command("minify_invoice_json", stdout=StringIO())
        inv.refresh_from_db()
        self.assertEqual(inv.invoice_json, padded)

    def test_backfill_leaves_unparseable_rows_alone(self):
        from django.core.management import call_command
        from io import StringIO
        junk = "{not json at all"
        inv = Invoice.objects.create(user=self.u, invoice_number=3, invoice_date=date(2026, 1, 1),
                                     invoice_customer=self.cust, invoice_json=junk)
        call_command("minify_invoice_json", "--commit", stdout=StringIO())
        inv.refresh_from_db()
        self.assertEqual(inv.invoice_json, junk)     # reported, never mangled


class QuotationRetentionTests(TestCase):
    """The opt-in stale-quotation purge.

    Policy: every status goes once past the window. These cases pin down that it really is
    every status, that age is measured honestly, and — most importantly — that the financial
    record (invoices, ledger) is never collateral damage."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.u = User.objects.create_user("quo_biz", password="x")
        UserProfile.objects.create(user=cls.u, business_title="Shop")
        cls.cust = Customer.objects.create(user=cls.u, customer_name="ACME")

    def _quotation(self, number, days_old, status="DRAFT", invoice=None):
        """A quotation dated `days_old` days ago, with updated_at aged to match."""
        from .models import Quotation
        when = timezone.localtime() - timedelta(days=days_old)
        q = Quotation.objects.create(
            user=self.u, quotation_number=number, quotation_date=when.date(),
            quotation_customer=self.cust, quotation_json="{}", status=status,
            converted_invoice=invoice)
        # updated_at is auto_now, so force it past the model layer.
        Quotation.objects.filter(pk=q.pk).update(updated_at=when)
        return q

    def _invoice(self, number):
        return Invoice.objects.create(user=self.u, invoice_number=number,
                                      invoice_date=date(2026, 1, 1),
                                      invoice_customer=self.cust, invoice_json="{}")

    def _alive(self, q):
        from .models import Quotation
        return Quotation.objects.filter(pk=q.pk).exists()

    # ---------------- what it does remove ----------------
    def test_deletes_abandoned_old_drafts_and_pending(self):
        from .cleanup import purge_quotations
        old_draft = self._quotation(1, 40, "DRAFT")
        old_pending = self._quotation(2, 40, "PENDING")
        out = purge_quotations(15)
        self.assertTrue(out["ok"])
        self.assertEqual(out["deleted"], 2)
        self.assertFalse(self._alive(old_draft))
        self.assertFalse(self._alive(old_pending))

    def test_keeps_anything_inside_the_window(self):
        from .cleanup import purge_quotations
        recent = self._quotation(3, 5, "DRAFT")
        self.assertEqual(purge_quotations(15)["deleted"], 0)
        self.assertTrue(self._alive(recent))

    # ---------------- what it must NOT remove ----------------
    def test_deletes_every_status_once_past_the_window(self):
        """No status is spared — DRAFT, PENDING, APPROVED and CONVERTED all age out."""
        from .cleanup import purge_quotations
        rows = {
            "DRAFT": self._quotation(4, 400, "DRAFT"),
            "PENDING": self._quotation(5, 400, "PENDING"),
            "APPROVED": self._quotation(6, 400, "APPROVED"),
            "CONVERTED": self._quotation(7, 400, "CONVERTED", invoice=self._invoice(9001)),
        }
        out = purge_quotations(15)
        self.assertEqual(out["deleted"], 4)
        self.assertEqual(set(out["by_status"]), set(rows))
        for status, q in rows.items():
            self.assertFalse(self._alive(q), status)

    def test_deletes_a_draft_linked_to_an_invoice_without_harming_the_invoice(self):
        """The real-data case: 12 live rows are DRAFT *and* linked to an invoice. They go
        too — but deleting a quotation must never touch the invoice it points at."""
        from .cleanup import purge_quotations
        inv = self._invoice(9002)
        linked = self._quotation(8, 400, "DRAFT", invoice=inv)
        out = purge_quotations(15)
        self.assertFalse(self._alive(linked))
        self.assertEqual(out["had_invoice_link"], 1)   # reported, not hidden
        inv.refresh_from_db()                          # invoice survives untouched
        self.assertTrue(Invoice.objects.filter(pk=inv.pk).exists())

    def test_invoice_can_still_become_a_quotation_after_its_source_was_purged(self):
        """The 'restore the original' path degrades gracefully: with the source gone,
        invoice_to_quotation builds a fresh quotation from the invoice instead."""
        from .models import Quotation
        from .cleanup import purge_quotations
        from .views.quotation import _quotation_from_invoice
        inv = self._invoice(9003)
        self._quotation(9, 400, "CONVERTED", invoice=inv)
        purge_quotations(15)
        self.assertFalse(Quotation.objects.filter(converted_invoice=inv).exists())
        # The fallback the real view uses when no source quotation survives.
        rebuilt = _quotation_from_invoice(inv, "rebuilt")
        self.assertEqual(rebuilt.quotation_json, inv.invoice_json)
        self.assertEqual(rebuilt.status, "DRAFT")

    def test_recently_touched_old_quotation_survives(self):
        """quotation_date can be back-dated by hand; updated_at proves nobody has touched
        it. Both clocks must agree before anything is deleted."""
        from .models import Quotation
        from .cleanup import purge_quotations
        q = self._quotation(20, 400, "DRAFT")
        Quotation.objects.filter(pk=q.pk).update(updated_at=timezone.now())  # edited today
        purge_quotations(15)
        self.assertTrue(self._alive(q))

    # ---------------- guards ----------------
    def test_refuses_a_dangerously_short_window(self):
        from .cleanup import purge_quotations, MIN_QUOTATION_RETENTION_DAYS
        q = self._quotation(21, 400, "DRAFT")
        out = purge_quotations(1)
        self.assertFalse(out["ok"])
        self.assertEqual(out["skipped"], "retention_too_short")
        self.assertEqual(out["minimum_days"], MIN_QUOTATION_RETENTION_DAYS)
        self.assertTrue(self._alive(q))               # nothing deleted

    def test_dry_run_deletes_nothing_but_reports_the_count(self):
        from .cleanup import purge_quotations
        q = self._quotation(22, 400, "DRAFT")
        out = purge_quotations(15, commit=False)
        self.assertEqual(out["would_delete"], 1)
        self.assertEqual(out["deleted"], 0)
        self.assertTrue(self._alive(q))

    def test_kept_count_is_correct_after_a_real_delete(self):
        """Regression: `kept` was computed after the delete but still subtracted the
        deleted count, so a live run reported a negative number."""
        from .cleanup import purge_quotations
        self._quotation(30, 400, "DRAFT")      # goes
        self._quotation(31, 400, "DRAFT")      # goes
        survivor = self._quotation(32, 2, "DRAFT")   # inside the window
        out = purge_quotations(15)
        self.assertEqual(out["deleted"], 2)
        self.assertEqual(out["kept"], 1)
        self.assertTrue(self._alive(survivor))

    def test_run_cleanup_touches_no_quotation_by_default(self):
        # Omitting the argument must never be destructive.
        from .cleanup import run_cleanup
        q = self._quotation(23, 400, "DRAFT")
        stats = run_cleanup()
        self.assertNotIn("quotations", stats)
        self.assertTrue(self._alive(q))

    def test_purge_never_touches_invoices_or_ledger(self):
        from .cleanup import purge_quotations
        inv = self._invoice(9003)
        book = Book.objects.create(user=self.u, customer=self.cust, current_balance=0)
        self._quotation(24, 400, "DRAFT")
        purge_quotations(15)
        self.assertTrue(Invoice.objects.filter(pk=inv.pk).exists())
        self.assertTrue(Book.objects.filter(pk=book.pk).exists())


class CronQuotationParamTests(_CronTestBase, TestCase):
    """?quotations=N on the cleanup endpoint."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.u = User.objects.create_user("quo_cron", password="x")
        UserProfile.objects.create(user=cls.u, business_title="Shop")

    def _old_draft(self, number):
        from .models import Quotation
        when = timezone.localtime() - timedelta(days=90)
        q = Quotation.objects.create(user=self.u, quotation_number=number,
                                     quotation_date=when.date(), quotation_json="{}",
                                     status="DRAFT")
        Quotation.objects.filter(pk=q.pk).update(updated_at=when)
        return q

    def test_param_triggers_the_purge(self):
        from .models import Quotation
        self._old_draft(1)
        with self._settings():
            body = self._get("cron_cleanup", "&quotations=15").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["quotations"]["deleted"], 1)
        self.assertEqual(Quotation.objects.count(), 0)

    def test_absent_param_purges_nothing(self):
        from .models import Quotation
        self._old_draft(2)
        with self._settings():
            body = self._get("cron_cleanup").json()
        self.assertNotIn("quotations", body)
        self.assertEqual(Quotation.objects.count(), 1)

    def test_malformed_param_is_ignored_not_defaulted(self):
        """A typo must not silently become a destructive default."""
        from .models import Quotation
        self._old_draft(3)
        with self._settings():
            for bad in ("abc", "0", "-5", ""):
                body = self._get("cron_cleanup", "&quotations=" + bad).json()
                self.assertNotIn("quotations", body, bad)
        self.assertEqual(Quotation.objects.count(), 1)

    def test_too_short_window_is_refused_over_http(self):
        from .models import Quotation
        self._old_draft(4)
        with self._settings():
            body = self._get("cron_cleanup", "&quotations=2").json()
        self.assertFalse(body["quotations"]["ok"])
        self.assertEqual(body["quotations"]["skipped"], "retention_too_short")
        self.assertEqual(Quotation.objects.count(), 1)


class ConversionWorkflowTests(TestCase):
    """Quotation -> invoice conversion.

    The workflow: an admin either bills directly, or raises a quotation and converts it.
    On conversion the DESKTOP quotation is deleted (the invoice is then the single source
    of truth), while a MOBILE order survives as CONVERTED because /m/c/orders is the
    customer's own record of what they ordered."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.owner = User.objects.create_user("conv_owner", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Shop",
                                   business_gst="33AAAAA0000A1Z5")
        cls.cust = Customer.objects.create(user=cls.owner, customer_name="ACME")
        # Conversion posts to the customer ledger, which add_customer_book() normally
        # creates alongside the customer.
        Book.objects.create(user=cls.owner, customer=cls.cust, current_balance=0)

    def _quotation(self, number, from_cart):
        from .models import Quotation
        payload = {"customer_name": "ACME", "items": [], "invoice_total_amt_with_gst": 0}
        return Quotation.objects.create(
            user=self.owner, quotation_number=number, quotation_date=date.today(),
            quotation_customer=self.cust, quotation_json=json.dumps(payload),
            status="APPROVED", created_from_cart=from_cart)

    def _convert(self, q):
        self.client.force_login(self.owner)
        return self.client.post(reverse("quotation_convert_to_invoice", args=[q.id]))

    def test_desktop_quotation_is_deleted_on_conversion(self):
        from .models import Quotation
        q = self._quotation(1, from_cart=False)
        r = self._convert(q)
        self.assertTrue(r.json()["success"], r.content)
        self.assertFalse(Quotation.objects.filter(pk=q.pk).exists())   # gone
        self.assertTrue(Invoice.objects.filter(pk=r.json()["invoice_id"]).exists())

    def test_mobile_order_survives_conversion_as_invoiced(self):
        from .models import Quotation
        q = self._quotation(2, from_cart=True)
        r = self._convert(q)
        self.assertTrue(r.json()["success"], r.content)
        q.refresh_from_db()                                            # still there
        self.assertEqual(q.status, "CONVERTED")
        self.assertEqual(q.converted_invoice_id, r.json()["invoice_id"])
        self.assertIsNotNone(q.converted_at)

    def test_converted_order_still_shows_in_customer_order_history(self):
        """The regression this guards: billing an order used to empty the customer's
        order list, because the row backing it was deleted."""
        from .models import Quotation
        q = self._quotation(3, from_cart=True)
        self._convert(q)
        rows = Quotation.objects.filter(user=self.owner, quotation_customer=self.cust,
                                        created_from_cart=True)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().get_status_display(), "Converted to Invoice")

    def test_a_converted_order_cannot_be_converted_twice(self):
        q = self._quotation(4, from_cart=True)
        self._convert(q)
        q.refresh_from_db()
        self.assertFalse(q.can_be_converted())
        r = self._convert(q)
        self.assertEqual(r.status_code, 400)

    def test_order_history_is_a_rolling_window(self):
        """A billed order shows as "Invoiced" straight away, then ages out with everything
        else — the customer's order list is the last 15 days, and the invoice is the
        permanent record."""
        from .models import Quotation
        from .cleanup import purge_quotations
        q = self._quotation(5, from_cart=True)
        r = self._convert(q)
        invoice_id = r.json()["invoice_id"]
        q.refresh_from_db()
        self.assertEqual(q.status, "CONVERTED")             # visible immediately...

        old = timezone.now() - timedelta(days=400)
        Quotation.objects.filter(pk=q.pk).update(quotation_date=old.date(), updated_at=old)
        purge_quotations(15)
        self.assertFalse(Quotation.objects.filter(pk=q.pk).exists())   # ...then ages out
        self.assertTrue(Invoice.objects.filter(pk=invoice_id).exists())  # invoice remains


class ConsoleAuthTests(TestCase):
    """The operator console's login is separate from the business login, in BOTH
    directions. That separation is the whole security model of this feature."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin, UserProfile
        cls.admin = PlatformAdmin(username="op_admin", full_name="Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.biz = User.objects.create_user("biz_owner", password="Bizzz!pass99")
        UserProfile.objects.create(user=cls.biz, business_title="Shop")

    def _login(self, username="op_admin", password="Cons0le!pass9"):
        return self.client.post(reverse("console_login"),
                                {"username": username, "password": password})

    def test_console_requires_login(self):
        r = self.client.get(reverse("console_businesses"))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/console/login", r["Location"])

    def test_admin_can_sign_in(self):
        r = self._login()
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.get(reverse("console_businesses")).status_code, 200)

    def test_business_owner_cannot_sign_into_console(self):
        # Correct credentials for a BUSINESS login must not open the console.
        r = self._login("biz_owner", "Bizzz!pass99")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.client.get(reverse("console_businesses")).status_code, 302)

    def test_business_session_grants_no_console_access(self):
        """force_login sets request.user; the console must ignore it entirely."""
        self.client.force_login(self.biz)
        r = self.client.get(reverse("console_businesses"))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/console/login", r["Location"])

    def test_console_session_grants_no_business_access(self):
        self._login()
        # The console login must not have authenticated request.user anywhere.
        r = self.client.get(reverse("invoices"))
        self.assertEqual(r.status_code, 302)          # bounced to the business login
        self.assertNotIn("/console/", r["Location"])

    def test_wrong_password_is_rejected(self):
        self.assertEqual(self._login("op_admin", "wrong").status_code, 401)

    def test_unknown_user_is_rejected(self):
        self.assertEqual(self._login("nobody", "whatever").status_code, 401)

    def test_revoked_admin_loses_access_mid_session(self):
        from .models import PlatformAdmin
        self._login()
        self.assertEqual(self.client.get(reverse("console_businesses")).status_code, 200)
        PlatformAdmin.objects.filter(pk=self.admin.pk).update(is_active=False)
        # Re-read on every request, so revocation is immediate — not at next login.
        self.assertEqual(self.client.get(reverse("console_businesses")).status_code, 302)

    def test_admin_is_not_an_auth_user_at_all(self):
        """The two populations are disjoint by construction, not by a filter."""
        self.assertFalse(User.objects.filter(username="op_admin").exists())

    def test_password_is_stored_hashed_not_plaintext(self):
        from .models import PlatformAdmin
        a = PlatformAdmin.objects.get(username="op_admin")
        self.assertNotEqual(a.password, "Cons0le!pass9")
        self.assertTrue(a.password.startswith("pbkdf2_"))
        self.assertTrue(a.check_password("Cons0le!pass9"))
        self.assertFalse(a.check_password("wrong"))

    def test_an_admin_and_a_business_may_share_a_username(self):
        """Different tables, different login screens — no collision."""
        from .models import PlatformAdmin, UserProfile
        u = User.objects.create_user("samename", password="Bizzz!pass99")
        UserProfile.objects.create(user=u, business_title="Same")
        a = PlatformAdmin(username="samename")
        a.set_password("Cons0le!pass9")
        a.save()          # must not raise
        self.assertEqual(self._login("samename", "Cons0le!pass9").status_code, 302)

    def test_logout_clears_the_session(self):
        self._login()
        self.client.get(reverse("console_logout"))
        self.assertEqual(self.client.get(reverse("console_businesses")).status_code, 302)

    def test_next_only_follows_console_paths(self):
        """An open redirect out of the console would be a phishing vector."""
        r = self.client.post(reverse("console_login") + "?next=https://evil.example/x",
                             {"username": "op_admin", "password": "Cons0le!pass9"})
        self.assertNotIn("evil.example", r["Location"])


class ConsoleBusinessTests(TestCase):
    """Creating, suspending and deleting businesses from the console."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin, UserProfile
        cls.admin = PlatformAdmin(username="op2", full_name="Op2")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.biz = User.objects.create_user("shop_a", password="Bizzz!pass99")
        UserProfile.objects.create(user=cls.biz, business_title="SHOP A",
                                   business_gst="33AAAAA0000A1Z5")

    def setUp(self):
        self.client.post(reverse("console_login"),
                         {"username": "op2", "password": "Cons0le!pass9"})

    def test_list_shows_businesses_only(self):
        r = self.client.get(reverse("console_businesses"))
        # Assert on the row's link, not the label — the template upper-cases the username
        # for display and that styling choice should not be able to break this test.
        self.assertContains(r, reverse("console_business_detail", args=[self.biz.id]))
        self.assertContains(r, "SHOP A")                      # the business title
        # Admins aren't auth.Users, so they cannot appear as a row even by accident.
        self.assertNotContains(r, reverse("console_business_detail", args=[9999]))

    def test_create_business_makes_user_and_profile_together(self):
        from .models import UserProfile
        r = self.client.post(reverse("console_business_new"), {
            "username": "newshop", "password": "Fresh!pass2026",
            "business_title": "New Shop", "business_gst": "33BBBBB0000B1Z5",
        })
        self.assertEqual(r.status_code, 302)
        u = User.objects.get(username="newshop")
        self.assertTrue(UserProfile.objects.filter(user=u).exists())   # never half-created
        self.assertEqual(UserProfile.objects.get(user=u).business_title, "NEW SHOP")

    def test_create_rejects_duplicate_username(self):
        r = self.client.post(reverse("console_business_new"), {
            "username": "shop_a", "password": "Fresh!pass2026", "business_title": "X"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(User.objects.filter(username="shop_a").count(), 1)

    def test_create_rejects_weak_password(self):
        r = self.client.post(reverse("console_business_new"), {
            "username": "weakshop", "password": "123", "business_title": "X"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(User.objects.filter(username="weakshop").exists())

    def test_suspend_blocks_business_login(self):
        self.client.post(reverse("console_business_toggle_active", args=[self.biz.id]))
        self.biz.refresh_from_db()
        self.assertFalse(self.biz.is_active)
        # Django's auth backend refuses an inactive user, so nothing else is needed.
        c2 = self.client_class()
        self.assertFalse(c2.login(username="shop_a", password="Bizzz!pass99"))

    def test_reset_password_changes_it(self):
        self.client.post(reverse("console_business_reset_password", args=[self.biz.id]),
                         {"password": "Rotated!pass77"})
        self.biz.refresh_from_db()
        self.assertTrue(self.biz.check_password("Rotated!pass77"))

    def test_purge_requires_typing_the_username(self):
        r = self.client.post(reverse("console_business_purge", args=[self.biz.id]),
                             {"confirm_username": "wrong"})
        self.assertEqual(r.status_code, 400)
        self.assertTrue(User.objects.filter(pk=self.biz.pk).exists())

    def test_purge_removes_the_business_and_leaves_no_orphans(self):
        """The point of purge: SET_NULL means deleting the User alone would leave the
        rows behind with no owner."""
        from .models import UserProfile
        cust = Customer.objects.create(user=self.biz, customer_name="ACME")
        inv = Invoice.objects.create(user=self.biz, invoice_number=1,
                                     invoice_date=date(2026, 1, 1),
                                     invoice_customer=cust, invoice_json="{}")
        book = Book.objects.create(user=self.biz, customer=cust, current_balance=0)
        BookLog.objects.create(parent_book=book, change=10, change_type=0, date=timezone.now())

        self.client.post(reverse("console_business_purge", args=[self.biz.id]),
                         {"confirm_username": "shop_a"})

        self.assertFalse(User.objects.filter(pk=self.biz.pk).exists())
        self.assertFalse(UserProfile.objects.filter(user_id=self.biz.pk).exists())
        self.assertFalse(Invoice.objects.filter(pk=inv.pk).exists())      # gone, not orphaned
        self.assertFalse(Customer.objects.filter(pk=cust.pk).exists())
        self.assertFalse(Book.objects.filter(pk=book.pk).exists())
        self.assertEqual(BookLog.objects.count(), 0)
        self.assertEqual(Invoice.objects.filter(user__isnull=True).count(), 0)

    def test_purge_does_not_touch_another_business(self):
        from .models import UserProfile
        other = User.objects.create_user("shop_b", password="Other!pass99")
        UserProfile.objects.create(user=other, business_title="SHOP B")
        keep = Customer.objects.create(user=other, customer_name="KEEP")
        Customer.objects.create(user=self.biz, customer_name="GOES")

        self.client.post(reverse("console_business_purge", args=[self.biz.id]),
                         {"confirm_username": "shop_a"})

        self.assertTrue(User.objects.filter(pk=other.pk).exists())
        self.assertTrue(Customer.objects.filter(pk=keep.pk).exists())

    def test_purging_a_business_never_touches_an_admin(self):
        from .models import PlatformAdmin
        self.client.post(reverse("console_business_purge", args=[self.biz.id]),
                         {"confirm_username": "shop_a"})
        self.assertTrue(PlatformAdmin.objects.filter(username="op2").exists())


class PublicSignupRemovedTests(TestCase):
    """Self-service signup is gone, not merely disabled. Businesses are created by an
    operator in the console."""

    def test_no_signup_route_exists(self):
        from django.urls import NoReverseMatch
        with self.assertRaises(NoReverseMatch):
            reverse("signup_view")

    def test_signup_url_404s(self):
        # Whatever the old path was, nothing answers there now.
        for path in ("/signup", "/signup/"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
            self.assertEqual(self.client.post(path, {"username": "sneaky"}).status_code,
                             404, path)
        self.assertFalse(User.objects.filter(username="sneaky").exists())

    def test_signup_view_is_gone_from_the_module(self):
        from .views import auth
        self.assertFalse(hasattr(auth, "signup_view"))

    def test_login_page_offers_no_signup_link(self):
        html = self.client.get(reverse("login_view")).content.decode()
        self.assertNotIn("signUp(", html)
        self.assertNotIn("Create an account", html)

    def test_login_page_renders_with_admin_querystring(self):
        """The removed link lived behind ?admin — that branch must not have left a
        dangling {% url %} that raises at render time."""
        self.assertEqual(self.client.get(reverse("login_view") + "?admin=1").status_code, 200)


class CreatePlatformAdminCommandTests(TestCase):
    """The first admin has to come from the server, not from the console."""

    def _run(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command("create_platform_admin", *args, stdout=out)
        return out.getvalue()

    def test_generates_and_prints_a_password(self):
        from .models import PlatformAdmin
        out = self._run("firstop", "--name", "First Op")
        a = PlatformAdmin.objects.get(username="firstop")
        self.assertEqual(a.full_name, "First Op")
        # The generated password is printed once and must actually work.
        shown = [l.split("Password")[1].strip() for l in out.splitlines() if "Password " in l]
        self.assertEqual(len(shown), 1, out)
        self.assertTrue(a.check_password(shown[0]))
        self.assertNotEqual(a.password, shown[0])       # stored hashed

    def test_generated_passwords_are_unique_and_strong(self):
        from .management.commands.create_platform_admin import generate_password
        pws = {generate_password() for _ in range(50)}
        self.assertEqual(len(pws), 50)
        for pw in pws:
            self.assertGreaterEqual(len(pw), 18)
            self.assertTrue(any(c.isupper() for c in pw))
            self.assertTrue(any(c.islower() for c in pw))
            self.assertTrue(any(c.isdigit() for c in pw))
            # No look-alike characters — this gets typed off a terminal.
            self.assertFalse(set(pw) & set("0O1lI"))

    def test_creating_twice_is_refused(self):
        from django.core.management.base import CommandError
        self._run("dupop")
        with self.assertRaises(CommandError):
            self._run("dupop")

    def test_reset_password_issues_a_new_one(self):
        from .models import PlatformAdmin
        first = self._run("resetop")
        old_hash = PlatformAdmin.objects.get(username="resetop").password
        second = self._run("resetop", "--reset-password")
        new = PlatformAdmin.objects.get(username="resetop")
        self.assertNotEqual(new.password, old_hash)
        shown = [l.split("Password")[1].strip() for l in second.splitlines() if "Password " in l]
        self.assertTrue(new.check_password(shown[0]))

    def test_revoke_blocks_console_login(self):
        from .console_auth import authenticate_admin
        out = self._run("revokeop")
        pw = [l.split("Password")[1].strip() for l in out.splitlines() if "Password " in l][0]
        self.assertIsNotNone(authenticate_admin("revokeop", pw))
        self._run("revokeop", "--revoke")
        self.assertIsNone(authenticate_admin("revokeop", pw))
        self._run("revokeop", "--restore")
        self.assertIsNotNone(authenticate_admin("revokeop", pw))


class ConsoleChangePasswordTests(TestCase):
    """An admin changes their own console password from the UI."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="pwop", full_name="Pw Op")
        cls.admin.set_password("Origin4l!pass")
        cls.admin.save()

    def setUp(self):
        self.client.post(reverse("console_login"),
                         {"username": "pwop", "password": "Origin4l!pass"})

    def test_changes_the_password(self):
        from .models import PlatformAdmin
        r = self.client.post(reverse("console_change_password"), {
            "current_password": "Origin4l!pass",
            "new_password": "Rotated!pass77", "confirm_password": "Rotated!pass77"})
        self.assertEqual(r.status_code, 302)
        a = PlatformAdmin.objects.get(pk=self.admin.pk)
        self.assertTrue(a.check_password("Rotated!pass77"))
        self.assertFalse(a.check_password("Origin4l!pass"))

    def test_wrong_current_password_is_rejected(self):
        from .models import PlatformAdmin
        r = self.client.post(reverse("console_change_password"), {
            "current_password": "nope",
            "new_password": "Rotated!pass77", "confirm_password": "Rotated!pass77"})
        self.assertEqual(r.status_code, 400)
        self.assertTrue(PlatformAdmin.objects.get(pk=self.admin.pk)
                        .check_password("Origin4l!pass"))

    def test_mismatched_confirmation_is_rejected(self):
        r = self.client.post(reverse("console_change_password"), {
            "current_password": "Origin4l!pass",
            "new_password": "Rotated!pass77", "confirm_password": "Different!pass88"})
        self.assertEqual(r.status_code, 400)

    def test_weak_password_is_rejected(self):
        r = self.client.post(reverse("console_change_password"), {
            "current_password": "Origin4l!pass",
            "new_password": "12345678", "confirm_password": "12345678"})
        self.assertEqual(r.status_code, 400)

    def test_requires_console_login(self):
        self.client.get(reverse("console_logout"))
        r = self.client.get(reverse("console_change_password"))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/console/login", r["Location"])


class ConsolePurgeCoverageTests(TestCase):
    """Guards the DERIVED ownership map in console_ops.

    The set of tables a business owns is worked out from the model graph, not listed by
    hand — so these tests are what makes adding a model safe. If a new model belongs to a
    business but is not reachable by the rule, one of these fails loudly instead of purge
    silently leaving its rows behind forever."""

    # Models that belong to the PLATFORM, not to any business. Anything else must be
    # reachable from a business, or the coverage test below fails.
    PLATFORM_MODELS = {"PlatformAdmin", "AppUser", "SyncUpSettings", "SyncUpJobRun",
                       "ConsoleNotice"}

    def _app_models(self):
        from django.apps import apps
        return set(apps.get_app_config("gstbillingapp").get_models())

    def test_every_fk_to_user_is_classified(self):
        """A new FK to auth.User is either the tenancy column or a plain reference. It
        must be declared as one of them — guessing would either miss rows or delete
        another business's."""
        from .console_ops import _NOT_OWNERSHIP, _OWNERSHIP_FIELD_NAMES, user_fk_fields
        unclassified = [
            "%s.%s" % (m.__name__, f.name)
            for m, f in user_fk_fields()
            if f.name not in _OWNERSHIP_FIELD_NAMES
            and (m.__name__, f.name) not in _NOT_OWNERSHIP
        ]
        self.assertEqual(unclassified, [], (
            "These FKs to auth.User are unclassified: %s. Add the field name to "
            "_OWNERSHIP_FIELD_NAMES if it means 'belongs to this business', or to "
            "_NOT_OWNERSHIP if it is only a reference." % unclassified))

    def test_every_model_is_owned_or_platform_level(self):
        from .console_ops import owned_lookups
        owned = set(owned_lookups())
        stray = sorted(m.__name__ for m in self._app_models() - owned
                       if m.__name__ not in self.PLATFORM_MODELS)
        self.assertEqual(stray, [], (
            "These models belong to neither a business nor the platform: %s. If a "
            "business owns it, give it a `user`/`business` FK or a CASCADE FK to "
            "something owned. If the platform owns it, add it to PLATFORM_MODELS." % stray))

    def test_ownership_lookups_actually_resolve(self):
        """A derived lookup that does not resolve would raise only at purge time — on
        live data, mid-delete. Execute every one of them here instead."""
        from .console_ops import owned_querysets
        u = User.objects.create_user("lookupcheck", password="Xx!998877aa")
        for label, qs in owned_querysets(u):
            self.assertEqual(qs.count(), 0, label)      # must not raise

    def test_purge_empties_every_owned_table(self):
        from .models import UserProfile
        from .console_ops import owned_querysets, purge_business
        u = User.objects.create_user("fullpurge", password="Xx!998877aa")
        UserProfile.objects.create(user=u, business_title="Full")
        cust = Customer.objects.create(user=u, customer_name="ACME")
        Invoice.objects.create(user=u, invoice_number=1, invoice_date=date(2026, 1, 1),
                               invoice_customer=cust, invoice_json="{}")
        book = Book.objects.create(user=u, customer=cust, current_balance=0)
        BookLog.objects.create(parent_book=book, change=5, change_type=0, date=timezone.now())

        pk = u.pk
        purge_business(u)

        # Re-derive and query by the raw pk — the User row is gone, so nothing can be
        # left pointing at it anywhere.
        from .console_ops import owned_lookups
        for model, lookup in owned_lookups().items():
            self.assertEqual(model.objects.filter(**{lookup: pk}).count(), 0,
                             "%s still has rows after purge" % model.__name__)

    def test_purge_total_counts_rows_only(self):
        """Two things at once:

        * bool is a subclass of int, so a naive sum() over the result dict counted
          `committed: True` as a deleted row and over-reported by one;
        * the total covers UserProfile too — the old hand-written table list omitted it,
          so the preview under-reported by one in the other direction.
        """
        from .models import UserProfile
        from .console_ops import purge_business
        u = User.objects.create_user("counted", password="Xx!998877aa")
        UserProfile.objects.create(user=u, business_title="C")
        Customer.objects.create(user=u, customer_name="ONE")
        Customer.objects.create(user=u, customer_name="TWO")
        preview = purge_business(u, commit=False)
        self.assertEqual(preview["total"], 3)            # 2 customers + 1 profile
        self.assertEqual(preview["userprofile"], 1)
        self.assertEqual(purge_business(u)["total"], 3)  # same number when committed

    def test_converted_by_is_not_treated_as_ownership(self):
        """Quotation.converted_by points at a User but is a reference. If it were treated
        as ownership, purging business A would delete business B's quotations."""
        from .models import Quotation, UserProfile
        from .console_ops import purge_business
        a = User.objects.create_user("op_a", password="Xx!998877aa")
        b = User.objects.create_user("op_b", password="Xx!998877aa")
        UserProfile.objects.create(user=a, business_title="A")
        UserProfile.objects.create(user=b, business_title="B")
        # B owns the quotation; A merely converted it.
        q = Quotation.objects.create(user=b, quotation_number=1, quotation_date=date(2026, 1, 1),
                                     quotation_json="{}", converted_by=a)
        purge_business(a)
        self.assertTrue(Quotation.objects.filter(pk=q.pk).exists())


class PlatformAdminInitialsTests(TestCase):
    """The console avatar is always two letters — never one, never blank."""

    def _initials(self, full_name=None, username="someone"):
        from .models import PlatformAdmin
        return PlatformAdmin(username=username, full_name=full_name).initials

    def test_two_words_use_first_and_last(self):
        self.assertEqual(self._initials("Ganesh S"), "GS")
        self.assertEqual(self._initials("Ganesh Saravanan"), "GS")

    def test_three_words_use_first_and_last(self):
        self.assertEqual(self._initials("Anna Maria Rossi"), "AR")

    def test_single_word_uses_its_first_two_characters(self):
        self.assertEqual(self._initials("ag"), "AG")
        self.assertEqual(self._initials("ganesh"), "GA")

    def test_single_character_name_is_doubled(self):
        # Better a filled "XX" than a lonely half-empty letter.
        self.assertEqual(self._initials("x"), "XX")

    def test_falls_back_to_the_username(self):
        self.assertEqual(self._initials(None, username="goldmedal"), "GO")
        self.assertEqual(self._initials("", username="op two"), "OT")

    def test_never_returns_fewer_than_two_characters(self):
        for name in ["Ganesh S", "ag", "x", "  ", None, "", "A B C D"]:
            self.assertEqual(len(self._initials(name)), 2, repr(name))

    def test_always_upper_case(self):
        self.assertEqual(self._initials("ganesh saravanan"), "GS")


class TelegramBackupTests(TestCase):
    """The nightly copy, sent off the server through SyncUp's relay.

    GSTSync has no bot token, so the file leaves the same way a message does. The send runs
    after the cron's reply, because PythonAnywhere gives us no threads and a cron service
    must not wait on a 7 MB upload."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="backupop", full_name="Backup Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()

    def setUp(self):
        import tempfile
        from django.core.cache import cache
        cache.clear()
        _syncup_on()
        self.folder = tempfile.mkdtemp()
        self.file = os.path.join(self.folder, "gstbillingdb-2026-11-25.sqlite3")
        with open(self.file, "wb") as f:
            f.write(b"SQLite format 3\x00" + b"x" * 2048)
        self.settings_patch = self.settings(DB_BACKUP_DIR=self.folder)
        self.settings_patch.enable()
        self.addCleanup(self.settings_patch.disable)
        self.send = mock.patch("gstbillingapp.syncup_client.telegram_document").start()
        self.send.return_value = {"success": True, "message_id": 7}
        self.addCleanup(mock.patch.stopall)
        self._unlock()
        self.addCleanup(self._unlock)

    def _unlock(self):
        from .cleanup import _lock_path
        for name in ("telegram_backup", "backup", "cleanup"):
            try:
                os.unlink(_lock_path(name))
            except OSError:
                pass

    def _chat(self, chat_id="-1001234567890"):
        from .models import SyncUpSettings
        cfg = SyncUpSettings.load()
        cfg.backup_chat_id = chat_id
        cfg.save()
        return cfg

    def _console(self):
        self.client.post(reverse("console_login"),
                         {"username": "backupop", "password": "Cons0le!pass9"})

    # ---- off by default -------------------------------------------------- #
    def test_it_is_off_until_a_chat_is_chosen(self):
        from . import telegram_backup
        self.assertFalse(telegram_backup.enabled())
        self.assertEqual(telegram_backup.run_daily(), "off")
        self.send.assert_not_called()

    # ---- sending --------------------------------------------------------- #
    def test_it_sends_the_newest_file_as_it_is(self):
        from . import telegram_backup
        self._chat()
        ok, message = telegram_backup.send()
        self.assertTrue(ok, message)
        chat, filename, source, caption = self.send.call_args.args
        self.assertEqual(chat, "-1001234567890")
        self.assertEqual(filename, "gstbillingdb-2026-11-25.sqlite3")
        # The path, not the bytes: the file is streamed from disk rather than held in a
        # worker's memory. Nothing rewrites it on the way out.
        self.assertEqual(source, self.file)
        self.assertIn("GSTSync database backup", caption)
        self.assertIn("gstbillingdb-2026-11-25.sqlite3", caption)
        self.assertNotIn("To restore", caption)     # that belongs on the console, not here

    def test_a_failure_is_recorded_and_not_raised(self):
        from . import telegram_backup
        from .models import SyncUpSettings
        self._chat()
        self.send.side_effect = syncup_client.SyncUpError("Telegram refused the file")
        ok, message = telegram_backup.send()
        self.assertFalse(ok)
        self.assertIn("refused", SyncUpSettings.load().backup_last_error)

    def test_no_file_on_disk_is_said_plainly(self):
        from . import telegram_backup
        os.unlink(self.file)
        self._chat()
        ok, message = telegram_backup.send()
        self.assertFalse(ok)
        self.assertIn("No backup file", message)

    # ---- once a day ------------------------------------------------------ #
    def test_a_good_send_holds_the_day(self):
        from . import telegram_backup
        self._chat()
        self.assertEqual(telegram_backup.run_daily(), "sent")
        self.assertEqual(telegram_backup.run_daily(), "sent today")
        self.assertEqual(self.send.call_count, 1)

    def test_a_failed_send_is_tried_again_next_run(self):
        from . import telegram_backup
        self._chat()
        self.send.side_effect = syncup_client.SyncUpError("down")
        self.assertNotIn(telegram_backup.run_daily(), ("sent", "sent today"))
        self.send.side_effect = None
        self.send.return_value = {"success": True}
        self.assertEqual(telegram_backup.run_daily(), "sent")

    def test_a_timeout_is_not_tried_again_today(self):
        """SyncUp keeps uploading after we stop waiting, so a second attempt would put a
        second copy of the database in the chat. The day is closed instead."""
        from . import telegram_backup
        self._chat()
        timed_out = syncup_client.SyncUpError("SyncUp didn't answer within 240s.")
        timed_out.timed_out = True
        self.send.side_effect = timed_out
        first = telegram_backup.run_daily()
        self.assertIn("didn't answer", first)
        self.assertEqual(telegram_backup.run_daily(), "sent today")   # lock kept
        self.assertEqual(self.send.call_count, 1)

    def test_an_ordinary_refusal_is_tried_again(self):
        """A refusal is final and cheap to repeat, unlike a timeout."""
        from . import telegram_backup
        self._chat()
        self.send.side_effect = syncup_client.SyncUpError("Telegram refused the file")
        telegram_backup.run_daily()
        self.send.side_effect = None
        self.send.return_value = {"success": True}
        self.assertEqual(telegram_backup.run_daily(), "sent")

    def test_a_chat_not_on_the_allowed_list_says_what_to_do(self):
        import urllib.error
        mock.patch.stopall()
        _syncup_on()
        body = b'{"success": false, "chat_id": "-100", "error": "chat not allowed"}'
        fail = urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(body))
        with mock.patch("urllib.request.urlopen", side_effect=fail):
            with self.assertRaises(syncup_client.SyncUpError) as caught:
                syncup_client.telegram_document("-100", "db.sqlite3", b"x")
        self.assertIn("allowed list", str(caught.exception))
        self.assertEqual(caught.exception.status, 403)

    def test_a_timeout_is_marked_as_one(self):
        mock.patch.stopall()
        _syncup_on()
        with mock.patch("urllib.request.urlopen",
                        side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            with self.assertRaises(syncup_client.SyncUpError) as caught:
                syncup_client.telegram_document("-100", "db.sqlite3", b"x")
        self.assertTrue(caught.exception.timed_out)
        self.assertIn("may still have reached Telegram", str(caught.exception))

    def test_a_front_server_413_that_is_not_json_is_still_readable(self):
        """PythonAnywhere's own limit answers with an HTML page, not the Partner API's JSON."""
        import urllib.error
        mock.patch.stopall()
        _syncup_on()
        page = b"<html><title>413 Request Entity Too Large</title></html>"
        fail = urllib.error.HTTPError("u", 413, "Too Large", {}, io.BytesIO(page))
        with mock.patch("urllib.request.urlopen", side_effect=fail):
            with self.assertRaises(syncup_client.SyncUpError) as caught:
                syncup_client.telegram_document("-100", "db.sqlite3", b"x")
        self.assertIn("too large", str(caught.exception).lower())

    # ---- what stays on the server ---------------------------------------- #
    def test_sending_offsite_shrinks_what_is_kept_here(self):
        """Seven copies of a growing database is most of a 512 MB account. Once Telegram
        holds the history, the server only needs enough to undo today."""
        from . import telegram_backup
        with self.settings(DB_BACKUP_KEEP=7, DB_BACKUP_KEEP_OFFSITE=2):
            self.assertEqual(telegram_backup.retention(), 7)
            self._chat()
            self.assertEqual(telegram_backup.retention(), 2)

    def test_the_backup_prunes_to_that_number(self):
        """VACUUM can't run inside a test's transaction, so the copy is stubbed; what is
        under test is how many files survive it."""
        from .cleanup import run_backup
        import time
        for day in range(10, 18):                   # a week of old copies, as on the server
            old = os.path.join(self.folder, "gstbillingdb-2026-11-%d.sqlite3" % day)
            open(old, "w").close()
            # Aged deliberately: files written in the same second sort arbitrarily, and the
            # pruning keeps the newest. On the server they are a day apart.
            os.utime(old, (time.time() - (20 - day) * 86400,) * 2)
        self._chat()
        def fake_vacuum(sql, *a):
            with open(sql.split("'")[1], "wb") as f:    # VACUUM INTO '<path>'
                f.write(b"SQLite format 3\x00")

        with self.settings(DB_BACKUP_KEEP=7, DB_BACKUP_KEEP_OFFSITE=2):
            with mock.patch("gstbillingapp.cleanup.connection") as db:
                db.cursor.return_value.__enter__.return_value.execute.side_effect = fake_vacuum
                out = run_backup()
        self.assertTrue(out["ok"], out)
        left = [n for n in os.listdir(self.folder) if n.endswith(".sqlite3")]
        self.assertEqual(len(left), 2, left)

    def test_an_explicit_keep_still_wins(self):
        from . import telegram_backup
        self._chat()
        with self.settings(DB_BACKUP_KEEP_OFFSITE=2):
            self.assertEqual(telegram_backup.retention(), 2)    # the default for the cron
        # but /cron/backup?keep=5 and the management command pass their own, untouched.

    # ---- riding the cron ------------------------------------------------- #
    def _cron_backup(self):
        """Taking the copy is /cron/backup's own job and has its own tests; what is under
        test here is what happens to the file afterwards."""
        with mock.patch("gstbillingapp.cron_views.run_backup",
                        return_value={"ok": True, "file": "gstbillingdb-2026-11-25.sqlite3"}):
            return self.client.get(reverse("cron_backup"), HTTP_X_CRON_KEY="k")

    @override_settings(CRON_KEY="k")
    def test_the_cron_answers_before_the_upload(self):
        """The reply goes first; close() does the sending. Django's test client calls
        close() too, so this is the same path a WSGI server takes."""
        self._chat()
        body = json.loads(self._cron_backup().content)
        self.assertEqual(body["telegram"], "sending after this reply")
        self.send.assert_called()                   # the test client closed the response

    @override_settings(CRON_KEY="k")
    def test_the_cron_says_off_when_no_chat_is_chosen(self):
        self.assertEqual(json.loads(self._cron_backup().content)["telegram"], "off")
        self.send.assert_not_called()

    @override_settings(CRON_KEY="k")
    def test_an_upload_that_fails_never_fails_the_cron(self):
        self._chat()
        self.send.side_effect = syncup_client.SyncUpError("down")
        r = self._cron_backup()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(json.loads(r.content)["ok"])

    # ---- the console ----------------------------------------------------- #
    def test_the_console_chooses_and_clears_the_chat(self):
        from .models import SyncUpSettings
        self._console()
        self.client.post(reverse("console_backup_chat"),
                         {"backup_chat_id": "-1009999", "backup_chat_label": "My backups"})
        self.assertEqual(SyncUpSettings.load().backup_chat_id, "-1009999")
        self.client.post(reverse("console_backup_chat"), {"backup_chat_id": ""})
        self.assertEqual(SyncUpSettings.load().backup_chat_id, "")

    def test_a_chat_id_that_is_not_one_is_refused(self):
        from .models import SyncUpSettings
        self._console()
        self.client.post(reverse("console_backup_chat"), {"backup_chat_id": "my group"})
        self.assertEqual(SyncUpSettings.load().backup_chat_id, "")

    def test_backup_now_sends_without_touching_the_daily_lock(self):
        from . import telegram_backup
        self._chat()
        self._console()
        self.client.post(reverse("console_backup_now"))
        self.send.assert_called_once()
        self.assertEqual(telegram_backup.run_daily(), "sent")   # the day is still open

    def test_the_settings_page_warns_what_is_in_the_file(self):
        self._console()
        r = self.client.get(reverse("console_syncup"))
        self.assertContains(r, "Daily database backup")
        self.assertContains(r, "Everyone in that chat gets the whole database")

    def test_the_console_login_is_required(self):
        for url in (reverse("console_backup_chat"), reverse("console_backup_now")):
            r = self.client.post(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn("/console/login", r["Location"])

    # ---- the client call ------------------------------------------------- #
    def test_a_file_too_large_for_telegram_is_refused_before_sending(self):
        """Checked from the size, so 50 MB is never sent only to be turned away."""
        mock.patch.stopall()
        _syncup_on()
        with self.assertRaises(syncup_client.SyncUpError) as caught:
            syncup_client.telegram_document("-100", "big.sqlite3", b"x" * (51 * 1048576))
        self.assertIn("50 MB", str(caught.exception))

    def test_the_new_status_codes_say_what_went_wrong(self):
        import urllib.error
        mock.patch.stopall()
        _syncup_on()
        for code, body, expect in (
                (411, b'{"success": false, "message": "no length"}', "length"),
                (415, b'{"success": false, "message": "not octet-stream"}', "raw body"),
                (502, b'{"success": false, "error": "Telegram said no"}', "Telegram said no"),
        ):
            fail = urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(body))
            with mock.patch("urllib.request.urlopen", side_effect=fail):
                with self.assertRaises(syncup_client.SyncUpError) as caught:
                    syncup_client.telegram_document("-100", "db.sqlite3", b"x")
            self.assertIn(expect, str(caught.exception))
            self.assertEqual(caught.exception.status, code)

    def test_the_body_is_the_file_and_nothing_else(self):
        """SyncUp passes the body straight to Telegram without storing it, so everything
        describing the file travels in the query string."""
        mock.patch.stopall()
        _syncup_on()
        payload = bytes(range(256))                 # every byte value, including NULs
        seen = {}

        def capture(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = req.data
            seen["headers"] = {k.lower(): v for k, v in req.headers.items()}
            return io.BytesIO(b'{"success": true, "message_id": "7"}')

        with mock.patch("urllib.request.urlopen", side_effect=capture):
            syncup_client.telegram_document("-100", "db.sqlite3", payload, "a note")
        self.assertEqual(seen["body"], payload)     # byte for byte, nothing wrapped round it
        self.assertEqual(seen["headers"]["content-type"], "application/octet-stream")
        self.assertEqual(seen["headers"]["content-length"], str(len(payload)))
        self.assertIn("chat_id=-100", seen["url"])
        self.assertIn("filename=db.sqlite3", seen["url"])
        self.assertIn("caption=a+note", seen["url"])

    def test_a_path_is_streamed_rather_than_read_into_memory(self):
        mock.patch.stopall()
        _syncup_on()
        seen = {}

        def capture(req, timeout=None):
            seen["body"] = req.data
            seen["length"] = req.headers.get("Content-length")
            return io.BytesIO(b'{"success": true}')

        with mock.patch("urllib.request.urlopen", side_effect=capture):
            syncup_client.telegram_document("-100", "db.sqlite3", self.file, "note")
        self.assertTrue(hasattr(seen["body"], "read"))      # an open file, not bytes
        self.assertEqual(seen["length"], str(os.path.getsize(self.file)))

    def test_an_empty_file_is_refused_before_uploading(self):
        mock.patch.stopall()
        _syncup_on()
        empty = os.path.join(self.folder, "empty.sqlite3")
        open(empty, "wb").close()
        with self.assertRaises(syncup_client.SyncUpError) as caught:
            syncup_client.telegram_document("-100", "empty.sqlite3", empty)
        self.assertIn("empty", str(caught.exception))


class ConsoleNoticeTests(TestCase):
    """The console's one message to business owners: a dialog at sign-in, then a corner
    button. Off by default, and off costs the dashboard nothing."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="noticeop", full_name="Notice Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.a, = _businesses("ALPHA")

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def _notice(self, **kw):
        from .models import ConsoleNotice
        row = ConsoleNotice.load()
        row.enabled = kw.pop("enabled", True)
        row.title = kw.pop("title", "Renewal due")
        row.body = kw.pop("body", "The subscription ends soon.")
        for k, v in kw.items():
            setattr(row, k, v)
        row.save()
        return row

    def _console(self):
        self.client.post(reverse("console_login"),
                         {"username": "noticeop", "password": "Cons0le!pass9"})

    # ---- what the owner sees -------------------------------------------- #
    def test_nothing_is_rendered_when_no_notice_is_running(self):
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        self.assertNotContains(r, "gsnotice")

    def test_an_owner_sees_it_after_signing_in(self):
        import datetime
        self._notice(amount=4500, due_date=datetime.date(2026, 12, 31),
                     contact="Call 98765 43210.")
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        for bit in ("gsnotice", "Renewal due", "4,500", "31 Dec 2026", "Call 98765 43210."):
            self.assertContains(r, bit)

    def test_a_signed_out_visitor_never_sees_it(self):
        self._notice()
        self.assertNotContains(self.client.get(reverse("landing_page")), "gsnotice")

    def test_closing_it_lasts_for_the_session_then_the_corner_button_remains(self):
        self._notice()
        self.client.force_login(self.a)
        self.assertNotContains(self.client.get(reverse("landing_page")), "gsn-wrap gsn-min")
        r = self.client.post(reverse("notice_close"))
        self.assertEqual(r.status_code, 200)
        page = self.client.get(reverse("landing_page"))
        self.assertContains(page, "gsn-wrap gsn-min")       # starts collapsed
        self.assertContains(page, "gsn-tab")        # the button is still there
        self.assertContains(page, "Renewal due")    # with the words behind it

    def test_signing_in_again_brings_it_back(self):
        self._notice()
        self.client.force_login(self.a)
        self.client.post(reverse("notice_close"))
        self.client.get(reverse("logout_view"))
        self.client.force_login(self.a)
        self.assertNotContains(self.client.get(reverse("landing_page")), "gsn-wrap gsn-min")

    def test_changing_the_words_reaches_people_who_closed_the_last_one(self):
        row = self._notice()
        self.client.force_login(self.a)
        self.client.post(reverse("notice_close"))
        self._console()
        self.client.post(reverse("console_notice"),
                         {"title": "Price change", "body": "New rates from January.",
                          "enabled": "on"})
        self.client.force_login(self.a)                  # same session, new notice
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, "Price change")
        self.assertNotContains(r, "gsn-wrap gsn-min")

    def test_the_mobile_app_never_shows_it(self):
        """It is addressed to the owner; /m/ is where their customers and staff look."""
        self._notice()
        c = Customer.objects.create(user=self.a, customer_name="KMR",
                                    customer_phone="9876500091", is_mobile_user=True)
        self.client.get("/m/customer/", {"t": _app_token(c)})   # token, then the clean URL
        r = self.client.get("/m/customer/")
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "gsnotice")

    # ---- the console side ------------------------------------------------ #
    def test_the_console_writes_and_switches_it_on(self):
        from .models import ConsoleNotice
        self._console()
        r = self.client.post(reverse("console_notice"),
                             {"title": "Renewal due", "body": "Ends on the 31st.",
                              "amount": "4,500", "due_date": "2026-12-31", "enabled": "on"})
        self.assertEqual(r.status_code, 302)
        row = ConsoleNotice.load()
        self.assertTrue(row.enabled)
        self.assertEqual(str(row.amount), "4500.00")       # a typed comma is fine
        self.assertEqual(row.updated_by, "Notice Op")

    def test_a_notice_with_no_words_is_refused(self):
        self._console()
        r = self.client.post(reverse("console_notice"), {"title": "", "body": "", "enabled": "on"})
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "needs a title", status_code=400)

    def test_a_bad_amount_or_date_is_refused(self):
        self._console()
        r = self.client.post(reverse("console_notice"),
                             {"title": "T", "body": "B", "amount": "soon"})
        self.assertContains(r, "is not a number", status_code=400)
        r = self.client.post(reverse("console_notice"),
                             {"title": "T", "body": "B", "due_date": "31-12-2026"})
        self.assertContains(r, "is not a date", status_code=400)

    def test_a_button_without_a_link_is_refused(self):
        self._console()
        r = self.client.post(reverse("console_notice"),
                             {"title": "T", "body": "B", "action_text": "Pay now"})
        self.assertContains(r, "needs a link", status_code=400)

    def test_the_switch_works_on_its_own(self):
        from .models import ConsoleNotice
        self._notice(enabled=False)
        self._console()
        self.client.post(reverse("console_notice_toggle"))
        self.assertTrue(ConsoleNotice.load().enabled)
        self.client.post(reverse("console_notice_toggle"))
        self.assertFalse(ConsoleNotice.load().enabled)

    def test_switching_off_takes_it_away_at_once(self):
        self._notice()
        self.client.force_login(self.a)
        self.assertContains(self.client.get(reverse("landing_page")), "gsnotice")
        self._console()
        self.client.post(reverse("console_notice_toggle"))
        self.client.force_login(self.a)
        self.assertNotContains(self.client.get(reverse("landing_page")), "gsnotice")

    # ---- what was paid, and when it runs out ----------------------------- #
    def test_the_card_shows_what_they_paid_and_when_it_runs_out(self):
        import datetime
        self._notice(last_paid=4500, last_paid_on=datetime.date(2026, 1, 1),
                     due_date=datetime.date(2026, 12, 31), amount=5000)
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        for bit in ("Last paid", "4,500", "on 01 Jan 2026",
                    "Expires on", "31 Dec 2026", "To renew", "5,000"):
            self.assertContains(r, bit)

    def test_it_keeps_showing_after_the_date_unless_told_otherwise(self):
        """An unpaid renewal matters most after the date, so the default is to stay."""
        import datetime
        self._notice(due_date=datetime.date(2020, 1, 1))
        self.client.force_login(self.a)
        self.assertContains(self.client.get(reverse("landing_page")), "gsnotice")

    def test_it_stops_by_itself_when_told_to(self):
        import datetime
        self._notice(due_date=datetime.date(2020, 1, 1), stop_after_due=True)
        self.client.force_login(self.a)
        self.assertNotContains(self.client.get(reverse("landing_page")), "gsnotice")

    def test_a_date_still_to_come_still_shows(self):
        import datetime
        self._notice(due_date=datetime.date.today() + datetime.timedelta(days=1),
                     stop_after_due=True)
        self.client.force_login(self.a)
        self.assertContains(self.client.get(reverse("landing_page")), "gsnotice")

    def test_the_console_saves_the_new_money_fields(self):
        import datetime
        from .models import ConsoleNotice
        self._console()
        self.client.post(reverse("console_notice"),
                         {"title": "T", "body": "B", "last_paid": "4,500",
                          "last_paid_on": "2026-01-01", "due_date": "2026-12-31",
                          "amount": "5000", "stop_after_due": "on", "enabled": "on"})
        row = ConsoleNotice.load()
        self.assertEqual(str(row.last_paid), "4500.00")
        self.assertEqual(row.last_paid_on, datetime.date(2026, 1, 1))
        self.assertEqual(row.due_date, datetime.date(2026, 12, 31))
        self.assertTrue(row.stop_after_due)

    def test_stopping_by_itself_needs_a_date_to_stop_on(self):
        self._console()
        r = self.client.post(reverse("console_notice"),
                             {"title": "T", "body": "B", "stop_after_due": "on"})
        self.assertContains(r, "needs an expiry date", status_code=400)

    def test_saving_an_already_expired_notice_says_so(self):
        self._console()
        r = self.client.post(reverse("console_notice"),
                             {"title": "T", "body": "B", "due_date": "2020-01-01",
                              "stop_after_due": "on", "enabled": "on"}, follow=True)
        self.assertContains(r, "nobody sees it")

    def test_the_card_adds_gst_to_the_renewal(self):
        """The console types what was agreed; the owner reads what they will pay."""
        self._notice(amount=5000)
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, "5,900")             # 5000 + 18%
        self.assertContains(r, "18% GST")
        self.assertContains(r, "900")

    def test_gst_rounds_to_paise(self):
        from .models import ConsoleNotice
        self._notice(amount=4999)
        row = ConsoleNotice.load()
        self.assertEqual(str(row.gst), "899.82")
        self.assertEqual(str(row.total), "5898.82")

    def test_what_they_last_paid_carries_gst_the_same_way(self):
        """Two figures worked out the same way, so they can be compared."""
        from .models import ConsoleNotice
        self._notice(last_paid=4500, amount=5000)
        row = ConsoleNotice.load()
        self.assertEqual(str(row.last_paid_gst), "810.00")
        self.assertEqual(str(row.last_paid_total), "5310.00")
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, "5,310")             # last paid, tax included
        self.assertContains(r, "810")               # the tax on it
        self.assertContains(r, "5,900")             # and the renewal, same treatment

    def test_no_amount_means_no_tax_line(self):
        from .models import ConsoleNotice
        self._notice(amount=None)
        self.assertIsNone(ConsoleNotice.load().gst)
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, "gsnotice")                   # the notice is there
        self.assertNotContains(r, 'class="gsn-facts"')       # with no figures block at all

    def test_the_month_end_option_needs_no_date_and_rolls(self):
        """Set once in January and it still reads correctly in June."""
        import calendar
        from django.utils import timezone
        self._notice(due_end_of_month=True, due_date=None)
        today = timezone.localdate()
        last = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        self.client.force_login(self.a)
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, "Expires on")
        self.assertContains(r, last.strftime("%d %b %Y"))

    def test_a_rolling_notice_never_expires(self):
        self._notice(due_end_of_month=True, due_date=datetime.date(2020, 1, 1),
                     stop_after_due=True)
        self.client.force_login(self.a)
        self.assertContains(self.client.get(reverse("landing_page")), "gsnotice")

    def test_the_console_saves_the_month_end_option_and_drops_the_date(self):
        from .models import ConsoleNotice
        self._console()
        self.client.post(reverse("console_notice"),
                         {"title": "T", "body": "B", "due_date": "2026-12-31",
                          "due_end_of_month": "on", "enabled": "on"})
        row = ConsoleNotice.load()
        self.assertTrue(row.due_end_of_month)
        self.assertIsNone(row.due_date)             # the month decides it now

    def test_rolling_and_stopping_by_itself_are_refused_together(self):
        self._console()
        r = self.client.post(reverse("console_notice"),
                             {"title": "T", "body": "B", "due_end_of_month": "on",
                              "stop_after_due": "on"})
        self.assertContains(r, "Pick one or the other", status_code=400)

    def test_the_console_preview_is_driven_by_the_form(self):
        """It has to answer "what will they see when I press Save", so the preview reads the
        fields rather than the saved row."""
        self._console()
        r = self.client.get(reverse("console_notice"))
        self.assertContains(r, 'id="pv-title"')
        self.assertContains(r, "nothing is saved yet")

    def test_the_console_page_needs_a_console_login(self):
        for url in (reverse("console_notice"), reverse("console_notice_toggle")):
            r = self.client.post(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn("/console/login", r["Location"])

    def test_a_business_cannot_write_the_notice(self):
        self.client.force_login(self.a)
        r = self.client.post(reverse("console_notice"), {"title": "mine", "body": "b"})
        self.assertEqual(r.status_code, 302)
        self.assertIn("/console/login", r["Location"])


class AdsTests(TestCase):
    """Ads sit on one page of their own; the ownership tag sits where Google looks for it."""

    TAG = 'content="ca-pub-9329737502568531"'

    def test_the_home_page_carries_the_ownership_tag(self):
        """Google checks the home page, and its crawler is never signed in."""
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, 'name="google-adsense-account"')
        self.assertContains(r, self.TAG)

    def test_the_ads_page_is_public_and_carries_the_ads(self):
        r = self.client.get(reverse("ads_page"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, self.TAG)
        self.assertContains(r, "adsbygoogle")

    def test_one_publisher_id_everywhere(self):
        from django.conf import settings
        for url in (reverse("landing_page"), reverse("ads_page")):
            self.assertContains(self.client.get(url), "ca-" + settings.ADSENSE_PUBLISHER_ID,
                                msg_prefix=url)

    @override_settings(ADSENSE_PUBLISHER_ID="")
    def test_an_empty_publisher_id_switches_everything_off(self):
        for url in (reverse("landing_page"), reverse("ads_page")):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)        # the pages stand on their own
            self.assertNotContains(r, "google-adsense-account", msg_prefix=url)
            self.assertNotContains(r, "googlesyndication", msg_prefix=url)

    def test_every_ad_slot_on_the_page_has_an_id(self):
        """An <ins> with an empty data-ad-slot draws nothing, reports nothing and raises no
        error — the quietest way to run ads that never earn."""
        page = self.client.get(reverse("ads_page")).content.decode()
        self.assertIn('data-ad-slot="1247635388"', page)
        self.assertNotIn('data-ad-slot=""', page)
        self.assertEqual(page.count("adsbygoogle = window.adsbygoogle"),
                         page.count('class="adsbygoogle"'))   # one push per slot

    def test_no_google_code_reaches_the_app(self):
        """A third-party script has no business on screens showing someone's ledger."""
        a, = _businesses("ALPHA")
        self.client.force_login(a)
        for url in (reverse("landing_page"), reverse("customers")):
            r = self.client.get(url)
            self.assertNotContains(r, "googlesyndication", msg_prefix=url)
            self.assertNotContains(r, "google-adsense-account", msg_prefix=url)


class FaviconTests(TestCase):
    """Every shell carries the brand icon, and /favicon.ico resolves at the root."""

    def test_favicon_files_exist(self):
        import os
        from django.conf import settings
        base = os.path.join(settings.BASE_DIR, "gstbillingapp", "static",
                            "gstbillingapp", "images")
        for name in ("favicon.svg", "favicon-32.png", "favicon.ico", "apple-touch-icon.png"):
            path = os.path.join(base, name)
            self.assertTrue(os.path.exists(path), name)
            self.assertGreater(os.path.getsize(path), 200, name)

    def test_root_favicon_ico_redirects_to_the_file(self):
        r = self.client.get("/favicon.ico")
        self.assertEqual(r.status_code, 301)
        self.assertIn("favicon.ico", r["Location"])

    def test_console_pages_link_the_icon(self):
        from .models import PlatformAdmin
        a = PlatformAdmin(username="favop", full_name="Fav Op")
        a.set_password("Cons0le!pass9")
        a.save()
        self.client.post(reverse("console_login"),
                         {"username": "favop", "password": "Cons0le!pass9"})
        html = self.client.get(reverse("console_businesses")).content.decode()
        self.assertIn('rel="icon"', html)
        self.assertIn("favicon.svg", html)
        self.assertIn("apple-touch-icon", html)

    def test_console_login_links_the_icon_too(self):
        html = self.client.get(reverse("console_login")).content.decode()
        self.assertIn("favicon.svg", html)

    def test_business_login_links_the_icon(self):
        html = self.client.get(reverse("login_view")).content.decode()
        self.assertIn("favicon.svg", html)


class TemplateCommentLeakTests(TestCase):
    """`{# ... #}` is SINGLE-LINE in Django. Spread it over two lines and it stops being
    a comment — the text renders into the page. That shipped once, visible at the top of
    every screen, so it is worth a test rather than a code review."""

    def test_no_multiline_hash_comments_in_any_template(self):
        import os
        from django.conf import settings
        root = os.path.join(settings.BASE_DIR, "gstbillingapp", "templates")
        offenders = []
        for dirpath, _, files in os.walk(root):
            for name in files:
                if not name.endswith(".html"):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8", errors="replace") as fh:
                    for lineno, line in enumerate(fh, 1):
                        if "{#" in line and "#}" not in line:
                            offenders.append("%s:%d" % (
                                os.path.relpath(path, settings.BASE_DIR), lineno))
        self.assertEqual(offenders, [], (
            "Unterminated {# #} comment(s) at %s — these render as visible text. "
            "Use {%% comment %%}...{%% endcomment %%} for anything multi-line."
            % offenders))

    def test_rendered_shells_contain_no_raw_template_syntax(self):
        from .models import PlatformAdmin
        a = PlatformAdmin(username="leakop", full_name="Leak Op")
        a.set_password("Cons0le!pass9")
        a.save()
        self.client.post(reverse("console_login"),
                         {"username": "leakop", "password": "Cons0le!pass9"})
        for url in (reverse("login_view"), reverse("console_login"),
                    reverse("console_businesses"), reverse("console_admins")):
            html = self.client.get(url).content.decode()
            self.assertNotIn("{#", html, url)
            self.assertNotIn("{%", html, url)


class NotFoundPageTests(TestCase):
    """The branded 404 — shown for pages, never for machine-facing paths."""

    def test_missing_page_renders_the_branded_404(self):
        r = self.client.get("/definitely-not-a-page")
        self.assertEqual(r.status_code, 404)
        html = r.content.decode()
        self.assertIn("We couldn", html)                 # the headline
        self.assertIn("/definitely-not-a-page", html)    # shows what was missing
        self.assertIn("favicon.svg", html)

    def test_it_pulls_no_cdn_stylesheets(self):
        """The old page fetched Bootstrap + Bootstrap-Icons from two CDNs — exactly when
        the network is least likely to be working."""
        html = self.client.get("/nope").content.decode()
        self.assertNotIn("bootstrapcdn", html)
        self.assertNotIn("jsdelivr", html)

    def test_signed_out_visitor_is_offered_sign_in(self):
        html = self.client.get("/nope").content.decode()
        self.assertIn("Sign in", html)
        self.assertNotIn("Go to dashboard", html)

    def test_signed_in_user_is_offered_the_dashboard(self):
        from .models import UserProfile
        u = User.objects.create_user("e404", password="Xx!998877aa")
        UserProfile.objects.create(user=u, business_title="Shop")
        self.client.force_login(u)
        html = self.client.get("/nope").content.decode()
        self.assertIn("Go to dashboard", html)
        self.assertNotIn(">Sign in<", html)

    def test_console_404_offers_the_console_not_the_business_app(self):
        html = self.client.get("/console/no-such-screen").content.decode()
        self.assertIn("Back to console", html)
        self.assertNotIn("Go to dashboard", html)

    def test_mobile_404_offers_no_dead_link(self):
        """There is no /m/ root, so the mobile branch must not link to one."""
        html = self.client.get("/m/no-such-screen").content.decode()
        self.assertNotIn('href="/m/"', html)
        self.assertIn("Go back", html)

    # ---------------- machine-facing paths stay bare ----------------
    def test_cron_404_stays_bare(self):
        """The cron endpoints 404 to look like nothing is there — a branded page would
        announce the app and ship KBs to a cron service on every bad poll."""
        r = self.client.get("/cron/health")                  # no key configured
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(b"<!doctype html>", r.content.lower())
        self.assertEqual(r.content, b"")

    def test_api_404_stays_bare(self):
        r = self.client.get("/books/api/does-not-exist")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(b"<!doctype html>", r.content.lower())

    def test_static_404_stays_bare(self):
        r = self.client.get("/static/gstbillingapp/nope.css")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(b"<!doctype html>", r.content.lower())


class SecurityLockdownTests(TestCase):
    """Endpoints that used to accept anonymous or cross-business requests.

    Each case pins one hole shut: an anonymous caller is sent to the login page, and a
    logged-in business cannot reach another business's records."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, ChequeLeaf, Product, Inventory, InventoryLog
        cls.a = User.objects.create_user("sec_a", password="x")
        cls.b = User.objects.create_user("sec_b", password="x")
        UserProfile.objects.create(user=cls.a, business_title="Shop A")
        UserProfile.objects.create(user=cls.b, business_title="Shop B")
        cls.cust_a = Customer.objects.create(user=cls.a, customer_name="A CUST", collection_day=1)
        cls.cust_b = Customer.objects.create(user=cls.b, customer_name="B CUST", collection_day=1,
                                             customer_place="OLD PLACE")
        cls.book_b = Book.objects.create(user=cls.b, customer=cls.cust_b, current_balance=-5)
        cls.log_b = BookLog.objects.create(parent_book=cls.book_b, change=-5, change_type=1,
                                           is_active=False)
        cls.leaf_b = ChequeLeaf.objects.create(user=cls.b, cheque_number="SEC-CHQ-B")
        cls.prod_b = Product.objects.create(user=cls.b, model_no="SEC-M", product_name="Thing")
        cls.inv_b = Inventory.objects.create(user=cls.b, product=cls.prod_b, current_stock=3)
        cls.ilog_b = InventoryLog.objects.create(user=cls.b, product=cls.prod_b, change=3)

    # -- anonymous callers are turned away -------------------------------------------
    def test_book_apis_require_login(self):
        for name, data in (("book_logs_api_active", {"booklog": self.log_b.id}),
                           ("book_logs_api_roundoff", {"book_id": self.book_b.id}),
                           ("book_logs_api_recalculate", {"book_id": self.book_b.id}),
                           ("book_logs_api_recalculate_all", {})):
            r = self.client.post(reverse(name), data)
            self.assertEqual(r.status_code, 302, name)
            self.assertIn("/login", r["Location"], name)
        self.log_b.refresh_from_db()
        self.assertFalse(self.log_b.is_active)

    def test_book_logs_pending_requires_login(self):
        r = self.client.post(reverse("book_logs_pending"), {
            "booklog_id": self.log_b.id, "booklog_change": "1",
            "booklog_options": "1", "booklog_description": "x"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(BookLog.objects.filter(parent_book=self.book_b).count(), 1)

    def test_collection_day_update_requires_login(self):
        r = self.client.post(reverse("customer_collection_day_update"),
                             {"customer_id": self.cust_b.id, "collection_day": 4,
                              "customer_place": "HACKED"})
        self.assertEqual(r.status_code, 302)
        self.cust_b.refresh_from_db()
        self.assertEqual(self.cust_b.customer_place, "OLD PLACE")

    # -- a business cannot reach another business's records ----------------------------
    def test_book_api_cannot_touch_another_business(self):
        self.client.force_login(self.a)
        self.assertEqual(self.client.post(reverse("book_logs_api_active"),
                                          {"booklog": self.log_b.id}).status_code, 404)
        self.assertEqual(self.client.post(reverse("book_logs_api_roundoff"),
                                          {"book_id": self.book_b.id}).status_code, 404)
        self.assertEqual(self.client.post(reverse("book_logs_api_recalculate"),
                                          {"book_id": self.book_b.id}).status_code, 404)
        self.log_b.refresh_from_db()
        self.assertFalse(self.log_b.is_active)

    def test_state_changing_book_api_rejects_get(self):
        self.client.force_login(self.b)
        r = self.client.get(reverse("book_logs_api_active"), {"booklog": self.log_b.id})
        self.assertEqual(r.status_code, 405)
        self.log_b.refresh_from_db()
        self.assertFalse(self.log_b.is_active)

    def test_owner_can_still_use_book_api(self):
        self.client.force_login(self.b)
        r = self.client.post(reverse("book_logs_api_active"), {"booklog": self.log_b.id})
        self.assertEqual(r.status_code, 200)
        self.log_b.refresh_from_db()
        self.assertTrue(self.log_b.is_active)

    def test_collection_day_update_is_scoped(self):
        self.client.force_login(self.a)
        r = self.client.post(reverse("customer_collection_day_update"),
                             {"customer_id": self.cust_b.id, "collection_day": 4,
                              "customer_place": "HACKED"})
        self.assertEqual(r.json()["status"], "error")
        self.cust_b.refresh_from_db()
        self.assertEqual(self.cust_b.customer_place, "OLD PLACE")
        r = self.client.post(reverse("customer_collection_day_update"),
                             {"customer_id": self.cust_a.id, "collection_day": 3,
                              "customer_place": "Route 3"})
        self.assertEqual(r.json()["status"], "success")

    def test_cheque_leaf_is_scoped(self):
        from .models import ChequeLeaf
        self.client.force_login(self.a)
        self.assertEqual(self.client.get(
            reverse("cheque_leaf_edit", args=[self.leaf_b.id])).status_code, 404)
        self.assertEqual(self.client.get(
            reverse("cheque_leaf_delete", args=[self.leaf_b.id])).status_code, 404)
        self.assertTrue(ChequeLeaf.objects.filter(pk=self.leaf_b.pk).exists())

    def test_inventory_log_delete_is_scoped(self):
        from .models import InventoryLog
        self.client.force_login(self.a)
        r = self.client.get(reverse("inventory_logs_del", args=[self.ilog_b.id]))
        self.assertEqual(r.status_code, 404)
        self.assertTrue(InventoryLog.objects.filter(pk=self.ilog_b.pk).exists())

    def test_inventory_log_delete_recomputes_the_right_row(self):
        self.client.force_login(self.b)
        r = self.client.get(reverse("inventory_logs_del", args=[self.ilog_b.id]))
        self.assertEqual(r.status_code, 302)
        self.inv_b.refresh_from_db()
        self.assertEqual(self.inv_b.current_stock, 0)

    # -- removed endpoints are gone ------------------------------------------------------
    def test_removed_endpoints_no_longer_exist(self):
        self.client.force_login(self.a)
        for path in ("/customers/api/location-mapper", "/customers/api/default_password",
                     "/customers/api/all_userid_set",
                     "/customers/%d/mobile-link" % self.cust_a.id):
            self.assertEqual(self.client.post(path).status_code, 404, path)

    # -- the mobile-access toggle --------------------------------------------------------
    def test_mobile_toggle_is_keyed_by_id_and_scoped(self):
        self.client.force_login(self.a)
        r = self.client.post(reverse("customer_is_mobile_user"), {"customer_id": self.cust_b.id})
        self.assertEqual(r.json()["status"], "error")
        self.cust_b.refresh_from_db()
        self.assertFalse(self.cust_b.is_mobile_user)
        r = self.client.post(reverse("customer_is_mobile_user"), {"customer_id": self.cust_a.id})
        self.assertEqual(r.json()["status"], "success")
        self.cust_a.refresh_from_db()
        self.assertTrue(self.cust_a.is_mobile_user)

    def test_mobile_toggle_rejects_get(self):
        self.client.force_login(self.a)
        self.assertEqual(self.client.get(reverse("customer_is_mobile_user")).status_code, 405)


def _app_token(row, active=True):
    """The link a person gets — for whoever holds this row's mobile number (or email).

    One link per PERSON now: the same call works for a customer row and for an employee,
    because both are the same kind of thing once they carry a number."""
    from .identity import attach
    from .mobile_auth import mint_user_token
    from .models import AppUser
    person = row if isinstance(row, AppUser) else attach(row)
    assert person is not None, "%s has no usable mobile number or email" % (row,)
    if active:
        AppUser.objects.filter(pk=person.pk).update(login_status=AppUser.LOGIN_ACTIVE)
        person.refresh_from_db()
    return mint_user_token(person)


def _told(person):
    """Mark this person as already described to SyncUp.

    A test that sets up a login with .update() leaves no record of what SyncUp was told, and
    /cron/syncup reads that as "never told" and pushes. Tests about app state say so here."""
    from .models import AppUser
    AppUser.objects.filter(pk=person.pk).update(
        identity_sent=appusers.identity_signature(person))
    person.refresh_from_db()
    return person


def _person_of(row):
    from .identity import attach
    return attach(row)


def _live_person(row):
    """The person holding this row's number, with their app login switched on."""
    from .models import AppUser
    person = _person_of(row)
    assert person is not None, "%s has no usable mobile number or email" % (row,)
    AppUser.objects.filter(pk=person.pk).update(login_status=AppUser.LOGIN_ACTIVE)
    person.refresh_from_db()
    return person


def _syncup_on(**fields):
    """Save SyncUp settings (as an admin would on Console -> Settings) for a test."""
    from .models import SyncUpSettings
    cfg = SyncUpSettings.load()
    values = {"api_base": "https://syncup.test", "partner_key": "key",
              "link_base": "https://gstsync.test"}
    values.update(fields)
    for name, value in values.items():
        setattr(cfg, name, value)
    cfg.save()
    return cfg


def _gstin(first14):
    """A GSTIN with a correct check character, so it counts as evidence."""
    from .gstin import gstin_check_char
    return first14 + gstin_check_char(first14)


def _businesses(*names):
    from .models import UserProfile
    out = []
    for n in names:
        u = User.objects.create_user("pt_" + n.lower(), password="Xx!998877aa")
        UserProfile.objects.create(user=u, business_title=n + " CO", business_brand=n)
        out.append(u)
    return out


class CustomerAppSwitchTests(TestCase):
    """The business side honours the console's customer-app switch, and every visibility
    change reaches SyncUp without ever blocking the business."""

    @classmethod
    def setUpTestData(cls):
        from .models import AppUser
        cls.owner, cls.other = _businesses("ALPHA", "BETA")
        cls.c = Customer.objects.create(user=cls.owner, customer_name="KMR",
                                        customer_phone="9000000001", is_mobile_user=True)
        cls.c2 = Customer.objects.create(user=cls.other, customer_name="KMR",
                                         customer_phone="9000000001", is_mobile_user=True)
        # One number, so one person — nobody mapped anything.
        cls.party = _person_of(cls.c)
        AppUser.objects.filter(pk=cls.party.pk).update(login_status=AppUser.LOGIN_ACTIVE,
                                                       syncup_active=True)
        cls.party.refresh_from_db()
        _told(cls.party)

    def setUp(self):
        self.client.force_login(self.owner)

    def _switch(self, on):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.owner).update(customer_app_enabled=on)

    def _toggle(self, customer=None):
        return self.client.post(reverse("customer_is_mobile_user"),
                                {"customer_id": (customer or self.c).id}).json()

    def test_toggle_is_refused_while_the_app_is_off(self):
        self._switch(False)
        self.assertEqual(self._toggle()["status"], "error")
        self.c.refresh_from_db()
        self.assertTrue(self.c.is_mobile_user)

    def test_list_hides_the_toggle_while_the_app_is_off(self):
        marker = "IsMobileUser_Status(%d" % self.c.id
        self.assertContains(self.client.get(reverse("customers")), marker)
        self._switch(False)
        self.assertNotContains(self.client.get(reverse("customers")), marker)

    def test_edit_form_keeps_the_flag_while_the_app_is_off(self):
        """The toggle isn't on the form, so a save mustn't read it as switched off."""
        self._switch(False)
        url = reverse("customer_edit", args=[self.c.id])
        self.assertNotContains(self.client.get(url), 'name="is_mobile_user"')
        r = self.client.post(url, {"customer_name": "KMR", "customer_phone": "9000000001",
                                   "collection_day": 0})
        self.assertEqual(r.status_code, 302)
        self.c.refresh_from_db()
        self.assertTrue(self.c.is_mobile_user)

    def test_toggle_pushes_to_syncup_when_the_last_ledger_goes(self):
        # The push runs once the change commits (identity_hooks), so the test commits it.
        with mock.patch("gstbillingapp.syncup_client.set_account_active") as push:
            with self.captureOnCommitCallbacks(execute=True):
                self._toggle()                               # BETA still shows them
            push.assert_not_called()
            self.client.force_login(self.other)
            with self.captureOnCommitCallbacks(execute=True):
                self._toggle(self.c2)
        push.assert_called_once_with(self.party.external_id, False, timeout=2)

    def test_a_syncup_outage_never_blocks_the_business(self):
        from .syncup_client import SyncUpError
        Customer.objects.filter(pk=self.c2.pk).update(is_mobile_user=False)
        with mock.patch("gstbillingapp.syncup_client.set_account_active",
                        side_effect=SyncUpError("down")):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self._toggle()["status"], "success")
        self.party.refresh_from_db()
        self.assertIn("down", self.party.syncup_error)

    def test_deleting_the_last_shown_row_pushes_to_syncup(self):
        Customer.objects.filter(pk=self.c2.pk).update(is_mobile_user=False)
        with mock.patch("gstbillingapp.syncup_client.set_account_active") as push:
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(reverse("customer_delete"), {"customer_id": self.c.id})
        push.assert_called_once_with(self.party.external_id, False, timeout=2)


class SyncUpSettingsTests(TestCase):
    """SyncUp's address, key, public address and login domain live in the database and are
    edited on the console - never in settings.py."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="setop", full_name="Set Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()

    def setUp(self):
        self.client.post(reverse("console_login"),
                         {"username": "setop", "password": "Cons0le!pass9"})

    def _save(self, **fields):
        data = {"api_base": "https://syncup.test", "partner_key": "",
                "link_base": "https://gstsync.test", "timeout": "5"}
        data.update(fields)
        return self.client.post(reverse("console_syncup"), data)

    def _cfg(self):
        from .models import SyncUpSettings
        return SyncUpSettings.load()

    def test_requires_console_login(self):
        self.client.get(reverse("console_logout"))
        for r in (self.client.get(reverse("console_syncup")),
                  self.client.post(reverse("console_syncup_test"))):
            self.assertEqual(r.status_code, 302)
            self.assertIn("/console/login", r["Location"])

    def test_defaults_before_anything_is_saved(self):
        from .syncup_client import is_configured
        r = self.client.get(reverse("console_syncup"))
        self.assertContains(r, "Not set up")
        self.assertFalse(is_configured())

    def test_settings_is_in_the_console_nav(self):
        self.assertContains(self.client.get(reverse("console_businesses")),
                            'href="%s"' % reverse("console_syncup"))

    def test_saving_stores_and_normalises(self):
        r = self._save(api_base="https://syncup.test/partner/v1/", partner_key="sk_live_ABCD1234")
        self.assertRedirects(r, reverse("console_syncup"))
        cfg = self._cfg()
        self.assertEqual((cfg.api_base, cfg.partner_key, cfg.link_base, cfg.updated_by),
                         ("https://syncup.test", "sk_live_ABCD1234", "https://gstsync.test",
                          self.admin))

    def test_the_partner_key_is_write_only(self):
        self._save(partner_key="sk_live_ABCD1234")
        page = self.client.get(reverse("console_syncup"))
        self.assertNotContains(page, "sk_live_ABCD1234")
        self.assertContains(page, "1234")                        # only a hint
        self._save()                                              # blank keeps it
        self.assertEqual(self._cfg().partner_key, "sk_live_ABCD1234")
        self._save(clear_key="1")
        self.assertEqual(self._cfg().partner_key, "")

    def test_bad_values_are_refused_and_nothing_is_saved(self):
        from .models import SyncUpSettings
        for fields in ({"link_base": "http://gstsync.test"},      # SyncUp needs https links
                       {"api_base": "http://syncup.example.com"},  # key in the clear
                       {"api_base": "syncup.test"},
                       {"timeout": "0"}):
            self.assertEqual(self._save(**fields).status_code, 400, fields)
        self.assertFalse(SyncUpSettings.objects.exists())

    def test_plain_http_is_allowed_for_a_local_syncup(self):
        self._save(api_base="http://127.0.0.1:8001")
        self.assertEqual(self._cfg().api_base, "http://127.0.0.1:8001")

    def test_the_client_uses_the_saved_settings(self):
        import io
        from .syncup_client import set_account_active
        _syncup_on(timeout=7)
        seen = {}

        def fake_urlopen(req, timeout):
            seen.update(url=req.full_url, auth=req.get_header("Authorization"), timeout=timeout)
            return io.BytesIO(b'{"user": {"id": "1"}}')

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            self.assertEqual(set_account_active("party-1", True), {"id": "1"})
        self.assertEqual(seen, {"url": "https://syncup.test/partner/v1/users/external/party-1",
                                "auth": "Bearer key", "timeout": 7})

    def test_check_connection_reads_syncups_answer(self):
        from .syncup_client import SyncUpError, check_connection
        _syncup_on()
        for exc, ok in ((SyncUpError("x", 404, {"success": False}), True),    # key accepted
                        (SyncUpError("x", 401, {"success": False}), False),   # key rejected
                        (SyncUpError("x", 404, None), False),     # something else answered
                        (SyncUpError("unreachable"), False)):
            with mock.patch("gstbillingapp.syncup_client._request", side_effect=exc):
                self.assertEqual(check_connection()[0], ok, exc.status)

    def test_the_test_button_reports_the_result(self):
        _syncup_on()
        with mock.patch("gstbillingapp.views.console_settings.check_connection",
                        return_value=(False, "SyncUp rejected the partner key.")):
            r = self.client.post(reverse("console_syncup_test"), follow=True)
        self.assertContains(r, "SyncUp rejected the partner key.")


def _employee(business, name="RAVI", **fields):
    from .models import Employee
    return Employee.objects.create(business=business, name=name, **fields)


class SyncUpSpeedTests(TestCase):
    """Every action is one Partner API call, a business never waits more than
    QUICK_TIMEOUT on SyncUp, and /cron/syncup catches up anything that fell behind."""

    def setUp(self):
        _syncup_on(timeout=5)

    @staticmethod
    def _urlopen(reply, seen):
        import io

        def fake(req, timeout):
            seen.append({"method": req.get_method(), "timeout": timeout,
                         "body": json.loads(req.data.decode()) if req.data else None})
            return io.BytesIO(json.dumps(reply).encode())
        return fake

    def test_issuing_sends_the_account_and_its_link_in_one_call(self):
        from .syncup_client import upsert_account
        link = "https://gstsync.test/m/customer/?t=abc"
        seen = []
        reply = {"success": True, "user": {"id": "1"}, "links": [{"id": "9", "url": link}]}
        with mock.patch("urllib.request.urlopen", self._urlopen(reply, seen)):
            upsert_account("user-1", name="KMR", phone="9876500001",
                           password="Abcd1234xy", app_link=link)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["method"], "PUT")
        self.assertEqual(seen[0]["body"]["links"], [
            {"external_id": "gstsync", "title": "GSTSync", "url": link, "icon": "home"}])

    def test_a_syncup_that_drops_the_link_is_an_error(self):
        """An older SyncUp ignores `links`: say so, rather than leave a login with no link."""
        from .syncup_client import SyncUpError, upsert_account
        with mock.patch("urllib.request.urlopen",
                        self._urlopen({"success": True, "user": {"id": "1"}}, [])):
            with self.assertRaises(SyncUpError):
                upsert_account("user-1", name="KMR", phone="9876500001",
                               password="Abcd1234xy", app_link="https://gstsync.test/m/customer/?t=abc")

    def test_business_side_pushes_wait_at_most_the_quick_timeout(self):
        from .syncup_client import QUICK_TIMEOUT, set_account_active
        seen = []
        with mock.patch("urllib.request.urlopen", self._urlopen({"user": {}}, seen)):
            set_account_active("party-1", False, timeout=QUICK_TIMEOUT)     # a business toggle
            set_account_active("party-1", False)                            # a console action
        self.assertEqual([s["timeout"] for s in seen], [QUICK_TIMEOUT, 5])

    def test_a_toggle_uses_the_quick_timeout(self):
        from .models import AppUser
        from .appusers import refresh_login
        a, = _businesses("ALPHA")
        c = Customer.objects.create(user=a, customer_name="KMR", customer_phone="9876500031",
                                    is_mobile_user=False)
        person = _person_of(c)
        AppUser.objects.filter(pk=person.pk).update(login_status=AppUser.LOGIN_ACTIVE,
                                                    syncup_active=True)
        person.refresh_from_db()
        party = _told(person)
        with mock.patch("gstbillingapp.syncup_client.set_account_active") as push:
            self.assertEqual(refresh_login(party), "pushed")
        push.assert_called_once_with(party.external_id, False, timeout=2)

    def test_the_connection_check_reports_the_round_trip(self):
        from .syncup_client import SyncUpError, check_connection
        with mock.patch("gstbillingapp.syncup_client._request",
                        side_effect=SyncUpError("x", 404, {"success": False})):
            ok, message = check_connection()
        self.assertTrue(ok)
        self.assertRegex(message, r"\(\d+ ms\)")

    @override_settings(CRON_KEY="k")
    def test_cron_catches_up_logins_that_fell_behind(self):
        from .models import AppUser
        a, = _businesses("ALPHA")
        c = Customer.objects.create(user=a, customer_name="KMR", customer_phone="9876500041",
                                    is_mobile_user=True)
        party = _person_of(c)
        AppUser.objects.filter(pk=party.pk).update(login_status=AppUser.LOGIN_ACTIVE,
                                                   syncup_active=True, syncup_error="timed out")
        party.refresh_from_db()
        _told(party)
        staff = _employee(a, "GANESH", phone="9000000009")
        AppUser.objects.filter(pk=_person_of(staff).pk).update(
            login_status=AppUser.LOGIN_ACTIVE, syncup_active=True)        # already in step
        _told(_person_of(staff))
        with mock.patch("gstbillingapp.syncup_client.set_account_active") as push:
            r = self.client.get("/cron/syncup", {"key": "k"})
        body = r.json()
        self.assertEqual((body["logins"]["pushed"], body["logins"]["unchanged"]), (1, 1))
        push.assert_called_once_with(party.external_id, True, timeout=2)
        party.refresh_from_db()
        self.assertEqual(party.syncup_error, "")
        self.assertEqual(self.client.get("/cron/syncup", {"key": "wrong"}).status_code, 404)

    @override_settings(CRON_KEY="k")
    def test_cron_skips_until_syncup_is_set_up(self):
        _syncup_on(api_base="")
        self.assertEqual(self.client.get("/cron/syncup", {"key": "k"}).json().get("skipped"),
                         "not_configured")


class SyncUpErrorMessageTests(TestCase):
    """When SyncUp itself crashes, the console says what broke instead of a bare 500."""

    def _crash(self, body):
        import io
        import urllib.error

        def fake(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {},
                                         io.BytesIO(body.encode()))
        return fake

    def test_a_syncup_crash_names_the_error_from_its_debug_page(self):
        from .syncup_client import SyncUpError, set_account_active
        _syncup_on()
        page = ("<html><head><title>OperationalError at /partner/v1/users/external/party-3"
                "</title></head><body>no such column</body></html>")
        with mock.patch("urllib.request.urlopen", self._crash(page)):
            with self.assertRaises(SyncUpError) as ctx:
                set_account_active("party-3", True)
        message = str(ctx.exception)
        self.assertIn("OperationalError at /partner/v1/users/external/party-3", message)
        self.assertIn("error log", message)
        self.assertEqual(ctx.exception.status, 500)

    def test_a_plain_crash_still_reads_sensibly(self):
        from .syncup_client import SyncUpError, set_account_active
        _syncup_on()
        with mock.patch("urllib.request.urlopen", self._crash("")):
            with self.assertRaises(SyncUpError) as ctx:
                set_account_active("party-3", True)
        self.assertIn("SyncUp hit an error on its side (500): Internal Server Error", str(ctx.exception))


class GooglePlayTests(TestCase):
    """The SyncUp app's Google Play listing: one URL on the console, shown wherever it's set,
    and never half-shown when it isn't."""

    PLAY = "https://play.google.com/store/apps/details?id=com.agani.syncup"

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="playop", full_name="Play Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.a, = _businesses("ALPHA")

    def _play(self, **fields):
        return _syncup_on(play_url=self.PLAY, **fields)

    def _console(self):
        self.client.post(reverse("console_login"),
                         {"username": "playop", "password": "Cons0le!pass9"})

    def _save(self, **fields):
        data = {"api_base": "", "partner_key": "", "link_base": "", "timeout": "5",
                "play_url": "", "customer_share_text": "",
                "share_text": ""}
        data.update(fields)
        return self.client.post(reverse("console_syncup"), data)

    # ---- the listing ----------------------------------------------------------------
    def test_play_links_are_recognised_and_made_canonical(self):
        from .syncup_app import parse_play_url
        want = (self.PLAY, "com.agani.syncup")
        for raw in ("https://play.google.com/store/apps/details?id=com.agani.syncup&hl=en_IN&gl=US",
                    "  https://play.google.com/store/apps/details/?id=com.agani.syncup  ",
                    "market://details?id=com.agani.syncup",
                    "com.agani.syncup"):
            self.assertEqual(parse_play_url(raw), want, raw)
        for bad in ("https://example.com/store/apps/details?id=com.agani.syncup",
                    "https://play.google.com/store/apps/details", "not a link", "syncup",
                    "javascript:alert(1)"):
            self.assertEqual(parse_play_url(bad), ("", ""), bad)

    def test_nothing_until_a_url_is_set_then_each_place_is_tagged(self):
        from .syncup_app import listing
        self.assertIsNone(listing())
        self._play()
        app = listing()
        self.assertEqual(app["package"], "com.agani.syncup")
        self.assertEqual(app["staff"],
                         self.PLAY + "&referrer=utm_source%3Dgstsync%26utm_medium%3Dstaff")

    def test_share_texts_fill_in_and_survive_stray_braces(self):
        from .syncup_app import customer_text, share_text
        cfg = self._play()
        self.assertIn("Hello KMR, see your ALPHA ledger",
                      customer_text(cfg, customer="KMR", business="ALPHA", link="L"))
        self.assertEqual(share_text(cfg, business="ALPHA", link="L"),
                         "Get the SyncUp app for ALPHA: L")
        cfg.customer_share_text = "Hi {customer} {oops} } { {link}"
        self.assertEqual(customer_text(cfg, customer="KMR", business="B", link="L"),
                         "Hi KMR {oops} } { L")

    # ---- console --------------------------------------------------------------------
    def test_console_saves_a_canonical_play_link(self):
        from .models import SyncUpSettings
        self._console()
        r = self._save(play_url=self.PLAY + "&hl=en", play_on_landing="1",
                       share_text="Get {business}: {link}")
        self.assertRedirects(r, reverse("console_syncup"))
        cfg = SyncUpSettings.load()
        self.assertEqual((cfg.play_url, cfg.play_on_landing, cfg.share_text),
                         (self.PLAY, True, "Get {business}: {link}"))
        self.assertContains(self.client.get(reverse("console_syncup")), "com.agani.syncup")

    def test_console_refuses_a_link_that_isnt_google_play(self):
        from .models import SyncUpSettings
        self._console()
        self.assertEqual(self._save(play_url="https://example.com/app").status_code, 400)
        self.assertFalse(SyncUpSettings.objects.exists())

    # ---- where it shows -------------------------------------------------------------
    def test_public_landing_page_only_when_set_and_switched_on(self):
        self.assertNotContains(self.client.get("/"), "Google Play")
        self._play()
        r = self.client.get("/")
        self.assertContains(r, "Get SyncUp on Google Play")
        self.assertContains(r, "utm_medium%3Dlanding")
        self._play(play_on_landing=False)
        self.assertNotContains(self.client.get("/"), "Google Play")

    def test_business_dashboard_and_profile_offer_the_app(self):
        self.client.force_login(self.a)
        self.assertNotContains(self.client.get("/"), "SyncUp on Google Play")
        self.assertNotContains(self.client.get(reverse("user_profile")), 'class="papp"')
        self._play()
        home = self.client.get("/")
        self.assertContains(home, "SyncUp on Google Play")
        self.assertContains(home, "https://wa.me/?text=Get%20the%20SyncUp%20app%20for%20ALPHA")
        profile = self.client.get(reverse("user_profile"))
        self.assertContains(profile, 'class="papp"')      # the block beside Bank & payments
        self.assertContains(profile, "utm_medium%3Dbusiness")

    def test_staff_can_invite_only_customers_shown_in_the_app(self):
        self._play()
        emp = _employee(self.a, "GANESH", phone="9000000003")
        shown = Customer.objects.create(user=self.a, customer_name="KMR",
                                        customer_phone="9000000001", is_mobile_user=True)
        hidden = Customer.objects.create(user=self.a, customer_name="LONE",
                                         customer_phone="9000000002", is_mobile_user=False)
        self.client.get("/m/employee/", {"t": _app_token(emp)})
        r = self.client.get(reverse("m_employee_customer", args=[shown.id]))
        self.assertContains(r, 'onclick="shareApp()"')
        self.assertContains(r, "utm_medium%3Dstaff")
        self.assertNotContains(self.client.get(reverse("m_employee_customer", args=[hidden.id])),
                               'onclick="shareApp()"')


class PasskeyTests(TestCase):
    """Business passkeys: set on the console, stored only as a digest, never hard-coded, and
    guarded against guessing."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="keyop", full_name="Key Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.a, cls.b = _businesses("ALPHA", "BETA")

    def setUp(self):
        from django.core.cache import cache
        cache.clear()                         # the attempt limit lives in the cache

    def _console(self):
        self.client.post(reverse("console_login"),
                         {"username": "keyop", "password": "Cons0le!pass9"})

    def _sign_in(self, passkey, client=None):
        return (client or self.client).post(reverse("passkey_auth"),
                                            data=json.dumps({"passkey": passkey}),
                                            content_type="application/json")

    def test_the_old_hard_coded_passkeys_are_gone_for_good(self):
        from .passkeys import problem
        for old in ("11111", "22222", "33333", "44444", "55555"):
            self.assertEqual(self._sign_in(old).status_code, 400, old)
        self.assertIn("published", problem("97911"))

    def test_generate_shows_it_once_and_it_signs_in(self):
        from django.forms.models import model_to_dict
        from django.test import Client
        from .models import BusinessPasskey
        self._console()
        r = self.client.post(reverse("console_business_passkey_generate", args=[self.a.id]))
        self.assertIn("no-store", r["Cache-Control"])
        passkey = r.context["passkey"]
        self.assertRegex(passkey, r"^[A-Z0-9]{5}$")
        record = BusinessPasskey.objects.get(user=self.a)
        self.assertNotIn(passkey, repr(model_to_dict(record)))        # only the digest is kept
        self.assertEqual(record.set_by, self.admin)
        self.assertNotContains(self.client.get(reverse("console_business_detail", args=[self.a.id])),
                               'data-passkey="%s"' % passkey)
        phone = Client()
        self.assertEqual(self._sign_in(passkey.lower(), phone).status_code, 200)   # any case
        self.assertEqual(int(phone.session["_auth_user_id"]), self.a.id)
        record.refresh_from_db()
        self.assertIsNotNone(record.last_used_at)

    def test_weak_leaked_and_taken_passkeys_are_refused(self):
        from .models import BusinessPasskey
        from .passkeys import set_passkey
        set_passkey(self.b, "K7M2Q")
        self._console()
        url = reverse("console_business_passkey_set", args=[self.a.id])
        for bad in ("AAAAA", "12345", "54321", "ABCDE", "11111", "K7M2", "K7M2Q9", "K7M2Q"):
            self.client.post(url, {"passkey": bad})
            self.assertFalse(BusinessPasskey.objects.filter(user=self.a).exists(), bad)
        ok = self.client.post(url, {"passkey": "r8t3w"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.context["passkey"], "R8T3W")

    def test_turning_it_off_stops_it(self):
        from django.test import Client
        from .passkeys import set_passkey
        set_passkey(self.a, "R8T3W")
        self._console()
        self.client.post(reverse("console_business_passkey_off", args=[self.a.id]))
        self.assertEqual(self._sign_in("R8T3W", Client()).status_code, 400)

    def test_a_suspended_business_cant_sign_in(self):
        from .passkeys import set_passkey
        set_passkey(self.a, "R8T3W")
        User.objects.filter(pk=self.a.pk).update(is_active=False)
        self.assertEqual(self._sign_in("R8T3W").status_code, 400)

    def test_wrong_tries_are_limited_per_device(self):
        from .passkeys import set_passkey
        set_passkey(self.a, "R8T3W")
        for _ in range(5):
            self.assertEqual(self._sign_in("ZZZZ9").status_code, 400)
        self.assertEqual(self._sign_in("R8T3W").status_code, 429)   # even the right one, for now

    def test_one_answer_for_every_failure(self):
        from .passkeys import set_passkey
        set_passkey(self.a, "R8T3W")
        User.objects.filter(pk=self.a.pk).update(is_active=False)
        answers = {self._sign_in(p).json()["error"] for p in ("R8T3W", "ZZZZ9", "")}
        self.assertEqual(answers, {"That passkey isn't right."})

    def test_csrf_is_enforced_and_only_post(self):
        from django.test import Client
        from .passkeys import set_passkey
        set_passkey(self.a, "R8T3W")
        self.assertEqual(self._sign_in("R8T3W", Client(enforce_csrf_checks=True)).status_code, 403)
        self.assertEqual(self.client.get(reverse("passkey_auth")).status_code, 405)

    def test_console_shows_passkey_status(self):
        from .passkeys import set_passkey
        set_passkey(self.a, "R8T3W", admin=self.admin)
        self._console()
        detail = self.client.get(reverse("console_business_detail", args=[self.a.id]))
        self.assertContains(detail, "not used yet")
        self.assertContains(self.client.get(reverse("console_businesses")), 'data-l="Passkey"')

    def test_setting_needs_the_console(self):
        r = self.client.post(reverse("console_business_passkey_generate", args=[self.a.id]))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/console/login", r["Location"])

    def test_generated_passkeys_pass_the_rules_and_skip_look_alikes(self):
        from .passkeys import generate, problem
        for _ in range(40):
            p = generate()
            self.assertEqual(problem(p), "")
            self.assertFalse(set(p) & set("01OIL"), p)


def _local(day, hour, minute=0):
    import datetime as _dt
    return timezone.make_aware(_dt.datetime.combine(day, _dt.time(hour, minute)))


class SyncUpMessageTests(TestCase):
    """SyncUp messages: queued (never sent inline, except an approval's quick try), only when
    the console has switched them on, only to the right people, never at night."""

    ALL = {"c_bill", "c_payment", "c_order", "c_overdue", "e_payment", "e_morning",
           "a_approval", "a_order", "a_evening"}

    @classmethod
    def setUpTestData(cls):
        from .models import AppUser
        cls.a, = _businesses("ALPHA")
        cls.cust = Customer.objects.create(user=cls.a, customer_name="KMR",
                                           customer_phone="9876511111", is_mobile_user=True)
        cls.book = Book.objects.create(user=cls.a, customer=cls.cust, current_balance=0)
        cls.staff = _employee(cls.a, "RIZWAN", phone="9876522222")
        cls.boss = _employee(cls.a, "GANESH", phone="9876533333")
        cls.boss.postings.filter(is_home=True).update(is_admin=True)
        # Every one of them is whoever holds their number, with a live login.
        cls.party, cls.staff_user, cls.boss_user = (_live_person(r) for r in
                                                    (cls.cust, cls.staff, cls.boss))
        cls.c_ext = cls.party.external_id
        cls.s_ext, cls.b_ext = cls.staff_user.external_id, cls.boss_user.external_id

    def setUp(self):
        from .syncup_messages import set_events
        _syncup_on(messages_enabled=True)
        set_events(self.a, self.ALL)
        self.today = timezone.localdate()
        self.clock = mock.patch("gstbillingapp.syncup_messages._now",
                                return_value=_local(self.today, 12)).start()
        self.bulk = mock.patch("gstbillingapp.syncup_client.notify_bulk", side_effect=lambda msgs, timeout=None: [
            {"external_id": m["external_id"], "delivered": 1} for m in msgs]).start()
        self.action = mock.patch("gstbillingapp.syncup_client.create_action", return_value={
            "success": True, "request_id": "req-1", "delivered": 1}).start()
        self.addCleanup(mock.patch.stopall)

    # ---- helpers ----
    def _msgs(self, **kw):
        from .models import SyncUpMessage
        return list(SyncUpMessage.objects.filter(**kw).order_by("id"))

    def _bill(self, total=48900):
        with self.captureOnCommitCallbacks(execute=True):
            return Invoice.objects.create(
                user=self.a, invoice_number=7, invoice_date=self.today, invoice_customer=self.cust,
                invoice_json=json.dumps({"invoice_total_amt_with_gst": total}))

    def _log(self, change, change_type=0, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return BookLog.objects.create(parent_book=self.book, change_type=change_type,
                                          change=change, **kw)

    def _as(self, emp):
        self.client.get("/m/employee/", {"t": _app_token(emp)})

    def _staff_pays(self, amount=400):
        self._as(self.staff)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("m_employee_record_payment", args=[self.cust.id]),
                             data=json.dumps({"amount": amount}), content_type="application/json")
        return BookLog.objects.get(parent_book=self.book, change_type=0, is_active=False)

    def _act(self, log, action):
        self._as(self.boss)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("m_employee_approval_act", args=[log.id]),
                                    data=json.dumps({"action": action}),
                                    content_type="application/json")

    # ---- switches and people ----
    def test_nothing_is_queued_until_switched_on(self):
        from .syncup_messages import set_events
        _syncup_on(messages_enabled=False)
        self._bill()
        self.assertEqual(self._msgs(), [])
        _syncup_on(messages_enabled=True)
        set_events(self.a, self.ALL - {"c_bill"})
        self._bill()
        self.assertEqual(self._msgs(), [])

    def test_a_bill_tells_the_customer_once(self):
        inv = self._bill()
        m, = self._msgs()
        self.assertEqual((m.event, m.external_id, m.title), ("c_bill", self.c_ext, "ALPHA · Bill #7"))
        self.assertIn("₹48,900", m.body)
        self.assertEqual(m.url, "https://gstsync.test/m/customer/invoice/%d?acct=%d"
                         % (inv.id, self.cust.id))
        with self.captureOnCommitCallbacks(execute=True):
            inv.save()                                           # an edit doesn't notify again
        self.assertEqual(len(self._msgs()), 1)
        self.bulk.assert_not_called()                            # queued, not sent inline

    def test_a_row_not_shown_in_the_app_gets_nothing(self):
        Customer.objects.filter(pk=self.cust.pk).update(is_mobile_user=False)
        self.cust.refresh_from_db()
        self._bill()
        self.assertEqual(self._msgs(), [])

    def test_a_desktop_payment_tells_the_customer_the_new_balance(self):
        self._log(-1000, change_type=1)
        self._log(400)
        m, = self._msgs()
        self.assertEqual(m.title, "ALPHA · Payment received ₹400")
        self.assertEqual(m.body, "Balance: ₹600 due")
        self.assertTrue(m.url.endswith("/m/customer/books?acct=%d" % self.cust.id))

    # ---- approvals ----
    def test_staff_payment_asks_only_admins_straight_away(self):
        self._staff_pays(400)
        m, = self._msgs(event="a_approval")
        self.assertEqual((m.external_id, m.kind), (self.b_ext, "notify"))
        self.assertEqual(m.title, "Approve ₹400 from KMR?")
        self.assertIn("recorded by RIZWAN", m.body)
        self.bulk.assert_called_once()                            # the immediate try
        self.assertEqual(self.bulk.call_args.kwargs["timeout"], 2)
        self.assertIsNotNone(self._msgs(event="a_approval")[0].sent_at)

    def test_approving_tells_the_customer_and_the_employee(self):
        log = self._staff_pays(400)
        self.assertTrue(self._act(log, "approve").json()["approved"])
        self.assertEqual([(m.event, m.external_id) for m in self._msgs(event__in=["c_payment", "e_payment"])],
                         [("c_payment", self.c_ext), ("e_payment", self.s_ext)])
        self.assertEqual(self._msgs(event="e_payment")[0].title, "₹400 from KMR approved")

    def test_rejecting_tells_the_employee(self):
        log = self._staff_pays(400)
        self.assertTrue(self._act(log, "reject").json()["rejected"])
        m, = self._msgs(event="e_payment")
        self.assertEqual((m.external_id, m.title), (self.s_ext, "₹400 from KMR rejected"))
        self.assertEqual(self._msgs(event="c_payment"), [])

    def test_approve_buttons_go_out_as_a_prompt(self):
        from .syncup_messages import set_events
        set_events(self.a, self.ALL | {"a_approval_prompt"})
        self._staff_pays(400)
        m, = self._msgs(event="a_approval")
        self.assertEqual((m.kind, m.request_id), ("approve", "req-1"))
        ext, payload = self.action.call_args.args
        self.assertEqual(ext, self.b_ext)
        self.assertEqual((payload["type"], payload["callback_url"], payload["ttl_seconds"]),
                         ("approve", "https://gstsync.test/syncup/callback", 3600))

    def _prompted(self):
        from .syncup_messages import set_events
        set_events(self.a, self.ALL | {"a_approval_prompt"})
        _syncup_on(messages_enabled=True, signing_secret="s3cret")
        return self._staff_pays(400)

    def _callback(self, value, secret="s3cret", request_id="req-1"):
        import hashlib
        import hmac
        body = json.dumps({"request_id": request_id, "type": "approve", "status": "completed",
                           "value": value, "user": {"id": "9", "external_id": self.b_ext},
                           "approved": value == "approved"}).encode()
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/syncup/callback", data=body, content_type="application/json",
                                    HTTP_X_SYNCUP_SIGNATURE=sig)

    def test_approve_from_the_notification(self):
        log = self._prompted()
        r = self._callback("approved")
        self.assertEqual(r.json()["result"], "approved")
        log.refresh_from_db()
        self.assertTrue(log.is_active)
        self.book.refresh_from_db()
        self.assertAlmostEqual(self.book.current_balance, 400)
        self.assertEqual(len(self._msgs(event="e_payment")), 1)
        self.assertEqual(self._callback("rejected").json()["result"], "ignored")   # replay
        self.assertTrue(BookLog.objects.filter(pk=log.pk, is_active=True).exists())

    def test_reject_from_the_notification(self):
        log = self._prompted()
        self.assertEqual(self._callback("rejected").json()["result"], "rejected")
        self.assertFalse(BookLog.objects.filter(pk=log.pk).exists())

    def test_a_forged_or_unconfigured_callback_is_refused(self):
        log = self._prompted()
        self.assertEqual(self._callback("approved", secret="guess").status_code, 403)
        _syncup_on(signing_secret="")
        self.assertEqual(self._callback("approved").status_code, 404)
        log.refresh_from_db()
        self.assertFalse(log.is_active)

    def test_someone_no_longer_admin_cannot_decide(self):
        log = self._prompted()
        self.boss.postings.update(is_admin=False)
        self.assertEqual(self._callback("approved").json()["result"], "not an admin any more")
        log.refresh_from_db()
        self.assertFalse(log.is_active)                           # still in Approvals

    def test_the_cron_picks_up_an_answer_whose_callback_was_lost(self):
        from .syncup_messages import reconcile
        log = self._prompted()
        with mock.patch("gstbillingapp.syncup_client.action_status",
                        return_value={"status": "completed", "value": "approved"}):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(reconcile(), 1)
        log.refresh_from_db()
        self.assertTrue(log.is_active)

    def test_a_payment_handled_in_the_app_skips_the_prompt(self):
        from .syncup_messages import flush
        from .syncup_client import SyncUpError
        from .models import SyncUpMessage
        self.action.side_effect = SyncUpError("down")             # the quick try fails
        log = self._prompted()
        self._act(log, "approve")
        self.action.reset_mock()
        flush()
        self.action.assert_not_called()
        self.assertEqual(SyncUpMessage.objects.get(event="a_approval").answer, "moot")

    # ---- orders ----
    def test_app_orders_tell_admins_then_the_customer(self):
        from .models import Quotation
        with self.captureOnCommitCallbacks(execute=True):
            q = Quotation.objects.create(user=self.a, quotation_number=812, quotation_date=self.today,
                                         quotation_customer=self.cust, created_from_cart=True,
                                         quotation_json=json.dumps({"invoice_total_amt_with_gst": 28440}),
                                         status="DRAFT")
        self.assertEqual(self._msgs(), [])
        with self.captureOnCommitCallbacks(execute=True):
            q.status = "PENDING"
            q.save(update_fields=["status"])
        m, = self._msgs(event="a_order")
        self.assertEqual((m.external_id, m.title), (self.b_ext, "New order from KMR · ₹28,440"))
        with self.captureOnCommitCallbacks(execute=True):
            q.status = "APPROVED"
            q.save()
        m, = self._msgs(event="c_order")
        self.assertEqual((m.external_id, m.title), (self.c_ext, "ALPHA · Order QT-812 approved"))

    # ---- sending ----
    def test_nothing_goes_out_at_night(self):
        from .syncup_messages import flush
        self.clock.return_value = _local(self.today, 22, 30)
        self._bill()
        m, = self._msgs()
        self.assertEqual(timezone.localtime(m.send_after),
                         _local(self.today + timedelta(days=1), 8))
        self.assertEqual(flush()["sent"], 0)
        self.bulk.assert_not_called()
        self.clock.return_value = _local(self.today + timedelta(days=1), 8, 5)
        self.assertEqual(flush()["sent"], 1)

    def test_the_queue_goes_25_per_call_and_keeps_what_failed(self):
        from .syncup_messages import MAX_ATTEMPTS, flush, queue
        from .syncup_client import SyncUpError
        for i in range(30):
            queue(business=self.a, event="c_bill", external_id="party-%d" % i, title="t",
                  dedupe="t:%d" % i)
        self.bulk.side_effect = lambda msgs, timeout=None: (
            [{"error": "User not found"}] + [{"delivered": 1}] * (len(msgs) - 1))
        self.assertEqual(flush(), {"sent": 28, "failed": 2})
        self.assertEqual([len(c.args[0]) for c in self.bulk.call_args_list], [25, 5])

        queue(business=self.a, event="c_bill", external_id=self.c_ext, title="t", dedupe="late")
        self.bulk.side_effect = SyncUpError("SyncUp is unreachable")
        for _ in range(MAX_ATTEMPTS - 1):
            flush()
        m, = self._msgs(dedupe_key="late")
        self.assertEqual((m.attempts, m.failed, m.sent_at), (MAX_ATTEMPTS - 1, False, None))
        flush()
        self.assertTrue(self._msgs(dedupe_key="late")[0].failed)

    # ---- schedules ----
    def _owing(self, amount=1000, billed=None):
        from .models import Book
        billed = billed or self.today - timedelta(days=40)
        with self.captureOnCommitCallbacks(execute=True):
            BookLog.objects.create(parent_book=self.book, change_type=1, change=-amount,
                                   date=_local(billed, 11))
        Book.objects.filter(pk=self.book.pk).update(current_balance=-amount)

    def test_monday_morning_lists_and_overdue_reminders_run_once(self):
        from .syncup_messages import run_schedules
        monday = self.today - timedelta(days=self.today.weekday())
        Customer.objects.filter(pk=self.cust.pk).update(collection_day=1)   # Monday
        self._owing(billed=monday - timedelta(days=40))
        out = run_schedules(_local(monday, 10, 30))
        self.assertEqual((out["morning"], out["overdue"]), (2, 1))
        self.assertEqual(sorted(m.external_id for m in self._msgs(event="e_morning")),
                         sorted([self.s_ext, self.b_ext]))
        self.assertEqual(self._msgs(event="e_morning")[0].title, "Today at ALPHA: 1 to collect")
        m, = self._msgs(event="c_overdue")
        self.assertEqual((m.external_id, m.title), (self.c_ext, "₹1,000 due at ALPHA"))
        self.assertIn("40 days", m.body)
        self.assertEqual(run_schedules(_local(monday, 11)), {})             # once per period

    def test_the_evening_summary_goes_to_admins(self):
        from .syncup_messages import run_schedules
        self._log(250)
        out = run_schedules(_local(self.today, 19, 30))
        self.assertEqual(out["evening"], 1)
        m, = self._msgs(event="a_evening")
        self.assertEqual(m.external_id, self.b_ext)
        self.assertIn("collected ₹250", m.body)

    def test_the_tile_shows_whats_due_and_only_changes_when_it_does(self):
        from .syncup_messages import refresh_tiles, run_schedules
        from .models import AppUser
        _syncup_on(messages_enabled=True, tile_due=True)
        self._owing(1000)
        with mock.patch("gstbillingapp.syncup_client.update_app_link") as tile:
            self.assertEqual(run_schedules(_local(self.today, 7, 30))["tiles"], 1)
            self.assertEqual(tile.call_args.kwargs["description"], "₹1,000 due")
            self.assertEqual(refresh_tiles(), 0)                 # unchanged: no call
            self.assertEqual(tile.call_count, 1)
            _syncup_on(tile_due=False)
            run_schedules(_local(self.today, 13))
            self.assertEqual(tile.call_args.kwargs["description"], "")
        self.assertEqual(AppUser.objects.get(pk=self.party.pk).tile_text, "")

    # ---- balance confirmation ----
    def test_balance_confirmation_is_asked_and_answered(self):
        from .models import BalanceConfirmation
        from .syncup_messages import request_balance_confirmations
        self._owing(1000)
        self.assertEqual(request_balance_confirmations(self.a, self.today), 1)
        bc = BalanceConfirmation.objects.get()
        self.assertEqual(bc.balance, -1000)
        m, = self._msgs(event="c_confirm")
        self.assertTrue(m.url.endswith("/m/customer/confirm/%d?acct=%d" % (bc.id, self.cust.id)))
        self.client.get("/m/customer/", {"t": _app_token(self.party)})
        url = reverse("m_customer_confirm", args=[bc.id]) + "?acct=%d" % self.cust.id
        self.assertContains(self.client.get(url), "I confirm this balance")
        self.assertContains(self.client.post(url), "You confirmed this balance")
        bc.refresh_from_db()
        self.assertIsNotNone(bc.confirmed_at)

    def test_a_confirmation_is_only_open_to_its_customer(self):
        from .models import BalanceConfirmation
        bc = BalanceConfirmation.objects.create(customer=self.cust, balance=-5, as_of=self.today)
        other = Customer.objects.create(user=self.a, customer_name="OTHER",
                                        customer_phone="9876500071", is_mobile_user=True)
        self.client.get("/m/customer/", {"t": _app_token(other)})
        self.assertEqual(self.client.get(reverse("m_customer_confirm", args=[bc.id])).status_code, 404)

    # ---- cron and console ----
    @override_settings(CRON_KEY="k")
    def test_the_cron_sends_the_queue(self):
        self._bill()
        with mock.patch("gstbillingapp.syncup_client.set_account_active"):   # login catch-up
            body = self.client.get("/cron/syncup", {"key": "k"}).json()
        self.assertEqual(body["messages"]["sent"], 1)
        self.bulk.assert_called_once()


class ConsoleMessageScreenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="msgop", full_name="Msg Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.a, = _businesses("ALPHA")

    def setUp(self):
        self.client.post(reverse("console_login"), {"username": "msgop", "password": "Cons0le!pass9"})

    def test_settings_hold_the_switches_and_a_write_only_secret(self):
        from .models import SyncUpSettings
        _syncup_on()
        form = {"api_base": "https://syncup.test", "link_base": "https://gstsync.test",
                "timeout": "5", "messages_enabled": "1",
                "tile_due": "1", "signing_secret": "s3cret-value"}
        self.client.post(reverse("console_syncup"), form)
        cfg = SyncUpSettings.load()
        self.assertEqual((cfg.messages_enabled, cfg.tile_due, cfg.signing_secret),
                         (True, True, "s3cret-value"))
        page = self.client.get(reverse("console_syncup"))
        self.assertNotContains(page, "s3cret-value")
        self.assertContains(page, "https://gstsync.test/syncup/callback")
        self.client.post(reverse("console_syncup"), dict(form, signing_secret=""))
        self.assertEqual(SyncUpSettings.load().signing_secret, "s3cret-value")   # blank keeps it

    def test_business_page_switches_each_message(self):
        from .syncup_messages import events_for
        page = self.client.get(reverse("console_business_detail", args=[self.a.id]))
        self.assertContains(page, "SyncUp messages")
        self.assertContains(page, "Send SyncUp messages")                        # not ready yet
        self.client.post(reverse("console_business_messages", args=[self.a.id]),
                         {"events": ["c_bill", "a_approval_prompt", "nonsense"]})
        self.assertEqual(events_for(self.a), {"c_bill", "a_approval", "a_approval_prompt"})

    def test_balance_confirmation_needs_messages_on(self):
        r = self.client.post(reverse("console_business_confirm_balances", args=[self.a.id]),
                             {"as_of": timezone.localdate().isoformat()}, follow=True)
        self.assertContains(r, "Turn on SyncUp messages")


class TelegramReportTests(TestCase):
    """Telegram reports: the console decides whether a business may send and to which groups;
    the business decides which reports and when, on each report's own page."""

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = _businesses("ALPHA", "BETA")
        cls.cust = Customer.objects.create(user=cls.a, customer_name="KMR",
                                           customer_phone="9876543210", collection_day=1,
                                           customer_place="SALEM")
        cls.book = Book.objects.create(user=cls.a, customer=cls.cust, current_balance=-1000)

    def setUp(self):
        from .models import BusinessTelegram, TelegramChat
        _syncup_on(telegram_enabled=True)
        BusinessTelegram.objects.update_or_create(user=self.a, defaults={"enabled": True})
        self.chat = TelegramChat.objects.create(business=self.a, chat_id="-1001234567890",
                                                label="Owner group")
        self.bulk = mock.patch("gstbillingapp.syncup_client.telegram_bulk", side_effect=lambda msgs, timeout=None: [
            {"chat_id": m["chat_id"], "message_id": "11"} for m in msgs]).start()
        self.one = mock.patch("gstbillingapp.syncup_client.telegram_send",
                              return_value={"success": True, "message_id": "11"}).start()
        self.addCleanup(mock.patch.stopall)

    # ---- helpers ----
    def _owing(self, days_old=100, amount=1000):
        when = timezone.now() - timedelta(days=days_old)
        BookLog.objects.create(parent_book=self.book, change_type=1, change=-amount, date=when)

    def _login(self, user=None):
        self.client.force_login(user or self.a)

    def _console(self):
        from .models import PlatformAdmin
        admin = PlatformAdmin(username="tgop", full_name="TG Op")
        admin.set_password("Cons0le!pass9")
        admin.save()
        self.client.post(reverse("console_login"), {"username": "tgop",
                                                    "password": "Cons0le!pass9"})
        return admin

    def _settings(self, report="overdue"):
        return self.client.get(reverse("telegram_report_settings", args=[report])).json()

    def _save(self, rows, report="overdue"):
        return self.client.post(reverse("telegram_report_settings", args=[report]),
                                data=json.dumps({"rows": rows}), content_type="application/json")

    def _msgs(self, event=None):
        """This report's queued messages. Signing in queues a login alert of its own
        (telegram_alerts), which is not what these tests are about."""
        from .models import SyncUpMessage
        qs = SyncUpMessage.objects.filter(kind="telegram").exclude(event="login")
        return list(qs.filter(event=event) if event else qs.order_by("id"))

    # ---- the reports themselves ----
    def test_the_reports_read_like_the_ones_the_group_already_gets(self):
        from .telegram_reports import build
        self._owing()
        text, count = build("overdue", self.a, {"days": 90})
        self.assertEqual(count, 1)
        for bit in ("📋  *OVERDUE REPORT*", "🏢  *ALPHA CO*", "KMR", "9876543210",
                    "⚠️  Overdue Customers: *1*", "SyncUp"):
            self.assertIn(bit, text)

        text, count = build("collection", self.a, {})
        self.assertIn("COLLECTION ROUTE", text)
        # Only counts today's route — the customer collects on Mondays.
        self.assertEqual(count, 1 if timezone.localdate().weekday() == 0 else 0)

        from .models import ChequeLeaf
        ChequeLeaf.objects.create(user=self.a, cheque_number="000123", bank="HDFC",
                                  payee_name="RAJ", amount=5000, status="ISSUED",
                                  clearance_date=timezone.localdate() + timedelta(days=1))
        text, count = build("cheque", self.a, {})
        self.assertEqual(count, 1)
        self.assertIn("Cheque Clearance Reminder", text)
        self.assertIn("000123", text)

    def test_a_long_report_is_split_not_lost(self):
        from .telegram_reports import MAX_TEXT, split_parts
        parts = split_parts("\n".join("line %d" % i for i in range(3000)))
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= MAX_TEXT + 40 for p in parts))
        self.assertIn("_Part 1 of %d_" % len(parts), parts[0])

    # ---- the popup ----
    def test_the_popup_says_when_telegram_is_not_set_up(self):
        from .models import BusinessTelegram
        self._login(self.b)                                    # no chat ids, not enabled
        state = self._settings()
        self.assertFalse(state["available"])
        self.assertIn("isn't switched on", state["reason"])
        BusinessTelegram.objects.update_or_create(user=self.b, defaults={"enabled": True})
        self.assertIn("No Telegram group", self._settings()["reason"])
        self._login()
        self.assertTrue(self._settings()["available"])

    def test_saving_times_and_groups(self):
        from .models import TelegramReport
        self._login()
        r = self._save([{"enabled": True, "send_at": "09:00", "days": 90, "chats": [self.chat.id]},
                        {"enabled": True, "send_at": "09:05", "days": 120, "chats": [self.chat.id]}])
        self.assertEqual(r.status_code, 200)
        rows = TelegramReport.objects.filter(business=self.a, report="overdue")
        self.assertEqual([(str(x.send_at)[:5], x.days) for x in rows.order_by("send_at")],
                         [("09:00", 90), ("09:05", 120)])
        self.assertEqual([c.id for c in rows.first().chats.all()], [self.chat.id])
        # Saving fewer rows removes the extra one.
        self._save([{"enabled": False, "send_at": "10:30", "days": 90, "chats": []}])
        self.assertEqual(rows.count(), 1)

    def test_a_bad_time_or_another_business_chat_is_refused(self):
        from .models import TelegramChat, TelegramReport
        theirs = TelegramChat.objects.create(business=self.b, chat_id="-100999", label="Theirs")
        self._login()
        r = self._save([{"enabled": True, "send_at": "nine", "days": 90, "chats": []}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("HH:MM", r.json()["message"])
        self._save([{"enabled": True, "send_at": "09:00", "days": 90, "chats": [theirs.id]}])
        row = TelegramReport.objects.get(business=self.a)
        self.assertEqual(list(row.chats.all()), [])            # not ours to send to
        self.assertEqual(self._save([{"enabled": True, "send_at": "09:00", "days": 7,
                                      "chats": []}]).status_code, 400)

    def test_the_popup_is_only_the_signed_in_business(self):
        url = reverse("telegram_report_settings", args=["overdue"])
        self.assertIn("/login", self.client.get(url)["Location"])
        self._login()
        self.assertEqual(self.client.get(reverse("telegram_report_settings",
                                                 args=["nonsense"])).status_code, 404)

    def test_send_now_posts_the_report(self):
        self._owing()
        self._login()
        r = self.client.post(reverse("telegram_report_send", args=["overdue"]),
                             data=json.dumps({"days": 90, "chats": [self.chat.id]}),
                             content_type="application/json")
        self.assertTrue(r.json()["ok"])
        self.bulk.assert_called_once()
        sent = self.bulk.call_args.args[0]
        self.assertEqual(sent[0]["chat_id"], "-1001234567890")
        self.assertEqual(sent[0]["parse_mode"], "MarkdownV2")
        self.assertIn("OVERDUE REPORT", sent[0]["text"])
        self.assertIsNotNone(self._msgs()[0].sent_at)

    def test_each_row_sends_its_own_days(self):
        """Two rows of one report (90 and 120 days) each send THEIR report — pressing Send
        now on the second must not re-send the first."""
        self._owing(days_old=100)                    # overdue by 100 days: in 90, not in 120
        self._login()
        url = reverse("telegram_report_send", args=["overdue"])
        for days, customers in ((90, 1), (120, 0)):
            r = self.client.post(url, data=json.dumps({"days": days, "chats": [self.chat.id]}),
                                 content_type="application/json")
            self.assertTrue(r.json()["ok"])
            self.assertIn("(%d days)" % days, r.json()["message"])
            self.assertIn("%d customer" % customers, r.json()["message"])
        self.assertEqual(self.bulk.call_count, 2)
        first, second = [c.args[0][0]["text"] for c in self.bulk.call_args_list]
        self.assertIn("⏳ 90 Days", first)
        self.assertIn("KMR", first)
        self.assertIn("⏳ 120 Days", second)          # the second row really sent 120
        self.assertIn("No overdue customers", second)

    def test_two_manual_sends_in_the_same_second_both_go(self):
        from .models import SyncUpMessage
        self._owing()
        self._login()
        url = reverse("telegram_report_send", args=["overdue"])
        for days in (90, 120):
            self.client.post(url, data=json.dumps({"days": days, "chats": [self.chat.id]}),
                             content_type="application/json")
        self.assertEqual(SyncUpMessage.objects.filter(event="overdue").count(), 2)

    # ---- the schedule ----
    def _schedule(self, at="09:00", report="overdue", days=90):
        from .models import TelegramReport
        row = TelegramReport.objects.create(business=self.a, report=report,
                                            send_at=datetime.time(*[int(x) for x in at.split(":")]),
                                            params={"days": days} if days else {})
        row.chats.set([self.chat])
        return row

    def test_it_goes_once_at_the_time_that_was_set(self):
        from .telegram_reports import run_due
        self._owing()
        row = self._schedule("09:00")
        today = timezone.localdate()
        self.assertEqual(run_due(_local(today, 8, 50)), 0)          # not yet
        self.assertEqual(run_due(_local(today, 9, 5)), 1)           # first run after 9:00
        self.assertEqual(run_due(_local(today, 9, 15)), 0)          # and only once
        row.refresh_from_db()
        self.assertEqual(row.last_sent_on, today)
        self.assertIn("Queued", row.last_status)
        m, = self._msgs()
        self.assertEqual((m.external_id, m.event), ("-1001234567890", "overdue"))
        self.assertIn("OVERDUE REPORT", m.text)

    def test_a_missed_report_waits_for_tomorrow_rather_than_arriving_late(self):
        from .telegram_reports import run_due
        self._owing()
        self._schedule("03:00")
        self.assertEqual(run_due(_local(timezone.localdate(), 9, 0)), 0)
        self.assertEqual(self._msgs(), [])

    def test_an_empty_report_is_not_sent(self):
        from .telegram_reports import run_due
        row = self._schedule("09:00")                               # nothing overdue at all
        self.assertEqual(run_due(_local(timezone.localdate(), 9, 5)), 0)
        row.refresh_from_db()
        self.assertEqual(row.last_status, "Nothing to report")

    def test_nothing_goes_out_while_a_switch_is_off(self):
        from .models import BusinessTelegram, TelegramChat
        from .telegram_reports import run_due
        self._owing()
        self._schedule("09:00")
        at = _local(timezone.localdate(), 9, 5)
        _syncup_on(telegram_enabled=False)                          # the platform switch
        self.assertEqual(run_due(at), 0)
        _syncup_on(telegram_enabled=True)
        BusinessTelegram.objects.filter(user=self.a).update(enabled=False)   # the business switch
        self.assertEqual(run_due(at), 0)
        BusinessTelegram.objects.filter(user=self.a).update(enabled=True)
        TelegramChat.objects.filter(pk=self.chat.pk).update(is_active=False)  # the chat id
        self.assertEqual(run_due(at), 0)
        self.assertEqual(self._msgs(), [])

    def test_the_cron_sends_what_is_due(self):
        from .models import TelegramChat
        self._owing()
        self._schedule("00:01")                 # already due, but only within the catch-up window
        from .telegram_reports import CATCH_UP
        with override_settings(CRON_KEY="k"), \
             mock.patch("gstbillingapp.telegram_reports.CATCH_UP", timedelta(days=1)), \
             mock.patch("gstbillingapp.syncup_client.set_account_active"):
            body = self.client.get("/cron/syncup", {"key": "k"}).json()
        self.assertEqual(body["telegram"], 1)
        self.assertEqual(body["messages"]["sent"], 1)
        self.bulk.assert_called_once()
        self.assertIsNotNone(TelegramChat.objects.get(pk=self.chat.pk).last_ok_at)

    def test_a_chat_telegram_refuses_is_not_retried(self):
        from .models import SyncUpMessage, TelegramChat
        from .telegram_reports import queue_report
        from .syncup_messages import flush
        self._owing()
        self.bulk.side_effect = lambda msgs, timeout=None: [
            {"chat_id": m["chat_id"], "error": "chat not found"} for m in msgs]
        queue_report(self.a, "overdue", {"days": 90}, [self.chat])
        flush()
        m = SyncUpMessage.objects.get(event="overdue")
        self.assertTrue(m.failed)
        self.assertIn("chat not found", TelegramChat.objects.get(pk=self.chat.pk).last_error)
        self.bulk.reset_mock()
        flush()
        self.bulk.assert_not_called()

    def test_reports_ignore_the_quiet_hours(self):
        from .telegram_reports import queue_report
        with mock.patch("gstbillingapp.syncup_messages._now",
                        return_value=_local(timezone.localdate(), 22, 30)):
            self._owing()
            queue_report(self.a, "overdue", {"days": 90}, [self.chat])
        m, = self._msgs()
        self.assertEqual(timezone.localtime(m.send_after).hour, 22)

    # ---- the console side ----
    def test_console_adds_checks_and_tests_a_chat_id(self):
        from .models import TelegramChat
        self._console()
        url = reverse("console_business_telegram_chat_add", args=[self.b.id])
        self.client.post(url, {"chat_id": "not-an-id", "label": "Nope"})
        self.assertFalse(TelegramChat.objects.filter(business=self.b).exists())
        self.client.post(url, {"chat_id": "-1009876543210", "label": "Beta group"})
        chat = TelegramChat.objects.get(business=self.b)
        self.assertEqual(chat.label, "Beta group")
        r = self.client.post(url, {"chat_id": "-1009876543210"}, follow=True)
        self.assertContains(r, "already on this business")
        self.client.post(reverse("console_business_telegram_chat_test",
                                 args=[self.b.id, chat.id]))
        self.one.assert_called_once()
        chat.refresh_from_db()
        self.assertIsNotNone(chat.last_ok_at)

    def test_console_switch_and_removal(self):
        from .models import TelegramChat
        from .telegram_reports import business_enabled
        self._console()
        self.client.post(reverse("console_business_telegram", args=[self.b.id]))
        self.assertTrue(business_enabled(self.b))
        self.client.post(reverse("console_business_telegram", args=[self.b.id]))
        self.assertFalse(business_enabled(self.b))
        self.client.post(reverse("console_business_telegram_chat_delete",
                                 args=[self.a.id, self.chat.id]))
        self.assertFalse(TelegramChat.objects.filter(pk=self.chat.pk).exists())

    def test_the_console_needs_a_console_login(self):
        r = self.client.post(reverse("console_business_telegram", args=[self.a.id]))
        self.assertIn("/console/login", r["Location"])

    def test_the_business_page_shows_what_is_scheduled(self):
        self._schedule("09:00")
        self._console()
        page = self.client.get(reverse("console_business_detail", args=[self.a.id]))
        self.assertContains(page, "Telegram reports")
        self.assertContains(page, "Owner group")
        self.assertContains(page, "Overdue report")

    def test_the_button_is_on_all_three_report_pages(self):
        self._login()
        for name in ("overdue_report", "cheque_leafs", "customers_collection_calendar"):
            r = self.client.get(reverse(name))
            self.assertEqual(r.status_code, 200, name)
            self.assertContains(r, 'onclick="tgOpen()"', msg_prefix=name)
            self.assertContains(r, "/telegram/report/", msg_prefix=name)

    # ---- re-using one group across an owner's businesses ----
    def test_a_group_can_be_picked_instead_of_typed_again(self):
        from .models import TelegramChat
        from .views.console import reusable_chats
        self._console()
        # BETA has none of its own yet, so ALPHA's group is on offer…
        offered = reusable_chats(self.b)
        self.assertEqual([(r["chat_id"], r["label"]) for r in offered],
                         [(self.chat.chat_id, "Owner group")])
        self.assertIn("ALPHA", offered[0]["used_by"])
        self.client.post(reverse("console_business_telegram_chat_reuse", args=[self.b.id]),
                         {"chat_id": self.chat.chat_id})
        copy = TelegramChat.objects.get(business=self.b)
        self.assertEqual((copy.chat_id, copy.label), (self.chat.chat_id, "Owner group"))
        # …and once taken it is no longer offered to BETA.
        self.assertEqual(reusable_chats(self.b), [])

    def test_the_copy_lives_its_own_life(self):
        from .models import TelegramChat
        self._console()
        self.client.post(reverse("console_business_telegram_chat_reuse", args=[self.b.id]),
                         {"chat_id": self.chat.chat_id, "label": "Shared with BETA"})
        copy = TelegramChat.objects.get(business=self.b)
        self.assertEqual(copy.label, "Shared with BETA")        # its own label
        self.client.post(reverse("console_business_telegram_chat_toggle",
                                 args=[self.b.id, copy.id]))
        self.chat.refresh_from_db()
        self.assertTrue(self.chat.is_active)                    # ALPHA's is untouched
        self.client.post(reverse("console_business_telegram_chat_delete",
                                 args=[self.a.id, self.chat.id]))
        self.assertTrue(TelegramChat.objects.filter(pk=copy.pk).exists())

    def test_only_a_group_we_already_hold_can_be_picked(self):
        from .models import TelegramChat
        self._console()
        r = self.client.post(reverse("console_business_telegram_chat_reuse", args=[self.b.id]),
                             {"chat_id": "-100555000"}, follow=True)
        self.assertContains(r, "Pick one of the groups we already have")
        self.assertFalse(TelegramChat.objects.filter(business=self.b).exists())
        self.client.post(reverse("console_business_telegram_chat_reuse", args=[self.b.id]),
                         {"chat_id": self.chat.chat_id})
        again = self.client.post(reverse("console_business_telegram_chat_reuse",
                                         args=[self.b.id]),
                                 {"chat_id": self.chat.chat_id}, follow=True)
        self.assertContains(again, "already on this business")
        self.assertEqual(TelegramChat.objects.filter(business=self.b).count(), 1)

    def test_a_shared_group_can_tell_the_businesses_apart(self):
        from .telegram_reports import build
        text, _ = build("collection", self.a, {})
        self.assertIn("COLLECTION ROUTE", text)
        self.assertIn("ALPHA", text)                            # whose route this is

    # ---- what the old SyncUp job used ----
    def test_the_open_report_endpoints_are_gone(self):
        for url in ("/api/reports/overdue", "/api/cheque_leaf_reminder",
                    "/customers/api/collection-day/show?markdown=true&user_id=1"):
            self.assertEqual(self.client.get(url).status_code, 404, url)


class TelegramLoginAlertTests(TestCase):
    """The owner hears when their customer or employee opens the app — once per visit,
    only where it was asked for, and never in the way of the page itself."""

    @classmethod
    def setUpTestData(cls):
        from .models import AppUser
        cls.a, cls.b = _businesses("ALPHA", "BETA")
        # One number at both businesses — that is what makes them one person.
        cls.cust = Customer.objects.create(user=cls.a, customer_name="KMR", customer_place="SALEM",
                                           customer_phone="9876544444", is_mobile_user=True)
        cls.cust_b = Customer.objects.create(user=cls.b, customer_name="KMR TRADERS",
                                             customer_phone="9876544444", is_mobile_user=True)
        cls.emp = _employee(cls.a, "RIZWAN", phone="9876555555")
        cls.party, cls.emp_user = _live_person(cls.cust), _live_person(cls.emp)

    def setUp(self):
        from .models import BusinessTelegram, TelegramChat
        _syncup_on(telegram_enabled=True)
        self.bulk = self._relay(side_effect=lambda msgs, timeout=None, longer=True: [
            {"chat_id": m["chat_id"], "message_id": "7"} for m in msgs])
        self.addCleanup(mock.patch.stopall)
        for biz in (self.a, self.b):
            BusinessTelegram.objects.update_or_create(
                user=biz, defaults={"enabled": True, "login_alerts": True})
            TelegramChat.objects.create(business=biz, chat_id="-100%d" % biz.id,
                                        label="%s group" % biz.username)

    def _msgs(self):
        from .models import SyncUpMessage
        return list(SyncUpMessage.objects.filter(event="login").order_by("id"))

    @property
    def AppUser(self):
        from .models import AppUser
        return AppUser

    def _relay(self, **kwargs):
        """Stand in for SyncUp's relay — an alert tries to send the moment it is made."""
        return mock.patch("gstbillingapp.syncup_client.telegram_bulk", **kwargs).start()

    def _open_customer(self):
        return self.client.get("/m/customer/", {"t": _app_token(self.party)},
                               HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 14) Chrome/128")

    def _open_employee(self):
        return self.client.get("/m/employee/", {"t": _app_token(self.emp)})

    def test_a_customer_opening_the_app_tells_every_business_they_can_see(self):
        self._open_customer()
        msgs = self._msgs()
        self.assertEqual(sorted(m.external_id for m in msgs), ["-100%d" % self.a.id,
                                                               "-100%d" % self.b.id])
        text = msgs[0].text
        for bit in ("Mobile Login", "KMR", "Customer", "1 Times", "Android · Chrome", "SyncUp"):
            self.assertIn(bit, text)
        self.assertEqual(self.AppUser.objects.get(pk=self.party.pk).app_opens, 1)
        self.assertIsNotNone(self.AppUser.objects.get(pk=self.party.pk).last_open_at)

    def test_an_employee_opening_the_app_tells_their_business(self):
        from .models import AppUser
        self._open_employee()
        m, = self._msgs()
        self.assertEqual(m.external_id, "-100%d" % self.a.id)
        self.assertIn("Employee", m.text)
        self.assertIn("RIZWAN", m.text)
        self.assertEqual(AppUser.objects.get(pk=self.emp_user.pk).app_opens, 1)

    def test_the_rest_of_the_visit_is_quiet(self):
        self._open_customer()
        self.client.get(reverse("m_customer_books"))
        self.client.get(reverse("m_customer_profile"))
        self.assertEqual(len(self._msgs()), 2)          # the two businesses, once each

    def test_opening_the_app_again_later_is_a_second_login(self):
        """9 am, close the app, open it again at 11 am — two alerts, because tapping the
        tile brings the link with it."""
        from .telegram_alerts import SESSION_KEY
        self._open_customer()
        session = self.client.session
        session[SESSION_KEY] = session[SESSION_KEY] - 2 * 3600      # two hours later
        session.save()
        self._open_customer()
        self.assertEqual(len(self._msgs()), 4)                      # two businesses, twice
        self.assertEqual(self.AppUser.objects.get(pk=self.party.pk).app_opens, 2)
        self.assertIn("2 Times", self._msgs()[-1].text)

    def test_a_double_tap_on_the_tile_is_one_login(self):
        self._open_customer()
        self._open_customer()
        self.assertEqual(len(self._msgs()), 2)

    def test_coming_back_later_is_a_new_login(self):
        from .telegram_alerts import SESSION_KEY, SESSION_GAP
        self._open_customer()
        session = self.client.session
        session[SESSION_KEY] = session[SESSION_KEY] - SESSION_GAP - 60
        session.save()
        self.client.get(reverse("m_customer_home"))
        self.assertEqual(len(self._msgs()), 4)
        self.assertEqual(self.AppUser.objects.get(pk=self.party.pk).app_opens, 2)
        self.assertIn("2 Times", self._msgs()[-1].text)

    def test_a_business_with_telegram_off_hears_nothing(self):
        from .models import BusinessTelegram
        BusinessTelegram.objects.all().update(enabled=False)
        self._open_customer()
        self.assertEqual(self._msgs(), [])
        self.client.cookies.clear()
        self._open_employee()
        self.assertEqual(self._msgs(), [])

    def test_login_notifications_must_be_allowed_on_the_console(self):
        from .models import BusinessTelegram
        BusinessTelegram.objects.all().update(login_alerts=False)   # Telegram still on
        self._open_customer()
        self.assertEqual(self._msgs(), [])

    def test_the_business_chooses_desktop_or_mobile(self):
        from .models import BusinessTelegram
        BusinessTelegram.objects.filter(user=self.a).update(notify_mobile=False)
        self._open_customer()
        self.assertEqual([m.external_id for m in self._msgs()], ["-100%d" % self.b.id])
        BusinessTelegram.objects.filter(user=self.a).update(notify_desktop=False)
        self.a.set_password("Xx!998877aa")
        self.a.save()
        self.client.post(reverse("login_view"), {"username": self.a.username,
                                                 "password": "Xx!998877aa"})
        self.assertEqual(len(self._msgs()), 1)                      # still just BETA's

    def test_the_business_chooses_which_group_hears_it(self):
        from .models import BusinessTelegram, TelegramChat
        second = TelegramChat.objects.create(business=self.a, chat_id="-100999",
                                             label="Second group")
        row = BusinessTelegram.objects.get(user=self.a)
        row.alert_chats.set([second])
        self._open_customer()
        alpha = [m.external_id for m in self._msgs() if m.business_id == self.a.id]
        self.assertEqual(alpha, ["-100999"])

    def test_the_profile_page_shows_it_only_when_allowed(self):
        from .models import BusinessTelegram
        self.a.set_password("Xx!998877aa")
        self.a.save()
        self.client.force_login(self.a)
        page = self.client.get(reverse("user_profile"))
        self.assertContains(page, "Login notifications")
        from .models import TelegramChat
        mine = TelegramChat.objects.get(business=self.a)
        self.assertContains(page, mine.label)               # its own group, by name
        self.assertNotContains(page, mine.chat_id)          # never the raw id
        BusinessTelegram.objects.filter(user=self.a).update(login_alerts=False)
        self.assertNotContains(self.client.get(reverse("user_profile")),
                               "Login notifications")

    def test_the_business_saves_its_own_choice(self):
        from .models import BusinessTelegram, TelegramChat
        second = TelegramChat.objects.create(business=self.a, chat_id="-100999", label="Second")
        theirs = TelegramChat.objects.create(business=self.b, chat_id="-100888", label="Theirs")
        self.client.force_login(self.a)
        self.client.post(reverse("telegram_login_alerts"),
                         {"mobile": "1", "chats": [str(second.id), str(theirs.id)]})
        row = BusinessTelegram.objects.get(user=self.a)
        self.assertEqual((row.notify_desktop, row.notify_mobile), (False, True))
        # Another business's group is not theirs to pick.
        self.assertEqual([c.id for c in row.alert_chats.all()], [second.id])

    def test_ticking_every_group_keeps_following_the_list(self):
        from .models import BusinessTelegram, TelegramChat
        self.client.force_login(self.a)
        mine = TelegramChat.objects.filter(business=self.a)
        self.client.post(reverse("telegram_login_alerts"),
                         {"mobile": "1", "desktop": "1",
                          "chats": [str(c.id) for c in mine]})
        row = BusinessTelegram.objects.get(user=self.a)
        self.assertEqual(list(row.alert_chats.all()), [])       # "all" is stored as none…
        later = TelegramChat.objects.create(business=self.a, chat_id="-100777", label="Later")
        self.client.cookies.clear()
        self._open_customer()
        self.assertIn(later.chat_id, [m.external_id for m in self._msgs()])   # …so a new one counts

    def test_the_view_shows_the_choice_and_the_edit_page_changes_it(self):
        from .models import TelegramChat
        self.client.force_login(self.a)
        view = self.client.get(reverse("user_profile")).content.decode()
        self.assertIn("Login notifications", view)
        self.assertNotIn('name="desktop"', view)                  # read-only there
        self.assertIn(reverse("user_profile_edit") + "#notifications", view)
        edit = self.client.get(reverse("user_profile_edit")).content.decode()
        self.assertIn('id="tg-form"', edit)
        # Its own form, after the profile form closes — never posted along with it.
        closes = edit.index("</form>", edit.index('<form method="POST" class="gform">'))
        self.assertGreater(edit.index('id="tg-form"'), closes)
        # Mail on the left, Telegram on the right, in one section.
        self.assertLess(edit.index('id="mail"'), edit.index('id="notifications"'))
        self.assertIn('name="desktop"', edit)
        mine = TelegramChat.objects.get(business=self.a)
        self.assertNotIn(mine.chat_id, edit)                      # never the raw id

    def test_saving_from_the_edit_page_answers_without_a_reload(self):
        """A reload would throw away unsaved business details on the same page."""
        self.client.force_login(self.a)
        r = self.client.post(reverse("telegram_login_alerts"), {"desktop": "1"},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

    def test_a_plain_save_returns_to_the_edit_page(self):
        self.client.force_login(self.a)
        r = self.client.post(reverse("telegram_login_alerts"), {"desktop": "1"})
        self.assertRedirects(r, reverse("user_profile_edit"), fetch_redirect_response=False)

    def test_a_business_cannot_save_what_was_never_allowed(self):
        from .models import BusinessTelegram
        BusinessTelegram.objects.filter(user=self.a).update(login_alerts=False)
        self.client.force_login(self.a)
        r = self.client.post(reverse("telegram_login_alerts"), {"desktop": "1"})
        self.assertEqual(r.status_code, 400)

    def test_the_owner_signing_in_on_the_desktop_is_announced(self):
        self.a.set_password("Xx!998877aa")
        self.a.save()
        r = self.client.post(reverse("login_view"),
                             {"username": self.a.username, "password": "Xx!998877aa"},
                             HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0) Chrome/128")
        self.assertIn(r.status_code, (200, 302))
        msgs = self._msgs()
        self.assertEqual([m.external_id for m in msgs], ["-100%d" % self.a.id])
        for bit in ("Desktop Login", "ALPHA", "Owner", "Windows · Chrome"):
            self.assertIn(bit, msgs[0].text)
        self.assertNotIn("Times", msgs[0].text)         # no count for the owner

    def test_a_passkey_sign_in_is_announced_too(self):
        from django.core.cache import cache
        from .passkeys import set_passkey
        # The wrong-passkey limiter is per device and lives in the cache, which the test
        # client shares across tests — start this one with a clean slate.
        cache.clear()
        set_passkey(self.a, "R8T3W")
        r = self.client.post(reverse("passkey_auth"), data=json.dumps({"passkey": "R8T3W"}),
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([m.external_id for m in self._msgs()], ["-100%d" % self.a.id])

    def test_the_console_is_never_announced(self):
        from .models import PlatformAdmin
        admin = PlatformAdmin(username="quietop", full_name="Quiet Op")
        admin.set_password("Cons0le!pass9")
        admin.save()
        self.client.post(reverse("console_login"), {"username": "quietop",
                                                    "password": "Cons0le!pass9"})
        self.assertEqual(self._msgs(), [])

    def test_the_count_is_kept_even_when_nobody_is_listening(self):
        from .models import AppUser, BusinessTelegram
        BusinessTelegram.objects.all().update(enabled=False)
        self._open_customer()
        self.assertEqual(self._msgs(), [])
        self.assertEqual(self.AppUser.objects.get(pk=self.party.pk).app_opens, 1)

    def test_a_broken_alert_never_blocks_the_page(self):
        with mock.patch("gstbillingapp.telegram_alerts.note_app_open",
                        side_effect=RuntimeError("boom")):
            self.assertEqual(self._open_customer().status_code, 302)
            self.assertEqual(self.client.get(reverse("m_customer_home")).status_code, 200)

    def test_it_goes_out_at_once_not_at_the_next_cron_run(self):
        from .models import SyncUpMessage
        from .telegram_alerts import INSTANT_TIMEOUT
        self._open_customer()
        self.bulk.assert_called_once()                      # sent while they signed in
        self.assertEqual(self.bulk.call_args.kwargs["timeout"], INSTANT_TIMEOUT)
        self.assertFalse(self.bulk.call_args.kwargs["longer"])   # a cap, not an extension
        self.assertEqual(self.bulk.call_args.args[0][0]["parse_mode"], "MarkdownV2")
        self.assertFalse(SyncUpMessage.objects.filter(event="login",
                                                      sent_at__isnull=True).exists())

    def test_a_failed_instant_try_is_left_for_the_cron(self):
        from .models import SyncUpMessage
        from .syncup_client import SyncUpError
        from .syncup_messages import flush
        self.bulk.side_effect = SyncUpError("SyncUp is unreachable")
        self._open_customer()
        waiting = SyncUpMessage.objects.filter(event="login", sent_at__isnull=True, failed=False)
        self.assertEqual(waiting.count(), 2)                # still queued, one try spent
        self.assertEqual(waiting.first().attempts, 1)
        self.bulk.side_effect = lambda msgs, timeout=None, longer=True: [
            {"chat_id": m["chat_id"], "message_id": "7"} for m in msgs]
        self.assertEqual(flush()["sent"], 2)                # the cron gets it out

    def test_signing_in_is_never_held_up_by_a_broken_relay(self):
        self.bulk.side_effect = RuntimeError("relay exploded")
        self.assertEqual(self._open_customer().status_code, 302)
        self.assertEqual(len(self._msgs()), 2)              # queued, to go with the cron

    def test_each_kind_of_sign_in_is_named_for_what_it_was(self):
        from .models import SyncUpMessage
        self._open_customer()
        for m in self._msgs():
            self.assertIn("📱 Mobile Login", m.text)
            self.assertEqual(m.title, "Mobile login")
        self.a.set_password("Xx!998877aa")
        self.a.save()
        self.client.cookies.clear()
        self.client.post(reverse("login_view"), {"username": self.a.username,
                                                 "password": "Xx!998877aa"})
        owner = SyncUpMessage.objects.filter(event="login", title="Desktop login")
        self.assertEqual(owner.count(), 1)
        self.assertIn("🖥️ Desktop Login", owner.first().text)
        self.assertNotIn("Mobile", owner.first().text)

    def test_a_login_alert_names_the_business_it_belongs_to(self):
        """One group can serve several businesses, so "KMR opened the app" has to say where."""
        self._open_customer()
        for m in self._msgs():
            mine, other = ("ALPHA", "BETA") if m.business_id == self.a.id else ("BETA", "ALPHA")
            self.assertIn("🏢 %s" % mine, m.text)
            # Separate groups: an owner never learns where else this person buys.
            self.assertNotIn(other, m.text)

    def _share_one_group(self):
        """BETA reports to ALPHA's group too (the console's re-use picker)."""
        from .models import TelegramChat
        TelegramChat.objects.filter(business=self.b).update(chat_id="-100%d" % self.a.id)

    def test_several_businesses_in_one_group_are_one_message(self):
        self._share_one_group()
        self._open_customer()
        m, = self._msgs()                                   # not one per business
        self.assertIn("2 Businesses", m.text)
        self.assertIn("ALPHA", m.text)
        self.assertIn("BETA", m.text)
        self.assertEqual(sorted(m.data["businesses"]), sorted([self.a.id, self.b.id]))
        self.bulk.assert_called_once()                      # and sent once, at once

    def test_an_employee_posted_to_several_businesses_is_one_message(self):
        from .models import EmployeePosting
        EmployeePosting.objects.create(employee=self.emp, business=self.b, is_active=True)
        self._share_one_group()
        self._open_employee()
        m, = self._msgs()
        for bit in ("Mobile Login", "RIZWAN", "Employee", "2 Businesses", "ALPHA", "BETA"):
            self.assertIn(bit, m.text)

    def test_a_shared_message_credits_every_business_it_spoke_for(self):
        from .models import TelegramChat
        self._share_one_group()
        self._open_customer()
        rows = TelegramChat.objects.filter(chat_id="-100%d" % self.a.id)
        self.assertEqual(rows.count(), 2)
        self.assertTrue(all(r.last_ok_at for r in rows))    # both businesses see it went

    def test_a_business_that_chose_another_group_is_not_listed(self):
        from .models import BusinessTelegram, TelegramChat
        self._share_one_group()
        own = TelegramChat.objects.create(business=self.b, chat_id="-100424242", label="BETA only")
        BusinessTelegram.objects.get(user=self.b).alert_chats.set([own])
        self._open_customer()
        shared = [m for m in self._msgs() if m.external_id == "-100%d" % self.a.id]
        self.assertEqual(len(shared), 1)
        self.assertNotIn("BETA", shared[0].text)            # BETA sends its logins elsewhere
        beta_only, = [m for m in self._msgs() if m.external_id == "-100424242"]
        self.assertNotIn("ALPHA", beta_only.text)

    def test_the_owners_own_alert_does_not_repeat_the_name(self):
        from .telegram_alerts import message
        text = message("ALPHA", "owner", None, timezone.localtime(), "Windows · Chrome",
                       at="ALPHA")
        self.assertNotIn("🏢", text)

    def test_a_late_alert_still_says_when_they_logged_in(self):
        from .telegram_alerts import message
        when = timezone.localtime().replace(hour=22, minute=5)
        text = message("KMR", "customer", 3, when, "iPhone · Safari")
        self.assertIn("10:05 PM", text)
        self.assertIn("3 Times", text)

    def test_the_device_is_named_when_the_browser_says_so(self):
        from .telegram_alerts import device_name
        self.assertEqual(device_name("Mozilla/5.0 (Linux; Android 14) Chrome/128"),
                         "Android · Chrome")
        self.assertEqual(device_name("Mozilla/5.0 (iPhone) Version/17 Safari/605"),
                         "iPhone · Safari")
        self.assertEqual(device_name(""), "")

    def test_the_console_allows_or_stops_login_notifications(self):
        from .models import BusinessTelegram, PlatformAdmin
        admin = PlatformAdmin(username="alertop", full_name="Alert Op")
        admin.set_password("Cons0le!pass9")
        admin.save()
        self.client.post(reverse("console_login"), {"username": "alertop",
                                                    "password": "Cons0le!pass9"})
        page = self.client.get(reverse("console_business_detail", args=[self.a.id]))
        self.assertContains(page, "Login notifications")
        self.client.post(reverse("console_business_telegram_logins", args=[self.a.id]), {})
        self.assertFalse(BusinessTelegram.objects.get(user=self.a).login_alerts)
        self.client.post(reverse("console_business_telegram_logins", args=[self.a.id]),
                         {"login_alerts": "1"})
        self.assertTrue(BusinessTelegram.objects.get(user=self.a).login_alerts)


class SurveyTests(TestCase):
    """Customer surveys: builder, lifecycle, scoping, results, and mobile answering."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile, Employee, EmployeePosting
        cls.owner = User.objects.create_user(username="surveyowner", password="x")
        UserProfile.objects.create(user=cls.owner, business_title="Survey Co")
        cls.customer = Customer.objects.create(
            user=cls.owner, customer_name="Gamma Store", customer_phone="9000000001",
            is_mobile_user=True)
        cls.emp = Employee.objects.create(business=cls.owner, name="Field Rep", email="fr@syncup.local")
        cls.posting, _ = EmployeePosting.objects.get_or_create(
            employee=cls.emp, business=cls.owner, defaults={"is_admin": True, "is_home": True})

    def setUp(self):
        self.client.force_login(self.owner)

    # ---- builder ----
    def test_builder_creates_survey_with_questions(self):
        qs = json.dumps([
            {"text": "Do you have a PC?", "type": "bool", "required": True, "options": []},
            {"text": "Which software?", "type": "single", "required": False, "options": ["Tally", "Busy"]},
        ])
        r = self.client.post("/surveys/new", {"title": "IT survey", "description": "d", "questions_json": qs})
        self.assertEqual(r.status_code, 302)
        from .models import Survey
        s = Survey.objects.get(user=self.owner, title="IT survey")
        self.assertEqual(s.questions.count(), 2)
        single = s.questions.get(type="single")
        self.assertEqual([o["id"] for o in single.options], ["o1", "o2"])

    def test_choice_needs_two_options(self):
        qs = json.dumps([{"text": "Pick", "type": "single", "required": True, "options": ["only one"]}])
        r = self.client.post("/surveys/new", {"title": "Bad", "questions_json": qs})
        self.assertEqual(r.status_code, 400)
        from .models import Survey
        self.assertFalse(Survey.objects.filter(title="Bad").exists())

    # ---- lifecycle ----
    def test_activate_requires_questions(self):
        from .models import Survey, SurveyQuestion
        s = Survey.objects.create(user=self.owner, title="Empty")
        self.client.post("/surveys/%d/activate" % s.id)
        s.refresh_from_db()
        self.assertEqual(s.status, "draft")
        SurveyQuestion.objects.create(survey=s, order=0, text="q", type="bool")
        self.client.post("/surveys/%d/activate" % s.id)
        s.refresh_from_db()
        self.assertEqual(s.status, "active")

    def test_structure_locks_after_response(self):
        from .models import Survey, SurveyQuestion, SurveyResponse
        s = Survey.objects.create(user=self.owner, title="Locked", status="active")
        SurveyQuestion.objects.create(survey=s, order=0, text="q1", type="bool")
        SurveyResponse.objects.create(survey=s, customer=self.customer, source="customer")
        qs = json.dumps([{"text": "NEW", "type": "bool", "required": True, "options": []},
                         {"text": "q2", "type": "bool", "required": False, "options": []}])
        self.client.post("/surveys/%d/edit" % s.id, {"title": "Renamed", "questions_json": qs})
        s.refresh_from_db()
        self.assertEqual(s.title, "Renamed")            # meta editable
        self.assertEqual(s.questions.count(), 1)         # structure frozen
        self.assertEqual(s.questions.first().text, "q1")

    # ---- scoping ----
    def test_other_business_cannot_access(self):
        from .models import Survey
        s = Survey.objects.create(user=self.owner, title="Mine")
        other = User.objects.create_user("intruder", password="x")
        self.client.force_login(other)
        self.assertEqual(self.client.get("/surveys/%d/edit" % s.id).status_code, 404)
        self.assertEqual(self.client.get("/surveys/%d/results" % s.id).status_code, 404)

    # ---- save helper ----
    def test_one_response_per_customer_and_required(self):
        from .models import Survey, SurveyQuestion
        from .views.surveys import save_survey_response
        s = Survey.objects.create(user=self.owner, title="Once", status="active")
        q = SurveyQuestion.objects.create(survey=s, order=0, text="PC?", type="bool", required=True)
        ok, _ = save_survey_response(s, self.customer, "customer", None, {str(q.id): True})
        self.assertTrue(ok)
        ok2, _ = save_survey_response(s, self.customer, "customer", None, {str(q.id): False})
        self.assertTrue(ok2)
        self.assertEqual(s.responses.count(), 1)                       # upsert, not duplicate
        self.assertFalse(s.responses.first().answers.first().value["bool"])
        bad, err = save_survey_response(s, self.customer, "customer", None, {})
        self.assertFalse(bad)
        self.assertIn("PC?", err)

    # ---- mobile ----
    def test_mobile_customer_answers(self):
        from .models import Survey, SurveyQuestion, SurveyResponse
        s = Survey.objects.create(user=self.owner, title="M", status="active")
        q = SurveyQuestion.objects.create(survey=s, order=0, text="PC?", type="bool", required=True)
        cl = Client()
        cl.get("/m/customer/", {"t": _app_token(self.customer)})
        r = cl.post("/m/customer/survey/%d" % s.id,
                    data=json.dumps({"answers": {str(q.id): True}}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        resp = SurveyResponse.objects.get(survey=s, customer=self.customer)
        self.assertEqual(resp.source, "customer")
        bad = cl.post("/m/customer/survey/%d" % s.id,
                      data=json.dumps({"answers": {}}), content_type="application/json")
        self.assertEqual(bad.status_code, 400)

    def test_mobile_employee_answers_for_customer(self):
        from .models import Survey, SurveyQuestion, SurveyResponse
        s = Survey.objects.create(user=self.owner, title="E", status="active")
        q = SurveyQuestion.objects.create(survey=s, order=0, text="PC?", type="bool", required=True)
        cl = Client()
        cl.get("/m/employee/", {"t": _app_token(self.emp)})
        r = cl.post("/m/employee/customer/%d/survey/%d" % (self.customer.id, s.id),
                    data=json.dumps({"answers": {str(q.id): False}}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        resp = SurveyResponse.objects.get(survey=s, customer=self.customer)
        self.assertEqual(resp.source, "employee")
        self.assertEqual(resp.answered_by_employee_id, self.posting.id)

    # ---- results / export ----
    def test_results_and_export(self):
        from .models import Survey, SurveyQuestion, SurveyResponse, SurveyAnswer
        s = Survey.objects.create(user=self.owner, title="R", status="active")
        q = SurveyQuestion.objects.create(survey=s, order=0, text="PC?", type="bool")
        resp = SurveyResponse.objects.create(survey=s, customer=self.customer, source="customer")
        SurveyAnswer.objects.create(response=resp, question=q, value={"bool": True})
        rr = self.client.get("/surveys/%d/results" % s.id)
        self.assertEqual(rr.status_code, 200)
        self.assertContains(rr, "Answers summary")
        ex = self.client.get("/surveys/%d/export" % s.id)
        self.assertEqual(ex.status_code, 200)
        self.assertEqual(ex["Content-Type"], "text/csv")

    def test_owner_desktop_records_response(self):
        from .models import Survey, SurveyQuestion, SurveyResponse
        s = Survey.objects.create(user=self.owner, title="Desk", status="active")
        q = SurveyQuestion.objects.create(survey=s, order=0, text="PC?", type="bool", required=True)
        page = self.client.get("/surveys/%d/respond?customer=%d" % (s.id, self.customer.id))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "PC?")
        r = self.client.post("/surveys/%d/respond" % s.id,
                             {"customer": self.customer.id, "q%d" % q.id: "true"})
        self.assertEqual(r.status_code, 302)
        resp = SurveyResponse.objects.get(survey=s, customer=self.customer)
        self.assertEqual(resp.source, "owner")
        self.assertTrue(resp.answers.first().value["bool"])


class IdentityTests(TestCase):
    """A person IS their mobile number. Nobody maps anyone: the same number in two businesses
    is one person, and changing a number moves the row to whoever holds the new one."""

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = _businesses("ALPHA", "BETA")

    def _cust(self, business, name, phone="", email=None, **kw):
        return Customer.objects.create(user=business, customer_name=name, customer_phone=phone,
                                       customer_email=email, is_mobile_user=True, **kw)

    # ---- what counts as a number ----
    def test_only_a_ten_digit_indian_mobile_is_an_identity(self):
        from .identity import clean_mobile
        for good, want in (("9876543210", "9876543210"), ("+91 98765 43210", "9876543210"),
                           ("09876543210", "9876543210"), ("919876543210", "9876543210")):
            self.assertEqual(clean_mobile(good), want, good)
        for bad in ("0424-2412345",                      # landline
                    "9876543210 / 9123456789",           # two numbers
                    "1234567890", "98765", "", None, "abcd"):
            self.assertEqual(clean_mobile(bad), "", repr(bad))

    def test_the_form_refuses_anything_else(self):
        from .forms import CustomerForm
        form = CustomerForm({"customer_name": "KMR", "customer_phone": "0424-2412345",
                             "collection_day": 0}, user=self.a)
        self.assertFalse(form.is_valid())
        self.assertIn("10-digit Indian mobile", str(form.errors["customer_phone"]))
        ok = CustomerForm({"customer_name": "KMR", "customer_phone": "+91 98765 43210",
                           "collection_day": 0}, user=self.a)
        self.assertTrue(ok.is_valid(), ok.errors)
        self.assertEqual(ok.cleaned_data["customer_phone"], "9876543210")   # stored bare

    # ---- the join ----
    def test_one_number_in_two_businesses_is_one_person(self):
        ca = self._cust(self.a, "KMR", "9876543210")
        cb = self._cust(self.b, "KMR TRADERS", "9876543210")
        self.assertEqual(_person_of(ca), _person_of(cb))
        self.assertEqual(sorted(r.id for r in appusers.visible_rows(_person_of(ca))),
                         sorted([ca.id, cb.id]))

    def test_different_numbers_are_different_people(self):
        ca = self._cust(self.a, "KMR", "9876543210")
        cb = self._cust(self.b, "KMR", "9876500000")
        self.assertNotEqual(_person_of(ca), _person_of(cb))

    def test_an_email_joins_when_there_is_no_number(self):
        from .identity import attach
        ea = Employee.objects.create(business=self.a, name="RAVI", email="ravi@shop.test")
        eb = Employee.objects.create(business=self.b, name="RAVI K", email="RAVI@shop.test")
        self.assertEqual(attach(ea), attach(eb))

    def test_a_row_with_no_number_belongs_to_nobody(self):
        c = self._cust(self.a, "WALK IN")
        self.assertIsNone(_person_of(c))

    def test_changing_the_number_moves_the_row(self):
        from .models import AppUser
        c = self._cust(self.a, "KMR", "9876543210")
        first = _person_of(c)
        with self.captureOnCommitCallbacks(execute=True):
            c.customer_phone = "9876500002"
            c.save()
        c.refresh_from_db()
        second = c.app_user
        self.assertNotEqual(first, second)
        self.assertEqual(second.mobile, "9876500002")
        # The person they left held nothing else and no login, so they are gone.
        self.assertFalse(AppUser.objects.filter(pk=first.pk).exists())

    # ---- one identifier, one customer per business ----
    def test_a_second_customer_cannot_take_the_same_number(self):
        from .forms import CustomerForm
        self._cust(self.a, "KMR", "9876543210")
        form = CustomerForm({"customer_name": "OTHER", "customer_phone": "9876543210",
                             "collection_day": 0}, user=self.a)
        self.assertFalse(form.is_valid())
        self.assertIn("One mobile number belongs to one customer", str(form.errors))
        # …but the same number at ANOTHER business is fine — that is the join.
        self.assertTrue(CustomerForm({"customer_name": "KMR", "customer_phone": "9876543210",
                                      "collection_day": 0}, user=self.b).is_valid())

    def test_two_customers_of_one_business_cannot_share_a_number(self):
        """One number is one person, so inside a business it can only be one customer."""
        from .forms import CustomerForm
        self._cust(self.a, "KMR", "9876543210")
        form = CustomerForm({"customer_name": "KMR SECOND SHOP", "customer_phone": "9876543210",
                             "collection_day": 0}, user=self.a)
        self.assertFalse(form.is_valid())
        self.assertIn("One mobile number belongs to one customer", str(form.errors))


class AppLoginTests(TestCase):
    """The login SyncUp performs: the person's own number, never an address we invented."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")
        cls.cust = Customer.objects.create(user=cls.a, customer_name="KMR",
                                           customer_phone="9876543210", is_mobile_user=True)

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.addCleanup(mock.patch.stopall)

    def test_a_customer_with_a_number_gets_their_login_by_itself(self):
        """Nobody issues anything: adding the customer opens the app for them."""
        from .models import AppUser
        with self.captureOnCommitCallbacks(execute=True):
            c = Customer.objects.create(user=self.a, customer_name="RAJ",
                                        customer_phone="9876500081", is_mobile_user=True)
        person = AppUser.objects.get(mobile="9876500081")
        self.assertEqual(person.login_status, "active")
        kwargs = self.upsert.call_args.kwargs
        self.assertEqual(kwargs["phone"], "9876500081")
        self.assertEqual(kwargs["password"], "9876500081")      # their number IS the password
        link, = kwargs["links"]                                 # a customer: one tile
        self.assertEqual(link["external_id"], "gstsync")
        self.assertTrue(link["url"].startswith("https://gstsync.test/m/customer/?t="))
        self.assertEqual(c.app_user, person)

    def test_a_password_they_have_changed_is_never_overwritten(self):
        """The password is sent once, when the account is made."""
        person = _person_of(self.cust)
        appusers.ensure_login(person)
        self.upsert.reset_mock()
        person.refresh_from_db()
        self.assertIsNone(appusers.ensure_login(person))        # already open
        self.upsert.assert_not_called()

    def test_no_number_means_no_login(self):
        with self.captureOnCommitCallbacks(execute=True):
            Customer.objects.create(user=self.a, customer_name="WALK IN", is_mobile_user=True)
        self.upsert.assert_not_called()

    def test_a_hidden_ledger_opens_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            Customer.objects.create(user=self.a, customer_name="QUIET",
                                    customer_phone="9876500082", is_mobile_user=False)
        self.upsert.assert_not_called()

    def test_another_business_typing_the_same_number_joins_them_later(self):
        """Business A has X. Tomorrow business B puts X's number on its own customer Y —
        from then on SyncUp sees one person with both ledgers."""
        from .models import AppUser
        b, = _businesses("BETA")
        with self.captureOnCommitCallbacks(execute=True):
            y = Customer.objects.create(user=b, customer_name="Y", customer_phone="9876500083",
                                        is_mobile_user=True)
        x_person, y_person = _person_of(self.cust), _person_of(y)
        self.assertNotEqual(x_person, y_person)
        with self.captureOnCommitCallbacks(execute=True):
            y.customer_phone = self.cust.customer_phone      # B corrects the number
            y.save()
        y.refresh_from_db()
        self.assertEqual(y.app_user, x_person)               # one person now
        self.assertEqual(sorted(r.id for r in appusers.visible_rows(x_person)),
                         sorted([self.cust.id, y.id]))
        # The person Y used to be has nothing left, so their login is switched off.
        self.assertFalse(appusers.can_use_app(AppUser.objects.get(pk=y_person.pk)))
        self.assertIn(mock.call(y_person.external_id, False, timeout=2), self.push.call_args_list)

    def test_syncup_is_told_their_own_number(self):
        person = _person_of(self.cust)
        password = appusers.issue_login(person)
        self.assertEqual(self.upsert.call_args.args, (person.external_id,))
        kwargs = self.upsert.call_args.kwargs
        self.assertEqual(kwargs["phone"], "9876543210")
        self.assertNotIn("email", kwargs)                 # nothing invented
        self.assertEqual(kwargs["password"], password)
        link, = kwargs["links"]
        self.assertTrue(link["url"].startswith("https://gstsync.test/m/customer/?t="))
        person.refresh_from_db()
        self.assertEqual(person.login_status, "active")

    def test_an_email_only_person_signs_in_with_it(self):
        emp = Employee.objects.create(business=self.a, name="RAVI", email="ravi@shop.test")
        person = _person_of(emp)
        appusers.issue_login(person)
        self.assertEqual(self.upsert.call_args.kwargs["email"], "ravi@shop.test")
        self.assertNotIn("phone", self.upsert.call_args.kwargs)

    def test_nothing_to_open_blocks_the_login(self):
        Customer.objects.filter(pk=self.cust.pk).update(is_mobile_user=False)
        person = _person_of(self.cust)
        with self.assertRaises(appusers.LoginBlocked):
            appusers.issue_login(person)

    def test_deactivating_kills_the_link_at_once(self):
        person = _person_of(self.cust)
        appusers.issue_login(person)
        token = self.upsert.call_args.kwargs["links"][0]["url"].split("?t=", 1)[1]
        self.assertEqual(self.client.get("/m/", {"t": token}).status_code, 302)
        self.client.cookies.clear()
        appusers.deactivate_login(person)
        self.assertEqual(self.client.get("/m/", {"t": token}).status_code, 403)

    # ---- one number, two sides ----
    def test_a_customer_who_is_also_staff_gets_a_tile_for_each(self):
        """One number is one person — but two sides, so two tiles rather than one that has to
        guess which they meant."""
        emp = Employee.objects.create(business=self.a, name="KMR", phone="9876543210")
        person = _person_of(emp)                          # the customer row's number
        appusers.issue_login(person)
        links = {l["external_id"]: l for l in self.upsert.call_args.kwargs["links"]}
        self.assertEqual(set(links), {"gstsync", "gstsync-staff"})
        self.assertTrue(links["gstsync"]["url"].startswith("https://gstsync.test/m/customer/?t="))
        self.assertTrue(links["gstsync-staff"]["url"].startswith("https://gstsync.test/m/employee/?t="))
        token = links["gstsync"]["url"].split("?t=", 1)[1]        # either tile opens its side
        self.assertEqual(self.client.get("/m/customer/", {"t": token}).status_code, 302)
        self.assertEqual(self.client.get(reverse("m_employee_home")).status_code, 200)

    def test_gaining_the_staff_side_adds_its_tile(self):
        """Only a customer until today, when a business makes them staff on the same number."""
        person = _person_of(self.cust)
        appusers.ensure_login(person)
        person.refresh_from_db()
        self.assertEqual(person.link_keys, "gstsync")
        self.upsert.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            Employee.objects.create(business=self.a, name="KMR", phone="9876543210")
        person.refresh_from_db()
        self.assertEqual(person.link_keys, "gstsync,gstsync-staff")
        self.assertEqual({l["external_id"] for l in self.upsert.call_args.kwargs["links"]},
                         {"gstsync", "gstsync-staff"})

    def test_an_unchanged_set_of_tiles_costs_no_call(self):
        person = _person_of(self.cust)
        appusers.ensure_login(person)
        person.refresh_from_db()
        self.upsert.reset_mock()
        self.assertFalse(appusers.sync_links(person))
        self.upsert.assert_not_called()

    def test_a_renamed_tile_re_pushes_though_the_set_is_unchanged(self):
        """A tile whose label changed — "GSTSync" to "GSTSync Customer" — reaches SyncUp on the
        next sync even though the set of tiles (link_keys) is exactly the same. An account synced
        before the label fingerprint existed carries an empty one, so it corrects itself once."""
        person = _person_of(self.cust)
        appusers.ensure_login(person)
        self.upsert.reset_mock()
        # Stand in for a pre-existing account: same tiles, but no record of what they were called.
        AppUserModel.objects.filter(pk=person.pk).update(link_sig="")
        person = AppUserModel.objects.get(pk=person.pk)
        self.assertTrue(appusers.sync_links(person))
        self.upsert.assert_called_once()
        after = AppUserModel.objects.get(pk=person.pk)
        self.assertEqual(after.link_sig, appusers.links_signature(appusers.desired_links(after)))
        self.assertFalse(appusers.sync_links(after))            # and now it is quiet again

    def test_a_tile_goes_when_that_side_does(self):
        """They stop being staff: that tile is taken away, their ledger tile stays."""
        emp = Employee.objects.create(business=self.a, name="KMR", phone="9876543210")
        person = _person_of(emp)
        appusers.ensure_login(person)
        person.refresh_from_db()
        with mock.patch("gstbillingapp.syncup_client.list_links",
                        return_value=[{"id": 7, "external_id": "gstsync-staff"},
                                      {"id": 8, "external_id": "gstsync"}]),              mock.patch("gstbillingapp.syncup_client.delete_link") as drop:
            emp.delete()
            appusers.sync_links(AppUserModel.objects.get(pk=person.pk))
        drop.assert_called_once_with(7)                   # only the staff tile
        self.assertEqual(AppUserModel.objects.get(pk=person.pk).link_keys, "gstsync")


class ConnectionStatusTests(TestCase):
    """SyncUp answers every upsert with the state of OUR connection. A number that already
    belonged to a SyncUp account stays that person's: our tiles appear only once they switch
    this business on. Showing them "Open" when they are not would send a business chasing a
    tile that was never going to appear."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="connop", full_name="Conn Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _add(self, phone, name="KMR"):
        with self.captureOnCommitCallbacks(execute=True):
            return Customer.objects.create(user=self.a, customer_name=name,
                                           customer_phone=phone, is_mobile_user=True)

    def test_a_number_already_on_syncup_waits_for_its_owner(self):
        from .models import AppUser
        self.upsert.return_value = {"status": "not_enabled", "pending": ["connection"]}
        self._add("9876500091")
        person = AppUser.objects.get(mobile="9876500091")
        self.assertEqual(person.connection, "not_enabled")
        self.assertEqual(person.login_status, "active")     # the account exists on our side

    def test_an_ordinary_new_number_is_simply_enabled(self):
        from .models import AppUser
        self._add("9876500092")
        self.assertEqual(AppUser.objects.get(mobile="9876500092").connection, "enabled")

    def test_switching_us_off_in_their_app_is_recorded(self):
        from .models import AppUser
        c = self._add("9876500093")
        person = _person_of(c)
        self.push.return_value = {"status": "disabled"}
        AppUser.objects.filter(pk=person.pk).update(syncup_active=False)
        appusers.refresh_login(AppUser.objects.get(pk=person.pk))
        self.assertEqual(AppUser.objects.get(pk=person.pk).connection, "disabled")

    def test_an_answer_without_a_status_leaves_what_we_knew(self):
        from .models import AppUser
        self.upsert.return_value = {"status": "not_enabled"}
        c = self._add("9876500094")
        self.upsert.return_value = {}                        # older SyncUp, no field
        appusers.issue_login(_person_of(c))
        self.assertEqual(AppUser.objects.get(mobile="9876500094").connection, "not_enabled")

    def test_the_console_says_whose_turn_it_is(self):
        self.upsert.return_value = {"status": "not_enabled"}
        self._add("9876500095", name="WAITING SHOP")
        self.client.post(reverse("console_login"),
                         {"username": "connop", "password": "Cons0le!pass9"})
        r = self.client.get(reverse("console_customers"))
        self.assertContains(r, "Their turn")
        self.assertNotContains(r, "Open</span>")
        person = _person_of(Customer.objects.get(customer_phone="9876500095"))
        r = self.client.get(reverse("console_person", args=[person.id]))
        self.assertContains(r, "The account stays theirs")


class SyncUpPacingTests(TestCase):
    """SyncUp allows 120 calls a minute. A business importing its customer list must not turn
    that limit into a column of failures."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _people(self, n):
        from .models import AppUser
        for i in range(n):
            Customer.objects.create(user=self.a, customer_name="C%d" % i,
                                    customer_phone="98765%05d" % i, is_mobile_user=True)
        AppUser.objects.update(login_status=AppUser.LOGIN_NONE)

    def test_too_many_stops_the_run_instead_of_failing_everybody(self):
        from .models import AppUser
        self._people(5)
        self.upsert.side_effect = syncup_client.SyncUpError("too many requests", status=429)
        counts = appusers.retry_pending()
        self.assertEqual(counts["busy"], 1)                  # asked once, then stopped
        self.assertEqual(self.upsert.call_count, 1)
        self.assertEqual(counts["left"], 5)                  # all still waiting, none "failed"
        self.assertEqual(counts["failed"], 0)
        self.assertEqual(AppUser.objects.filter(login_status=AppUser.LOGIN_NONE).count(), 5)

    def test_an_ordinary_failure_does_not_stop_the_others(self):
        self._people(3)
        self.upsert.side_effect = [syncup_client.SyncUpError("bad request", status=400),
                                   {"status": "enabled"}, {"status": "enabled"}]
        counts = appusers.retry_pending()
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["created"], 2)

    def test_one_run_opens_no_more_than_the_cap(self):
        self._people(4)
        with mock.patch.object(appusers, "PER_RUN", 2):
            counts = appusers.retry_pending()
        self.assertEqual(counts["created"], 2)
        self.assertEqual(counts["left"], 2)                  # the next run takes these


class NumberChangedTests(TestCase):
    """A corrected number must not cost somebody their app account."""

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = _businesses("ALPHA", "BETA")

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _customer(self, business, phone, name="KMR"):
        with self.captureOnCommitCallbacks(execute=True):
            return Customer.objects.create(user=business, customer_name=name,
                                           customer_phone=phone, is_mobile_user=True)

    def test_a_typo_fixed_keeps_the_same_account(self):
        from .models import AppUser
        c = self._customer(self.a, "9876500011")
        person = _person_of(c)
        with self.captureOnCommitCallbacks(execute=True):
            c.customer_phone = "9876500012"
            c.save()
        c.refresh_from_db()
        self.assertEqual(c.app_user_id, person.id)           # the same person, re-numbered
        self.assertEqual(AppUser.objects.count(), 1)
        moved = AppUser.objects.get(pk=person.pk)
        self.assertEqual(moved.mobile, "9876500012")
        self.assertEqual(moved.login_status, "active")
        sent = self.upsert.call_args.kwargs                  # SyncUp told, password untouched
        self.assertEqual(sent["phone"], "9876500012")
        self.assertNotIn("password", sent)

    def test_a_number_handed_to_someone_else_makes_a_second_person(self):
        """Two businesses share the person, so one of them changing a number is a different
        person now — not a correction."""
        from .models import AppUser
        ca = self._customer(self.a, "9876500021")
        self._customer(self.b, "9876500021", name="KMR TRADERS")
        with self.captureOnCommitCallbacks(execute=True):
            ca.customer_phone = "9876500022"
            ca.save()
        self.assertEqual(AppUser.objects.count(), 2)
        ca.refresh_from_db()
        self.assertEqual(ca.app_user.mobile, "9876500022")
        self.assertTrue(AppUser.objects.filter(mobile="9876500021").exists())

    def test_moving_onto_a_number_someone_already_has_joins_them(self):
        from .models import AppUser
        self._customer(self.b, "9876500031", name="RAJ")
        ca = self._customer(self.a, "9876500032")
        with self.captureOnCommitCallbacks(execute=True):
            ca.customer_phone = "9876500031"
            ca.save()
        ca.refresh_from_db()
        self.assertEqual(ca.app_user.mobile, "9876500031")   # same person as BETA's RAJ
        # The number they left keeps its account — it is somebody's app access, and the
        # external id has to stay addressable — but it no longer opens anything.
        self.assertFalse(AppUser.objects.get(mobile="9876500032").syncup_active)

    def test_syncup_refusing_the_new_number_is_shown_not_lost(self):
        from .models import AppUser
        c = self._customer(self.a, "9876500041")
        self.upsert.side_effect = syncup_client.SyncUpError(
            "that number belongs to another account", status=409)
        with self.captureOnCommitCallbacks(execute=True):
            c.customer_phone = "9876500042"
            c.save()
        person = AppUser.objects.get(mobile="9876500042")
        self.assertIn("another account", person.syncup_error)


    def test_a_refused_sign_in_change_is_tried_again_by_the_cron(self):
        from .models import AppUser
        c = self._customer(self.a, "9876500045")
        self.upsert.side_effect = syncup_client.SyncUpError("SyncUp is unreachable")
        with self.captureOnCommitCallbacks(execute=True):
            c.customer_phone = "9876500046"
            c.save()
        self.assertTrue(AppUser.objects.get(mobile="9876500046").identity_pending)
        self.upsert.side_effect = None                       # SyncUp is back
        self.upsert.return_value = {"status": "enabled"}
        appusers.retry_pending()
        person = AppUser.objects.get(mobile="9876500046")
        self.assertFalse(person.identity_pending)
        self.assertEqual(person.syncup_error, "")
        self.assertEqual(self.upsert.call_args.kwargs["phone"], "9876500046")


class IdentityChangeReachesSyncUpTests(TestCase):
    """An edit that doesn't reach SyncUp is worse than one that fails: nothing says so.

    The case that found this: an employee synced by mobile, an email added to them days
    later, and the email still not on their app the next day. It was saved on our side and
    never sent."""

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = _businesses("ALPHA", "BETA")

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _employee(self, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return Employee.objects.create(business=self.a, name="RIZWAN", **kw)

    def test_an_email_added_later_is_sent_to_syncup(self):
        from .models import AppUser
        emp = self._employee(phone="9876500021")
        person = _person_of(emp)
        self.upsert.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            emp.email = "rizwan@example.com"
            emp.save()
        person.refresh_from_db()
        self.assertEqual(person.email, "rizwan@example.com")     # ours
        self.upsert.assert_called()                              # and theirs
        sent = self.upsert.call_args.kwargs
        self.assertEqual(sent["email"], "rizwan@example.com")
        self.assertEqual(sent["phone"], "9876500021")
        self.assertNotIn("password", sent)                       # their password stands
        self.assertFalse(AppUser.objects.get(pk=person.pk).identity_pending)

    def test_a_changed_email_replaces_the_old_one(self):
        """The second half of the same bug: a value that was already there was ignored, so
        our own database kept the old address too."""
        emp = self._employee(phone="9876500022", email="old@example.com")
        person = _person_of(emp)
        self.upsert.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            emp.email = "new@example.com"
            emp.save()
        person.refresh_from_db()
        self.assertEqual(person.email, "new@example.com")
        self.assertEqual(self.upsert.call_args.kwargs["email"], "new@example.com")

    def test_a_changed_number_on_a_row_with_an_email_follows_too(self):
        emp = self._employee(phone="9876500023", email="rb@example.com")
        person = _person_of(emp)
        with self.captureOnCommitCallbacks(execute=True):
            emp.phone = "9876500024"
            emp.save()
        person.refresh_from_db()
        self.assertEqual(person.mobile, "9876500024")
        self.assertEqual(self.upsert.call_args.kwargs["phone"], "9876500024")

    def test_a_shared_person_keeps_the_address_entered_first(self):
        """Two businesses, one person. One of them must not silently rewrite the other's
        sign-in — but a blank is still filled."""
        with self.captureOnCommitCallbacks(execute=True):
            ca = Customer.objects.create(user=self.a, customer_name="KMR",
                                         customer_phone="9876500025", is_mobile_user=True)
            cb = Customer.objects.create(user=self.b, customer_name="KMR TRADERS",
                                         customer_phone="9876500025", is_mobile_user=True)
        with self.captureOnCommitCallbacks(execute=True):
            ca.customer_email = "first@example.com"
            ca.save()
        self.assertEqual(_person_of(ca).email, "first@example.com")
        with self.captureOnCommitCallbacks(execute=True):
            cb.customer_email = "second@example.com"
            cb.save()
        self.assertEqual(_person_of(ca).email, "first@example.com")

    def test_the_cron_sends_what_a_failed_push_left_behind(self):
        from .models import AppUser
        emp = self._employee(phone="9876500026")
        self.upsert.side_effect = syncup_client.SyncUpError("SyncUp is unreachable")
        with self.captureOnCommitCallbacks(execute=True):
            emp.email = "late@example.com"
            emp.save()
        person = _person_of(emp)
        self.assertTrue(person.identity_pending)
        self.upsert.side_effect = None
        self.upsert.return_value = {"status": "enabled"}
        appusers.retry_pending()
        self.assertFalse(AppUser.objects.get(pk=person.pk).identity_pending)
        self.assertEqual(self.upsert.call_args.kwargs["email"], "late@example.com")


class CronRepairsDriftTests(TestCase):
    """/cron/syncup is the thing that runs by itself, so it is the thing that has to notice.

    It compares the fingerprint of what SyncUp was last told with what we hold now, which
    costs no API call — so a person whose email never reached them is found on the next run
    without asking SyncUp about all 157 people every ten minutes."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _employee(self, phone, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return Employee.objects.create(business=self.a, name="RIZWAN", phone=phone, **kw)

    def test_a_person_from_before_we_kept_track_is_pushed_once(self):
        """Everyone live today has no fingerprint. The cron treats that as "never told"
        and brings them up to date — which is how the employee's missing email is fixed
        without anybody running anything."""
        from .models import AppUser
        emp = self._employee("9876500041")
        person = _person_of(emp)
        # As the live database looks: the email is ours, SyncUp was never told, and nothing
        # is flagged because the flag didn't exist when it happened.
        AppUser.objects.filter(pk=person.pk).update(
            email="late@example.com", identity_pending=False, identity_sent="")
        self.upsert.reset_mock()

        appusers.retry_pending()

        self.upsert.assert_called_once()
        self.assertEqual(self.upsert.call_args.kwargs["email"], "late@example.com")
        self.assertTrue(AppUser.objects.get(pk=person.pk).identity_sent)

    def test_a_second_run_costs_nothing(self):
        self._employee("9876500042")
        appusers.retry_pending()
        self.upsert.reset_mock()
        self.push.reset_mock()
        counts = appusers.retry_pending()
        self.upsert.assert_not_called()
        self.assertEqual(counts["pushed"], 0)

    def test_a_run_stops_at_a_hundred_calls_and_the_next_one_carries_on(self):
        from .models import AppUser
        for i in range(5):
            self._employee("98764%05d" % i)
        AppUser.objects.update(identity_sent="")        # everyone looks untold
        self.upsert.reset_mock()
        with mock.patch.object(appusers, "PER_RUN", 2):
            counts = appusers.retry_pending()
        self.assertEqual(self.upsert.call_count, 2)
        self.assertEqual(counts["later"], 3)
        with mock.patch.object(appusers, "PER_RUN", 2):
            appusers.retry_pending()
        self.assertEqual(AppUser.objects.filter(identity_sent="").count(), 1)

    def test_a_push_syncup_refuses_is_tried_again_next_run(self):
        from .models import AppUser
        emp = self._employee("9876500043")
        person = _person_of(emp)
        AppUser.objects.filter(pk=person.pk).update(email="x@example.com", identity_sent="")
        self.upsert.side_effect = syncup_client.SyncUpError("down")
        appusers.retry_pending()
        self.assertEqual(AppUser.objects.get(pk=person.pk).identity_sent, "")
        self.upsert.side_effect = None
        self.upsert.return_value = {"status": "enabled"}
        appusers.retry_pending()
        self.assertTrue(AppUser.objects.get(pk=person.pk).identity_sent)

    @override_settings(CRON_KEY="k")
    def test_the_cron_endpoint_reports_what_it_did(self):
        from .models import AppUser
        self._employee("9876500044")
        AppUser.objects.update(identity_sent="")
        r = self.client.get(reverse("cron_syncup"), HTTP_X_CRON_KEY="k")
        self.assertEqual(r.status_code, 200)
        self.assertIn("logins", r.json())
        self.assertFalse(AppUser.objects.filter(identity_sent="").exists())


class SyncUpResurrectsDeletedTests(TestCase):
    """An account deleted on SyncUp's side. Our state still says it is live, so nothing would
    ever touch it again — the cron's existence audit is what finds it and re-creates it."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")
        cls.cust = Customer.objects.create(user=cls.a, customer_name="KMR",
                                           customer_phone="9876543210", is_mobile_user=True)

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _live(self, person):
        appusers.ensure_login(person)
        self.upsert.reset_mock()
        return AppUserModel.objects.get(pk=person.pk)

    def test_a_present_account_is_confirmed_without_being_recreated(self):
        person = self._live(_person_of(self.cust))
        with mock.patch("gstbillingapp.syncup_client.list_links",
                        return_value=[{"id": 1, "external_id": "gstsync"}]) as links:
            self.assertEqual(appusers.verify_present(person), "ok")
        links.assert_called_once()
        self.upsert.assert_not_called()                    # a live account is never rewritten
        self.assertIsNotNone(AppUserModel.objects.get(pk=person.pk).syncup_checked_at)

    def test_an_account_deleted_on_syncup_is_recreated(self):
        person = self._live(_person_of(self.cust))
        gone = syncup_client.SyncUpError("no such account", status=404)
        with mock.patch("gstbillingapp.syncup_client.list_links", side_effect=gone):
            self.assertEqual(appusers.verify_present(person), "healed")
        self.upsert.assert_called_once()
        kwargs = self.upsert.call_args.kwargs
        self.assertEqual(kwargs["password"], "9876543210")       # their number, as on first open
        self.assertEqual({l["external_id"] for l in kwargs["links"]}, {"gstsync"})
        self.assertIsNotNone(AppUserModel.objects.get(pk=person.pk).syncup_checked_at)

    def test_a_flaky_syncup_never_recreates_the_account(self):
        """A timeout or a 5xx is not a delete. Re-creating on anything but an explicit 404 would
        wipe a password the person had chosen the moment SyncUp had a bad minute."""
        person = self._live(_person_of(self.cust))
        for err in (syncup_client.SyncUpError("down"),                       # unreachable
                    syncup_client.SyncUpError("boom", status=500)):          # SyncUp broke
            with mock.patch("gstbillingapp.syncup_client.list_links", side_effect=err):
                self.assertEqual(appusers.verify_present(person), "failed")
        self.upsert.assert_not_called()
        self.assertIsNone(AppUserModel.objects.get(pk=person.pk).syncup_checked_at)

    def test_the_cron_recreates_an_account_deleted_on_syncup(self):
        self._live(_person_of(self.cust))
        with mock.patch("gstbillingapp.syncup_client.list_links",
                        side_effect=syncup_client.SyncUpError("gone", status=404)):
            counts = appusers.retry_pending()
        self.upsert.assert_called_once()                   # the re-create, nothing else
        self.assertEqual(counts.get("verify_healed"), 1)

    def test_the_audit_is_paced_by_its_budget(self):
        for i in range(3):
            c = Customer.objects.create(user=self.a, customer_name="C%d" % i,
                                        customer_phone="98765010%02d" % i, is_mobile_user=True)
            appusers.ensure_login(_person_of(c))
        with mock.patch("gstbillingapp.syncup_client.list_links",
                        return_value=[{"id": 1, "external_id": "gstsync"}]) as links:
            appusers.audit_present(2)
        self.assertEqual(links.call_count, 2)              # two this run, the third waits

    def test_a_confirmed_account_is_not_re_checked_until_it_goes_stale(self):
        person = self._live(_person_of(self.cust))
        with mock.patch("gstbillingapp.syncup_client.list_links",
                        return_value=[{"id": 1, "external_id": "gstsync"}]):
            appusers.verify_present(person)                # marks it checked just now
        with mock.patch("gstbillingapp.syncup_client.list_links") as links:
            appusers.audit_present(10)
        links.assert_not_called()                          # freshly checked, so skipped


class BackfillTests(TestCase):
    """A database that existed before identity.py has rows pointing at nobody. Until they are
    walked once, every console people screen is empty and nobody can open the app."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def _orphans(self):
        """Rows as a pre-identity database holds them: saved, then unlinked behind the hooks."""
        c = Customer.objects.create(user=self.a, customer_name="OLD SHOP",
                                    customer_phone="9876500061", is_mobile_user=True)
        e = Employee.objects.create(business=self.a, name="OLD REP", phone="9876500062")
        Customer.objects.create(user=self.a, customer_name="LANDLINE",
                                customer_phone="0424-2412345", is_mobile_user=True)
        from .models import AppUser
        Customer.objects.update(app_user=None)
        Employee.objects.update(app_user=None)
        AppUser.objects.all().delete()
        return c, e

    def test_the_command_links_every_row_that_has_a_number(self):
        from django.core.management import call_command
        from .models import AppUser
        self._orphans()
        call_command("link_people", verbosity=0)
        self.assertEqual(AppUser.objects.count(), 2)         # the landline is nobody
        self.assertTrue(Customer.objects.get(customer_name="OLD SHOP").app_user_id)
        self.assertTrue(Employee.objects.get(name="OLD REP").app_user_id)

    def test_a_dry_run_changes_nothing(self):
        from django.core.management import call_command
        from .models import AppUser
        self._orphans()
        call_command("link_people", "--dry-run", verbosity=0)
        self.assertEqual(AppUser.objects.count(), 0)

    def test_running_it_twice_is_harmless(self):
        from django.core.management import call_command
        from .models import AppUser
        self._orphans()
        call_command("link_people", verbosity=0)
        call_command("link_people", "--all", verbosity=0)
        self.assertEqual(AppUser.objects.count(), 2)

    def test_the_cron_picks_up_rows_nobody_walked(self):
        from .models import AppUser
        self._orphans()
        appusers.retry_pending()
        self.assertEqual(AppUser.objects.count(), 2)
        self.assertEqual(AppUser.objects.get(mobile="9876500061").login_status, "active")


class StaffAppSwitchTests(TestCase):
    """Employment and app access are two questions, as they are for a customer."""

    @classmethod
    def setUpTestData(cls):
        cls.a, = _businesses("ALPHA")

    def setUp(self):
        _syncup_on()
        self.upsert = mock.patch("gstbillingapp.syncup_client.upsert_account").start()
        self.push = mock.patch("gstbillingapp.syncup_client.set_account_active").start()
        self.upsert.return_value = {"status": "enabled"}
        self.push.return_value = {"status": "enabled"}
        self.addCleanup(mock.patch.stopall)

    def test_staff_app_is_on_by_default(self):
        with self.captureOnCommitCallbacks(execute=True):
            e = Employee.objects.create(business=self.a, name="RIZWAN", phone="9876500051")
        person = _person_of(e)
        self.assertTrue(appusers.is_staff(person))
        self.assertEqual([l["external_id"] for l in appusers.desired_links(person)],
                         ["gstsync-staff"])

    def test_switching_the_app_off_keeps_the_employee(self):
        with self.captureOnCommitCallbacks(execute=True):
            e = Employee.objects.create(business=self.a, name="RIZWAN", phone="9876500052")
        with self.captureOnCommitCallbacks(execute=True):
            e.is_mobile_user = False
            e.save()
        person = _person_of(e)
        self.assertFalse(appusers.is_staff(person))          # no staff tile
        self.assertFalse(appusers.can_use_app(person))       # nothing to open
        e.refresh_from_db()
        self.assertTrue(e.is_active)                         # still works here

    def test_a_customer_who_is_also_staff_keeps_their_customer_tile(self):
        with self.captureOnCommitCallbacks(execute=True):
            Customer.objects.create(user=self.a, customer_name="RIZWAN",
                                    customer_phone="9876500053", is_mobile_user=True)
            e = Employee.objects.create(business=self.a, name="RIZWAN", phone="9876500053",
                                        is_mobile_user=False)
        person = _person_of(e)
        self.assertEqual([l["external_id"] for l in appusers.desired_links(person)],
                         ["gstsync"])
        self.assertTrue(appusers.can_use_app(person))


class SecretBoxTests(TestCase):
    """Encryption for secrets GSTSync must read back. Standard library only."""

    def test_a_sealed_value_comes_back_unchanged(self):
        from . import secretbox
        for text in ("abcdefghijklmnop", "", "ரூ 4,500 — unicode too", "x" * 500):
            self.assertEqual(secretbox.unseal(secretbox.seal(text)), text)

    def test_the_stored_value_does_not_contain_the_secret(self):
        from . import secretbox
        sealed = secretbox.seal("abcdefghijklmnop")
        self.assertTrue(sealed.startswith("s1:"))
        self.assertNotIn("abcdefghijklmnop", sealed)

    def test_sealing_twice_gives_different_text(self):
        """A fresh nonce each time, so two businesses with the same password don't show it."""
        from . import secretbox
        self.assertNotEqual(secretbox.seal("same"), secretbox.seal("same"))

    def test_an_altered_value_is_refused_not_misread(self):
        from . import secretbox
        sealed = secretbox.seal("abcdefghijklmnop")
        flipped = sealed[:-6] + ("A" if sealed[-6] != "A" else "B") + sealed[-5:]
        with self.assertRaises(secretbox.Unreadable):
            secretbox.unseal(flipped)

    def test_a_different_secret_key_cannot_read_it(self):
        from . import secretbox
        sealed = secretbox.seal("abcdefghijklmnop")
        with self.settings(SECRET_KEY="a-completely-different-key-for-this-test"):
            with self.assertRaises(secretbox.Unreadable):
                secretbox.unseal(sealed)

    def test_rubbish_is_refused(self):
        from . import secretbox
        for junk in ("", "plain", "s1:", "s1:not-base64!!", "s1:AAAA"):
            with self.assertRaises(secretbox.Unreadable, msg=junk):
                secretbox.unseal(junk)


class BusinessMailTests(TestCase):
    """A business's Gmail App Password: saved encrypted, never shown again, and proved by a
    real test mail. Gmail itself is mocked here."""

    APP_PW = "abcd efgh ijkl mnop"

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.a, cls.b = _businesses("ALPHA", "BETA")
        UserProfile.objects.filter(user=cls.a).update(business_email="alpha@gmail.com",
                                                      business_brand="ALPHA")

    def setUp(self):
        self.client.force_login(self.a)
        self.smtp = mock.patch("gstbillingapp.business_mail.smtplib.SMTP").start()
        self.addCleanup(mock.patch.stopall)

    def _profile(self, user=None):
        from .models import UserProfile
        return UserProfile.objects.get(user=user or self.a)

    def _save(self, pw=None):
        return self.client.post(reverse("mail_password"),
                                {"app_password": self.APP_PW if pw is None else pw})

    # ---- saving ----------------------------------------------------------- #
    def test_it_is_stored_encrypted_without_the_spaces(self):
        from . import secretbox
        r = self._save()
        self.assertEqual(r.status_code, 200)
        stored = self._profile().smtp_password
        self.assertNotIn("abcd", stored)
        self.assertEqual(secretbox.unseal(stored), "abcdefghijklmnop")

    def test_a_normal_google_password_is_refused(self):
        """Only the 16-letter shape is accepted, so a real account password is never kept."""
        for wrong in ("MyGooglePass@123", "abcdefgh", "abcd efgh ijkl mno1", ""):
            r = self._save(wrong)
            self.assertEqual(r.status_code, 400, wrong)
        self.assertEqual(self._profile().smtp_password, "")

    def test_it_is_never_shown_again(self):
        self._save()
        sealed = self._profile().smtp_password
        for name in ("user_profile", "user_profile_edit"):
            page = self.client.get(reverse(name)).content.decode()
            self.assertNotIn("abcdefghijklmnop", page, name)
            self.assertNotIn(sealed, page, name)                   # not even sealed
        self.assertIn("saved", self.client.get(reverse("user_profile_edit")).content.decode())
        self.assertNotIn("abcdefghijklmnop", self._save().content.decode())

    # ---- where it lives --------------------------------------------------- #
    def test_the_profile_page_only_shows_it(self):
        """The view is read-only: status and the sending address, nothing to type into."""
        self._save()
        page = self.client.get(reverse("user_profile")).content.decode()
        self.assertIn("Saved — not verified yet", page)
        self.assertIn("alpha@gmail.com", page)
        self.assertNotIn('id="app_password"', page)
        self.assertNotIn('id="mail-verify"', page)
        self.assertIn(reverse("user_profile_edit") + "#mail", page)  # where to change it

    def test_the_edit_page_is_where_it_is_set(self):
        page = self.client.get(reverse("user_profile_edit")).content.decode()
        self.assertIn('id="app_password"', page)
        self.assertIn('id="mail-verify"', page)
        self.assertIn(reverse("mail_password"), page)

    def test_the_mail_form_is_not_inside_the_profile_form(self):
        """Saving the business details must never post the App Password along with them."""
        page = self.client.get(reverse("user_profile_edit")).content.decode()
        opens = page.index('<form method="POST" class="gform">')   # the profile form itself
        closes = page.index("</form>", opens)                       # not the navbar's
        self.assertGreater(page.index('id="app_password"'), closes)

    def test_saving_a_new_one_clears_the_verified_stamp(self):
        from django.utils import timezone
        self._save()
        type(self._profile()).objects.filter(user=self.a).update(smtp_verified_at=timezone.now())
        self._save("qrst uvwx yzab cdef")
        self.assertIsNone(self._profile().smtp_verified_at)

    def test_it_can_be_removed(self):
        self._save()
        self.client.post(reverse("mail_password"), {"clear": "1"})
        p = self._profile()
        self.assertEqual(p.smtp_password, "")
        self.assertIsNone(p.smtp_verified_at)

    # ---- verifying -------------------------------------------------------- #
    def test_verify_sends_a_test_mail_to_the_business_itself(self):
        self._save()
        r = self.client.post(reverse("mail_verify"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        conn = self.smtp.return_value.__enter__.return_value
        conn.starttls.assert_called_once()
        conn.login.assert_called_once_with("alpha@gmail.com", "abcdefghijklmnop")
        sent = conn.send_message.call_args.args[0]
        self.assertEqual(sent["To"], "alpha@gmail.com")            # nobody else is mailed
        self.assertIn("alpha@gmail.com", sent["From"])
        self.assertIsNotNone(self._profile().smtp_verified_at)

    def test_a_refused_sign_in_says_what_to_check(self):
        import smtplib
        self._save()
        self.smtp.return_value.__enter__.return_value.login.side_effect = \
            smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")
        r = self.client.post(reverse("mail_verify"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("refused the sign-in", r.json()["message"])
        self.assertIsNone(self._profile().smtp_verified_at)

    def test_gmail_unreachable_is_reported_not_crashed(self):
        self._save()
        self.smtp.side_effect = OSError("network unreachable")
        r = self.client.post(reverse("mail_verify"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("Couldn't get through", r.json()["message"])

    def test_verify_needs_a_password_first(self):
        r = self.client.post(reverse("mail_verify"))
        self.assertEqual(r.status_code, 400)
        self.assertIn("No App Password", r.json()["message"])
        self.smtp.assert_not_called()

    def test_verify_needs_a_business_email(self):
        self._save()
        type(self._profile()).objects.filter(user=self.a).update(business_email="")
        r = self.client.post(reverse("mail_verify"))
        self.assertIn("business email", r.json()["message"])
        self.smtp.assert_not_called()

    def test_a_password_sealed_under_another_key_asks_to_re_enter(self):
        """Called directly: a new SECRET_KEY also signs every session out, which is a
        different thing to what is being tested here."""
        from . import business_mail
        self._save()
        with self.settings(SECRET_KEY="moved-to-a-new-server-key"):
            ok, message = business_mail.verify(self._profile())
        self.assertFalse(ok)
        self.assertIn("enter it again", message)
        self.smtp.assert_not_called()

    def test_changing_the_business_email_clears_the_verified_stamp(self):
        from django.utils import timezone
        self._save()
        type(self._profile()).objects.filter(user=self.a).update(smtp_verified_at=timezone.now())
        p = self._profile()
        form = {"business_title": p.business_title or "ALPHA",
                "business_email": "new-address@gmail.com"}
        self.client.post(reverse("user_profile_edit"), form)
        self.assertIsNone(self._profile().smtp_verified_at)

    # ---- the edges -------------------------------------------------------- #
    def test_each_business_has_its_own(self):
        self._save()
        self.assertEqual(self._profile(self.b).smtp_password, "")

    def test_signing_in_is_required(self):
        self.client.logout()
        for name in ("mail_password", "mail_verify"):
            self.assertEqual(self.client.post(reverse(name)).status_code, 302, name)

    def test_the_console_data_page_never_shows_it(self):
        from . import dbviewer
        from .models import UserProfile
        self.assertTrue(dbviewer.is_secret(UserProfile._meta.get_field("smtp_password")))


class InvoiceMailTests(TestCase):
    """A new invoice is mailed to the customer by itself — only if the customer has an email
    and the business has mail set up. Gmail is mocked."""

    @classmethod
    def setUpTestData(cls):
        from . import secretbox
        from .models import UserProfile
        cls.a, cls.b = _businesses("ALPHA", "BETA")
        UserProfile.objects.filter(user=cls.a).update(
            business_email="alpha@gmail.com", business_brand="GOLD MEDAL",
            smtp_password=secretbox.seal("abcdefghijklmnop"))
        cls.with_email = Customer.objects.create(user=cls.a, customer_name="SRI RAM",
                                                 customer_phone="9876500101",
                                                 customer_email="sriram@example.com")
        cls.no_email = Customer.objects.create(user=cls.a, customer_name="WALK IN",
                                               customer_phone="9876500102")

    def setUp(self):
        self.smtp = mock.patch("gstbillingapp.business_mail.smtplib.SMTP").start()
        self.addCleanup(mock.patch.stopall)
        self.client.force_login(self.a)

    def _conn(self):
        return self.smtp.return_value.__enter__.return_value

    def _invoice(self, customer=None, is_gst=True, number=101, user=None):
        """Made the way the app makes one, committed, with its reply sent."""
        from django.core.signals import request_finished
        from .models import Invoice
        data = {"customer_name": (customer or self.with_email).customer_name,
                "items": [{"invoice_product": "MCB 32A", "invoice_model_no": "MCB-32",
                           "invoice_hsn": "8536", "invoice_qty": "10",
                           "invoice_rate_without_gst": 211.86, "invoice_amt_without_gst": 2118.6,
                           "invoice_gst_percentage": "18", "invoice_discount": "0"}],
                "invoice_total_amt_without_gst": 2118.6, "invoice_total_amt_cgst": 190.67,
                "invoice_total_amt_sgst": 190.67, "invoice_total_amt_with_gst": 2500.0,
                "invoice_round_off": 0.06}
        with self.captureOnCommitCallbacks(execute=True):
            inv = Invoice.objects.create(user=user or self.a, invoice_number=number,
                                         invoice_date=datetime.date(2026, 12, 14),
                                         invoice_customer=customer or self.with_email,
                                         invoice_json=json.dumps(data), is_gst=is_gst)
        request_finished.send(sender=self.__class__)   # the page has gone back
        inv.refresh_from_db()
        return inv

    # ---- by itself -------------------------------------------------------- #
    def test_a_new_invoice_is_mailed_to_the_customer(self):
        inv = self._invoice()
        self._conn().login.assert_called_once_with("alpha@gmail.com", "abcdefghijklmnop")
        sent = self._conn().send_message.call_args.args[0]
        self.assertEqual(sent["To"], "sriram@example.com")
        self.assertIn("Tax Invoice 101", sent["Subject"])
        self.assertIn("2,500.00", sent["Subject"])
        self.assertEqual(inv.mail_sent_to, "sriram@example.com")
        self.assertIsNotNone(inv.mail_sent_at)
        self.assertFalse(inv.mail_pending)

    def test_no_customer_email_means_no_mail_at_all(self):
        inv = self._invoice(self.no_email)
        self._conn().send_message.assert_not_called()
        self.assertFalse(inv.mail_pending)           # and nothing queued for later

    def test_no_mail_set_up_means_no_mail_at_all(self):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.a).update(smtp_password="")
        inv = self._invoice()
        self._conn().send_message.assert_not_called()
        self.assertFalse(inv.mail_pending)

    def test_existing_invoices_are_never_mailed_by_the_deploy(self):
        """Only invoices made after this existed are ever queued — the cron finds nothing."""
        from . import invoice_mail
        from .models import Invoice
        Invoice.objects.create(user=self.a, invoice_number=1, invoice_date=datetime.date(2025, 1, 1),
                               invoice_customer=self.with_email, invoice_json="{}")
        Invoice.objects.update(mail_pending=False)   # as old rows are after the migration
        self.assertEqual(invoice_mail.send_pending(), 0)
        self._conn().send_message.assert_not_called()

    def test_the_mail_goes_once_even_if_the_cron_also_tries(self):
        from . import invoice_mail
        inv = self._invoice()
        self.assertIsNone(invoice_mail.send_claimed(inv.id))     # already taken
        self.assertEqual(invoice_mail.send_pending(), 0)
        self.assertEqual(self._conn().send_message.call_count, 1)

    @override_settings(CRON_KEY="k")
    def test_the_cron_sends_one_whose_reply_never_finished(self):
        from .models import Invoice
        with self.captureOnCommitCallbacks(execute=False):      # the worker died first
            inv = Invoice.objects.create(user=self.a, invoice_number=7,
                                         invoice_date=datetime.date(2026, 12, 14),
                                         invoice_customer=self.with_email, invoice_json="{}")
        self.assertTrue(Invoice.objects.get(pk=inv.pk).mail_pending)
        r = self.client.get(reverse("cron_syncup"), HTTP_X_CRON_KEY="k")
        self.assertEqual(r.json()["invoice_mail"], 1)
        self.assertIsNotNone(Invoice.objects.get(pk=inv.pk).mail_sent_at)

    def test_a_failed_send_is_recorded_on_the_invoice(self):
        import smtplib
        self._conn().login.side_effect = smtplib.SMTPAuthenticationError(535, b"no")
        inv = self._invoice()
        self.assertIn("refused the sign-in", inv.mail_error)
        self.assertIsNone(inv.mail_sent_at)

    # ---- the invoice page ------------------------------------------------- #
    def test_the_page_says_when_it_was_mailed_and_offers_send_again(self):
        inv = self._invoice()
        page = self.client.get(reverse("invoice_viewer", args=[inv.id])).content.decode()
        self.assertIn("Mailed to <b>sriram@example.com</b>", page)
        self.assertIn("Send again", page)

    def test_the_page_says_no_email_and_offers_no_button(self):
        inv = self._invoice(self.no_email)
        page = self.client.get(reverse("invoice_viewer", args=[inv.id])).content.decode()
        self.assertIn("No email on this customer", page)
        self.assertNotIn('id="mail-btn"', page)

    def test_sending_again_from_the_page(self):
        inv = self._invoice()
        r = self.client.post(reverse("invoice_mail_send", args=[inv.id]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["state"], "sent")
        self.assertEqual(self._conn().send_message.call_count, 2)

    def test_send_again_needs_an_email(self):
        inv = self._invoice(self.no_email)
        r = self.client.post(reverse("invoice_mail_send", args=[inv.id]))
        self.assertEqual(r.status_code, 400)
        self._conn().send_message.assert_not_called()

    def test_another_business_cannot_mail_your_invoice(self):
        inv = self._invoice()
        self.client.force_login(self.b)
        self.assertEqual(
            self.client.post(reverse("invoice_mail_send", args=[inv.id])).status_code, 404)

    def test_the_status_line_is_never_printed(self):
        inv = self._invoice()
        page = self.client.get(reverse("invoice_viewer", args=[inv.id])).content.decode()
        line = page[page.index('id="mail-line"') - 60:page.index('id="mail-line"')]
        self.assertIn("d-print-none", line + page[page.index('id="mail-line"'):][:120])

    # ---- the mail itself -------------------------------------------------- #
    def test_the_mail_carries_the_whole_invoice_both_ways(self):
        self._invoice()
        sent = self._conn().send_message.call_args.args[0]
        html = sent.get_body(preferencelist=("html",)).get_content()
        text = sent.get_body(preferencelist=("plain",)).get_content()
        for bit in ("GOLD MEDAL", "SRI RAM", "MCB 32A", "8536", "2,118.60", "190.67", "2,500.00"):
            self.assertIn(bit, html, bit)
            self.assertIn(bit, text, bit)

    def test_a_non_gst_invoice_reads_as_one(self):
        self._invoice(is_gst=False, number=12)
        sent = self._conn().send_message.call_args.args[0]
        self.assertIn("Invoice INV-12", sent["Subject"])
        self.assertNotIn("Tax Invoice", sent["Subject"])

    def test_customer_text_is_escaped_in_the_html(self):
        evil = Customer.objects.create(user=self.a, customer_name="<script>x</script>",
                                       customer_phone="9876500103",
                                       customer_email="evil@example.com")
        self._invoice(evil)
        html = self._conn().send_message.call_args.args[0].get_body(
            preferencelist=("html",)).get_content()
        self.assertNotIn("<script>x</script>", html)

    # ---- how it reads ----------------------------------------------------- #
    def _html(self):
        return self._conn().send_message.call_args.args[0].get_body(
            preferencelist=("html",)).get_content()

    def test_the_customer_is_greeted_by_name_in_bold(self):
        self._invoice()
        self.assertIn('Dear <span style="font-weight:700;color:#0f172a;">SRI RAM</span>',
                      self._html())

    def test_it_is_signed_by_the_brand_then_the_business_name(self):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.a).update(business_title="SRI MANISH ENTERPRISES")
        self._invoice()
        html = self._html()
        signoff = html[html.index("Regards,"):]
        self.assertLess(signoff.index("GOLD MEDAL"), signoff.index("SRI MANISH ENTERPRISES"))
        text = self._conn().send_message.call_args.args[0].get_body(
            preferencelist=("plain",)).get_content()
        self.assertIn("Regards,\nGOLD MEDAL\nSRI MANISH ENTERPRISES", text.replace("\r\n", "\n"))

    def _post_to_ledger(self, inv, balance_before):
        """As the invoice form does: the invoice goes on the customer's ledger before its
        mail is built. An opening entry carries the earlier balance, so the ledger adds up
        the way the delete view recomputes it — as the sum of its entries."""
        from .models import Book, BookLog
        book = Book.objects.create(user=self.a, customer=inv.invoice_customer,
                                   current_balance=balance_before - 2500.0)
        if balance_before:
            # "Other" keeps the sign given; "Paid" would force an opening debt positive.
            BookLog.objects.create(parent_book=book, change_type=3, change=balance_before,
                                   is_active=True)
        BookLog.objects.create(parent_book=book, change_type=1, change=-2500.0,
                               associated_invoice=inv, is_active=True)

    def _account(self, inv):
        from . import invoice_mail
        return invoice_mail.invoice_balance(inv, 2500.0)

    def test_the_total_includes_this_invoice_and_says_so(self):
        """Previous balance + this invoice = total, laid out so the invoice is visibly in it."""
        from . import invoice_mail
        inv = self._invoice()
        self._post_to_ledger(inv, -12340.5)       # owed 12,340.50 before this invoice
        account = self._account(inv)
        self.assertEqual(account["previous"], {"amount": 12340.5, "kind": "owes"})
        self.assertEqual(account["this"], 2500.0)
        self.assertEqual(account["total"], {"amount": 14840.5, "kind": "owes"})
        html = invoice_mail.build(inv, self._profile_a())[2]
        for bit in ("Previous balance", "12,340.50", "This invoice", "2,500.00",
                    "Total outstanding", "14,840.50"):
            self.assertIn(bit, html, bit)

    def test_an_invoice_on_the_ledger_is_never_counted_twice(self):
        inv = self._invoice()
        self._post_to_ledger(inv, -1000.0)
        self.assertEqual(self._account(inv)["total"]["amount"], 3500.0)   # not 6,000

    def test_an_invoice_missing_from_the_ledger_is_still_counted(self):
        from .models import Book
        inv = self._invoice()
        Book.objects.create(user=self.a, customer=self.with_email, current_balance=-1000.0)
        account = self._account(inv)
        self.assertEqual(account["previous"]["amount"], 1000.0)
        self.assertEqual(account["total"]["amount"], 3500.0)

    def test_money_paid_ahead_is_taken_off(self):
        inv = self._invoice()
        self._post_to_ledger(inv, 500.0)           # 500 paid in advance before this
        account = self._account(inv)
        self.assertEqual(account["previous"], {"amount": 500.0, "kind": "advance"})
        self.assertEqual(account["total"], {"amount": 2000.0, "kind": "owes"})

    def test_an_advance_bigger_than_the_invoice_stays_an_advance(self):
        inv = self._invoice()
        self._post_to_ledger(inv, 5000.0)
        self.assertEqual(self._account(inv)["total"], {"amount": 2500.0, "kind": "advance"})

    def test_a_first_invoice_is_the_whole_balance(self):
        inv = self._invoice()                      # no ledger yet: nothing owed before it
        account = self._account(inv)
        self.assertEqual(account["previous"], {"amount": 0.0, "kind": "clear"})
        self.assertEqual(account["total"], {"amount": 2500.0, "kind": "owes"})

    def _profile_a(self):
        from .models import UserProfile
        return UserProfile.objects.get(user=self.a)

    # ---- cancelling a mailed invoice ------------------------------------- #
    def test_the_invoice_mail_remembers_how_to_reply_to_it(self):
        inv = self._invoice()
        sent = self._conn().send_message.call_args.args[0]
        self.assertEqual(inv.mail_message_id, sent["Message-ID"])
        self.assertEqual(inv.mail_subject, sent["Subject"])

    def test_deleting_a_mailed_invoice_replies_in_the_same_thread(self):
        from .models import Invoice
        inv = self._invoice()
        original = self._conn().send_message.call_args.args[0]
        r = self.client.post(reverse("invoice_delete"), {"invoice_id": inv.id})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Invoice.objects.filter(pk=inv.pk).exists())
        notice = self._conn().send_message.call_args.args[0]
        self.assertEqual(notice["To"], "sriram@example.com")
        self.assertEqual(notice["In-Reply-To"], original["Message-ID"])
        self.assertEqual(notice["References"], original["Message-ID"])
        self.assertEqual(notice["Subject"], "Re: " + original["Subject"])
        body = notice.get_body(preferencelist=("html",)).get_content()
        self.assertIn("cancelled", body)
        self.assertIn("101", body)

    def _cancel_html(self):
        return self._conn().send_message.call_args.args[0].get_body(
            preferencelist=("html",)).get_content()

    def test_the_cancellation_shows_the_invoice_coming_off_the_balance(self):
        """The same statement as the invoice mail, the other way round."""
        inv = self._invoice()
        self._post_to_ledger(inv, -750.0)          # owed 750 before; 3,250 with the invoice
        self.client.post(reverse("invoice_delete"), {"invoice_id": inv.id, "book-del": "1"})
        body = self._cancel_html()
        for bit in ("Previous balance", "3,250.00", "Cancelled invoice No. 101", "2,500.00",
                    "Total outstanding", "750.00"):
            self.assertIn(bit, body, bit)
        text = self._conn().send_message.call_args.args[0].get_body(
            preferencelist=("plain",)).get_content()
        self.assertIn("Cancelled invoice     - Rs. 2,500.00", text)

    def test_kept_on_the_ledger_means_no_subtraction_is_claimed(self):
        """Deleted with "Remove book deductions" unticked, the amount stays on the books — so
        the mail shows the balance as it plainly stands, not a sum the books don't agree with."""
        inv = self._invoice()
        self._post_to_ledger(inv, -750.0)
        self.client.post(reverse("invoice_delete"), {"invoice_id": inv.id})   # no book-del
        body = self._cancel_html()
        self.assertNotIn("Cancelled invoice No.", body)
        self.assertIn("Total outstanding", body)
        self.assertIn("3,250.00", body)            # what the ledger still says

    def test_the_statement_comes_with_a_convert_back_too(self):
        inv = self._invoice()
        self._post_to_ledger(inv, -750.0)
        self.client.post(reverse("invoice_to_quotation", args=[inv.id]), {"mode": "move"})
        body = self._cancel_html()
        self.assertIn("Cancelled invoice No. 101", body)
        self.assertIn("750.00", body)

    def test_a_cancelled_invoice_that_leaves_an_advance_says_so(self):
        inv = self._invoice()
        self._post_to_ledger(inv, 400.0)           # 400 paid ahead, then a 2,500 invoice
        self.client.post(reverse("invoice_delete"), {"invoice_id": inv.id, "book-del": "1"})
        body = self._cancel_html()
        self.assertIn("2,100.00", body)            # what was owed with the invoice
        self.assertIn("400.00 in advance", body)   # what's left once it's gone

    def test_an_invoice_never_mailed_is_deleted_quietly(self):
        inv = self._invoice(self.no_email)
        self.client.post(reverse("invoice_delete"), {"invoice_id": inv.id})
        self._conn().send_message.assert_not_called()

    def test_converting_back_to_a_quotation_also_tells_the_customer(self):
        inv = self._invoice()
        original = self._conn().send_message.call_args.args[0]
        r = self.client.post(reverse("invoice_to_quotation", args=[inv.id]), {"mode": "move"})
        self.assertTrue(r.json()["success"])
        notice = self._conn().send_message.call_args.args[0]
        self.assertEqual(notice["In-Reply-To"], original["Message-ID"])

    def test_keeping_the_invoice_while_copying_sends_nothing(self):
        inv = self._invoice()
        self.client.post(reverse("invoice_to_quotation", args=[inv.id]), {"mode": "copy"})
        self.assertEqual(self._conn().send_message.call_count, 1)    # just the invoice

    def test_deleting_outside_the_business_screens_mails_nobody(self):
        """A console purge deletes every invoice of a business. It must not mail every
        customer that business ever had."""
        inv = self._invoice()
        inv.delete()
        self.assertEqual(self._conn().send_message.call_count, 1)

    def test_a_failed_cancellation_still_deletes_and_says_so(self):
        import smtplib
        from .models import Invoice
        inv = self._invoice()
        self._conn().send_message.side_effect = smtplib.SMTPServerDisconnected("gone")
        r = self.client.post(reverse("invoice_delete"), {"invoice_id": inv.id}, follow=True)
        self.assertFalse(Invoice.objects.filter(pk=inv.pk).exists())
        self.assertContains(r, "cancellation couldn")

    # ---- BCC -------------------------------------------------------------- #
    def test_every_mail_carries_the_bcc(self):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.a).update(smtp_bcc="owner@example.com, ca@example.com")
        self._invoice()
        sent = self._conn().send_message.call_args.args[0]
        self.assertEqual(sent["Bcc"], "owner@example.com, ca@example.com")
        self.assertEqual(sent["To"], "sriram@example.com")

    def test_the_bcc_is_saved_tidied_from_the_edit_page(self):
        from .models import UserProfile
        r = self.client.post(reverse("mail_bcc"), {"bcc": " owner@example.com ;owner@example.com, ca@example.com"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(UserProfile.objects.get(user=self.a).smtp_bcc,
                         "owner@example.com, ca@example.com")

    def test_a_bad_bcc_address_is_refused(self):
        r = self.client.post(reverse("mail_bcc"), {"bcc": "owner@example.com, not-an-address"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("not-an-address", r.json()["error"])

    def test_bcc_is_limited(self):
        many = ", ".join("p%d@example.com" % i for i in range(6))
        self.assertEqual(self.client.post(reverse("mail_bcc"), {"bcc": many}).status_code, 400)

    def test_bcc_can_be_cleared(self):
        from .models import UserProfile
        self.client.post(reverse("mail_bcc"), {"bcc": "owner@example.com"})
        self.client.post(reverse("mail_bcc"), {"bcc": ""})
        self.assertEqual(UserProfile.objects.get(user=self.a).smtp_bcc, "")

    def test_the_customer_is_not_also_copied_by_bcc(self):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.a).update(smtp_bcc="sriram@example.com")
        self._invoice()
        self.assertIsNone(self._conn().send_message.call_args.args[0]["Bcc"])


class PaymentMailTests(TestCase):
    """A receipt mailed to the customer when their payment comes to count on the books —
    only if the customer has an email and the business has mail set up. Gmail is mocked."""

    @classmethod
    def setUpTestData(cls):
        from . import secretbox
        from .models import Book, UserProfile
        cls.a, = _businesses("ALPHA")
        UserProfile.objects.filter(user=cls.a).update(
            business_email="alpha@gmail.com", business_brand="GOLD MEDAL",
            business_title="SRI MANISH ENTERPRISES", smtp_password=secretbox.seal("abcdefghijklmnop"))
        cls.cust = Customer.objects.create(user=cls.a, customer_name="SRI RAM",
                                           customer_phone="9876500201",
                                           customer_email="sriram@example.com")
        cls.no_email = Customer.objects.create(user=cls.a, customer_name="WALK IN",
                                               customer_phone="9876500202")
        cls.rep = Employee.objects.create(business=cls.a, name="RIZWAN", phone="9876500203")

    def setUp(self):
        self.smtp = mock.patch("gstbillingapp.business_mail.smtplib.SMTP").start()
        self.addCleanup(mock.patch.stopall)

    def _conn(self):
        return self.smtp.return_value.__enter__.return_value

    def _book(self, customer=None, owed=10000.0):
        """A ledger that already shows `owed`, the way a real one adds up."""
        from .models import Book, BookLog
        book, _ = Book.objects.get_or_create(user=self.a, customer=customer or self.cust)
        if owed:
            BookLog.objects.create(parent_book=book, change_type=3, change=-owed)
        from .utils import recalculate_book_current_balance
        recalculate_book_current_balance(book)
        return book

    def _finish(self, book):
        """As the views do: settle the ledger, then the page goes back."""
        from django.core.signals import request_finished
        from .utils import recalculate_book_current_balance
        recalculate_book_current_balance(book)
        request_finished.send(sender=self.__class__)

    def _pay(self, book, amount=4000.0, active=True, change_type=0, note="Cash", by=None):
        from .models import BookLog
        with self.captureOnCommitCallbacks(execute=True):
            entry = BookLog.objects.create(parent_book=book, change_type=change_type,
                                           change=amount, description=note,
                                           is_active=active, recorded_by=by)
        self._finish(book)
        entry.refresh_from_db()
        return entry

    def _html(self):
        return self._conn().send_message.call_args.args[0].get_body(
            preferencelist=("html",)).get_content()

    # ---- when it goes ----------------------------------------------------- #
    def test_a_payment_received_mails_a_receipt(self):
        entry = self._pay(self._book(owed=10000.0), 4000.0)
        sent = self._conn().send_message.call_args.args[0]
        self.assertEqual(sent["To"], "sriram@example.com")
        self.assertEqual(sent["Subject"], "Payment received — ₹4,000.00 — GOLD MEDAL")
        self.assertIsNotNone(entry.mail_sent_at)
        self.assertFalse(entry.mail_pending)

    def test_the_receipt_shows_the_payment_coming_off_the_balance(self):
        self._pay(self._book(owed=10000.0), 4000.0)
        html = self._html()
        for bit in ("Previous balance", "10,000.00", "Payment received", "4,000.00",
                    "Total outstanding", "6,000.00", "Rupees Four Thousand Only",
                    "Dear <span style=\"font-weight:700;color:#0f172a;\">SRI RAM</span>"):
            self.assertIn(bit, html, bit)
        signoff = html[html.index("Regards,"):]
        self.assertLess(signoff.index("GOLD MEDAL"), signoff.index("SRI MANISH ENTERPRISES"))

    def test_paying_more_than_owed_shows_an_advance(self):
        self._pay(self._book(owed=1000.0), 1500.0)
        self.assertIn("500.00 in advance", self._html())

    def test_no_customer_email_means_no_receipt(self):
        entry = self._pay(self._book(customer=self.no_email))
        self._conn().send_message.assert_not_called()
        self.assertFalse(entry.mail_pending)

    def test_no_mail_set_up_means_no_receipt(self):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.a).update(smtp_password="")
        entry = self._pay(self._book())
        self._conn().send_message.assert_not_called()
        self.assertFalse(entry.mail_pending)

    # ---- staff payments --------------------------------------------------- #
    def test_a_staff_payment_waiting_for_approval_sends_nothing_yet(self):
        entry = self._pay(self._book(), active=False, by=self.rep)
        self._conn().send_message.assert_not_called()
        self.assertFalse(entry.mail_pending)

    def test_approving_it_sends_the_receipt_and_says_who_collected(self):
        from django.core.signals import request_finished
        from .syncup_messages import approve_pending_payment
        book = self._book()
        entry = self._pay(book, active=False, note="Payment (mobile)", by=self.rep)
        with self.captureOnCommitCallbacks(execute=True):
            approve_pending_payment(entry)
        request_finished.send(sender=self.__class__)
        html = self._html()
        self.assertIn("Collected by RIZWAN", html)
        self.assertNotIn("Payment (mobile)", html)          # the app's stock note says nothing

    def test_a_rejected_staff_payment_never_gets_a_receipt(self):
        from .syncup_messages import delete_booklog
        entry = self._pay(self._book(), active=False, by=self.rep)
        with self.captureOnCommitCallbacks(execute=True):
            delete_booklog(entry)
        self._conn().send_message.assert_not_called()

    # ---- what isn't a payment received ------------------------------------ #
    def test_editing_a_payment_sends_no_second_receipt(self):
        entry = self._pay(self._book())
        with self.captureOnCommitCallbacks(execute=True):
            entry.description = "Cash — corrected"
            entry.save()
        self._finish(entry.parent_book)
        self.assertEqual(self._conn().send_message.call_count, 1)

    def test_purchases_and_adjustments_send_nothing(self):
        book = self._book()
        self._pay(book, 500.0, change_type=1)               # a purchase
        self._pay(book, 50.0, change_type=3)                # an adjustment
        self._conn().send_message.assert_not_called()

    def test_an_entry_cleared_to_paid_sends_a_receipt(self):
        """The pending list's "mark as paid" — a cheque clearing, say."""
        book = self._book()
        entry = self._pay(book, 2500.0, change_type=3, note="Cheque 004512")
        self._conn().send_message.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            entry.change_type = 0
            entry.save()
        self._finish(book)
        self.assertIn("Cheque 004512", self._html())

    # ---- safety ----------------------------------------------------------- #
    def test_payments_already_on_the_books_are_never_mailed_by_the_deploy(self):
        from . import payment_mail
        from .models import BookLog
        BookLog.objects.create(parent_book=self._book(), change_type=0, change=100)
        BookLog.objects.update(mail_pending=False)          # as old rows are after the migration
        self.assertEqual(payment_mail.send_pending(), 0)
        self._conn().send_message.assert_not_called()

    def test_the_receipt_goes_once_even_if_the_cron_also_tries(self):
        from . import payment_mail
        entry = self._pay(self._book())
        self.assertIsNone(payment_mail.send_claimed(entry.id))
        self.assertEqual(self._conn().send_message.call_count, 1)

    @override_settings(CRON_KEY="k")
    def test_the_cron_sends_one_whose_reply_never_finished(self):
        from .models import BookLog
        book = self._book()
        with self.captureOnCommitCallbacks(execute=False):  # the worker died first
            entry = BookLog.objects.create(parent_book=book, change_type=0, change=300)
        self.assertTrue(BookLog.objects.get(pk=entry.pk).mail_pending)
        r = self.client.get(reverse("cron_syncup"), HTTP_X_CRON_KEY="k")
        self.assertEqual(r.json()["payment_mail"], 1)
        self.assertIsNotNone(BookLog.objects.get(pk=entry.pk).mail_sent_at)

    def test_a_failed_receipt_is_kept_on_the_entry(self):
        import smtplib
        self._conn().login.side_effect = smtplib.SMTPAuthenticationError(535, b"no")
        entry = self._pay(self._book())
        self.assertIn("refused the sign-in", entry.mail_error)
        self.assertIsNone(entry.mail_sent_at)

    def test_every_receipt_carries_the_bcc(self):
        from .models import UserProfile
        UserProfile.objects.filter(user=self.a).update(smtp_bcc="owner@example.com")
        self._pay(self._book())
        self.assertEqual(self._conn().send_message.call_args.args[0]["Bcc"], "owner@example.com")


class DeviceNoteTests(TestCase):
    """Lines passed between the screens one person is signed in on.

    Both ends talk, it rides the presence heartbeat that was already running, and it keeps
    nothing: everything older than a minute is dropped."""

    @classmethod
    def setUpTestData(cls):
        cls.a, cls.b = _businesses("ALPHA", "BETA")

    def setUp(self):
        from .views.presence import clear_note
        clear_note(self.a.id)
        clear_note(self.b.id)
        self.addCleanup(clear_note, self.a.id)
        self.addCleanup(clear_note, self.b.id)
        self.client.force_login(self.a)

    def _other_screen(self):
        from django.test import Client
        phone = Client()
        phone.force_login(self.a)
        return phone

    def _ping(self, token="laptop", client=None):
        return (client or self.client).post(reverse("presence_ping"), {"token": token}).json()

    def _say(self, text, token="laptop", client=None, **extra):
        return (client or self.client).post(
            reverse("presence_say"), {"text": text, "token": token}, **extra).json()

    # ---- both ends talk --------------------------------------------------- #
    def test_each_screen_sends_and_sees_the_reply(self):
        phone = self._other_screen()
        self._say("Bank closes at 4", "laptop")
        heard = self._ping("phone", phone)["notes"]
        self.assertEqual([n["text"] for n in heard], ["Bank closes at 4"])

        self._say("On my way", "phone", phone)                  # the reply
        back = self._ping("laptop")["notes"]
        self.assertEqual([n["text"] for n in back], ["Bank closes at 4", "On my way"])

    def test_each_line_says_which_screen_it_came_from(self):
        phone = self._other_screen()
        self._say("from the counter", "laptop")
        self._say("from the road", "phone", phone,
                  HTTP_USER_AGENT="Mozilla/5.0 (iPhone) Safari")
        lines = self._ping("laptop")["notes"]
        self.assertEqual(lines[0]["by"], "laptop")              # so a browser can take sides
        self.assertEqual(lines[1]["by"], "phone")
        self.assertIn("iPhone", lines[1]["from"])
        self.assertTrue(lines[1]["when"])

    def test_the_sender_sees_their_own_line_at_once(self):
        said = self._say("hello")
        self.assertEqual([n["text"] for n in said["notes"]], ["hello"])

    def test_each_line_carries_the_seconds_it_has_left(self):
        """Counted on the server, because that is the clock that decides. The browser only
        ticks it down between beats."""
        import time as _time
        from .views import presence
        said = self._say("tick tock")
        self.assertEqual(said["notes"][0]["left"], presence.NOTE_LIFE)
        with mock.patch.object(presence.time, "time", return_value=_time.time() + 45):
            self.assertEqual(self._ping()["notes"][0]["left"], 15)

    def test_the_countdown_never_goes_below_zero(self):
        import time as _time
        from .views import presence
        self._say("nearly gone")
        with mock.patch.object(presence.time, "time",
                               return_value=_time.time() + presence.NOTE_LIFE - 0.4):
            self.assertGreaterEqual(self._ping()["notes"][0]["left"], 0)

    # ---- it keeps nothing ------------------------------------------------- #
    def test_a_line_is_gone_after_a_minute(self):
        import time as _time
        from .views import presence
        self.assertEqual(presence.NOTE_LIFE, 60)
        self._say("old news")
        with mock.patch.object(presence.time, "time",
                               return_value=_time.time() + 61):
            self.assertEqual(self._ping()["notes"], [])

    def test_only_the_last_minute_survives_a_new_line(self):
        import time as _time
        from .views import presence
        self._say("ancient")
        later = _time.time() + 61
        with mock.patch.object(presence.time, "time", return_value=later):
            said = self._say("current")
        self.assertEqual([n["text"] for n in said["notes"]], ["current"])

    def test_a_thread_cannot_grow_without_limit(self):
        from .views import presence
        for i in range(presence.THREAD_MAX + 5):
            self._say("line %d" % i)
        self.assertEqual(len(self._ping()["notes"]), presence.THREAD_MAX)

    def test_an_empty_line_clears_the_lot(self):
        self._say("something")
        self.assertEqual(self._say("  ")["notes"], [])
        self.assertEqual(self._ping()["notes"], [])

    def test_nothing_is_written_to_the_database(self):
        """No table, no migration, no rows to clean up later."""
        from .models import ActiveDevice
        before = ActiveDevice.objects.count()
        self._say("hello")
        self.assertEqual(ActiveDevice.objects.count(), before)

    # ---- the edges -------------------------------------------------------- #
    def test_nobody_elses_screens_see_it(self):
        from django.test import Client
        self._say("mine")
        other = Client()
        other.force_login(self.b)
        self.assertEqual(other.post(reverse("presence_ping"),
                                    {"token": "x"}).json()["notes"], [])

    def test_a_long_line_is_refused_rather_than_cut(self):
        r = self.client.post(reverse("presence_say"), {"text": "x" * 500})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self._ping()["notes"], [])

    def test_signing_in_is_required(self):
        self.client.logout()
        self.assertEqual(
            self.client.post(reverse("presence_say"), {"text": "hi"}).status_code, 302)

    def test_the_navbar_carries_the_box_and_its_close_button(self):
        r = self.client.get(reverse("landing_page"))
        self.assertContains(r, 'id="notebox"')
        self.assertContains(r, 'id="note-x"')
        self.assertContains(r, reverse("presence_say"))

    def test_an_arriving_line_puts_the_panel_up_by_itself(self):
        """It is an announcement — waiting behind an icon is how a one-minute line gets
        missed. The panel opens without taking the caret out of whatever is being typed."""
        page = self.client.get(reverse("landing_page")).content.decode()
        self.assertIn("openBox(true, false)", page)      # opened, not focused
        self.assertNotIn('id="note-dot"', page)          # nothing left to click first


class ConsoleNavTests(TestCase):
    """The console header. It has grown to seven sections, and the last one added is the
    one that falls off the end — so the links are checked, not assumed."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="navop", full_name="Nav Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()

    def setUp(self):
        self.client.post(reverse("console_login"),
                         {"username": "navop", "password": "Cons0le!pass9"})

    def test_every_section_is_reachable_from_the_header(self):
        r = self.client.get(reverse("console_businesses"))
        for name in ("console_businesses", "console_customers", "console_employees",
                     "console_data", "console_notice", "console_admins", "console_syncup"):
            self.assertContains(r, 'href="%s"' % reverse(name), msg_prefix=name)

    def test_the_account_links_live_behind_the_avatar(self):
        """They were costing two sections' worth of bar spelled out."""
        r = self.client.get(reverse("console_businesses"))
        self.assertContains(r, "acct-menu")
        self.assertContains(r, 'href="%s"' % reverse("console_change_password"))
        self.assertContains(r, 'href="%s"' % reverse("console_logout"))
        self.assertContains(r, "NAV OP")

    def test_the_current_section_is_marked(self):
        r = self.client.get(reverse("console_notice"))
        self.assertContains(r, '#i-bell"/></svg> Notice</a>')
        self.assertContains(r, 'class="on"')


class ConsoleDataTests(TestCase):
    """The Data screens: every table, every row, and the rails around editing them."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin, SyncUpSettings
        cls.admin = PlatformAdmin(username="dataop", full_name="Data Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.a, = _businesses("ALPHA")
        cls.cust = Customer.objects.create(user=cls.a, customer_name="KMR",
                                           customer_phone="9876543210", is_mobile_user=True)
        cfg = SyncUpSettings.load()
        cfg.partner_key = "secret-partner-key-xyz"
        cfg.save()

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.client.post(reverse("console_login"),
                         {"username": "dataop", "password": "Cons0le!pass9"})

    # ---- getting there -------------------------------------------------- #
    def test_one_screen_lists_every_table_in_its_picker(self):
        r = self.client.get(reverse("console_data"))
        for name in ("Customer", "Invoice", "AppUser", "SyncUpSettings", "User"):
            self.assertContains(r, ">%s (" % name)          # an option in the dropdown
        self.assertContains(r, "live database")

    def test_it_opens_on_a_table_without_being_asked(self):
        r = self.client.get(reverse("console_data"))
        self.assertContains(r, "KMR")                       # rows, not an empty prompt

    def test_every_column_is_shown_not_a_summary(self):
        r = self.client.get(reverse("console_data"), {"t": "gstbillingapp.customer"})
        for column in ("customer_name", "customer_phone", "customer_gst", "credit_limit",
                       "customer_place", "collection_day"):
            self.assertContains(r, column)

    def test_a_table_that_does_not_exist_is_not_found(self):
        for label in ("gstbillingapp.nosuch", "django_session", "auth.permission"):
            self.assertEqual(self.client.get(
                reverse("console_data"), {"t": label}).status_code, 404, label)

    def test_the_console_login_is_required(self):
        self.client.get(reverse("console_logout"))
        for url in (reverse("console_data"),
                    reverse("console_data_row", args=["gstbillingapp.customer", self.cust.pk])):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn("/console/login", r["Location"])

    # ---- reading --------------------------------------------------------- #
    def test_rows_can_be_filtered_in_any_column_or_in_one(self):
        Customer.objects.create(user=self.a, customer_name="ZZTOP", customer_phone="9876500071")
        url = reverse("console_data")
        r = self.client.get(url, {"t": "gstbillingapp.customer", "q": "ZZTOP"})
        self.assertContains(r, "ZZTOP")
        self.assertNotContains(r, ">KMR<")
        r = self.client.get(url, {"t": "gstbillingapp.customer", "f_customer_name": "KMR"})
        self.assertContains(r, "KMR")
        self.assertNotContains(r, "ZZTOP")
        r = self.client.get(url, {"t": "gstbillingapp.customer", "f_user": self.a.id})
        self.assertContains(r, "KMR")

    def test_a_foreign_key_filters_on_the_words_behind_it(self):
        """A book log shows its book as the customer's name, because a Book has no words of
        its own. Typing part of that name has to reach through two tables, or the filter
        looks broken — which is exactly what it did."""
        from .models import Book, BookLog
        book = Book.objects.create(user=self.a, customer=self.cust)
        other = Customer.objects.create(user=self.a, customer_name="AMBAL TRADERS",
                                        customer_phone="9876500061")
        now = timezone.now()
        BookLog.objects.create(parent_book=book, change=10, change_type=1, date=now)
        BookLog.objects.create(parent_book=Book.objects.create(user=self.a, customer=other),
                               change=20, change_type=1, date=now)
        url = reverse("console_data")
        r = self.client.get(url, {"t": "gstbillingapp.booklog", "f_parent_book": "ambal"})
        self.assertContains(r, "AMBAL TRADERS")
        self.assertNotContains(r, ">KMR<")
        r = self.client.get(url, {"t": "gstbillingapp.booklog", "f_parent_book": book.pk})
        self.assertContains(r, "KMR")               # an id still works
        r = self.client.get(url, {"t": "gstbillingapp.booklog", "q": "ambal"})
        self.assertContains(r, "AMBAL TRADERS")     # and so does the any-column box

    def test_part_of_a_number_or_a_date_matches(self):
        from .models import Book, BookLog
        book = Book.objects.create(user=self.a, customer=self.cust)
        BookLog.objects.create(parent_book=book, change=-275.5, change_type=1,
                               date=timezone.now())
        url = reverse("console_data")
        r = self.client.get(url, {"t": "gstbillingapp.booklog", "f_change": "275"})
        self.assertContains(r, "275")
        r = self.client.get(url, {"t": "gstbillingapp.booklog", "f_change": "<-100"})
        self.assertContains(r, "275")               # a comparison, not just equality
        r = self.client.get(url, {"t": "gstbillingapp.booklog", "f_change": ">0"})
        self.assertNotContains(r, "275")

    def test_a_boolean_takes_a_word_not_just_a_digit(self):
        url = reverse("console_data")
        for value in ("yes", "true", "1"):
            r = self.client.get(url, {"t": "gstbillingapp.customer", "f_is_mobile_user": value})
            self.assertContains(r, "KMR", msg_prefix=value)
        for value in ("no", "false", "0"):
            r = self.client.get(url, {"t": "gstbillingapp.customer", "f_is_mobile_user": value})
            self.assertNotContains(r, ">KMR<", msg_prefix=value)

    def test_every_column_of_every_table_can_be_filtered(self):
        """The sweep: each column of each table, with a word, a number and a date. Any
        combination that can't build valid SQL shows up here rather than on a live page."""
        from . import dbviewer
        for model in dbviewer.all_models():
            label = dbviewer.label_of(model)
            for field in dbviewer.fields_of(model):
                if dbviewer.is_secret(field):
                    continue
                for value in ("ambal", "27", "2026-09", ">5"):
                    rows, typed, filtered = dbviewer.apply_filters(
                        model, model._default_manager.all(), {"f_" + field.name: value})
                    where = "%s.%s = %s" % (label, field.name, value)
                    self.assertTrue(filtered, where)
                    # The bug this guards: a filter the page accepted and then quietly
                    # dropped, leaving every row on screen.
                    self.assertTrue(rows.query.where.children, where)
                    list(rows[:1])                  # runs the SQL
            for value in ("ambal", "27"):
                rows, _typed, _f = dbviewer.apply_filters(
                    model, model._default_manager.all(), {"q": value})
                list(rows[:1])

    def test_a_filter_the_column_cannot_hold_is_ignored_not_fatal(self):
        r = self.client.get(reverse("console_data"),
                            {"t": "gstbillingapp.customer", "f_credit_limit": "not a number"})
        self.assertEqual(r.status_code, 200)

    def test_a_secret_is_never_printed(self):
        r = self.client.get(reverse("console_data"), {"t": "gstbillingapp.syncupsettings"})
        self.assertNotContains(r, "secret-partner-key-xyz")
        from .models import SyncUpSettings
        row = SyncUpSettings.load()
        r = self.client.get(reverse("console_data_row",
                                    args=["gstbillingapp.syncupsettings", row.pk]))
        self.assertNotContains(r, "secret-partner-key-xyz")
        self.assertNotContains(r, 'name="partner_key"')

    def test_a_password_hash_is_never_printed(self):
        r = self.client.get(reverse("console_data_row", args=["auth.user", self.a.pk]))
        self.assertNotContains(r, self.a.password[:20])
        self.assertNotContains(r, 'name="password"')

    # ---- writing --------------------------------------------------------- #
    def test_editing_a_row_saves_it(self):
        r = self.client.post(
            reverse("console_data_row", args=["gstbillingapp.customer", self.cust.pk]),
            {"user": self.a.id, "customer_name": "KMR AND SONS",
             "customer_phone": "9876543210", "is_mobile_user": "on",
             "collection_day": self.cust.collection_day,
             "mobile_token_version": self.cust.mobile_token_version}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.cust.refresh_from_db()
        self.assertEqual(self.cust.customer_name, "KMR AND SONS")

    def test_a_secret_cannot_be_written_from_here(self):
        from .models import SyncUpSettings
        row = SyncUpSettings.load()
        self.client.post(reverse("console_data_row", args=["gstbillingapp.syncupsettings", row.pk]),
                         {"partner_key": "overwritten", "timeout": "10"})
        row.refresh_from_db()
        self.assertEqual(row.partner_key, "secret-partner-key-xyz")

    def test_the_model_rules_still_apply(self):
        """No special path to the database: a bad mobile is refused here too."""
        r = self.client.post(
            reverse("console_data_row", args=["gstbillingapp.appuser",
                                              _person_of(self.cust).pk]),
            {"mobile": "12345", "name": "KMR", "login_status": "none", "token_version": "1"})
        self.assertEqual(r.status_code, 200)                 # redisplayed, not saved
        self.assertEqual(_person_of(self.cust).mobile, "9876543210")

    def test_adding_a_row(self):
        self.client.post(reverse("console_data_add", args=["gstbillingapp.customer"]),
                         {"user": self.a.id, "customer_name": "NEW SHOP",
                          "customer_phone": "9876500072", "collection_day": "0",
                          "mobile_token_version": "1"})
        self.assertTrue(Customer.objects.filter(customer_name="NEW SHOP").exists())

    # ---- deleting -------------------------------------------------------- #
    def test_deleting_needs_the_row_id_typed(self):
        r = self.client.post(
            reverse("console_data_delete", args=["gstbillingapp.customer", self.cust.pk]),
            {"confirm": "yes"})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Customer.objects.filter(pk=self.cust.pk).exists())

    def test_deleting_with_the_row_id_removes_it(self):
        self.client.post(
            reverse("console_data_delete", args=["gstbillingapp.customer", self.cust.pk]),
            {"confirm": str(self.cust.pk)})
        self.assertFalse(Customer.objects.filter(pk=self.cust.pk).exists())

    def test_the_row_page_says_what_would_go_with_it(self):
        from .models import Book
        Book.objects.create(customer=self.cust, user=self.a)
        r = self.client.get(reverse("console_data_row",
                                    args=["gstbillingapp.customer", self.cust.pk]))
        self.assertContains(r, "point at nobody afterwards")     # Book.customer is SET_NULL

    def test_you_cannot_delete_the_login_you_are_using(self):
        from .models import PlatformAdmin
        self.client.post(reverse("console_data_delete",
                                 args=["gstbillingapp.platformadmin", self.admin.pk]),
                         {"confirm": str(self.admin.pk)})
        self.assertTrue(PlatformAdmin.objects.filter(pk=self.admin.pk).exists())

    def test_a_delete_cannot_be_done_with_a_get(self):
        r = self.client.get(reverse("console_data_delete",
                                    args=["gstbillingapp.customer", self.cust.pk]))
        self.assertEqual(r.status_code, 405)
        self.assertTrue(Customer.objects.filter(pk=self.cust.pk).exists())


class ConsolePeopleTests(TestCase):
    """The console: people, their login, and the rows a number can't speak for."""

    @classmethod
    def setUpTestData(cls):
        from .models import PlatformAdmin
        cls.admin = PlatformAdmin(username="peopleop", full_name="People Op")
        cls.admin.set_password("Cons0le!pass9")
        cls.admin.save()
        cls.a, cls.b = _businesses("ALPHA", "BETA")
        cls.ca = Customer.objects.create(user=cls.a, customer_name="KMR",
                                         customer_phone="9876543210", is_mobile_user=True)
        cls.cb = Customer.objects.create(user=cls.b, customer_name="KMR TRADERS",
                                         customer_phone="9876543210", is_mobile_user=True)
        cls.emp = Employee.objects.create(business=cls.a, name="RIZWAN", phone="9876500004")

    def setUp(self):
        _syncup_on()
        self.client.post(reverse("console_login"),
                         {"username": "peopleop", "password": "Cons0le!pass9"})

    def test_the_customers_screen_lists_people_not_rows(self):
        r = self.client.get(reverse("console_customers"))
        self.assertContains(r, "KMR")
        self.assertContains(r, "9876543210")
        self.assertContains(r, "ALPHA, BETA")            # one person, both businesses
        self.assertNotContains(r, "RIZWAN")              # staff live on their own screen

    def test_the_employees_screen_lists_staff(self):
        r = self.client.get(reverse("console_employees"))
        self.assertContains(r, "RIZWAN")
        self.assertNotContains(r, "KMR TRADERS")

    def test_the_person_page_shows_every_ledger(self):
        person = _person_of(self.ca)
        r = self.client.get(reverse("console_person", args=[person.id]))
        for bit in ("KMR", "ALPHA", "BETA", "App login"):
            self.assertContains(r, bit)

    def test_the_problems_page_shows_what_a_number_cannot_answer(self):
        Customer.objects.create(user=self.a, customer_name="LANDLINE",
                                customer_phone="0424-2412345", is_mobile_user=True)
        r = self.client.get(reverse("console_problems"))
        self.assertContains(r, "LANDLINE")
        self.assertContains(r, "Not a 10-digit Indian mobile")
        self.assertContains(r, "9876543210")             # the join, listed but not a fault

    def test_a_shared_number_shows_what_each_business_calls_them(self):
        """A number in three businesses is only readable with the three shop names beside it:
        the same number under three spellings is how you tell a real join from a typo."""
        r = self.client.get(reverse("console_problems"))
        self.assertContains(r, "KMR TRADERS")                # BETA's name for them
        self.assertContains(r, "ALPHA")
        self.assertContains(r, "BETA")

    def test_one_name_everywhere_is_said_once(self):
        Customer.objects.create(user=self.b, customer_name="SAME SHOP",
                                customer_phone="9876500077", is_mobile_user=True)
        Customer.objects.create(user=self.a, customer_name="SAME SHOP",
                                customer_phone="9876500077", is_mobile_user=True)
        r = self.client.get(reverse("console_problems"))
        self.assertContains(r, "the same name everywhere")

    def test_the_console_needs_a_console_login(self):
        self.client.get(reverse("console_logout"))
        for url in (reverse("console_customers"), reverse("console_employees"),
                    reverse("console_customer_rows"), reverse("console_problems")):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, url)
            self.assertIn("/console/login", r["Location"])


class LedgerSheetTests(TestCase):
    """The ledger as a spreadsheet: edit cells, add rows, one Save that is all-or-nothing."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("sheetowner", password="pw12345!")
        cls.other = User.objects.create_user("sheetother", password="pw12345!")
        cls.cust = Customer.objects.create(user=cls.owner, customer_name="Ambal Stores")
        cls.book = Book.objects.create(user=cls.owner, customer=cls.cust, current_balance=-700)
        cls.buy = BookLog.objects.create(parent_book=cls.book, change_type=1, change=1000,
                                         description="Opening", date=timezone.now() - timedelta(days=5))
        cls.paid = BookLog.objects.create(parent_book=cls.book, change_type=0, change=300,
                                          description="Cash", date=timezone.now() - timedelta(days=2))
        cls.inv = Invoice.objects.create(user=cls.owner, invoice_number=41, invoice_date=date.today(),
                                         invoice_customer=cls.cust, invoice_json="{}")
        cls.from_invoice = BookLog.objects.create(parent_book=cls.book, change_type=1, change=250,
                                                  associated_invoice=cls.inv,
                                                  description="Purchase - Auto Deduct")
        emp = Employee.objects.create(business=cls.owner, name="Field Rep", email="rep@sheet.local")
        cls.waiting = BookLog.objects.create(parent_book=cls.book, change_type=0, change=90,
                                             recorded_by=emp, is_active=False)

    def setUp(self):
        self.client.force_login(self.owner)

    def save(self, rows, book=None):
        return self.client.post(reverse("book_logs_sheet_save", args=[(book or self.book).id]),
                                json.dumps({"rows": rows}), content_type="application/json")

    def test_ledger_page_has_the_spreadsheet_button(self):
        from .models import UserProfile
        UserProfile.objects.get_or_create(user=self.owner)
        r = self.client.get(reverse("book_logs", args=[self.book.id]))
        self.assertContains(r, reverse("book_logs_sheet", args=[self.book.id]))
        self.assertContains(r, "Spreadsheet")
        # date range filter + the period print header need each row's type/active/amount
        self.assertContains(r, "dateRange: { col: 0 }")
        self.assertContains(r, "printTotalCol: 2")
        self.assertContains(r, 'data-type="0" data-active="1" data-change="300.0"')
        self.assertContains(r, "var allRows = true;")
        r = self.client.get(reverse("book_logs", args=[self.book.id]), {"filter": "paid"})
        self.assertContains(r, "var allRows = false;")

    def test_sheet_lists_every_entry_and_locks_invoice_and_waiting_rows(self):
        r = self.client.get(reverse("book_logs_sheet", args=[self.book.id]))
        self.assertEqual(r.status_code, 200)
        rows = {x["id"]: x for x in r.context["rows"]}
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[self.buy.id]["locked"], "")
        self.assertEqual(rows[self.buy.id]["type"], "Purchased Items")
        self.assertEqual(rows[self.from_invoice.id]["locked"], "Invoice 41")
        self.assertEqual(rows[self.waiting.id]["locked"], "Waiting approval")
        self.assertFalse(rows[self.waiting.id]["active"])     # left out of the type totals
        self.assertTrue(rows[self.buy.id]["active"])
        self.assertContains(r, 'id="sheet-sums"')
        self.assertContains(r, 'id="sheet-q"')                            # search box
        self.assertContains(r, '<option value="Returned Items">Returned Items</option>', html=True)
        self.assertContains(r, 'id="sheet-rows"')

    def test_another_business_cannot_open_or_save(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("book_logs_sheet", args=[self.book.id])).status_code, 404)
        self.assertEqual(self.save([]).status_code, 404)

    def test_edit_and_add_in_one_save(self):
        day = (timezone.localtime() - timedelta(days=1)).strftime("%Y-%m-%d")
        r = self.save([
            {"key": str(self.paid.id), "id": self.paid.id, "date": day, "type": "Paid",
             "amount": 400, "description": "Cash (corrected)"},
            {"key": "n1", "id": None, "date": day, "type": "Purchased Items",
             "amount": 150.4, "description": "Cement"},
        ])
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["saved"], 2)
        self.paid.refresh_from_db()
        self.assertEqual(self.paid.change, 400)
        self.assertEqual(self.paid.description, "Cash (corrected)")
        self.assertEqual(timezone.localtime(self.paid.date).strftime("%Y-%m-%d"), day)
        new = BookLog.objects.get(parent_book=self.book, description="Cement")
        self.assertEqual(new.change, -150)          # purchases are stored negative, whole rupees
        self.book.refresh_from_db()
        # -1000 + 400 - 250 (invoice) - 150 = -1000; the waiting payment doesn't count
        self.assertEqual(self.book.current_balance, -1000)
        self.assertEqual(data["balance"], -1000)
        self.assertEqual(len(data["rows"]), 5)

    def test_a_bad_row_saves_nothing(self):
        r = self.save([
            {"key": str(self.paid.id), "id": self.paid.id, "date": "2026-12-01", "type": "Paid",
             "amount": 999, "description": ""},
            {"key": "n2", "id": None, "date": "not a date", "type": "Paid", "amount": 0},
        ])
        self.assertEqual(r.status_code, 400)
        self.assertIn("n2", r.json()["errors"])
        self.assertIn("date", r.json()["errors"]["n2"])
        self.assertIn("amount", r.json()["errors"]["n2"])
        self.paid.refresh_from_db()
        self.assertEqual(self.paid.change, 300)
        self.assertEqual(BookLog.objects.filter(parent_book=self.book).count(), 4)

    def test_locked_rows_cannot_be_changed(self):
        for entry in (self.from_invoice, self.waiting):
            r = self.save([{"key": str(entry.id), "id": entry.id, "date": "2026-12-01",
                            "type": "Paid", "amount": 5, "description": "x"}])
            self.assertEqual(r.status_code, 400)
        self.from_invoice.refresh_from_db()
        self.waiting.refresh_from_db()
        self.assertEqual(self.from_invoice.change, -250)
        self.assertFalse(self.waiting.is_active)

    def test_delete_and_edit_in_one_save(self):
        r = self.save([
            {"key": str(self.paid.id), "id": self.paid.id, "delete": True},
            {"key": str(self.buy.id), "id": self.buy.id, "date": timezone.localtime(self.buy.date).strftime("%Y-%m-%d"),
             "type": "Purchased Items", "amount": 800, "description": "Opening"},
        ])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["deleted"], 1)
        self.assertEqual(r.json()["saved"], 1)
        self.assertFalse(BookLog.objects.filter(id=self.paid.id).exists())
        self.book.refresh_from_db()
        self.assertEqual(self.book.current_balance, -1050)     # -800 - 250 (invoice)

    def test_locked_rows_cannot_be_deleted(self):
        for entry in (self.from_invoice, self.waiting):
            r = self.save([{"key": str(entry.id), "id": entry.id, "delete": True}])
            self.assertEqual(r.status_code, 400)
            self.assertTrue(BookLog.objects.filter(id=entry.id).exists())

    def test_a_bad_row_keeps_the_delete_from_happening(self):
        r = self.save([
            {"key": str(self.paid.id), "id": self.paid.id, "delete": True},
            {"key": "n5", "id": None, "date": "", "type": "Paid", "amount": 10},
        ])
        self.assertEqual(r.status_code, 400)
        self.assertTrue(BookLog.objects.filter(id=self.paid.id).exists())

    def test_page_uses_the_shared_sheet(self):
        r = self.client.get(reverse("book_logs_sheet", args=[self.book.id]))
        self.assertTemplateUsed(r, "sheets/ledger_sheet.html")
        self.assertContains(r, reverse("book_logs_sheet_save", args=[self.book.id]))
        self.assertContains(r, "Back to ledger")

    def test_an_entry_from_another_book_is_refused(self):
        cust2 = Customer.objects.create(user=self.other, customer_name="Elsewhere")
        book2 = Book.objects.create(user=self.other, customer=cust2)
        theirs = BookLog.objects.create(parent_book=book2, change_type=0, change=10)
        r = self.save([{"key": "x", "id": theirs.id, "date": "2026-12-01", "type": "Paid",
                        "amount": 99999, "description": ""}])
        self.assertEqual(r.status_code, 400)
        theirs.refresh_from_db()
        self.assertEqual(theirs.change, 10)


class VendorSheetTests(TestCase):
    """The vendor purchase log as the same spreadsheet: paise kept, category and
    reference required, purchases stored negative."""

    @classmethod
    def setUpTestData(cls):
        from .models import VendorPurchase, PurchaseLog, UserProfile
        cls.owner = User.objects.create_user("vsheetowner", password="pw12345!")
        cls.other = User.objects.create_user("vsheetother", password="pw12345!")
        UserProfile.objects.get_or_create(user=cls.owner)
        cls.vendor = VendorPurchase.objects.create(user=cls.owner, vendor_name="GM Associate")
        cls.buy = PurchaseLog.objects.create(user=cls.owner, vendor=cls.vendor, change_type=1, change=-1000.50,
                                             category="SS", reference="GM001",
                                             date=timezone.now() - timedelta(days=3))
        cls.paid = PurchaseLog.objects.create(user=cls.owner, vendor=cls.vendor, change_type=0, change=400,
                                              category="SS", reference="CASH",
                                              date=timezone.now() - timedelta(days=1))

    def setUp(self):
        self.client.force_login(self.owner)

    def save(self, rows):
        return self.client.post(reverse("purchases_vendor_sheet_save", args=[self.vendor.id]),
                                json.dumps({"rows": rows}), content_type="application/json")

    def test_vendor_logs_page_has_the_spreadsheet_button(self):
        r = self.client.get(reverse("purchases_vendor_logs", args=[self.vendor.id]))
        self.assertContains(r, reverse("purchases_vendor_sheet", args=[self.vendor.id]))
        # date range filter + the period print header
        self.assertContains(r, "dateRange: { col: 0 }")
        self.assertContains(r, "printTotalCol: 2")
        self.assertContains(r, 'data-type="0" data-change="400.0"')
        self.assertContains(r, "var allRows = true;")
        r = self.client.get(reverse("purchases_vendor_logs", args=[self.vendor.id]), {"filter": "paid"})
        self.assertContains(r, "var allRows = false;")

    def test_sheet_shows_the_vendor_entries(self):
        r = self.client.get(reverse("purchases_vendor_sheet", args=[self.vendor.id]))
        self.assertEqual(r.status_code, 200)
        rows = {x["id"]: x for x in r.context["rows"]}
        self.assertEqual(rows[self.buy.id]["type"], "Purchase")
        self.assertEqual(rows[self.buy.id]["reference"], "GM001")
        self.assertEqual(r.context["balance"], 600.5)
        self.assertContains(r, "Back to vendor logs")
        self.assertContains(r, '<option value="Others">Others</option>', html=True)

    def test_add_edit_delete_in_one_save(self):
        from .models import PurchaseLog
        day = timezone.localtime().strftime("%Y-%m-%d")
        r = self.save([
            {"key": "n1", "id": None, "date": day, "type": "Purchase", "amount": 250.75,
             "category": "rods", "reference": "gm002"},
            {"key": str(self.paid.id), "id": self.paid.id, "date": day, "type": "Paid", "amount": 500,
             "category": "SS", "reference": "CASH"},
            {"key": str(self.buy.id), "id": self.buy.id, "delete": True},
        ])
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertEqual((data["saved"], data["deleted"]), (2, 1))
        new = PurchaseLog.objects.get(vendor=self.vendor, reference="GM002")
        self.assertEqual(new.change, -250.75)          # stored negative, paise kept
        self.assertEqual(new.category, "RODS")
        self.assertEqual(new.user, self.owner)
        self.assertFalse(PurchaseLog.objects.filter(id=self.buy.id).exists())
        self.assertEqual(data["balance"], 250.75 - 500)   # now paid more than bought

    def test_category_and_reference_are_required(self):
        r = self.save([{"key": "n1", "id": None, "date": "2026-12-01", "type": "Paid",
                        "amount": 10, "category": "", "reference": ""}])
        self.assertEqual(r.status_code, 400)
        self.assertIn("category", r.json()["errors"]["n1"])
        self.assertIn("reference", r.json()["errors"]["n1"])

    def test_another_business_cannot_open_or_touch_it(self):
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("purchases_vendor_sheet", args=[self.vendor.id])).status_code, 404)
        self.assertEqual(self.save([{"key": "x", "id": self.buy.id, "delete": True}]).status_code, 404)


class DateFilterTests(TestCase):
    """The Custom date filter on the list pages: either date may be left empty."""

    @classmethod
    def setUpTestData(cls):
        from .models import UserProfile
        cls.owner = User.objects.create_user("datefilt", password="pw12345!")
        UserProfile.objects.get_or_create(user=cls.owner)
        cust = Customer.objects.create(user=cls.owner, customer_name="Ambal")
        book = Book.objects.create(user=cls.owner, customer=cust)
        tz = timezone.get_current_timezone()
        for d, desc in ((datetime.datetime(2025, 6, 27, 10), "old"),
                        (datetime.datetime(2026, 4, 14, 0, 30), "start-day"),
                        (datetime.datetime(2026, 8, 1, 10), "new")):
            BookLog.objects.create(parent_book=book, change_type=1, change=100,
                                   description=desc, date=timezone.make_aware(d, tz))

    def setUp(self):
        self.client.force_login(self.owner)

    def shown(self, **params):
        from .utils import filter_by_date
        qs = BookLog.objects.filter(parent_book__user=self.owner)
        return set(filter_by_date(qs, 'date__date', 'custom', params.get('start', ''),
                                  params.get('end', '')).values_list('description', flat=True))

    def test_from_date_alone_filters(self):
        # The reported bug: From 14-04-2026 with no To date showed 2025 rows.
        self.assertEqual(self.shown(start='2026-04-14'), {"start-day", "new"})

    def test_to_date_alone_filters(self):
        self.assertEqual(self.shown(end='2026-04-14'), {"old", "start-day"})

    def test_both_dates_and_a_bad_date(self):
        self.assertEqual(self.shown(start='2026-04-14', end='2026-04-14'), {"start-day"})
        self.assertEqual(self.shown(start='not-a-date'), {"old", "start-day", "new"})

    def test_all_book_details_page_uses_it(self):
        r = self.client.get(reverse("book_logs_full"), {"date_filter": "custom",
                                                       "start_date": "2026-04-14", "end_date": ""})
        self.assertEqual(r.status_code, 200)
        self.assertEqual({e.description for e in r.context["page_obj"]}, {"start-day", "new"})
        self.assertEqual(r.context["total_count"], 2)
        self.assertEqual(r.context["total_purchased"], 200)     # the cards follow the filter

    def test_today_is_the_india_day(self):
        from .utils import filter_by_date
        # 00:30 IST on 14 Apr is still 13 Apr in UTC; "today" must be the IST day.
        with mock.patch("django.utils.timezone.now",
                        return_value=timezone.make_aware(datetime.datetime(2026, 4, 14, 0, 45),
                                                         timezone.get_current_timezone())):
            qs = BookLog.objects.filter(parent_book__user=self.owner)
            got = set(filter_by_date(qs, 'date__date', 'today').values_list('description', flat=True))
        self.assertEqual(got, {"start-day"})
