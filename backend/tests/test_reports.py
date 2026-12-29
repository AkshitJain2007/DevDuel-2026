"""Participant reporting and the restricted, single-case staff workflow."""

from datetime import timedelta
from unittest.mock import call, patch
from uuid import UUID, uuid4

from django.contrib.auth.models import Permission, User
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, OperationalError, transaction
from django.test import Client
from django.utils.timezone import now
from rest_framework.exceptions import NotFound

from core import staff
from core.access import chat_assignment
from core.models import Assignment, Event, Handover, Quest, Replay, Report, Run
from .test_lifecycle import LifecycleCase, quest_url, run_url
from .test_mutations import send, student_client
from .test_workflows import ASK, PING, ping_body

REPORTS = "/admin/core/report/"
PROFILES = "/admin/core/profile/"
REPORT_BODY = {"reason": "UNRESPONSIVE"}
REASON = "Confirmed with both participants"


def operator(name="operator", permissions=staff.RESOLVE):
    user = User.objects.create_user(name, is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(
        content_type__app_label="core", codename__in=[p.split(".")[1] for p in permissions]
    ))
    return user


def admin_client(user, path=REPORTS):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    client.get(path)
    if "csrftoken" in client.cookies:
        client.defaults["HTTP_X_CSRFTOKEN"] = client.cookies["csrftoken"].value
    return client


def decision(report, **changes):
    return {
        "action": "resolve_report", "_selected_action": str(report.pk), "confirm": "yes",
        "outcome": "DISMISS", "reason": REASON,
    } | changes


class ReportCase(LifecycleCase):
    def setUp(self):
        super().setUp()
        self.run = self.make_run(capacity=1)
        self.assignment = self.assigned(self.run)
        self.quest = self.assignment.quest
        self.detail = f"{ASK}/{self.quest.pk}"
        self.path = quest_url(self.quest, "report")
        self.link = {"assignmentId": str(self.assignment.pk)}

    def collect(self):
        self.write(self.r, self.detail + "/collect", self.link | {"authorized": True}, 200)
        return self.write(self.a, self.detail + "/code", {}, 200)["code"]

    def complete(self):
        code = self.collect()
        self.write(self.r, self.detail + "/verify", self.link | {"code": code}, 200)
        return Assignment.objects.get(pk=self.assignment.pk).completed_at

    def report(self, client=None, reason="UNRESPONSIVE"):
        receipt = self.write(client or self.a, self.path, {"reason": reason}, key=self.key)
        report = Report.objects.get(pk=receipt["id"])
        self.assertEqual(receipt, {"id": str(report.pk), "status": "OPEN"})
        return report


