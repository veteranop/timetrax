import re
import types
from datetime import date, datetime
from decimal import Decimal
from unittest import mock
from django.utils import timezone

from django.core import mail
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
        self.start, self.end = date(2026, 10, 1), date(2026, 10, 31)
        # WorkNote.created_at is auto_now_add, so the notes above land on "today" and
        # fall outside the billing period for any clock after that month — backdate them
        # into the period explicitly (auto_now_add ignores values on create, so update()
        # is the way in). The month must be AFTER the Drop-in SOW signature (2026-09-16)
        # or billing_rules classifies every note as pre-signature and refuses to bill.
        WorkNote.objects.update(
            created_at=timezone.make_aware(datetime(2026, 10, 15, 12, 0))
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

    def test_hosted_invoice_url_from_object_without_dict_get(self):
        """stripe>=13 StripeObject has no .get(): hosted_invoice_url must not raise."""
        class StrictStripeObject:
            def __init__(self, **kw):
                self._data = kw

            def __getitem__(self, k):
                return self._data[k]

            def __getattr__(self, k):
                if k == "get":            # real StripeObject: AttributeError('get')
                    raise AttributeError("get")
                return self._data[k]

            def to_dict(self):
                return dict(self._data)

        fake = _fake_stripe()
        fake.Invoice = types.SimpleNamespace(
            create=lambda **kw: StrictStripeObject(id="in_OBJ", hosted_invoice_url="https://inv.test/1"))
        with mock.patch.object(billing, "stripe", fake):
            inv = billing.create_draft_invoice(self.hourly, self.start, self.end, user=self.mark)
        self.assertEqual(inv.stripe_invoice_id, "in_OBJ")
        self.assertEqual(inv.hosted_invoice_url, "https://inv.test/1")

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
        resp = self.client.get("/billing/", {"year": 2026, "month": 10})
        self.assertContains(resp, "On subscription")
        self.assertContains(resp, "Ascend")           # listed for reference
        self.assertContains(resp, "sub_ABC")          # subscription id surfaced + linked

        # …and it's still exempt from an actual billing run.
        with mock.patch.object(billing, "stripe", _fake_stripe()):
            with self.assertRaises(billing.BillingError):
                billing.create_draft_invoice(self.retainer, self.start, self.end, user=self.mark)

    # ── billability classification + reassignment (2026-12-22) ────────────────

    def test_non_billable_notes_are_never_invoiced(self):
        """StudioFire is free forever; VENDOR TOOLING is VO's own cost."""
        sf = Item.objects.create(title="StudioFire: playlist report CSV", client=self.hourly, priority="M")
        WorkNote.objects.create(item=sf, author=self.mark, body="fixed export", hours=Decimal("3.00"))
        vt = Item.objects.create(title="Stream down", client=self.hourly, priority="H")
        WorkNote.objects.create(item=vt, author=self.mark, body="VENDOR TOOLING rebuild watchdog",
                                hours=Decimal("2.00"))
        WorkNote.objects.update(created_at=timezone.make_aware(datetime(2026, 10, 16, 12, 0)))

        p = billing.preview_client(self.hourly, self.start, self.end)
        self.assertEqual(p["billable_hours"], Decimal("17.25"))
        self.assertEqual(p["nonbillable_hours"], Decimal("5.00"))
        self.assertIn("studiofire", p["skipped"])
        self.assertIn("vendor_tooling", p["skipped"])

        fake = _fake_stripe()
        with mock.patch.object(billing, "stripe", fake):
            inv = billing.create_draft_invoice(self.hourly, self.start, self.end, user=self.mark)

        # only the original 17.25h of "Fix stream" work bills
        self.assertEqual(inv.total_hours, Decimal("17.25"))
        self.assertEqual(inv.amount, Decimal("2156.25"))
        self.assertEqual(inv.skipped_note_count, 2)
        self.assertEqual(inv.skipped_hours, Decimal("5.00"))
        # the non-billable notes were NOT stamped invoiced
        self.assertEqual(WorkNote.objects.filter(invoice=inv).count(), 3)
        self.assertTrue(WorkNote.objects.filter(item=sf, invoice__isnull=True).exists())

    def test_all_non_billable_period_refuses_to_bill(self):
        sf = Item.objects.create(title="StudioFire training video", client=self.retainer, priority="M")
        self.retainer.billing_mode = Client.BillingMode.HOURLY
        self.retainer.hourly_rate = Decimal("75.00")
        self.retainer.save()
        WorkNote.objects.filter(item__client=self.retainer).delete()
        WorkNote.objects.create(item=sf, author=self.mark, body="narrated", hours=Decimal("3.00"))
        WorkNote.objects.update(created_at=timezone.make_aware(datetime(2026, 10, 16, 12, 0)))
        with mock.patch.object(billing, "stripe", _fake_stripe()):
            with self.assertRaisesMessage(billing.BillingError, "No billable hours"):
                billing.create_draft_invoice(self.retainer, self.start, self.end, user=self.mark)

    def test_review_page_shows_verdict_and_reassign_moves_ticket(self):
        sf = Item.objects.create(title="StudioFire: spot rules wiped", client=self.hourly, priority="M")
        WorkNote.objects.create(item=sf, author=self.mark, body="restored", hours=Decimal("2.00"))
        WorkNote.objects.update(created_at=timezone.make_aware(datetime(2026, 10, 16, 12, 0)))

        self.client.force_login(self.mark)
        resp = self.client.get("/billing/review/", {"client": self.hourly.id, "year": 2026, "month": 10})
        self.assertContains(resp, "StudioFire: spot rules wiped")
        self.assertContains(resp, "StudioFire (free forever)")

        # move it to the retainer client (VeteranOp in real life)
        resp = self.client.post(f"/ticket/{sf.id}/reassign/",
                                {"client": self.retainer.id,
                                 "return": f"?client={self.hourly.id}&year=2026&month=10"})
        self.assertEqual(resp.status_code, 302)
        sf.refresh_from_db()
        self.assertEqual(sf.client_id, self.retainer.id)
        from .models import AuditEvent
        ev = AuditEvent.objects.filter(action="ticket_reassigned").latest("id")
        self.assertEqual(ev.detail["item_id"], sf.id)
        self.assertEqual(ev.detail["from_client"], self.hourly.id)
        self.assertEqual(ev.detail["to_client"], self.retainer.id)

    def test_reassign_is_operator_only(self):
        cu = User.objects.create_user("cli", password="pw", role=User.Role.CLIENT, client=self.hourly)
        self.client.force_login(cu)
        resp = self.client.post(f"/ticket/{Item.objects.first().id}/reassign/", {"client": self.retainer.id})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.client.get("/billing/review/").status_code, 404)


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
                                            "default_priority": "H", "backup_keep": 14})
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


