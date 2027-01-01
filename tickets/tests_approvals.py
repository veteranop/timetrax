"""Patch approvals and client/user management. All identities are made up (example.test)."""

import json
import os
import re
from datetime import datetime, time, timedelta
from unittest import mock

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from . import approvals
from .models import ApprovalLink, AuditEvent, Client, Comment, Item, PatchBatch, User

HOSTS = [{"name": "Front desk PC", "role": "Workstation", "reboot": True,
          "changes": ["Windows security update (December)", "Microsoft Edge 131 to 132"]},
         {"name": "Exam room 2 PC", "role": "", "reboot": False, "changes": ["Google Chrome 131 to 132"]}]

PORTAL = "portal.example.test"


@override_settings(PORTAL_HOSTS=[PORTAL], ALLOWED_HOSTS=[PORTAL, "testserver", "10.88.0.10"],
                   EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ApprovalBase(TestCase):
    def setUp(self):
        self.a = Client.objects.create(name="Clinic A")
        self.b = Client.objects.create(name="Clinic B")
        self.staff = User.objects.create_user("staff", email="staff@msp.example.test", password="pw",
                                              role=User.Role.OPERATOR, is_staff=True, is_superuser=True)
        self.approver = User.objects.create_user("appr", email="manager@a.example.test", role=User.Role.CLIENT,
                                                 client=self.a, first_name="Avery", last_name="Stone",
                                                 can_approve_changes=True)
        self.viewer = User.objects.create_user("view", email="desk@a.example.test", role=User.Role.CLIENT,
                                               client=self.a, first_name="Robin", last_name="Lee")
        self.other = User.objects.create_user("othr", email="manager@b.example.test", role=User.Role.CLIENT,
                                              client=self.b, first_name="Sam", last_name="Hart",
                                              can_approve_changes=True)

    def draft(self, client=None, **kw):
        return PatchBatch.objects.create(client=client or self.a, title="December security updates",
                                         summary="Fixes known problems.", hosts=HOSTS, created_by=self.staff, **kw)

    def send(self, batch):
        with self.captureOnCommitCallbacks(execute=True):
            approvals.send_for_approval(batch, self.staff)
        batch.refresh_from_db()
        return batch

    def link_url(self, to=None):
        msgs = [m for m in mail.outbox if "Approval needed" in m.subject and (to is None or to in m.to)]
        return re.search(r"https://[^\s]+/portal/approve/[^\s/]+/", msgs[-1].body).group(0)

    def path(self, url):
        return url.split(PORTAL, 1)[1]

    def portal_get(self, path, **kw):
        return self.client.get(path, HTTP_HOST=PORTAL, **kw)

    def portal_post(self, path, data, **kw):
        return self.client.post(path, data, HTTP_HOST=PORTAL, **kw)


class SendTests(ApprovalBase):
    def test_send_freezes_opens_ticket_and_emails_only_approvers(self):
        b = self.send(self.draft())
        self.assertEqual(b.status, PatchBatch.Status.PENDING)
        self.assertEqual(b.content_hash, b.compute_hash())
        self.assertIsNotNone(b.item)
        self.assertEqual(b.item.client, self.a)
        sent = [m for m in mail.outbox if "Approval needed" in m.subject]
        self.assertEqual([m.to for m in sent], [[self.approver.email]])
        self.assertIn("Review the updates", sent[0].alternatives[0][0])
        self.assertTrue(Comment.objects.filter(item=b.item, source="system", body__contains="sent for approval").exists())
        self.assertTrue(AuditEvent.objects.filter(action="approval_sent").exists())
        # token stored only as a hash
        token = self.link_url().rstrip("/").rsplit("/", 1)[1]
        self.assertFalse(ApprovalLink.objects.filter(token_hash=token).exists())

    def test_email_shows_the_plain_link_under_the_button(self):
        # Gmail rewrites anchors through google.com/url (Redirect Notice interstitial);
        # the visible address gives the approver something to copy when the button misbehaves.
        self.send(self.draft())
        sent = [m for m in mail.outbox if "Approval needed" in m.subject]
        html = sent[0].alternatives[0][0]
        self.assertIn(self.link_url(), html)
        self.assertIn("copy this address into your browser", html)

    def test_contents_cannot_change_after_sending(self):
        b = self.send(self.draft())
        b.hosts = HOSTS[:1]
        with self.assertRaises(ValueError):
            b.save()

    def test_send_refuses_without_approvers_or_portal(self):
        b = self.draft(client=self.b)
        self.other.can_approve_changes = False
        self.other.save()
        with self.assertRaises(approvals.ApprovalError):
            approvals.send_for_approval(b, self.staff)
        with override_settings(PORTAL_HOSTS=[]):
            with self.assertRaises(approvals.ApprovalError):
                approvals.send_for_approval(self.draft(), self.staff)

    def test_expiry_is_capped_at_window_start(self):
        start = timezone.localtime(timezone.now() + timedelta(days=2))
        b = self.send(self.draft(window_start=start))
        self.assertEqual(b.expires_at, start)
        # the hash must survive a database round trip (stored in UTC, created in local time)
        fresh = PatchBatch.objects.get(pk=b.pk)
        self.assertEqual(fresh.compute_hash(), fresh.content_hash)
        approvals.decide(fresh, self.approver, True, "Avery Stone")
        self.assertEqual(PatchBatch.objects.get(pk=b.pk).status, PatchBatch.Status.APPROVED)
        past = self.draft(window_start=timezone.now() - timedelta(hours=1))
        with self.assertRaises(approvals.ApprovalError):
            approvals.send_for_approval(past, self.staff)

    def test_decision_lock_does_not_join_the_nullable_item(self):
        # PostgreSQL refuses FOR UPDATE on the nullable side of an outer join, so a
        # locked query that select_related the nullable item failed every approve /
        # decline in production while SQLite (CI) happily accepted it. Lock only the
        # batch row plus the required client FK (inner join).
        q = approvals.locked_batch_queryset(1).query
        self.assertTrue(q.select_for_update)
        self.assertIsInstance(q.select_related, dict)
        self.assertIn("client", q.select_related)
        self.assertNotIn("item", q.select_related)


class EmailLinkTests(ApprovalBase):
    def setUp(self):
        super().setUp()
        self.batch = self.send(self.draft())
        self.url = self.path(self.link_url())

    def test_opening_the_link_changes_nothing_and_needs_no_sign_in(self):
        r = self.portal_get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Microsoft Edge 131 to 132")
        self.assertContains(r, "Approve updates")
        self.assertEqual(r["Cache-Control"], "no-store")
        self.assertEqual(r["Referrer-Policy"], "same-origin")
        self.assertNotIn("_auth_user_id", self.client.session)  # no portal session from a link
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, PatchBatch.Status.PENDING)
        link = ApprovalLink.objects.get(batch=self.batch)
        self.assertEqual(link.open_count, 1)
        self.assertIsNotNone(link.first_opened_at)
        # the link gives nothing else in the portal
        self.assertIn("/portal/login/", self.portal_get("/portal/requests/")["Location"])

    def test_approve_requires_typed_name(self):
        r = self.portal_post(self.url, {"decision": "approve", "typed_name": "someone else"})
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "Avery Stone", status_code=400)
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, PatchBatch.Status.PENDING)

    def test_approve_records_everything_and_closes_links(self):
        with self.captureOnCommitCallbacks(execute=True):
            r = self.portal_post(self.url, {"decision": "approve", "typed_name": "  avery   STONE ",
                                            "note": "Skip Friday"}, REMOTE_ADDR="198.51.100.7")
        self.assertContains(r, "Approved. Thank you")
        b = PatchBatch.objects.get(pk=self.batch.pk)
        self.assertEqual(b.status, PatchBatch.Status.APPROVED)
        self.assertEqual(b.decided_by, self.approver)
        self.assertEqual(b.decided_via, "email_link")
        self.assertEqual(b.decided_name, "avery STONE")
        self.assertEqual(b.decision_note, "Skip Friday")
        self.assertEqual(b.approved_hash, b.content_hash)
        self.assertEqual(b.decided_ip, "198.51.100.7")
        self.assertFalse(ApprovalLink.objects.filter(batch=b, revoked_at__isnull=True).exists())
        self.assertTrue(Comment.objects.filter(item=b.item, body__contains="approved by Avery Stone").exists())
        confirm = [m for m in mail.outbox if "approved" in m.subject]
        self.assertTrue(confirm)
        self.assertIn(self.approver.email, sum((m.to for m in confirm), []))
        self.assertIn(self.staff.email, sum((m.to for m in confirm), []))
        # reusing the link: read-only, can't decide again
        r = self.portal_get(self.url)
        self.assertContains(r, "Approved by Avery Stone")
        self.assertNotContains(r, "Approve updates</button>")
        r = self.portal_post(self.url, {"decision": "decline"})
        self.assertEqual(PatchBatch.objects.get(pk=b.pk).status, PatchBatch.Status.APPROVED)

    def test_decline_needs_no_name(self):
        self.portal_post(self.url, {"decision": "decline"})
        b = PatchBatch.objects.get(pk=self.batch.pk)
        self.assertEqual(b.status, PatchBatch.Status.DECLINED)
        self.assertEqual(b.approved_hash, "")

    def test_bad_token_and_lost_rights(self):
        self.assertEqual(self.portal_get("/portal/approve/not-a-real-token/").status_code, 404)
        self.approver.can_approve_changes = False
        self.approver.save()
        self.assertEqual(self.portal_get(self.url).status_code, 404)
        self.approver.can_approve_changes, self.approver.is_active = True, False
        self.approver.save()
        self.assertEqual(self.portal_get(self.url).status_code, 404)

    def test_expired_batch_cannot_be_approved(self):
        PatchBatch.objects.filter(pk=self.batch.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        ApprovalLink.objects.filter(batch=self.batch).update(expires_at=timezone.now() - timedelta(minutes=1))
        r = self.portal_post(self.url, {"decision": "approve", "typed_name": "Avery Stone"})
        self.assertEqual(r.status_code, 410)
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).status, PatchBatch.Status.EXPIRED)

    def test_resend_replaces_old_link(self):
        approvals.resend(self.batch, self.staff)
        self.assertEqual(self.portal_get(self.url).status_code, 410)
        new = self.path(self.link_url())
        self.assertNotEqual(new, self.url)
        self.assertEqual(self.portal_get(new).status_code, 200)

    def test_cancel_kills_link(self):
        approvals.cancel(self.batch, self.staff)
        r = self.portal_post(self.url, {"decision": "approve", "typed_name": "Avery Stone"})
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).status, PatchBatch.Status.CANCELLED)
        self.assertIn(r.status_code, (200, 400))

    def test_tampered_content_blocks_decision(self):
        PatchBatch.objects.filter(pk=self.batch.pk).update(hosts=HOSTS[:1])  # bypasses save() guard
        r = self.portal_post(self.url, {"decision": "approve", "typed_name": "Avery Stone"})
        self.assertContains(r, "changed after it was sent", status_code=400)
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).status, PatchBatch.Status.PENDING)


