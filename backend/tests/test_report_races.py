"""Independent PostgreSQL clients contend on the replay claim or first shared run lock."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Event as ThreadEvent
from unittest.mock import patch
from uuid import uuid4

from django.db import connection, connections, transaction
from django.utils.timezone import now

from core.models import Assignment, Event, Handover, Quest, Replay, Report, Run
from core.services import location_summaries
from .test_lifecycle import quest_url, run_url
from .test_lifecycle_races import expire
from .test_mutation_races import worker
from .test_mutations import send, student_client
from .test_reports import REPORT_BODY, REPORTS, admin_client, decision, operator
from .test_workflow_races import WorkflowRaceCase


def resolve(client, payload, intercept):
    try:
        with connection.execute_wrapper(intercept):
            return client.post(REPORTS, payload).status_code
    finally:
        connections.close_all()


class ReportRaces(WorkflowRaceCase):
    def assert_frozen(self):
        report = Report.objects.get()
        self.assertIsNone(report.resolved_at)
        self.assertTrue(report.quest.on_hold)
        self.assertEqual(report.opened_status, report.quest.status)
        self.assertEqual(report.assignment.run_id, report.quest.run_id)
        self.assertIsNone(report.assignment.released_at)
        self.assertEqual(Event.objects.filter(action="REPORT").count(), 1)
        self.assertEqual(Replay.objects.filter(scope="report").count(), 1)
        return report

    def test_both_participants_report_simultaneously(self):
        path, _ = self.custody(collected=False)
        pair = self.race(
            (self.a, uuid4(), REPORT_BODY, path + "/report"),
            (self.r, uuid4(), {"reason": "UNSAFE"}, path + "/report"), at_run=True,
        )
        winner = self.assert_conflict(pair, 201, "DUPLICATE")
        self.assertEqual(winner["id"], str(self.assert_frozen().pk))
        self.notify.assert_called_once()

    def test_identical_report_keys_share_receipt(self):
        path, _ = self.custody()
        request = (self.r, uuid4(), REPORT_BODY, path + "/report")
        first, second = self.race(request, request)
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.json()["data"], second.json()["data"])
        self.assert_frozen()
        self.notify.assert_called_once()

    def test_last_report_slot_across_sessions(self):
        path, _ = self.custody()
        client = student_client(self.a)
        run = Run.objects.get()
        paths = [path + "/report"]
        for i in range(3):
            at = now()
            quest = Quest.objects.create(
                requester=self.a, run=run, location=self.gate, parcel_ref=f"PKG-OLD{i}",
                status="COMPLETED", expires_at=run.expires_at, size="SMALL", authorized=True, prepaid=True,
            )
            Assignment.objects.create(quest=quest, run=run, accepted_at=at, collected_at=at, completed_at=at)
            paths.append(quest_url(quest, "report"))
        for url in paths[:2]:
            self.assertEqual(send(client, uuid4(), REPORT_BODY, url).status_code, 201)
        winner, denied = self.race(*[(self.a, uuid4(), REPORT_BODY, url) for url in paths[2:]])
        self.assertEqual((winner.status_code, denied.status_code), (201, 429))
        self.assertGreater(int(denied["Retry-After"]), 0)
        self.assertEqual(Report.objects.count(), 3)
        self.assertEqual(Quest.objects.filter(on_hold=True).count(), 3)
        self.assertEqual(Replay.objects.count(), 3)

    def test_report_versus_collection(self):
        path, link = self.custody(collected=False)
        pair = self.race(
            (self.a, uuid4(), REPORT_BODY, path + "/report"),
            (self.r, uuid4(), link | {"authorized": True}, path + "/collect"), at_run=True,
        )
        report = self.assert_frozen()
        if report.opened_status == "ACCEPTED":
            self.assertEqual([r.status_code for r in pair], [201, 409])
            self.assertEqual(pair[1].json()["error"]["code"], "ON_HOLD")
            self.assertIsNone(report.assignment.collected_at)
        else:
            self.assertEqual([r.status_code for r in pair], [200, 201])
            self.assertEqual(report.opened_status, "COLLECTED")
            self.assertIsNotNone(report.assignment.collected_at)
        self.assertEqual(location_summaries()[0]["openSlots"], 0)

    def test_report_versus_verification(self):
        path, link = self.custody()
        issued = send(student_client(self.a), uuid4(), {}, path + "/code")
        self.assertEqual(issued.status_code, 200)
        body = link | {"code": issued.json()["data"]["code"]}
        pair = self.race(
            (self.a, uuid4(), REPORT_BODY, path + "/report"),
            (self.r, uuid4(), body, path + "/verify"), at_run=True,
        )
        report = self.assert_frozen()
        handover = Handover.objects.get()
        self.assertFalse(handover.digest)
        if report.opened_status == "COLLECTED":
            self.assertEqual([r.status_code for r in pair], [201, 409])
            self.assertEqual(pair[1].json()["error"]["code"], "ON_HOLD")
            self.assertIsNone(handover.used_at)
            self.assertIsNone(report.assignment.completed_at)
        else:
            self.assertEqual([r.status_code for r in pair], [200, 201])
            self.assertEqual(report.opened_status, "COMPLETED")
            self.assertIsNotNone(handover.used_at)
            self.assertEqual(handover.used_at, report.assignment.completed_at)

    def test_report_versus_cancellation(self):
        path, _ = self.custody(collected=False)
        pair = self.race(
            (self.r, uuid4(), REPORT_BODY, path + "/report"),
            (self.a, uuid4(), {}, path + "/cancel"), at_run=True,
        )
        if Report.objects.exists():
            self.assert_frozen()
            self.assertEqual([r.status_code for r in pair], [201, 409])
            self.assertEqual(pair[1].json()["error"]["code"], "ON_HOLD")
        else:
            self.assertEqual([r.status_code for r in pair], [200, 404])
            self.assertEqual(Quest.objects.get().status, "CANCELLED")
            self.assertEqual(Assignment.objects.get().release_reason, "CANCELLED")
        self.assertEqual(Replay.objects.count(), 1)
        self.assertEqual(Event.objects.count(), 1)

    def test_report_versus_abort(self):
        path, _ = self.custody(collected=False)
        run = Run.objects.get()
        pair = self.race(
            (self.a, uuid4(), REPORT_BODY, path + "/report"),
            (self.r, uuid4(), {}, run_url(run, "abort")), at_run=True,
        )
        self.assertEqual(Run.objects.get().status, "ABORTED")
        if Report.objects.exists():
            self.assert_frozen()
            self.assertEqual([r.status_code for r in pair], [200, 201])
        else:
            self.assertEqual([r.status_code for r in pair], [200, 404])
            self.assertEqual(Quest.objects.get().status, "PENDING")
            self.assertEqual(Assignment.objects.get().release_reason, "RUN_ABORTED")

    def test_expiry_versus_report_at_acceptance_deadline(self):
        path, _ = self.custody(collected=False)
        opening = partial(worker, student_client(self.a), uuid4(), REPORT_BODY, path + "/report")
        with patch("core.expiry.timezone.now", return_value=Run.objects.get().expires_at):
            _, response = self.parallel([expire, opening])
        self.assertIn(response.status_code, (404, 410))
        self.assertFalse(Report.objects.exists())
        self.assertFalse(Quest.objects.get().on_hold)
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Assignment.objects.get().release_reason, "RUN_EXPIRED")
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["EXPIRE_RUN", "RELEASE"])

    def test_expiry_versus_collected_report_preserves_custody(self):
        path, _ = self.custody()
        opening = partial(worker, student_client(self.a), uuid4(), REPORT_BODY, path + "/report")
        with patch("core.expiry.timezone.now", return_value=Run.objects.get().expires_at):
            _, response = self.parallel([expire, opening])
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(self.assert_frozen().opened_status, "COLLECTED")
        self.assertEqual(Event.objects.filter(action="EXPIRE_RUN").count(), 1)

    def test_competing_staff_decisions_commit_one_outcome(self):
        path, _ = self.custody()
        self.assertEqual(send(student_client(self.a), uuid4(), REPORT_BODY, path + "/report").status_code, 201)
        report = self.assert_frozen()
        self.notify.reset_mock()
        clients = [admin_client(operator(name)) for name in ("first", "second")]
        results = self.parallel([
            partial(resolve, client, decision(report, outcome=outcome, evidence="Desk record"))
            for client, outcome in zip(clients, ("RETURN", "DELIVER"), strict=True)
        ])
        self.assertCountEqual(results, [302, 200])
        report.refresh_from_db()
        assignment = Assignment.objects.get()
        self.assertFalse(report.quest.on_hold)
        if report.resolution == "RETURN":
            self.assertEqual(report.quest.status, "CANCELLED")
            self.assertIsNone(assignment.completed_at)
            self.assertEqual(assignment.returned_at, report.resolved_at)
        else:
            self.assertEqual(report.resolution, "DELIVER")
            self.assertEqual(report.quest.status, "COMPLETED")
            self.assertEqual(assignment.completed_at, report.resolved_at)
            self.assertIsNone(assignment.returned_at)
        self.assertEqual(Event.objects.get(action="STAFF_RESOLVED").actor_id, report.resolved_by_id)
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(location_summaries()[0]["openSlots"], 1)

    def test_staff_permission_revoked_during_lock_wait(self):
        path, _ = self.custody()
        self.assertEqual(send(student_client(self.a), uuid4(), REPORT_BODY, path + "/report").status_code, 201)
        report = self.assert_frozen()
        actor = operator()
        client = admin_client(actor)
        waiting = ThreadEvent()

        def intercept(execute, sql, params, many, context):
            if 'FROM "core_run"' in sql and "FOR UPDATE" in sql:
                waiting.set()
            return execute(sql, params, many, context)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Run.objects.select_for_update().get()
                future = pool.submit(resolve, client, decision(report), intercept)
                self.assertTrue(waiting.wait(10))
                actor.user_permissions.clear()
            self.assertEqual(future.result(timeout=15), 403)
        self.assert_frozen()
        self.assertFalse(Event.objects.filter(action="STAFF_RESOLVED").exists())