class ParticipantReportTests(ReportCase):
    def test_requester_opens_and_retries_once_with_no_private_fields(self):
        report = self.report()
        self.assertEqual(report.reporter, self.requester)
        self.assertEqual((report.quest, report.assignment), (self.quest, self.assignment))
        self.assertEqual((report.opened_status, report.reason), ("ACCEPTED", "UNRESPONSIVE"))
        self.assertEqual(self.report(), report)
        self.write(self.a, self.path, {"reason": "UNSAFE"}, 409, "KEY_REUSED", self.key)
        for client in (self.a, self.r):
            self.write(client, self.path, REPORT_BODY, 409, "DUPLICATE")
            detail = self.envelope(client.get(self.detail))
            self.assertTrue(detail["quest"]["onHold"])
            self.assertFalse(detail["canChat"])
            self.assertNotIn("reason", detail["quest"])
        self.assertEqual(Event.objects.get().action, "REPORT")
        self.assertEqual(Replay.objects.get().resource_id, report.pk)
        self.assertEqual(Report.objects.count(), 1)
        self.notify.assert_called_once_with(
            recipient_id=self.runner.pk, kind="REPORTED", quest_id=self.quest.pk
        )
        self.assertEqual(self.slots(), 0)

    def test_strict_input_session_csrf_and_participant_authorization(self):
        self.write(self.client, self.path, REPORT_BODY, 403, "CSRF")
        self.envelope(self.post(self.path, REPORT_BODY, self.bootstrap(),
                                HTTP_IDEMPOTENCY_KEY=str(uuid4())), 401, "LOGIN_REQUIRED")
        self.envelope(self.a.post(self.path, REPORT_BODY, content_type="application/json"), 400, "INVALID")
        self.write(self.b, self.path, REPORT_BODY, 404, "NOT_FOUND")
        self.write(self.a, f"{ASK}/{uuid4()}/report", REPORT_BODY, 404, "NOT_FOUND")
        for body in ({}, {"reason": "OTHER"}, {"reason": "unsafe"}, {"reason": None},
                     REPORT_BODY | self.link, REPORT_BODY | {"reporter": str(uuid4())}):
            self.write(self.a, self.path, body, 400, "INVALID")
        self.assertFalse(Report.objects.exists())
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(Quest.objects.get().on_hold)

    def test_stale_runner_and_unassigned_work_are_not_reportable(self):
        self.write(self.r, run_url(self.run, "abort"), {}, 200)
        self.write(self.r, self.path, REPORT_BODY, 404, "NOT_FOUND")
        self.write(self.a, self.path, REPORT_BODY, 409, "INVALID_STATE")
        other = self.make_run(runner=self.other)
        self.write(self.b, self.detail + "/accept", {"runId": str(other.pk), "expectedStatus": "PENDING"}, 200)
        self.write(self.r, self.path, REPORT_BODY, 404, "NOT_FOUND")
        report = self.report(self.b, "WRONG_PARCEL")
        self.assertNotEqual(report.assignment_id, self.assignment.pk)
        self.assertEqual(report.assignment.run_id, other.pk)

    def test_expired_run_before_reporting_releases_work_exactly_once(self):
        with patch("core.expiry.timezone.now", return_value=self.run.expires_at):
            self.write(self.a, self.path, REPORT_BODY, 410, "EXPIRED")
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertIsNotNone(Assignment.objects.get().released_at)
        self.assertFalse(Report.objects.exists())
        self.assertFalse(Replay.objects.exists())

    def test_hold_blocks_collection_cancel_chat_and_automatic_release(self):
        self.report(self.r, "UNSAFE")
        self.write(self.a, self.detail + "/cancel", {}, 409, "ON_HOLD")
        self.write(self.r, self.detail + "/collect", self.link | {"authorized": True}, 409, "ON_HOLD")
        for user in (self.runner, self.requester):
            with self.assertRaises(NotFound):
                chat_assignment(user=user, quest_id=self.quest.pk, assignment_id=self.assignment.pk)
        self.write(self.r, run_url(self.run, "lock"), {}, 200)
        self.write(self.r, run_url(self.run, "abort"), {}, 200)
        self.assertEqual(Run.objects.get().status, "ABORTED")
        self.assertEqual(Quest.objects.get().run_id, self.run.pk)
        self.assertIsNone(Assignment.objects.get().released_at)
        self.write(self.r, PING, ping_body(self.gate), 409, "RUN_EXISTS")

    def test_collected_report_invalidates_code_and_blocks_verification(self):
        code = self.collect()
        self.notify.reset_mock()
        report = self.report(self.r, "WRONG_PARCEL")
        self.assertEqual(report.opened_status, "COLLECTED")
        self.assertFalse(Handover.objects.get().digest)
        self.assertIsNone(Handover.objects.get().used_at)
        self.write(self.a, self.detail + "/code", {}, 409, "ON_HOLD")
        self.write(self.r, self.detail + "/verify", self.link | {"code": code}, 409, "ON_HOLD")
        self.assertIsNone(Assignment.objects.get().completed_at)
        self.notify.assert_called_once_with(
            recipient_id=self.requester.pk, kind="REPORTED", quest_id=self.quest.pk
        )

    def test_completed_report_preserves_delivery_privacy_and_capacity(self):
        timestamp = self.complete()
        report = self.report()
        self.assertEqual(report.opened_status, "COMPLETED")
        self.assertEqual(Assignment.objects.get().completed_at, timestamp)
        self.assertEqual(self.slots(), 1)
        self.assertIsNone(self.envelope(self.r.get(self.detail))["parcelRef"])
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner"))[0]["onHold"], True)

    def test_open_uniqueness_and_resolution_completeness_in_database(self):
        report = self.report()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Report.objects.create(quest=self.quest, assignment=self.assignment, reporter=self.runner,
                                  reason="UNSAFE", opened_status="ACCEPTED")
        for fields in ({"reason": "OTHER"}, {"resolved_at": now()}, {"resolution": "CANCEL"},
                       {"resolution": "DELIVER", "resolved_at": now(), "resolved_by": self.runner,
                        "resolution_reason": REASON, "evidence": "Reference"}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Report.objects.filter(pk=report.pk).update(**fields)

    def test_three_successes_an_hour_across_sessions_and_quests(self):
        self.report()
        browser = student_client(self.requester)
        for index in range(3):
            quest = self.make_quest(run=self.run, status="COMPLETED", parcel_ref=f"PKG-PAST{index}")
            moment = now()
            Assignment.objects.create(quest=quest, run=self.run, accepted_at=moment,
                                      collected_at=moment, completed_at=moment)
            path = quest_url(quest, "report")
            if index < 2:
                self.write(browser, path, REPORT_BODY)
        limited = send(browser, uuid4(), REPORT_BODY, path)
        self.envelope(limited, 429, "LIMITED")
        self.assertIn(int(limited["Retry-After"]), range(1, 3601))
        self.report()
        self.assertEqual(Report.objects.count(), 3)
        boundary = now()
        Replay.objects.filter(key=self.key).update(created_at=boundary - timedelta(hours=1))
        with patch("core.mutations.timezone.now", return_value=boundary):
            self.write(browser, path, REPORT_BODY)
        self.assertEqual(Report.objects.count(), 4)

    def test_failed_notification_rolls_back_hold_generation_report_and_key(self):
        self.collect()
        previous = Handover.objects.get()
        self.notify.side_effect = OperationalError("Unavailable")
        self.write(self.a, self.path, REPORT_BODY, 503, "UNAVAILABLE", self.key)
        self.assertFalse(Quest.objects.get().on_hold)
        self.assertFalse(Report.objects.exists())
        self.assertFalse(Replay.objects.filter(scope="report").exists())
        self.assertFalse(Event.objects.filter(action="REPORT").exists())
        self.assertTrue(Handover.objects.get().digest == previous.digest)
        self.notify.side_effect = None
        self.report()


class StaffTests(ReportCase):
    def setUp(self):
        super().setUp()
        self.operator = operator()
        self.staff = admin_client(self.operator)

    def decide(self, report, **changes):
        response = self.staff.post(REPORTS, decision(report, **changes))
        self.assertEqual(response.status_code, 302)
        report.refresh_from_db()
        self.assertEqual(report.resolved_by_id, self.operator.pk)
        self.assertGreaterEqual(report.resolved_at, report.opened_at)
        self.assertEqual(report.resolution_reason, REASON)
        self.assertFalse(Quest.objects.get(pk=self.quest.pk).on_hold)
        return report

    def test_filtered_queue_confirmation_and_no_raw_admin_changes(self):
        report = self.report()
        queue = self.staff.get(REPORTS + "?state=open")
        self.assertContains(queue, str(report.pk))
        self.assertNotContains(queue, self.quest.parcel_ref)
        self.assertNotContains(queue, "delete_selected")
        self.assertNotContains(queue, self.requester.username)
        detail = self.staff.get(f"{REPORTS}{report.pk}/change/")
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, 'name="_save"')
        for endpoint in ("add/", f"{report.pk}/change/", f"{report.pk}/delete/"):
            self.assertEqual(self.staff.post(REPORTS + endpoint, {"resolution": "CANCEL"}).status_code, 403)
        self.assertEqual(self.staff.post(REPORTS, decision(report, action="delete_selected")).status_code, 403)
        initial = {"_selected_action": str(report.pk), "action": "resolve_report", "index": "0"}
        preview = self.staff.post(REPORTS, initial)
        self.assertContains(preview, "Confirm decision")
        self.assertNotContains(preview, self.quest.parcel_ref)
        self.assertIsNone(Report.objects.get().resolved_at)
        self.decide(report)
        self.assertNotContains(self.staff.get(REPORTS + "?state=open"), str(report.pk))
        self.assertContains(self.staff.get(REPORTS + "?state=resolved"), str(report.pk))

    def test_no_bulk_no_missing_permission_no_csrf_or_stale_actor(self):
        report = self.report()
        payload = decision(report)
        viewer = operator("viewer", ("core.view_report", "core.change_report"))
        inspection = admin_client(viewer)
        self.assertEqual(inspection.get(REPORTS).status_code, 200)
        self.assertEqual(inspection.post(REPORTS, payload).status_code, 403)
        self.assertEqual(self.staff.post(REPORTS, payload | {"select_across": "1"}).status_code, 403)
        self.assertEqual(self.staff.post(REPORTS, payload | {"_selected_action": "bad"}).status_code, 403)
        self.assertEqual(self.staff.post(REPORTS, payload | {
            "_selected_action": [str(report.pk), str(uuid4())]
        }).status_code, 403)
        self.assertEqual(self.staff.post(REPORTS, payload, HTTP_X_CSRFTOKEN="").status_code, 403)
        self.assertEqual(self.a.post(REPORTS, payload).status_code, 302)
        form = staff.ResolutionForm(payload)
        with self.assertRaises(PermissionDenied):
            staff.resolve_report(viewer, report.pk, form)
        self.assertTrue(self.operator.has_perm("core.resolve_report"))
        self.operator.user_permissions.clear()
        with self.assertRaises(PermissionDenied):
            staff.resolve_report(self.operator, report.pk, form)
        self.assertTrue(Quest.objects.get().on_hold)
        self.assertIsNone(Report.objects.get().resolved_at)

    def test_dismiss_keeps_collected_custody_without_reviving_code(self):
        code = self.collect()
        report = self.report()
        self.notify.reset_mock()
        self.decide(report)
        self.assertFalse(Handover.objects.get().digest)
        self.write(self.r, self.detail + "/verify", self.link | {"code": code}, 410, "CODE_EXPIRED")
        self.assertTrue(self.envelope(self.r.get(self.detail))["canChat"])
        self.assertEqual(Quest.objects.get().status, "COLLECTED")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertEqual(self.notify.call_count, 2)
        self.notify.assert_has_calls([call(recipient_id=u.pk, kind="RESOLVED", quest_id=self.quest.pk)
                                      for u in (self.runner, self.requester)], any_order=True)
        self.write(self.a, self.path, REPORT_BODY, 409, "INVALID_STATE", self.key)
        self.assertEqual(self.staff.post(REPORTS, decision(report)).status_code, 200)
        self.assertEqual(Event.objects.filter(action="STAFF_RESOLVED").count(), 1)
        later = self.write(self.a, self.path, REPORT_BODY)
        self.assertNotEqual(UUID(later["id"]), report.pk)
        self.assertEqual(Report.objects.filter(resolved_at=None).count(), 1)

    def test_expiry_freezes_report_then_dismissal_reconciles_once(self):
        report = self.report()
        with patch("core.expiry.timezone.now", return_value=self.run.expires_at):
            self.assertEqual(self.envelope(self.r.get(PING + "/mine"))[0]["status"], "EXPIRED")
            self.assertEqual(Quest.objects.get().status, "ACCEPTED")
            self.assertIsNone(Assignment.objects.get().released_at)
            self.decide(report)
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertIsNone(Quest.objects.get().run_id)
        self.assertEqual(Assignment.objects.get().released_at, self.run.expires_at)
        self.assertEqual(Event.objects.filter(action="RELEASE").count(), 1)
        self.envelope(self.r.get(self.detail), 404, "NOT_FOUND")

    def test_dismissal_after_both_deadlines_expires_request(self):
        report = self.report()
        with patch("core.expiry.timezone.now", return_value=self.quest.expires_at):
            self.decide(report)
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "EXPIRED")
        self.assertEqual(Assignment.objects.get().released_at, self.quest.expires_at)

    def test_verified_cancel_only_for_uncollected_work(self):
        report = self.report()
        for fields in ({"outcome": "CANCEL"}, {"outcome": "DISMISS", "reason": " "},
                       {"outcome": "DELIVER", "evidence": "desk record"},
                       {"outcome": "RETURN", "evidence": "desk record"}, {"outcome": "OTHER"}):
            self.assertEqual(self.staff.post(REPORTS, decision(report, **fields)).status_code, 200)
            self.assertIsNone(Report.objects.get().resolved_at)
            self.assertTrue(Quest.objects.get().on_hold)
        self.decide(report, outcome="CANCEL", verified_uncollected="yes")
        self.assertTrue(report.verified_uncollected)
        self.assertEqual(Quest.objects.get().status, "CANCELLED")
        self.assertEqual(Assignment.objects.get().release_reason, "CANCELLED")
        self.assertEqual(self.slots(), 1)
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner"))[0]["status"], "CANCELLED")
        self.envelope(self.r.get(self.detail), 404, "NOT_FOUND")

    def test_documented_return_ends_custody_without_recording_delivery(self):
        self.collect()
        report = self.report()
        self.write(self.r, run_url(self.run, "lock"), {}, 200)
        for fields in ({"outcome": "RETURN", "evidence": "   "}, {"outcome": "DELIVER"},
                       {"outcome": "CANCEL", "verified_uncollected": "yes"}):
            response = self.staff.post(REPORTS, decision(report, **fields))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(Quest.objects.get().status, "COLLECTED")
            self.assertTrue(Quest.objects.get().on_hold)
        self.decide(report, outcome="RETURN", evidence="Gate log R-A")
        self.assertEqual(report.evidence, "Gate log R-A")
        item = Assignment.objects.get()
        self.assertIsNotNone(item.collected_at)
        self.assertEqual(item.returned_at, report.resolved_at)
        self.assertIsNone(item.completed_at)
        self.assertIsNone(item.released_at)
        self.assertEqual(Quest.objects.get().status, "CANCELLED")
        self.assertEqual(Run.objects.get().status, "CLOSED")
        self.assertFalse(Event.objects.filter(action="VERIFY").exists())
        self.assertEqual(Event.objects.get(action="STAFF_RESOLVED").actor_id, self.operator.pk)
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner"))[0]["status"], "CANCELLED")
        self.write(self.r, PING, ping_body(self.gate))

    def test_documented_delivery_has_distinct_audit_no_handover_verification(self):
        self.collect()
        report = self.report()
        self.decide(report, outcome="DELIVER", evidence="Desk log D-A")
        self.assertEqual(Assignment.objects.get().completed_at, report.resolved_at)
        self.assertEqual(Quest.objects.get().status, "COMPLETED")
        self.assertIsNone(Handover.objects.get().used_at)
        self.assertFalse(Handover.objects.get().digest)
        self.assertEqual(self.slots(), 1)
        event = Event.objects.get(action="STAFF_RESOLVED")
        self.assertEqual((event.actor_id, event.request_id), (self.operator.pk, report.pk))
        self.assertEqual(event.reason, "DELIVER")
        self.assertEqual((event.old_status, event.new_status), ("COLLECTED", "COMPLETED"))
        self.assertFalse(Event.objects.filter(action="VERIFY").exists())

    def test_completed_history_can_only_be_dismissed(self):
        completed = self.complete()
        report = self.report()
        for fields in ({"outcome": "CANCEL", "verified_uncollected": "yes"},
                       {"outcome": "RETURN", "evidence": "Log"}, {"outcome": "DELIVER", "evidence": "Log"}):
            self.assertEqual(self.staff.post(REPORTS, decision(report, **fields)).status_code, 200)
            self.assertTrue(Quest.objects.get().on_hold)
        self.decide(report)
        self.assertEqual(Quest.objects.get().status, "COMPLETED")
        self.assertEqual(Assignment.objects.get().completed_at, completed)
        self.assertEqual(Handover.objects.get().used_at, completed)

    def test_resolution_rolls_back_if_second_notice_fails(self):
        self.collect()
        report = self.report()
        self.notify.side_effect = [None, OperationalError("Offline")]
        payload = decision(report, outcome="RETURN", evidence="Gate record")
        self.assertEqual(self.staff.post(REPORTS, payload).status_code, 200)
        self.assertTrue(Quest.objects.get().on_hold)
        self.assertEqual(Quest.objects.get().status, "COLLECTED")
        self.assertIsNone(Report.objects.get().resolved_at)
        self.assertIsNone(Assignment.objects.get().returned_at)
        self.assertFalse(Event.objects.filter(action="STAFF_RESOLVED").exists())
        self.notify.side_effect = None
        self.decide(report, outcome="RETURN", evidence="Gate record")

    def test_overdue_filter_includes_frozen_custody_at_thirty_minutes(self):
        self.collect()
        self.report()
        cutoff = Assignment.objects.get().collected_at + timedelta(minutes=30)
        path = "/admin/core/assignment/?overdue=yes"
        self.assertEqual(self.staff.get(path).status_code, 403)
        self.operator.user_permissions.add(Permission.objects.get(
            content_type__app_label="core", codename="view_assignment"
        ))
        with patch("core.admin.timezone.now", return_value=cutoff - timedelta(microseconds=1)):
            self.assertNotContains(self.staff.get(path), str(self.assignment.pk))
        with patch("core.admin.timezone.now", return_value=cutoff):
            self.assertContains(self.staff.get(path), str(self.assignment.pk))

    def test_deactivation_revokes_access_but_preserves_report_and_custody(self):
        self.collect()
        report = self.report()
        path = PROFILES
        payload = {"action": "deactivate_student", "_selected_action": str(self.runner.profile.pk),
                   "confirm": "yes", "reason": REASON}
        self.assertEqual(self.staff.post(path, payload).status_code, 403)
        manager = operator("manager", staff.DEACTIVATE)
        console = admin_client(manager, path)
        self.assertEqual(console.post(path, payload | {"reason": " "}).status_code, 200)
        self.assertEqual(console.post(path, payload).status_code, 302)
        self.runner.refresh_from_db()
        self.assertFalse(self.runner.is_active)
        self.envelope(self.r.get(self.detail), 401, "LOGIN_REQUIRED")
        self.assertEqual(Quest.objects.get().status, "COLLECTED")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertTrue(Quest.objects.get().on_hold)
        event = Event.objects.get(action="DEACTIVATE")
        self.assertEqual((event.actor_id, event.profile_id, event.reason),
                         (manager.pk, self.runner.profile.pk, REASON))
        self.decide(report, outcome="RETURN", evidence="Desk record")
        self.assertIsNotNone(Assignment.objects.get().returned_at)

    def test_dismissal_after_abort_keeps_termination_cause(self):
        report = self.report()
        self.write(self.r, run_url(self.run, "abort"), {}, 200)
        self.decide(report)
        self.assertEqual(Run.objects.get().status, "ABORTED")
        self.assertEqual(Assignment.objects.get().release_reason, "RUN_ABORTED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertIsNone(Quest.objects.get().run_id)

    def test_rejected_private_notes_are_not_echoed_or_recorded(self):
        report = self.report()
        private = "https://example.invalid/private"
        response = self.staff.post(REPORTS, decision(report, reason=private))
        self.assertNotContains(response, private)
        self.assertFalse(Report.objects.get().resolution_reason)
        self.assertEqual(self.staff.get(REPORTS + "?evidence__startswith=private").status_code, 400)
        self.assertTrue(Quest.objects.get().on_hold)

    def test_stale_staff_resolution_rechecks_exact_assignment(self):
        report = self.report()
        another = self.make_run(runner=self.other)
        Assignment.objects.filter(pk=self.assignment.pk).update(run=another)
        response = self.staff.post(REPORTS, decision(report, outcome="CANCEL", verified_uncollected="yes"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Quest.objects.get().on_hold)
        self.assertIsNone(Report.objects.get().resolved_at)
        self.assertIsNone(Assignment.objects.get().released_at)

    def test_return_cannot_be_an_ordinary_release_or_delivery(self):
        self.collect()
        report = self.report()
        self.decide(report, outcome="RETURN", evidence="Gate log")
        for changes in ({"completed_at": now()}, {"released_at": now(), "release_reason": "CANCELLED"},
                        {"collected_at": None}, {"returned_at": now() - timedelta(minutes=1)}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Assignment.objects.filter(pk=self.assignment.pk).update(**changes)