import json as _json
from unittest import mock as _mock

from django.test import override_settings


@_mock.patch.dict("os.environ", {"TIMETRAX_API_KEY": "k123"})
class ApiV1Tests(TestCase):
    H = {"HTTP_AUTHORIZATION": "Bearer k123"}

    def setUp(self):
        from .models import Client, Item, User
        self.u = User.objects.create_user("mark", password="pw")
        self.c = Client.objects.create(name="Clinic A", billing_mode="hourly", hourly_rate=100)
        self.t = Item.objects.create(title="Printer down", client=self.c, priority="H")

    def j(self, r):
        return _json.loads(r.content)

    def post(self, url, body, method="post"):
        return getattr(self.client, method)(url, data=_json.dumps(body), content_type="application/json", **self.H)

    def test_index_and_openapi_are_public(self):
        self.assertEqual(self.client.get("/api/v1/").status_code, 200)
        self.assertEqual(self.j(self.client.get("/api/v1/openapi.json"))["openapi"], "3.1.0")

    def test_committed_openapi_matches_code(self):
        from pathlib import Path
        from django.conf import settings
        from .openapi import spec
        committed = _json.loads((Path(settings.BASE_DIR) / "docs" / "openapi.json").read_text())
        self.assertEqual(committed, _json.loads(_json.dumps(spec())),
                         "docs/openapi.json is stale: run `python manage.py export_openapi`")

    def test_auth_required_with_error_envelope(self):
        r = self.client.get("/api/v1/tickets/")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.j(r)["error"]["code"], "unauthorized")
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION="Bearer nope")
        self.assertEqual(r.status_code, 401)

    def test_list_filter_and_paging(self):
        from .models import Item
        for i in range(3):
            Item.objects.create(title=f"Low {i}", client=self.c, priority="L")
        r = self.j(self.client.get("/api/v1/tickets/?priority=L&limit=2", **self.H))
        self.assertEqual(r["meta"], {"total": 3, "limit": 2, "offset": 0})
        self.assertEqual(len(r["data"]), 2)
        r = self.j(self.client.get("/api/v1/tickets/?q=printer", **self.H))
        self.assertEqual(r["data"][0]["ticket_number"], self.t.ticket_number)
        self.assertEqual(self.client.get("/api/v1/tickets/?status=bogus", **self.H).status_code, 400)

    def test_create_validates(self):
        r = self.post("/api/v1/tickets/", {"title": ""})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(self.j(r)["error"]["fields"]), {"title", "client_id"})
        r = self.post("/api/v1/tickets/", {"title": "New", "client_id": self.c.pk, "priority": "x"})
        self.assertEqual(self.j(r)["error"]["fields"], {"priority": "Use H, M or L."})
        r = self.post("/api/v1/tickets/", {"title": "New", "client_id": self.c.pk, "assignee": "mark"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(self.j(r)["data"]["assignee"], "mark")

    def test_patch_close_and_unknown_fields(self):
        r = self.post(f"/api/v1/tickets/{self.t.pk}/", {"status": "closed", "priority": "L"}, "patch")
        self.assertEqual(self.j(r)["data"]["status"], "closed")
        self.assertIsNotNone(self.j(r)["data"]["closed_at"])
        r = self.post(f"/api/v1/tickets/{self.t.pk}/", {"client_id": 9}, "patch")
        self.assertEqual(r.status_code, 400)

    def test_patch_reassigns_client(self):
        from .models import AuditEvent, Client
        other = Client.objects.create(name="Clinic B", billing_mode="hourly", hourly_rate=75)
        r = self.post(f"/api/v1/tickets/{self.t.pk}/", {"client_id": other.pk}, "patch")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.j(r)["data"]["client"]["id"], other.pk)
        self.t.refresh_from_db()
        self.assertEqual(self.t.client_id, other.pk)
        ev = AuditEvent.objects.get(action="ticket_reassigned")
        self.assertEqual(ev.detail["from_client"], self.c.pk)
        self.assertEqual(ev.detail["to_client"], other.pk)

    def test_comments_and_worklog(self):
        r = self.post(f"/api/v1/tickets/{self.t.pk}/comments/", {"body": "triage note"})
        self.assertEqual(self.j(r)["data"]["source"], "hermes")
        self.assertEqual(self.post(f"/api/v1/tickets/{self.t.pk}/comments/", {"body": "x", "source": "evil"}).status_code, 400)
        r = self.post(f"/api/v1/tickets/{self.t.pk}/worklog/", {"hours": 0.75, "body": "fixed", "author": "mark"})
        self.assertEqual(self.j(r)["data"]["hours"], "0.75")
        self.assertEqual(self.post(f"/api/v1/tickets/{self.t.pk}/worklog/", {"hours": 99}).status_code, 400)
        self.assertEqual(self.j(self.client.get(f"/api/v1/tickets/{self.t.pk}/worklog/", **self.H))["meta"]["total"], 1)

    def test_not_found_and_method(self):
        self.assertEqual(self.j(self.client.get("/api/v1/tickets/999/", **self.H))["error"]["code"], "not_found")
        r = self.client.delete(f"/api/v1/tickets/{self.t.pk}/", **self.H)
        self.assertEqual(r.status_code, 405)
        self.assertEqual(self.client.post("/api/v1/tickets/", data="{bad", content_type="application/json", **self.H).status_code, 400)

    def test_reports(self):
        r = self.j(self.client.get("/api/v1/reports/", **self.H))
        slugs = {x["slug"] for x in r["data"]}
        self.assertIn("open-aging", slugs)
        r = self.j(self.client.get("/api/v1/reports/open-aging/", **self.H))
        self.assertEqual(r["data"]["rows"][0][0], self.t.ticket_number)
        self.assertEqual(self.client.get("/api/v1/reports/stale/?days=abc", **self.H).status_code, 400)
        self.assertEqual(self.client.get("/api/v1/reports/nope/", **self.H).status_code, 404)

    def test_legacy_api_still_works_and_is_marked_deprecated(self):
        r = self.client.get("/api/tickets/", **self.H)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Deprecation"], "true")


@_mock.patch.dict("os.environ", {"TIMETRAX_API_KEY": "k123"})
class ApiNetworkGuardTests(TestCase):
    H = {"HTTP_AUTHORIZATION": "Bearer k123"}

    @override_settings(API_ALLOWED_NETWORKS=["10.90.0.0/24"])
    def test_blocks_outside_vpn(self):
        r = self.client.get("/api/v1/tickets/", REMOTE_ADDR="203.0.113.9", **self.H)
        self.assertEqual(r.status_code, 404)
        r = self.client.get("/api/v1/tickets/", REMOTE_ADDR="10.90.0.2", **self.H)
        self.assertEqual(r.status_code, 200)

    @override_settings(API_ALLOWED_NETWORKS=["10.90.0.0/24"])
    def test_forwarded_header_only_trusted_from_proxy(self):
        # Through the local proxy, the real client is the last X-Forwarded-For hop.
        r = self.client.get("/api/v1/tickets/", REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_FOR="10.90.0.2", **self.H)
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/v1/tickets/", REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_FOR="10.90.0.2, 203.0.113.9", **self.H)
        self.assertEqual(r.status_code, 404)
        # A direct caller can't spoof its way in with the header.
        r = self.client.get("/api/v1/tickets/", REMOTE_ADDR="203.0.113.9", HTTP_X_FORWARDED_FOR="10.90.0.2", **self.H)
        self.assertEqual(r.status_code, 404)

    @override_settings(API_ALLOWED_NETWORKS=["10.90.0.0/24"])
    def test_web_ui_not_affected(self):
        self.assertEqual(self.client.get("/login/", REMOTE_ADDR="203.0.113.9").status_code, 200)


class CannedReportPageTests(TestCase):
    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import Client, Item, User, WorkNote
        self.a = Client.objects.create(name="Clinic A", billing_mode="hourly", hourly_rate=50)
        self.b = Client.objects.create(name="Clinic B")
        self.op = User.objects.create_user("op", password="pw", role=User.Role.OPERATOR)
        self.ua = User.objects.create_user("ua", password="pw", role=User.Role.CLIENT, client=self.a)
        old = Item.objects.create(title="A old one", client=self.a)
        Item.objects.filter(pk=old.pk).update(updated_at=timezone.now() - timedelta(days=40),
                                              created_at=timezone.now() - timedelta(days=40))
        Item.objects.create(title="B thing", client=self.b)
        WorkNote.objects.create(item=old, author=self.op, body="w", hours=2)

    def test_operator_sees_all_reports_and_csv(self):
        from . import canned
        self.client.login(username="op", password="pw")
        for slug in canned.REGISTRY:
            self.assertEqual(self.client.get(f"/reports/canned/{slug}/").status_code, 200, slug)
        r = self.client.get("/reports/canned/stale/?days=30")
        self.assertContains(r, "A old one"); self.assertNotContains(r, "B thing")
        body = b"".join(self.client.get("/reports/canned/unbilled/?format=csv").streaming_content).decode()
        self.assertIn("100.00", body)

    def test_client_gets_scoped_reports_and_no_operator_reports(self):
        self.client.login(username="ua", password="pw")
        r = self.client.get("/reports/canned/open-aging/")
        self.assertContains(r, "A old one"); self.assertNotContains(r, "B thing")
        for slug in ("hours-by-client", "unbilled", "hours-by-person"):
            self.assertEqual(self.client.get(f"/reports/canned/{slug}/").status_code, 404, slug)


import importlib.util as _ilu
import unittest as _ut


@_ut.skipUnless(_ilu.find_spec("mcp") and _ilu.find_spec("httpx"), "pip install -r mcp_server/requirements.txt")
@_mock.patch.dict("os.environ", {"TIMETRAX_API_KEY": "k123"})
class McpServerTests(TestCase):
    """The MCP server's tools, run against the real API through the Django test client."""

    def setUp(self):
        import sys
        from pathlib import Path
        from django.conf import settings
        from .models import Client, Item
        sys.path.insert(0, str(Path(settings.BASE_DIR) / "mcp_server"))
        import timetrax_mcp
        self.m = timetrax_mcp
        self.c = Client.objects.create(name="Clinic A")
        self.t = Item.objects.create(title="Printer down", client=self.c, priority="H")

    def _api(self):
        import httpx
        dj = self.client

        def handler(req):
            path = req.url.path + (("?" + req.url.query.decode()) if req.url.query else "")
            fn = getattr(dj, req.method.lower())
            kw = {"HTTP_AUTHORIZATION": req.headers.get("authorization", "")}
            if req.method in ("POST", "PATCH"):
                r = fn(path, data=req.content, content_type="application/json", **kw)
            else:
                r = fn(path, **kw)
            return httpx.Response(r.status_code, content=r.content, headers={"content-type": r["Content-Type"]})
        return self.m.Api("http://tt.test", "k123", transport=httpx.MockTransport(handler))

    def _call(self, server, name, args):
        import asyncio
        from asgiref.sync import async_to_sync
        return async_to_sync(server.call_tool)(name, args)

    def test_tools_are_documented_and_annotated(self):
        from asgiref.sync import async_to_sync
        tools = {t.name: t for t in async_to_sync(self.m.build_server(self._api()).list_tools)()}
        self.assertEqual(set(tools), {"list_tickets", "get_ticket", "list_clients", "list_reports", "run_report",
                                      "create_ticket", "update_ticket", "add_comment", "log_work",
                                      "list_patch_batches", "get_patch_batch", "create_patch_batch_draft"})
        # No tool can send, approve, decline or report an install: those stay with people and the installer.
        for forbidden in ("approve", "decline", "send", "result", "apply"):
            self.assertFalse([n for n in tools if forbidden in n], forbidden)
        for t in tools.values():
            self.assertTrue(t.description and len(t.description) > 30, t.name)
        self.assertTrue(tools["list_tickets"].annotations.read_only_hint)
        self.assertFalse(tools["log_work"].annotations.read_only_hint)

    def test_read_only_mode_hides_write_tools(self):
        from asgiref.sync import async_to_sync
        names = {t.name for t in async_to_sync(self.m.build_server(self._api(), allow_write=False).list_tools)()}
        self.assertNotIn("log_work", names)
        self.assertNotIn("create_patch_batch_draft", names)
        self.assertIn("run_report", names)
        self.assertIn("get_patch_batch", names)

    def test_api_wrapper_round_trip(self):
        api = self._api()
        data = api.call("GET", "/tickets/", {"q": self.t.ticket_number})
        self.assertEqual(data["data"][0]["id"], self.t.id)
        api.call("POST", f"/tickets/{self.t.id}/worklog/", body={"hours": 1.5, "body": "fixed"})
        self.assertEqual(api.call("GET", f"/tickets/{self.t.id}/")["data"]["total_hours"], "1.50")
        with self.assertRaises(self.m.TimeTraxError) as e:
            api.call("POST", "/tickets/", body={"title": ""})
        self.assertIn("validation_error", str(e.exception))
        self.assertNotIn("k123", str(e.exception))

    def test_http_mode_refuses_public_bind(self):
        with self.assertRaises(SystemExit):
            self.m._require_private("0.0.0.0")
        with self.assertRaises(SystemExit):
            self.m._require_private("8.8.8.8")
        self.m._require_private("10.90.0.2")


class BackupTests(TestCase):
    def setUp(self):
        import tempfile
        from .models import Client, Item, User
        self.tmp = tempfile.mkdtemp()
        self.override = override_settings(BACKUP_ROOT=self.tmp, BACKUP_AGE_RECIPIENT="")
        self.override.enable()
        self.admin = User.objects.create_superuser("root", "r@example.com", "pw")
        self.op = User.objects.create_user("op", password="pw", role=User.Role.OPERATOR, is_staff=True)
        Item.objects.create(title="Something", client=Client.objects.create(name="C"))

    def tearDown(self):
        import shutil
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def enable(self, keep=2):
        from .models import SiteSettings
        s = SiteSettings.load(); s.backups_enabled = True; s.backup_keep = keep; s.save()

    def test_backup_writes_file_and_prunes(self):
        import os, sqlite3, time
        from .backup import run_backup
        from .models import BackupLocation
        self.enable(keep=2)
        loc = BackupLocation.objects.create(label="Nightly", path="nightly")
        names = []
        for i in range(3):
            runs = run_backup(user=self.admin)
            self.assertEqual(runs[0].status, "ok", runs[0].error)
            names.append(runs[0].filename)
            time.sleep(1.05)  # distinct timestamps in filenames
        folder = os.path.join(self.tmp, "nightly")
        files = sorted(os.listdir(folder))
        self.assertEqual(len(files), 2)
        self.assertNotIn(names[0], files)
        self.assertEqual(oct(os.stat(os.path.join(folder, files[0])).st_mode & 0o777), "0o600")
        # the copy is a readable SQLite database with the tickets table
        con = sqlite3.connect(os.path.join(folder, files[-1]))
        self.assertTrue(con.execute("select count(*) from tickets_item").fetchone()[0] >= 1)
        con.close()

    def test_backup_refused_when_off_or_no_location(self):
        from .backup import BackupError, run_backup
        from .models import BackupLocation
        with self.assertRaises(BackupError):
            run_backup()
        self.enable()
        with self.assertRaises(BackupError):
            run_backup()
        BackupLocation.objects.create(label="Paused", path="p", enabled=False)
        with self.assertRaises(BackupError):
            run_backup()

    def test_location_cannot_escape_backup_root(self):
        from .backup import BackupError, resolve_local
        for bad in ("../etc", "/etc/../../root", "a/../../x", "~root"):
            with self.assertRaises(BackupError, msg=bad):
                resolve_local(bad)
        self.client.login(username="root", password="pw")
        r = self.client.post("/settings/", {"action": "add_location", "label": "Evil", "path": "../../etc"})
        self.assertEqual(r.status_code, 200)
        from .models import BackupLocation
        self.assertFalse(BackupLocation.objects.exists())

    def test_settings_button_flow(self):
        from .models import BackupLocation, BackupRun
        self.client.login(username="root", password="pw")
        self.client.post("/settings/", {"action": "add_location", "label": "Server", "path": "server"})
        loc = BackupLocation.objects.get()
        r = self.client.post("/settings/", {"action": "backup_now"}, follow=True)
        self.assertContains(r, "Backup didn&#x27;t run: Backups are turned off")
        self.enable()
        r = self.client.post("/settings/", {"action": "backup_now"}, follow=True)
        self.assertContains(r, "Backed up to 1 location")
        self.assertEqual(BackupRun.objects.filter(status="ok").count(), 1)
        self.client.post("/settings/", {"action": "toggle_location", "location": loc.pk})
        loc.refresh_from_db(); self.assertFalse(loc.enabled)

    def test_backup_actions_admin_only(self):
        self.enable()
        self.client.login(username="op", password="pw")
        for action in ("backup_now", "add_location"):
            self.assertEqual(self.client.post("/settings/", {"action": action, "label": "x", "path": "x"}).status_code, 404)

    def test_management_command(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from .models import BackupLocation
        with self.assertRaises(CommandError):
            call_command("backup_db")
        self.enable()
        BackupLocation.objects.create(label="Nightly", path="nightly")
        call_command("backup_db")


class DataMigrationTests(TestCase):
    """Moving data between databases with dumpdata/loaddata must not fire side effects."""

    def test_loaddata_fires_no_webhooks_or_stripe_calls(self):
        import json, os, tempfile
        from django.core.management import call_command
        from .models import Client, Item
        c = Client.objects.create(name="Clinic A")
        Item.objects.create(title="Old ticket", client=c)
        fd, path = tempfile.mkstemp(suffix=".json"); os.close(fd)
        call_command("dumpdata", "tickets.client", "tickets.item", output=path, verbosity=0)
        Item.objects.all().delete(); Client.objects.all().delete()
        with _mock.patch("tickets.signals.urllib.request.urlopen") as hook, \
             _mock.patch("tickets.signals.billing.sync_client_to_stripe") as stripe, \
             override_settings(STRIPE_SECRET_KEY="sk_test_x"):
            with self.captureOnCommitCallbacks(execute=True):
                call_command("loaddata", path, verbosity=0)
        os.unlink(path)
        self.assertEqual(Item.objects.count(), 1)
        hook.assert_not_called()
        stripe.assert_not_called()

    def test_new_ticket_still_triggers_webhook(self):
        from .models import Client, Item
        c = Client.objects.create(name="Clinic B")
        with _mock.patch.dict("os.environ", {"N8N_TICKET_WEBHOOK": "http://127.0.0.1:5678/webhook/timetrax-triage"}), \
             _mock.patch("tickets.signals.urllib.request.urlopen") as hook:
            with self.captureOnCommitCallbacks(execute=True):
                Item.objects.create(title="New", client=c)
        hook.assert_called_once()

    def test_webhook_is_a_noop_when_n8n_ticket_webhook_empty(self):
        from .models import Client, Item
        c = Client.objects.create(name="Clinic C")
        with _mock.patch.dict("os.environ", {"N8N_TICKET_WEBHOOK": ""}), \
             _mock.patch("tickets.signals.urllib.request.urlopen") as hook:
            with self.captureOnCommitCallbacks(execute=True):
                Item.objects.create(title="New", client=c)
        hook.assert_not_called()

    def test_webhook_is_a_noop_when_n8n_ticket_webhook_unset(self):
        import os
        from .models import Client, Item
        c = Client.objects.create(name="Clinic D")
        env = {k: v for k, v in os.environ.items() if k != "N8N_TICKET_WEBHOOK"}
        with _mock.patch.dict("os.environ", env, clear=True), \
             _mock.patch("tickets.signals.urllib.request.urlopen") as hook:
            with self.captureOnCommitCallbacks(execute=True):
                Item.objects.create(title="New", client=c)
        hook.assert_not_called()

    def test_db_counts_command(self):
        from io import StringIO
        from django.core.management import call_command
        buf = StringIO(); call_command("db_counts", stdout=buf)
        self.assertIn("tickets.Item", buf.getvalue())


class PasswordRecoveryTests(TestCase):
    """Self-service reset link (by email or username) and the admin break-glass command."""

    def setUp(self):
        self.user = User.objects.create_user(
            "op", email="op@example.com", password="old-password-1", role=User.Role.OPERATOR
        )
        self.admin = User.objects.create_superuser(
            "boss", email="boss@example.com", password="old-password-1"
        )

    def _request_reset(self, value):
        return self.client.post("/password-reset/", {"email": value})

    def _extract_path(self, body):
        url = re.search(r"https?://[^\s]+/reset/[^\s]+", body).group(0)
        return "/" + url.split("://", 1)[1].split("/", 1)[1]

    def _use_link(self, path, new_password):
        r = self.client.get(path, follow=True)
        self.assertContains(r, "Choose a new password")
        final = r.redirect_chain[-1][0]
        return self.client.post(
            final, {"new_password1": new_password, "new_password2": new_password}, follow=True
        )

    def test_login_page_links_to_password_reset(self):
        r = self.client.get("/login/")
        self.assertContains(r, "Forgot password?")
        self.assertContains(r, "/password-reset/")

    def test_reset_by_email(self):
        r = self._request_reset("op@example.com")
        self.assertRedirects(r, "/password-reset/done/")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["op@example.com"])
        self.assertIn("Reset your TimeTrax password", mail.outbox[0].subject)

        r = self._use_link(self._extract_path(mail.outbox[0].body), "brand-new-pass-2")
        self.assertContains(r, "Password updated")
        self.assertFalse(self.client.login(username="op", password="old-password-1"))
        self.assertTrue(self.client.login(username="op", password="brand-new-pass-2"))

    def test_reset_by_username_finds_the_account(self):
        r = self._request_reset("op")
        self.assertRedirects(r, "/password-reset/done/")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["op@example.com"])

    def test_unknown_account_gets_same_response_and_no_mail(self):
        r = self._request_reset("nobody@example.com")
        self.assertRedirects(r, "/password-reset/done/")
        self.assertEqual(len(mail.outbox), 0)

    def test_user_without_email_is_silently_skipped(self):
        User.objects.create_user("nomail", email="", password="pw", role=User.Role.OPERATOR)
        r = self._request_reset("nomail")
        self.assertRedirects(r, "/password-reset/done/")
        self.assertEqual(len(mail.outbox), 0)

    def test_reset_works_for_a_superuser(self):
        self._request_reset("boss@example.com")
        self.assertEqual(len(mail.outbox), 1)
        r = self._use_link(self._extract_path(mail.outbox[0].body), "tired-admin-pass-9")
        self.assertContains(r, "Password updated")
        self.assertTrue(self.client.login(username="boss", password="tired-admin-pass-9"))

    def test_reset_link_expires_after_one_hour(self):
        from datetime import timedelta
        from django.conf import settings as dj_settings
        from django.contrib.auth.tokens import default_token_generator
        self.assertEqual(dj_settings.PASSWORD_RESET_TIMEOUT, 3600)
        token = default_token_generator.make_token(self.user)
        now = default_token_generator._now()
        with _mock.patch.object(default_token_generator, "_now",
                                return_value=now + timedelta(seconds=3590)):
            self.assertTrue(default_token_generator.check_token(self.user, token))
        with _mock.patch.object(default_token_generator, "_now",
                                return_value=now + timedelta(seconds=3601)):
            self.assertFalse(default_token_generator.check_token(self.user, token))

    def test_email_states_one_hour_validity(self):
        self._request_reset("op@example.com")
        self.assertIn("valid for 1 hour", mail.outbox[0].body)

    def test_superuser_reset_email_sent_by_default(self):
        from django.conf import settings as dj_settings
        self.assertTrue(dj_settings.ALLOW_SUPERUSER_EMAIL_RESET)
        r = self._request_reset("boss@example.com")
        self.assertRedirects(r, "/password-reset/done/")
        self.assertEqual([m.to for m in mail.outbox], [["boss@example.com"]])

    def test_superuser_gets_no_email_when_disabled_but_same_page(self):
        with override_settings(ALLOW_SUPERUSER_EMAIL_RESET=False):
            for value in ("boss@example.com", "boss"):
                r = self._request_reset(value)
                self.assertRedirects(r, "/password-reset/done/")
                self.assertEqual(len(mail.outbox), 0)
            done = self.client.get("/password-reset/done/")
            self.assertContains(done, "If an account matches what you entered")
            # a normal user is unaffected by the superuser switch
            r = self._request_reset("op@example.com")
            self.assertRedirects(r, "/password-reset/done/")
            self.assertEqual([m.to for m in mail.outbox], [["op@example.com"]])

    def test_superuser_break_glass_works_when_email_reset_disabled(self):
        from io import StringIO
        from django.core.management import call_command
        with override_settings(ALLOW_SUPERUSER_EMAIL_RESET=False):
            out = StringIO()
            call_command("password_reset_link", "boss", stdout=out)
            r = self._use_link(self._extract_path(out.getvalue()), "break-glass-pass-8")
            self.assertContains(r, "Password updated")
            self.assertTrue(self.client.login(username="boss", password="break-glass-pass-8"))

    def test_bad_token_shows_expired_message(self):
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        r = self.client.get(f"/reset/{uid}/not-a-real-token/")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "no longer valid")
        self.assertContains(r, "Request a new link")

    def test_link_is_single_use(self):
        self._request_reset("op@example.com")
        path = self._extract_path(mail.outbox[0].body)
        self._use_link(path, "brand-new-pass-2")
        r = self.client.get(path, follow=True)
        self.assertContains(r, "no longer valid")

    def test_break_glass_command_prints_working_link(self):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command("password_reset_link", "boss", stdout=out)
        text = out.getvalue()
        self.assertIn("Password reset link for boss", text)
        path = self._extract_path(text)
        r = self._use_link(path, "recovered-admin-pass-7")
        self.assertContains(r, "Password updated")
        self.assertTrue(self.client.login(username="boss", password="recovered-admin-pass-7"))

    def test_break_glass_command_rejects_unknown_and_inactive(self):
        from io import StringIO
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command("password_reset_link", "ghost", stdout=StringIO())
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        with self.assertRaises(CommandError):
            call_command("password_reset_link", "op", stdout=StringIO())