class ScopeAndTimeTests(ApprovalBase):
    """The approver picks which computers to approve and when to install them."""

    def setUp(self):
        super().setUp()
        self.batch = self.send(self.draft())
        self.url = self.path(self.link_url())

    def approve(self, url=None, **data):
        payload = {"decision": "approve", "typed_name": "Avery Stone", "hosts_present": "1",
                   "hosts": ["Front desk PC"], "when": ""}
        payload.update(data)
        with self.captureOnCommitCallbacks(execute=True):
            return self.portal_post(url or self.url, payload)

    def test_page_offers_each_computer_ticked_and_a_time_field(self):
        r = self.portal_get(self.url)
        self.assertContains(r, 'name="hosts" value="Front desk PC" checked')
        self.assertContains(r, 'name="hosts" value="Exam room 2 PC" checked')
        self.assertContains(r, 'name="hosts_present"')
        self.assertContains(r, 'type="datetime-local"')

    def test_default_time_is_the_clients_usual_window(self):
        self.a.patch_day, self.a.patch_time = 1, time(20, 0)  # Tuesdays, 8:00 PM
        self.a.save()
        r = self.portal_get(self.url)
        sug = approvals.next_patch_window(self.a)
        self.assertEqual(timezone.localtime(sug).weekday(), 1)
        self.assertEqual((timezone.localtime(sug).hour, timezone.localtime(sug).minute), (20, 0))
        self.assertContains(r, f'value="{timezone.localtime(sug).strftime("%Y-%m-%dT%H:%M")}"')
        self.assertContains(r, "Tuesdays, 8:00 PM")

    def test_next_patch_window_rolls_to_next_week_once_passed(self):
        now = timezone.make_aware(datetime(2026, 12, 19, 12, 0))  # a Saturday
        c = Client(patch_day=1, patch_time=time(20, 0))
        got = approvals.next_patch_window(c, now=now)
        self.assertEqual(timezone.localtime(got).strftime("%Y-%m-%d %H:%M"), "2026-12-22 20:00")
        late = timezone.make_aware(datetime(2026, 12, 22, 21, 0))  # after that Tuesday's slot
        got = approvals.next_patch_window(c, now=late)
        self.assertEqual(timezone.localtime(got).strftime("%Y-%m-%d %H:%M"), "2026-12-29 20:00")
        self.assertIsNone(approvals.next_patch_window(Client(), now=now))

    def test_approve_subset_records_hosts_and_time(self):
        chosen = timezone.localtime(timezone.now() + timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
        r = self.approve(hosts=["Exam room 2 PC"], when=timezone.localtime(chosen).strftime("%Y-%m-%dT%H:%M"))
        self.assertContains(r, "Approved. Thank you")
        b = PatchBatch.objects.get(pk=self.batch.pk)
        self.assertEqual(b.status, PatchBatch.Status.APPROVED)
        self.assertEqual(b.approved_hosts, ["Exam room 2 PC"])
        self.assertEqual(b.approved_host_count, 1)
        self.assertEqual([h["name"] for h in b.approved_host_objs], ["Exam room 2 PC"])
        self.assertEqual(b.approved_start, chosen)
        self.assertEqual(b.approved_hash, b.content_hash)
        note = Comment.objects.filter(item=b.item).order_by("-id").first().body
        self.assertIn("1 of 2", note)
        self.assertIn("Exam room 2 PC", note)
        confirm = [m for m in mail.outbox if m.subject.startswith(f"{b.reference} approved")]
        self.assertTrue(any("Exam room 2 PC" in m.body for m in confirm))

    def test_form_not_offering_boxes_approves_all(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.portal_post(self.url, {"decision": "approve", "typed_name": "Avery Stone"})
        b = PatchBatch.objects.get(pk=self.batch.pk)
        self.assertEqual(b.approved_hosts, ["Front desk PC", "Exam room 2 PC"])
        self.assertIsNone(b.approved_start)  # no window set -> as soon as possible

    def test_unticking_every_computer_is_refused(self):
        r = self.portal_post(self.url, {"decision": "approve", "typed_name": "Avery Stone",
                                        "hosts_present": "1", "when": ""})
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "Tick at least one computer", status_code=400)
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).status, PatchBatch.Status.PENDING)

    def test_time_in_the_past_is_refused(self):
        past = timezone.localtime(timezone.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        r = self.approve(when=past)
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "already passed", status_code=400)
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).status, PatchBatch.Status.PENDING)

    def test_unknown_computer_is_refused(self):
        r = self.approve(hosts=["Front desk PC", "Ghost PC"])
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "not on this request", status_code=400)

    def test_chosen_time_keeps_the_window_length(self):
        start = timezone.now() + timedelta(days=5)
        b = self.send(self.draft(window_start=start, window_end=start + timedelta(hours=2)))
        url = self.path(self.link_url())
        chosen = timezone.localtime(timezone.now() + timedelta(days=2)).replace(hour=3, minute=0, second=0, microsecond=0)
        self.approve(url=url, hosts=["Front desk PC", "Exam room 2 PC"],
                     when=timezone.localtime(chosen).strftime("%Y-%m-%dT%H:%M"))
        b.refresh_from_db()
        self.assertEqual(b.approved_start, chosen)
        self.assertEqual(b.approved_end, chosen + timedelta(hours=2))

    def test_after_choosing_a_new_time_the_pages_show_the_chosen_install_window(self):
        from django.utils.dateformat import format as dformat
        start = timezone.now() + timedelta(days=5)
        b = self.send(self.draft(window_start=start, window_end=start + timedelta(hours=3)))
        url = self.path(self.link_url())
        chosen = timezone.localtime(timezone.now() + timedelta(days=1)).replace(hour=21, minute=0, second=0, microsecond=0)
        r = self.approve(url=url, hosts=["Front desk PC", "Exam room 2 PC"],
                         when=timezone.localtime(chosen).strftime("%Y-%m-%dT%H:%M"))
        chosen_txt = dformat(timezone.localtime(chosen), "D, M j, g:i A")
        old_txt = dformat(timezone.localtime(start), "D, M j, g:i A")
        # the confirmation page the approver lands on shows the time they picked
        self.assertContains(r, chosen_txt)
        self.assertNotContains(r, old_txt)
        # and so does the request page when they come back to it
        r = self.portal_get(url)
        self.assertContains(r, chosen_txt)
        self.assertNotContains(r, old_txt)
        # staff pages: the batch detail and the approvals list Window column
        self.client.force_login(self.staff)
        r = self.client.get(f"/approvals/{b.pk}/")
        self.assertContains(r, chosen_txt)
        self.assertNotContains(r, old_txt)
        r = self.client.get("/approvals/?show=all")
        self.assertContains(r, dformat(timezone.localtime(chosen), "M j, g:i A"))

    def test_decline_records_no_scope(self):
        self.portal_post(self.url, {"decision": "decline", "hosts_present": "1", "hosts": ["Front desk PC"]})
        b = PatchBatch.objects.get(pk=self.batch.pk)
        self.assertEqual(b.status, PatchBatch.Status.DECLINED)
        self.assertEqual(b.approved_hosts, [])
        self.assertIsNone(b.approved_start)


