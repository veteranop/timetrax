"""Client portal tests: host guard, email-code sign-in, tenant isolation, audit trail.

All identities here are made up (example.test addresses)."""

import re
from datetime import timedelta

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import AuditEvent, Client, Comment, Item, LoginCode, User, WorkNote

CLIENT_A_EMAIL = "user-a@client-a.example.test"
CLIENT_B_EMAIL = "user-b@client-b.example.test"
STAFF_EMAIL = "staff@msp.example.test"


@override_settings(PORTAL_HOSTS=["portal.example.test"],
                   ALLOWED_HOSTS=["portal.example.test", "testserver", "10.88.0.10"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ClientPortalTests(TestCase):
    P = {"HTTP_HOST": "portal.example.test"}

    def setUp(self):
        self.a = Client.objects.create(name="Clinic A")
        self.b = Client.objects.create(name="Clinic B")
        self.ua = User.objects.create_user("user_a", email=CLIENT_A_EMAIL, role=User.Role.CLIENT,
                                           client=self.a, first_name="Avery")
        self.ua.set_unusable_password()
        self.ua.save()
        self.ub = User.objects.create_user("user_b", email=CLIENT_B_EMAIL, role=User.Role.CLIENT, client=self.b)
        self.staff = User.objects.create_user("staff", email=STAFF_EMAIL, password="pw",
                                              role=User.Role.OPERATOR, is_staff=True, is_superuser=True)
        self.ta = Item.objects.create(title="A printer", client=self.a)
        self.tb = Item.objects.create(title="B secret", client=self.b)
        WorkNote.objects.create(item=self.ta, author=self.staff, body="INTERNAL note", hours=1)
        Comment.objects.create(item=self.ta, source=Comment.Source.HERMES, body="AGENT triage")
        Comment.objects.create(item=self.ta, author=self.staff, body="We are on it")

    def get(self, url, **kw):
        return self.client.get(url, **self.P, **kw)

    def post(self, url, data=None, **kw):
        return self.client.post(url, data or {}, **self.P, **kw)

    def code_from_mail(self):
        return re.search(r"\b(\d{6})\b", mail.outbox[-1].body).group(1)

    def sign_in(self, email=CLIENT_A_EMAIL):
        self.post("/portal/login/", {"email": email})
        return self.post("/portal/login/code/", {"code": self.code_from_mail()})

    def signed_in(self):
        return "_auth_user_id" in self.client.session

    # ── host guard ──
    def test_portal_host_serves_only_portal(self):
        for url in ["/admin/", "/api/v1/tickets/", "/settings/", "/billing/", "/login/", "/ticket/1/",
                    "/reports/", "/password-reset/", "/preview/portal/"]:
            self.assertEqual(self.get(url).status_code, 404, url)
        self.assertEqual(self.get("/").status_code, 302)
        self.assertEqual(self.get("/portal/login/").status_code, 200)

    def test_vpn_host_unchanged(self):
        self.assertEqual(self.client.get("/login/", HTTP_HOST="10.88.0.10").status_code, 200)

    def test_staff_session_is_dropped_on_portal_host(self):
        self.client.force_login(self.staff)
        r = self.get("/portal/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/portal/login/", r["Location"])
        self.assertFalse(self.signed_in())

    # ── sign-in ──
    def test_code_sign_in_flow(self):
        r = self.post("/portal/login/", {"email": CLIENT_A_EMAIL.upper()})
        self.assertRedirects(r, "/portal/login/code/", fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn(self.code_from_mail(), mail.outbox[0].subject)
        self.post("/portal/login/code/", {"code": self.code_from_mail()})
        self.assertContains(self.get("/portal/"), "Hello, Avery")
        self.assertTrue(AuditEvent.objects.filter(action="portal_login", user=self.ua).exists())

    def test_unknown_and_staff_addresses_look_identical_and_get_nothing(self):
        r1 = self.post("/portal/login/", {"email": "nobody@nowhere.example.test"}, follow=True)
        r2 = self.post("/portal/login/", {"email": STAFF_EMAIL}, follow=True)
        self.assertEqual(len(mail.outbox), 0)
        self.assertContains(r1, "is registered with us")
        self.assertContains(r2, "is registered with us")
        self.assertContains(self.post("/portal/login/code/", {"code": "123456"}), "didn&#x27;t work")
        self.assertFalse(self.signed_in())

    def test_wrong_guesses_burn_the_code(self):
        self.post("/portal/login/", {"email": CLIENT_A_EMAIL})
        good = self.code_from_mail()
        wrong = "000000" if good != "000000" else "111111"
        for _ in range(5):
            self.post("/portal/login/code/", {"code": wrong})
        self.post("/portal/login/code/", {"code": good})
        self.assertFalse(self.signed_in())

    def test_expired_code_rejected(self):
        self.post("/portal/login/", {"email": CLIENT_A_EMAIL})
        LoginCode.objects.filter(used_at__isnull=True).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.post("/portal/login/code/", {"code": self.code_from_mail()})
        self.assertFalse(self.signed_in())

    def test_new_request_cancels_old_code_and_codes_are_hashed(self):
        self.post("/portal/login/", {"email": CLIENT_A_EMAIL})
        first = self.code_from_mail()
        self.post("/portal/login/", {"email": CLIENT_A_EMAIL})
        second = self.code_from_mail()
        if first != second:
            self.post("/portal/login/code/", {"code": first})
            self.assertFalse(self.signed_in())
        self.assertFalse(LoginCode.objects.filter(code_hash=second).exists())
        self.post("/portal/login/code/", {"code": second})
        self.assertTrue(self.signed_in())

    def test_rate_limit_per_address(self):
        for _ in range(5):
            self.post("/portal/login/", {"email": CLIENT_A_EMAIL})
        self.assertContains(self.post("/portal/login/", {"email": CLIENT_A_EMAIL}), "Too many codes")
        self.assertEqual(len(mail.outbox), 5)

    def test_inactive_user_gets_no_code(self):
        self.ua.is_active = False
        self.ua.save()
        self.post("/portal/login/", {"email": CLIENT_A_EMAIL})
        self.assertEqual(len(mail.outbox), 0)

    def test_next_redirect_stays_in_portal(self):
        self.post("/portal/login/", {"email": CLIENT_A_EMAIL, "next": "https://evil.example.test/"})
        r = self.post("/portal/login/code/", {"code": self.code_from_mail()})
        self.assertEqual(r["Location"], "/portal/")

    # ── pages + isolation ──
    def test_client_sees_own_requests_without_internals(self):
        self.sign_in()
        r = self.get(f"/portal/requests/{self.ta.pk}/")
        self.assertContains(r, "We are on it")
        self.assertNotContains(r, "INTERNAL note")
        self.assertNotContains(r, "AGENT triage")
        self.assertEqual(self.get(f"/portal/requests/{self.tb.pk}/").status_code, 404)
        r = self.get("/portal/requests/?status=all")
        self.assertContains(r, "A printer")
        self.assertNotContains(r, "B secret")

    def test_reply_and_new_request_scoped_and_audited(self):
        self.sign_in()
        self.post(f"/portal/requests/{self.ta.pk}/", {"body": "Thanks!"})
        self.assertTrue(Comment.objects.filter(item=self.ta, author=self.ua, body="Thanks!", source="human").exists())
        self.assertEqual(self.post(f"/portal/requests/{self.tb.pk}/", {"body": "x"}).status_code, 404)
        self.post("/portal/requests/new/", {"title": "Email down", "description": "", "priority": "H",
                                            "client": self.b.pk, "assignee": self.staff.pk})
        t = Item.objects.get(title="Email down")
        self.assertEqual(t.client, self.a)
        self.assertIsNone(t.assignee)
        self.assertTrue(AuditEvent.objects.filter(action="portal_new_request", user=self.ua).exists())

    def test_reports_scoped(self):
        self.sign_in()
        now = timezone.localdate()
        r = self.get(f"/portal/reports/service/{now.year}/{now.month}/")
        self.assertContains(r, "Clinic A")
        self.assertNotContains(r, "B secret")
        self.assertNotContains(r, "INTERNAL")
        self.assertEqual(self.get("/portal/reports/open-aging/").status_code, 200)
        self.assertEqual(self.get("/portal/reports/unbilled/").status_code, 404)
        body = b"".join(self.get("/portal/reports/open-aging/?format=csv").streaming_content).decode()
        self.assertIn("A printer", body)
        self.assertNotIn("B secret", body)

    def test_sign_in_required_and_logout(self):
        self.assertIn("/portal/login/", self.get("/portal/requests/")["Location"])
        self.sign_in()
        self.post("/portal/logout/")
        self.assertIn("/portal/login/", self.get("/portal/")["Location"])

    def test_staff_on_vpn_cannot_use_portal_pages(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/portal/", HTTP_HOST="10.88.0.10").status_code, 404)

    def test_audit_events_are_append_only(self):
        e = AuditEvent.objects.create(action="x")
        with self.assertRaises(ValueError):
            e.save()
        with self.assertRaises(ValueError):
            e.delete()