class GmailEmailBackendTests(TestCase):
    """The Gmail API backend sends each EmailMessage as a raw base64 Gmail payload."""

    def test_backend_posts_raw_message_to_gmail(self):
        import base64
        import json as _json
        from django.core.mail import EmailMessage
        from .email_backend import GmailApiEmailBackend

        b = GmailApiEmailBackend()
        b._token = "TOKEN123"
        msg = EmailMessage("Reset your TimeTrax password", "body text",
                           "TimeTrax <mark@veteranop.com>", ["op@example.com"])
        with _mock.patch("tickets.email_backend.urllib.request.urlopen") as up:
            up.return_value.read.return_value = b"{}"
            n = b.send_messages([msg])
        self.assertEqual(n, 1)
        req = up.call_args[0][0]
        self.assertEqual(req.full_url,
                         "https://gmail.googleapis.com/gmail/v1/users/me/messages/send")
        self.assertEqual(req.get_header("Authorization"), "Bearer TOKEN123")
        payload = _json.loads(req.data.decode())
        decoded = base64.urlsafe_b64decode(payload["raw"].encode()).decode(errors="replace")
        self.assertIn("To: op@example.com", decoded)
        self.assertIn("Reset your TimeTrax password", decoded)


class AutomationRoundingTests(TestCase):
    """Automated (cron/watcher) time tracks in 0.05h steps, not the 0.5h session floor."""

    def test_automation_body_detection(self):
        from . import billing_rules as br
        self.assertTrue(br.is_automated("Scheduled KDPI client watcher run (cron) — 2026-11-01."))
        self.assertTrue(br.is_automated("2026-12-08 13z Ticket Manager cycle - full open-queue review"))
        self.assertTrue(br.is_automated("2026-10-24 (automated watch run, kdpi-streamguys-watch)"))
        self.assertFalse(br.is_automated("KDPI EAS compliance - client email drafted"))
        self.assertFalse(br.is_automated(None))

    def test_round_up_automated_step(self):
        from . import billing_rules as br
        self.assertEqual(br.round_up_automated(Decimal("0.01")), Decimal("0.05"))
        self.assertEqual(br.round_up_automated(Decimal("0.02")), Decimal("0.05"))
        self.assertEqual(br.round_up_automated(Decimal("0.06")), Decimal("0.10"))
        self.assertEqual(br.round_up_automated(Decimal("0.5")), Decimal("0.50"))
        self.assertEqual(br.round_up_automated(Decimal("0")), Decimal("0"))
        # the human session rule is untouched
        self.assertEqual(br.round_up_half(Decimal("0.10")), Decimal("0.50"))