class PortalSessionTests(ApprovalBase):
    def setUp(self):
        super().setUp()
        self.batch = self.send(self.draft())

    def test_approver_sees_banner_and_can_decide(self):
        self.client.force_login(self.approver)
        r = self.portal_get("/portal/")
        self.assertContains(r, "Waiting for your approval")
        r = self.portal_post(f"/portal/approvals/{self.batch.pk}/", {"decision": "approve", "typed_name": "Avery Stone"})
        self.assertContains(r, "Approved. Thank you")
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).decided_via, "portal")

    def test_non_approver_can_view_not_decide(self):
        self.client.force_login(self.viewer)
        self.assertNotContains(self.portal_get("/portal/"), "Waiting for your approval")
        r = self.portal_get(f"/portal/approvals/{self.batch.pk}/")
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Approve updates</button>")
        r = self.portal_post(f"/portal/approvals/{self.batch.pk}/", {"decision": "approve", "typed_name": "Robin Lee"})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(PatchBatch.objects.get(pk=self.batch.pk).status, PatchBatch.Status.PENDING)

    def test_other_client_gets_404_and_drafts_are_hidden(self):
        self.client.force_login(self.other)
        self.assertEqual(self.portal_get(f"/portal/approvals/{self.batch.pk}/").status_code, 404)
        self.assertNotContains(self.portal_get("/portal/approvals/"), "December security")
        d = self.draft()
        self.client.force_login(self.approver)
        self.assertEqual(self.portal_get(f"/portal/approvals/{d.pk}/").status_code, 404)

    def test_staff_pages_not_on_portal_host(self):
        self.client.force_login(self.staff)
        for p in ["/approvals/", f"/approvals/{self.batch.pk}/", "/clients/"]:
            self.assertEqual(self.client.get(p, HTTP_HOST=PORTAL).status_code, 404)


