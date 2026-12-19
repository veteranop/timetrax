import types
from datetime import date, datetime
from decimal import Decimal
from unittest import mock
from django.utils import timezone

from django.test import TestCase, override_settings

from . import billing
from .models import Client, Invoice, Item, User, WorkNote


class _SO(dict):
    """Stand-in for a Stripe object: dict-like AND attribute access, like the real one."""
    __getattr__ = dict.get


def _fake_stripe(existing_by_email=None, sub_customer=None):
    """A stripe module stub. Records calls and returns SO objects. Optionally seeds
    existing customers (by email) and a subscription's customer for dedup tests."""
    fake = types.SimpleNamespace(
        api_key=None, items=[], invoice_kwargs=None, modified=[], created=[],
    )
    existing_by_email = existing_by_email or {}

    def _cust_create(**kw):
        fake.created.append(kw)
        return _SO(id="cus_TEST")

    def _cust_modify(cid, **kw):
        fake.modified.append((cid, kw))
        return _SO(id=cid, **kw)

    def _cust_list(email=None, limit=None):
        cid = existing_by_email.get(email)
        return _SO(data=[_SO(id=cid)] if cid else [])

    def _sub_retrieve(sid):
        return _SO(customer=sub_customer)

    def _invoice(**kw):
        fake.invoice_kwargs = kw
        return _SO(id="in_TEST", hosted_invoice_url="")

    def _item(**kw):
        fake.items.append(kw)
        return _SO(id=f"ii_{len(fake.items)}")

    fake.Customer = types.SimpleNamespace(create=_cust_create, modify=_cust_modify, list=_cust_list)
    fake.Subscription = types.SimpleNamespace(retrieve=_sub_retrieve)
    fake.Invoice = types.SimpleNamespace(create=_invoice)
    fake.InvoiceItem = types.SimpleNamespace(create=_item)
    return fake


@override_settings(STRIPE_SECRET_KEY="sk_test_fake", INVOICE_DAYS_UNTIL_DUE=14)
class BillingFlowTests(TestCase):
    def setUp(self):
        self.mark = User.objects.create_user("mark", password="x", role=User.Role.OPERATOR)
        self.hourly = Client.objects.create(
            name="Drop-in Radio", billing_mode=Client.BillingMode.HOURLY,
            hourly_rate=Decimal("125.00"),
        )
        self.retainer = Client.objects.create(
            name="Ascend", billing_mode=Client.BillingMode.CONTRACT,
        )
        item = Item.objects.create(title="Fix stream", client=self.hourly, priority="M")
        for h in ("4.00", "3.25", "10.00"):
            WorkNote.objects.create(item=item, author=self.mark, body="work", hours=Decimal(h))
        self.start, self.end = date(2026, 7, 1), date(2026, 7, 31)
        # WorkNote.created_at is auto_now_add, so the notes above land on "today" and
        # fall outside the July-2026 billing period for any clock after July 2026 —
        # these tests used to pass only while the calendar happened to say July.
        # Backdate them into the period explicitly (auto_now_add ignores values on
        # create, so update() is the way in).
        WorkNote.objects.update(
            created_at=timezone.make_aware(datetime(2026, 7, 15, 12, 0))
        )

    def test_creates_draft_invoice_and_marks_hours(self):
        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            inv = billing.create_draft_invoice(self.hourly, self.start, self.end, user=self.mark)

        # 17.25h × $125 = $2156.25
        self.assertEqual(inv.total_hours, Decimal("17.25"))
        self.assertEqual(inv.amount, Decimal("2156.25"))
        self.assertEqual(inv.status, Invoice.Status.DRAFT)
        self.assertEqual(inv.stripe_invoice_id, "in_TEST")
        # created as a DRAFT the operator reviews, sent via invoice email
        self.assertIs(fake.invoice_kwargs["auto_advance"], False)
        self.assertEqual(fake.invoice_kwargs["collection_method"], "send_invoice")
        # line items are integer cents and sum to the total
        self.assertTrue(all(isinstance(i["amount"], int) for i in fake.items))
        self.assertEqual(sum(i["amount"] for i in fake.items), 215625)
        # customer id cached on the client
        self.hourly.refresh_from_db()
        self.assertEqual(self.hourly.stripe_customer_id, "cus_TEST")
        # all three worknotes stamped invoiced
        self.assertEqual(WorkNote.objects.filter(invoice=inv).count(), 3)

    def test_no_double_billing(self):
        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            billing.create_draft_invoice(self.hourly, self.start, self.end, user=self.mark)
            with self.assertRaisesMessage(billing.BillingError, "No unbilled hours"):
                billing.create_draft_invoice(self.hourly, self.start, self.end, user=self.mark)

    def test_retainer_client_rejected(self):
        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            with self.assertRaises(billing.BillingError):
                billing.create_draft_invoice(self.retainer, self.start, self.end, user=self.mark)

    def test_missing_key_is_friendly_error(self):
        with override_settings(STRIPE_SECRET_KEY=""):
            with self.assertRaisesMessage(billing.BillingError, "No Stripe key configured"):
                billing.create_draft_invoice(self.hourly, self.start, self.end, user=self.mark)

    def test_subscription_client_listed_but_exempt(self):
        # Ascend is on a Stripe subscription: shown for reference, never hourly-billed.
        self.retainer.stripe_subscription_id = "sub_ABC"
        self.retainer.save()
        item = Item.objects.create(title="Monthly check", client=self.retainer, priority="L")
        WorkNote.objects.create(item=item, author=self.mark, body="patching", hours=Decimal("2.00"))

        self.client.force_login(self.mark)
        resp = self.client.get("/billing/", {"year": 2026, "month": 7})
        self.assertContains(resp, "On subscription")
        self.assertContains(resp, "Ascend")           # listed for reference
        self.assertContains(resp, "sub_ABC")          # subscription id surfaced + linked

        # …and it's still exempt from an actual billing run.
        with mock.patch.object(billing, "stripe", _fake_stripe()):
            with self.assertRaises(billing.BillingError):
                billing.create_draft_invoice(self.retainer, self.start, self.end, user=self.mark)