class TicketPageAndReportTests(TestCase):
    """Reassign + billability click on the ticket page, hours report, top-bar search."""

    def setUp(self):
        from .models import Client, Item, User, WorkNote
        self.op = User.objects.create_user("mark", password="pw", role=User.Role.OPERATOR)
        self.acme = Client.objects.create(name="Acme Radio", billing_mode="hourly",
                                          hourly_rate=Decimal("75.00"))
        self.other = Client.objects.create(name="Other Co", billing_mode="contract")
        self.t = Item.objects.create(title="Stream encoder on the fritz", client=self.acme, priority="H")
        self.n = WorkNote.objects.create(item=self.t, author=self.op, body="Rebuilt the encoder config",
                                         hours=Decimal("2.00"))
        self.clientuser = User.objects.create_user("cli", password="pw", role=User.Role.CLIENT,
                                                   client=self.acme)
        self.other_ticket = Item.objects.create(title="Acme-free secret job", client=self.other, priority="M")

    def test_ticket_page_has_reassign_toggle_and_print(self):
        self.client.force_login(self.op)
        html = self.client.get(f"/ticket/{self.t.id}/").content.decode()
        self.assertIn('value="reassign"', html)
        self.assertIn("Move", html)
        self.assertIn("set_billability", html)
        self.assertIn("Auto (rules)", html)
        self.assertIn("window.print()", html)
        self.assertIn("$150.00", html)   # 2h @ $75

    def test_billability_click_overrides_rules(self):
        from .models import AuditEvent
        self.client.force_login(self.op)
        r = self.client.post(f"/ticket/{self.t.id}/", {"action": "set_billability", "value": "non_billable"})
        self.assertEqual(r.status_code, 302)
        self.t.refresh_from_db()
        self.assertEqual(self.t.billing_override, "non_billable")
        self.assertEqual(billing.note_verdict(self.n), "manual_nonbillable")
        self.assertTrue(AuditEvent.objects.filter(action="ticket_billability_set",
                                                  detail__item_id=self.t.id).exists())
        # and back to billable — even a StudioFire-titled ticket then bills
        self.t.title = "StudioFire: training video"
        self.t.save(update_fields=["title"])
        self.client.post(f"/ticket/{self.t.id}/", {"action": "set_billability", "value": "billable"})
        self.t.refresh_from_db()
        self.assertEqual(billing.note_verdict(self.n), "billable")
        today = timezone.localdate()   # DB __date lookups use the local TZ, not UTC
        p = billing.preview_client(self.acme, today, today)
        self.assertEqual(p["billable_hours"], Decimal("2.00"))

    def test_reassign_from_ticket_page(self):
        self.client.force_login(self.op)
        r = self.client.post(f"/ticket/{self.t.id}/", {"action": "reassign", "client": self.other.id})
        self.assertEqual(r.status_code, 302)
        self.t.refresh_from_db()
        self.assertEqual(self.t.client_id, self.other.id)

    def test_client_cannot_reassign_or_toggle(self):
        self.client.force_login(self.clientuser)
        r = self.client.post(f"/ticket/{self.t.id}/", {"action": "reassign", "client": self.other.id})
        self.assertEqual(r.status_code, 404)
        r = self.client.post(f"/ticket/{self.t.id}/", {"action": "set_billability", "value": "non_billable"})
        self.assertEqual(r.status_code, 404)
        self.t.refresh_from_db()
        self.assertEqual(self.t.client_id, self.acme.id)

    def test_hours_report_for_operator(self):
        self.client.force_login(self.op)
        from django.utils import timezone
        today = timezone.localdate()
        resp = self.client.get("/reports/hours/", {"from": today.isoformat(), "to": today.isoformat()})
        html = resp.content.decode()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Stream encoder on the fritz", html)
        self.assertIn("Rebuilt the encoder config", html)   # the note is shown
        self.assertIn("$150.00", html)
        self.assertIn("2 h", html)

    def test_hours_report_for_client_is_scoped_and_shows_billability(self):
        self.client.force_login(self.clientuser)
        from django.utils import timezone
        today = timezone.localdate()
        resp = self.client.get(f"/reports/hours/?from={today}&to={today}")
        html = resp.content.decode()
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Stream encoder on the fritz", html)
        self.assertIn("Rebuilt the encoder config", html)
        self.assertIn("Billable", html)
        self.assertIn("$150.00", html)
        self.assertNotIn("Acme-free secret job", html)       # other customer's ticket

    def test_portal_hours_report(self):
        self.client.force_login(self.clientuser)
        resp = self.client.get("/portal/reports/hours/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Stream encoder on the fritz")
        self.assertNotContains(resp, "Acme-free secret job")

    def test_search_finds_ticket_number_title_and_note_text(self):
        self.client.force_login(self.op)
        r = self.client.get("/search/", {"q": self.t.ticket_number}).content.decode()
        self.assertIn("Stream encoder on the fritz", r)
        r = self.client.get("/search/", {"q": "encoder config"}).content.decode()
        self.assertIn("Stream encoder on the fritz", r)          # matched via work note body
        self.assertTrue(self.client.get("/search/", {"q": "zzzz-no-hit"}).status_code == 200)

    def test_search_is_tenant_scoped(self):
        self.client.force_login(self.clientuser)
        r = self.client.get("/search/", {"q": "secret job"}).content.decode()
        self.assertNotIn("Acme-free secret job", r)               # other client invisible