class StaffPageTests(ApprovalBase):
    def test_client_pages_operator_only(self):
        self.client.force_login(self.approver)
        for p in ["/clients/", f"/clients/{self.a.pk}/", "/approvals/", "/approvals/new/"]:
            self.assertEqual(self.client.get(p).status_code, 404, p)

    def test_add_client_and_people(self):
        self.client.force_login(self.staff)
        r = self.client.post("/clients/", {"name": "Clinic C", "billing_mode": "hourly"})
        c = Client.objects.get(name="Clinic C")
        self.assertRedirects(r, f"/clients/{c.pk}/")
        r = self.client.post(f"/clients/{c.pk}/", {"action": "add_user", "first_name": "Jo", "last_name": "Park",
                                                   "email": "Jo@C.example.test", "can_approve_changes": "on",
                                                   "send_welcome": "on"})
        u = User.objects.get(email="jo@c.example.test")
        self.assertEqual((u.role, u.client, u.can_approve_changes, u.has_usable_password()),
                         (User.Role.CLIENT, c, True, False))
        self.assertFalse(u.is_staff)
        self.assertTrue(any("client portal" in m.subject and m.to == [u.email] for m in mail.outbox))
        self.assertIn(f"https://{PORTAL}/portal/", mail.outbox[-1].body)
        # duplicate address refused
        r = self.client.post(f"/clients/{c.pk}/", {"action": "add_user", "first_name": "X", "last_name": "Y",
                                                   "email": "manager@a.example.test"})
        self.assertContains(r, "already uses this address")
        # toggles
        self.client.post(f"/clients/{c.pk}/", {"action": "toggle_approver", "user": u.pk})
        u.refresh_from_db()
        self.assertFalse(u.can_approve_changes)
        self.client.post(f"/clients/{c.pk}/", {"action": "toggle_active", "user": u.pk})
        u.refresh_from_db()
        self.assertFalse(u.is_active)
        # can't touch another client's user through this page
        r = self.client.post(f"/clients/{c.pk}/", {"action": "toggle_active", "user": self.approver.pk})
        self.assertEqual(r.status_code, 404)

    def test_staff_create_draft_and_send(self):
        self.client.force_login(self.staff)
        r = self.client.post("/approvals/new/", {
            "client": self.a.pk, "title": "January updates", "summary": "",
            "hosts_text": "Front desk PC | Workstation [restart]\n- Windows update\n\nLaptop\n- Zoom fix"})
        b = PatchBatch.objects.get(title="January updates")
        self.assertRedirects(r, f"/approvals/{b.pk}/")
        self.assertEqual(b.hosts[0], {"name": "Front desk PC", "role": "Workstation", "reboot": True, "changes": ["Windows update"]})
        self.assertContains(self.client.get(f"/approvals/{b.pk}/"), "Avery Stone")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/approvals/{b.pk}/action/", {"action": "send"})
        b.refresh_from_db()
        self.assertEqual(b.status, PatchBatch.Status.PENDING)
        self.assertEqual(len([m for m in mail.outbox if "Approval needed" in m.subject]), 1)
        # editing after send is refused
        r = self.client.get(f"/approvals/{b.pk}/edit/")
        self.assertRedirects(r, f"/approvals/{b.pk}/")

    def test_hosts_text_errors(self):
        self.client.force_login(self.staff)
        r = self.client.post("/approvals/new/", {"client": self.a.pk, "title": "x", "hosts_text": "- orphan change\nPC"})
        self.assertContains(r, "needs a computer line above it")
        self.assertContains(r, "add at least one change")