@override_settings(STRIPE_SECRET_KEY="sk_test_fake")
class ClientStripeSyncTests(TestCase):
    """TimeTrax is master → Stripe. Sync bonds clients dedup-safely."""

    def setUp(self):
        self.c = Client.objects.create(name="New Co", billing_mode=Client.BillingMode.HOURLY,
                                       hourly_rate=Decimal("100"))

    def test_creates_customer_when_none_exists(self):
        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            action = billing.sync_client_to_stripe(self.c)
        self.assertEqual(action, "created")
        self.c.refresh_from_db()
        self.assertEqual(self.c.stripe_customer_id, "cus_TEST")
        self.assertEqual(len(fake.created), 1)

    def test_updates_when_already_linked(self):
        self.c.stripe_customer_id = "cus_EXISTING"
        self.c.save()
        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            action = billing.sync_client_to_stripe(self.c)
        self.assertEqual(action, "updated")
        self.assertEqual(fake.modified[0][0], "cus_EXISTING")  # pushed to the same customer
        self.assertEqual(fake.created, [])                     # no duplicate created

    def test_adopts_subscription_customer_no_duplicate(self):
        # Ascend case: has a subscription already → reuse ITS customer, don't create one.
        self.c.stripe_subscription_id = "sub_ABC"
        self.c.save()
        fake = _fake_stripe(sub_customer="cus_FROM_SUB")
        with mock.patch.object(billing, "stripe", fake):
            action = billing.sync_client_to_stripe(self.c)
        self.assertEqual(action, "linked via subscription")
        self.c.refresh_from_db()
        self.assertEqual(self.c.stripe_customer_id, "cus_FROM_SUB")
        self.assertEqual(fake.created, [])

    def test_dedups_by_email(self):
        self.c.contact_email = "hi@newco.com"
        self.c.save()
        fake = _fake_stripe(existing_by_email={"hi@newco.com": "cus_BYEMAIL"})
        with mock.patch.object(billing, "stripe", fake):
            action = billing.sync_client_to_stripe(self.c)
        self.assertEqual(action, "linked by email")
        self.c.refresh_from_db()
        self.assertEqual(self.c.stripe_customer_id, "cus_BYEMAIL")
        self.assertEqual(fake.created, [])

    def test_sync_all_reports_counts(self):
        Client.objects.create(name="Another", billing_mode=Client.BillingMode.CONTRACT)
        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            counts, errors = billing.sync_all_clients()
        self.assertEqual(errors, [])
        self.assertEqual(counts.get("created"), 2)