class ReportTicketLinksTests(TestCase):
    """Closed tickets moved into the reports list; ticket cells in reports are clickable."""

    def setUp(self):
        from .models import Client, Item, User
        self.op = User.objects.create_user("mark", password="pw", role=User.Role.OPERATOR)
        self.acme = Client.objects.create(name="Acme Radio", billing_mode="hourly",
                                          hourly_rate=Decimal("75.00"))
        self.cli = User.objects.create_user("cli", password="pw", role=User.Role.CLIENT,
                                            client=self.acme)
        self.t = Item.objects.create(title="Fixed the encoder", client=self.acme, priority="H")
        self.t.close()
        self.other = Client.objects.create(name="Someone Else", billing_mode="contract")
        self.other_t = Item.objects.create(title="Their job", client=self.other, priority="M")
        self.other_t.close()

    def test_closed_report_lists_closed_tickets_with_links(self):
        self.client.force_login(self.op)
        html = self.client.get("/reports/canned/closed/?days=30").content.decode()
        self.assertIn("Fixed the encoder", html)
        self.assertIn(f'href="/ticket/{self.t.pk}/"', html)        # the ticket number is a link
        self.assertIn("Their job", html)

    def test_other_reports_link_ticket_numbers(self):
        self.client.force_login(self.op)
        html = self.client.get("/reports/canned/open-aging/").content.decode()
        self.assertEqual(self.client.get("/reports/canned/open-aging/").status_code, 200)
        self.assertNotIn("Fixed the encoder", html)   # closed → not in open aging

    def test_reports_page_has_closed_card_not_table(self):
        self.client.force_login(self.op)
        html = self.client.get("/reports/").content.decode()
        self.assertNotIn('<h2 class="section-title">Closed this month</h2>', html)
        self.assertIn("Closed tickets", html)
        self.assertIn("/reports/canned/closed/", html)

    def test_portal_canned_report_links_to_portal_request(self):
        self.client.force_login(self.cli)
        html = self.client.get("/portal/reports/closed/").content.decode()
        self.assertIn("Fixed the encoder", html)
        self.assertIn(f'href="/portal/requests/{self.t.pk}/"', html)
        self.assertNotIn("Their job", html)           # other tenant invisible

    def test_ticket_link_only_for_visible_ticket(self):
        from . import canned
        res = {"columns": ["Ticket", "Title"], "rows": [[self.other_t.ticket_number, "Their job"]]}
        rows = canned.display_rows(self.cli, res)
        self.assertIsNone(rows[0][0]["pk"])          # client can't see another tenant's ticket