@mock.patch.dict(os.environ, {"TIMETRAX_API_KEY": "k" * 40})
class ApiTests(ApprovalBase):
    H = {"HTTP_AUTHORIZATION": "Bearer " + "k" * 40, "REMOTE_ADDR": "127.0.0.1"}

    def post(self, path, body):
        return self.client.post(path, json.dumps(body), content_type="application/json", **self.H)

    def test_create_draft_cannot_send_or_approve(self):
        r = self.post("/api/v1/patch-batches/", {"client_id": self.a.pk, "title": "From scanner",
                                                 "hosts": HOSTS, "external_ref": "VS-42"})
        self.assertEqual(r.status_code, 201, r.content)
        d = r.json()["data"]
        self.assertEqual((d["status"], d["created_via"], d["content_hash"]), ("draft", "api", None))
        self.assertEqual(len(mail.outbox), 0)
        # no way to move it forward from the API
        r = self.client.patch(f"/api/v1/patch-batches/{d['id']}/", json.dumps({"status": "approved"}),
                              content_type="application/json", **self.H)
        self.assertEqual(r.status_code, 405)
        r = self.post(f"/api/v1/patch-batches/{d['id']}/result/", {"status": "applied", "content_hash": "x"})
        self.assertEqual(r.status_code, 409)

    def test_validation(self):
        r = self.post("/api/v1/patch-batches/", {"client_id": self.a.pk, "title": "t", "hosts": [{"name": "PC"}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("hosts", r.json()["error"]["fields"])

    def test_result_only_with_approved_hash(self):
        b = self.send(self.draft())
        approvals.decide(b, self.approver, True, "Avery Stone")
        b.refresh_from_db()
        r = self.post(f"/api/v1/patch-batches/{b.pk}/result/", {"status": "applied", "content_hash": "0" * 64})
        self.assertEqual(r.status_code, 409)
        r = self.post(f"/api/v1/patch-batches/{b.pk}/result/", {"status": "verified", "content_hash": b.approved_hash,
                                                               "note": "Rescan clean"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["data"]["status"], "verified")
        r = self.client.get(f"/api/v1/patch-batches/?status=verified", **self.H)
        self.assertEqual(r.json()["meta"]["total"], 1)
        r = self.client.get(f"/api/v1/patch-batches/{b.pk}/", **self.H)
        d = r.json()["data"]
        self.assertEqual(d["approved_hosts"], ["Front desk PC", "Exam room 2 PC"])
        self.assertIn("approved_start", d)
        self.assertIn("approved_end", d)

    def test_send_draft_emails_approver_and_freezes(self):
        r = self.post("/api/v1/patch-batches/", {"client_id": self.a.pk, "title": "From scanner",
                                                 "hosts": HOSTS, "external_ref": "VS-43"})
        bid = r.json()["data"]["id"]
        with self.captureOnCommitCallbacks(execute=True):
            r = self.post(f"/api/v1/patch-batches/{bid}/send/", {})
        self.assertEqual(r.status_code, 200, r.content)
        d = r.json()["data"]
        self.assertEqual(d["status"], "pending")
        self.assertEqual(d["recipients"], ["manager@a.example.test"])
        self.assertTrue(d["content_hash"])
        self.assertTrue(any("Approval needed" in m.subject and "manager@a.example.test" in m.to for m in mail.outbox))

    def test_send_refuses_non_draft_and_unknown(self):
        b = self.send(self.draft())
        r = self.post(f"/api/v1/patch-batches/{b.pk}/send/", {})
        self.assertEqual(r.status_code, 409)
        r = self.post("/api/v1/patch-batches/999999/send/", {})
        self.assertEqual(r.status_code, 404)

    def test_send_requires_key(self):
        b = self.draft()
        r = self.client.post(f"/api/v1/patch-batches/{b.pk}/send/", "{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)