class UiPagesTests(TestCase):
    """The redesigned pages render, and the portal previews are operator-only."""

    def setUp(self):
        from .models import Client, Item, User
        self.op = User.objects.create_user("op", password="pw", role=User.Role.OPERATOR)
        self.cli = User.objects.create_user("cli", password="pw", role=User.Role.CLIENT)
        c = Client.objects.create(name="Test Co")
        self.item = Item.objects.create(title="Printer offline", client=c, priority=Item.Priority.HIGH)

    def test_operator_pages_render(self):
        self.client.login(username="op", password="pw")
        for url in ["/", f"/ticket/{self.item.pk}/", "/ticket/new/", "/billing/",
                    "/preview/portal/", "/preview/approval/"]:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        r = self.client.get("/")
        self.assertContains(r, self.item.ticket_number)
        self.assertEqual(r.context["high_open"], 1)

    def test_previews_hidden_from_clients(self):
        self.client.login(username="cli", password="pw")
        for url in ["/preview/portal/", "/preview/approval/"]:
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_login_page_renders(self):
        self.assertEqual(self.client.get("/login/").status_code, 200)


class TenantIsolationTests(TestCase):
    """The tenant boundary. Client A must never read or change client B's data,
    through any page, and failures must look like 404s (no existence leak)."""

    def setUp(self):
        from .models import Client, Comment, Item, User, WorkNote
        self.a = Client.objects.create(name="Clinic A")
        self.b = Client.objects.create(name="Clinic B")
        self.op = User.objects.create_user("op", password="pw", role=User.Role.OPERATOR)
        self.ua = User.objects.create_user("ua", password="pw", role=User.Role.CLIENT, client=self.a)
        self.ub = User.objects.create_user("ub", password="pw", role=User.Role.CLIENT, client=self.b)
        self.orphan = User.objects.create_user("orphan", password="pw", role=User.Role.CLIENT)
        self.con = User.objects.create_user("con", password="pw", role=User.Role.CONTRACTOR)
        self.ta = Item.objects.create(title="A printer", client=self.a)
        self.tb = Item.objects.create(title="B secret server", client=self.b, assignee=self.con)
        self.wb = WorkNote.objects.create(item=self.tb, author=self.op, body="B internal note", hours=1)
        self.wa = WorkNote.objects.create(item=self.ta, author=self.op, body="A internal note", hours=1)
        self.cb = Comment.objects.create(item=self.tb, author=self.ub, body="B comment")
        self.agent_a = Comment.objects.create(item=self.ta, source=Comment.Source.HERMES, body="A agent triage")
        self.human_a = Comment.objects.create(item=self.ta, author=self.op, body="A visible reply")

    def login(self, name):
        self.client.logout()
        self.assertTrue(self.client.login(username=name, password="pw"))

    # ── reading ──
    def test_client_list_shows_only_own_tickets(self):
        self.login("ua")
        r = self.client.get("/?status=all")
        self.assertContains(r, "A printer")
        self.assertNotContains(r, "B secret server")
        self.assertNotContains(r, "Clinic B")
        # a forged client filter doesn't widen the view
        r = self.client.get(f"/?status=all&client={self.b.pk}")
        self.assertNotContains(r, "B secret server")

    def test_client_cannot_open_other_tenant_ticket(self):
        self.login("ua")
        self.assertEqual(self.client.get(f"/ticket/{self.tb.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/ticket/{self.ta.pk}/").status_code, 200)

    def test_client_sees_no_internal_notes_or_agent_comments(self):
        self.login("ua")
        r = self.client.get(f"/ticket/{self.ta.pk}/")
        self.assertContains(r, "A visible reply")
        self.assertNotContains(r, "A internal note")
        self.assertNotContains(r, "A agent triage")

    def test_orphan_client_user_sees_nothing(self):
        self.login("orphan")
        r = self.client.get("/?status=all")
        self.assertNotContains(r, "A printer")
        self.assertNotContains(r, "B secret server")
        self.assertEqual(self.client.get("/ticket/new/").status_code, 404)

    def test_contractor_sees_only_assigned(self):
        self.login("con")
        r = self.client.get("/?status=all")
        self.assertContains(r, "B secret server")
        self.assertNotContains(r, "A printer")
        self.assertEqual(self.client.get(f"/ticket/{self.ta.pk}/").status_code, 404)

    def test_operator_sees_everything(self):
        self.login("op")
        r = self.client.get("/?status=all")
        self.assertContains(r, "A printer")
        self.assertContains(r, "B secret server")

    # ── writing ──
    def test_client_cannot_comment_on_other_tenant(self):
        from .models import Comment
        self.login("ua")
        r = self.client.post(f"/ticket/{self.tb.pk}/", {"action": "add_comment", "body": "pwned"})
        self.assertEqual(r.status_code, 404)
        self.assertFalse(Comment.objects.filter(body="pwned").exists())

    def test_client_can_comment_but_not_log_time_or_close(self):
        from .models import Comment, WorkNote
        self.login("ua")
        self.client.post(f"/ticket/{self.ta.pk}/", {"action": "add_comment", "body": "thanks"})
        self.assertTrue(Comment.objects.filter(body="thanks", item=self.ta).exists())
        r = self.client.post(f"/ticket/{self.ta.pk}/", {"action": "add_note", "body": "x", "hours": "5"})
        self.assertEqual(r.status_code, 404)
        self.assertFalse(WorkNote.objects.filter(hours=5).exists())
        self.assertEqual(self.client.post(f"/ticket/{self.ta.pk}/", {"action": "close"}).status_code, 404)
        self.ta.refresh_from_db()
        self.assertEqual(self.ta.status, "open")

    def test_client_cannot_edit_notes_or_others_comments(self):
        self.login("ua")
        for url in [f"/worknote/{self.wa.pk}/edit/", f"/worknote/{self.wb.pk}/edit/",
                    f"/comment/{self.cb.pk}/edit/", f"/comment/{self.human_a.pk}/edit/",
                    f"/comment/{self.agent_a.pk}/edit/"]:
            self.assertEqual(self.client.get(url).status_code, 404, url)
            self.assertEqual(self.client.post(url, {"body": "x", "delete": "1"}).status_code, 404, url)
        from .models import Comment, WorkNote
        self.assertTrue(WorkNote.objects.filter(pk=self.wb.pk).exists())
        self.assertTrue(Comment.objects.filter(pk=self.cb.pk).exists())

    def test_client_can_edit_own_comment(self):
        from .models import Comment
        own = Comment.objects.create(item=self.ta, author=self.ua, body="typo")
        self.login("ua")
        self.assertEqual(self.client.get(f"/comment/{own.pk}/edit/").status_code, 200)

    def test_client_ticket_is_forced_to_own_client(self):
        from .models import Item
        self.login("ua")
        r = self.client.post("/ticket/new/", {"title": "Forged", "description": "", "priority": "M",
                                              "client": self.b.pk, "assignee": self.op.pk})
        self.assertEqual(r.status_code, 302)
        t = Item.objects.get(title="Forged")
        self.assertEqual(t.client_id, self.a.pk)
        self.assertIsNone(t.assignee_id)

    def test_billing_and_previews_are_operator_only(self):
        for name in ("ua", "con"):
            self.login(name)
            for url in ["/billing/", "/preview/portal/", "/preview/approval/"]:
                self.assertEqual(self.client.get(url).status_code, 404, (name, url))
            self.assertEqual(self.client.post("/billing/invoice/", {"client": self.a.pk, "year": 2026, "month": 1}).status_code, 404)
            self.assertEqual(self.client.post("/billing/sync-clients/").status_code, 404)

    def test_client_user_requires_client(self):
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.orphan.full_clean()


class ReportsAndSettingsTests(TestCase):
    def setUp(self):
        from django.utils import timezone
        from .models import Client, Item, User, WorkNote
        self.a = Client.objects.create(name="Clinic A", billing_mode="hourly", hourly_rate=100)
        self.b = Client.objects.create(name="Clinic B")
        self.admin = User.objects.create_superuser("root", "r@example.com", "pw")
        self.op = User.objects.create_user("op", password="pw", role=User.Role.OPERATOR, is_staff=True)
        self.ua = User.objects.create_user("ua", password="pw", role=User.Role.CLIENT, client=self.a)
        self.ta = Item.objects.create(title="A-ticket", client=self.a, priority="H")
        self.tb = Item.objects.create(title="B-ticket", client=self.b)
        self.ta.close()
        WorkNote.objects.create(item=self.ta, author=self.op, body="x", hours=2)
        now = timezone.localdate()
        self.q = f"?year={now.year}&month={now.month}"

    def login(self, name):
        self.client.logout(); self.client.login(username=name, password="pw")

    def test_operator_report_has_all_clients_and_amounts(self):
        self.login("op")
        r = self.client.get("/reports/" + self.q)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Clinic A"); self.assertContains(r, "Clinic B")
        self.assertContains(r, "$200.00")
        self.assertEqual(r.context["r"]["opened"], 2)
        self.assertEqual(r.context["r"]["closed"], 1)

    def test_client_report_is_scoped_and_has_no_hours(self):
        self.login("ua")
        r = self.client.get("/reports/" + self.q + f"&client={self.b.pk}")
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "B-ticket")
        self.assertNotContains(r, "Clinic B")
        self.assertNotIn("hours", r.context["r"])
        self.assertEqual(r.context["r"]["opened"], 1)

    def test_csv_export_is_scoped(self):
        self.login("ua")
        r = self.client.get("/reports/export.csv" + self.q + f"&client={self.b.pk}")
        body = b"".join(r.streaming_content).decode()
        self.assertIn("A-ticket", body)
        self.assertNotIn("B-ticket", body)
        self.assertNotIn("hours_total", body)
        self.login("op")
        body = b"".join(self.client.get("/reports/export.csv" + self.q).streaming_content).decode()
        self.assertIn("B-ticket", body); self.assertIn("hours_total", body)

    def test_bad_period_is_404(self):
        self.login("op")
        self.assertEqual(self.client.get("/reports/?year=x&month=13").status_code, 404)

    def test_settings_admin_only(self):
        for name in ("op", "ua"):
            self.login(name)
            self.assertEqual(self.client.get("/settings/").status_code, 404, name)
            self.assertEqual(self.client.post("/settings/", {"organization_name": "Hacked"}).status_code, 404)
        from .models import SiteSettings
        self.assertNotEqual(SiteSettings.load().organization_name, "Hacked")

    def test_admin_saves_settings_and_they_take_effect(self):
        from .models import SiteSettings
        self.login("root")
        self.assertEqual(self.client.get("/settings/").status_code, 200)
        r = self.client.post("/settings/", {"organization_name": "VeteranOp, LLC", "support_email": "help@example.com",
                                            "support_phone": "208-555-0100", "invoice_days_until_due": 30,
                                            "default_priority": "H"})
        self.assertEqual(r.status_code, 302)
        s = SiteSettings.load()
        self.assertEqual(s.invoice_days_until_due, 30)
        self.assertEqual(s.updated_by, self.admin)
        self.assertContains(self.client.get("/ticket/new/"), 'value="H" selected')
        self.login("ua")
        self.assertContains(self.client.get(f"/ticket/{self.ta.pk}/"), "208-555-0100")


class ClientServiceReportTests(TestCase):
    def setUp(self):
        from django.utils import timezone
        from .models import Client, Comment, Item, User, WorkNote
        self.a = Client.objects.create(name="Clinic A")
        self.b = Client.objects.create(name="Clinic B")
        self.op = User.objects.create_user("op", password="pw", role=User.Role.OPERATOR)
        self.ua = User.objects.create_user("ua", password="pw", role=User.Role.CLIENT, client=self.a)
        self.con = User.objects.create_user("con", password="pw", role=User.Role.CONTRACTOR)
        self.done = Item.objects.create(title="A fixed printer", client=self.a, priority="H")
        self.done.close()
        WorkNote.objects.create(item=self.done, author=self.op, body="SECRET internal note", hours=3)
        Comment.objects.create(item=self.done, source=Comment.Source.HERMES, body="SECRET triage")
        Item.objects.create(title="A open scanner", client=self.a)
        Item.objects.create(title="B private thing", client=self.b)
        now = timezone.localdate()
        self.q = f"?year={now.year}&month={now.month}"

    def login(self, name):
        self.client.logout(); self.client.login(username=name, password="pw")

    def test_client_gets_own_report_only(self):
        self.login("ua")
        r = self.client.get("/reports/service/" + self.q + f"&client={self.b.pk}")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "A fixed printer")
        self.assertContains(r, "A open scanner")
        self.assertNotContains(r, "B private thing")
        self.assertNotContains(r, "SECRET")
        self.assertNotContains(r, "Hours worked")
        self.assertEqual(r.context["rep"]["resolved"], 1)
        self.assertEqual(r.context["rep"]["high_resolved"], 1)

    def test_hours_only_when_enabled(self):
        from .models import SiteSettings
        s = SiteSettings.load(); s.client_reports_show_hours = True; s.save()
        self.login("ua")
        r = self.client.get("/reports/service/" + self.q)
        self.assertContains(r, "Hours worked")
        self.assertEqual(r.context["rep"]["hours"], 3)

    def test_operator_picks_client(self):
        self.login("op")
        r = self.client.get("/reports/service/" + self.q)
        self.assertIsNone(r.context["rep"])
        r = self.client.get("/reports/service/" + self.q + f"&client={self.b.pk}")
        self.assertContains(r, "B private thing")
        self.assertNotContains(r, "A fixed printer")

    def test_contractor_and_orphan_blocked(self):
        from .models import User
        User.objects.create_user("orphan", password="pw", role=User.Role.CLIENT)
        for name in ("con", "orphan"):
            self.login(name)
            self.assertEqual(self.client.get("/reports/service/" + self.q).status_code, 404, name)

    def test_reports_page_links_client_to_their_report(self):
        self.login("ua")
        self.assertContains(self.client.get("/reports/" + self.q), "/reports/service/")
