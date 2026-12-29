from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now

from core import workflow_reads
from core.models import (
    Assignment, Event, Location, LoginWindow, Quest, QuestStatus, Replay, Run, RunStatus, Skip,
)
from core.workflow_serializers import QuestOutput
from .support import API, LOCATIONS, FoundationCase
from .test_mutations import send, student_client

ASK = API + "quests"
PING = API + "runs"


def ask_body(gate, **overrides):
    return {"locationId": str(gate.pk), "parcelRef": "PKG-OPEN1", "size": "SMALL",
            "prepaid": True, "authorized": True} | overrides


def ping_body(gate, **overrides):
    return {"locationId": str(gate.pk), "capacity": 2, "durationMinutes": 10} | overrides


def accept_url(quest):
    return f"{ASK}/{quest.pk}/accept"


def accept_body(run, status="PENDING"):
    return {"runId": str(run.pk), "expectedStatus": status}


class WorkflowCase(FoundationCase):
    def setUp(self):
        super().setUp()
        self.a = student_client(self.requester)
        self.b = student_client(self.other)
        self.r = student_client(self.runner)
        self.key = uuid4()
        self.notify = self.enterContext(patch("comms.services.notify"))

    def write(self, client, path, data, status=201, error=None, key=None):
        return self.envelope(send(client, key or uuid4(), data, path), status, error)

    def slots(self):
        return self.envelope(self.a.get(LOCATIONS))[0]["openSlots"]


class AskTests(WorkflowCase):
    def test_open_history_detail_privacy_and_replay(self):
        body = ask_body(self.gate)
        result = self.write(self.a, ASK, body, key=self.key)
        quest = Quest.objects.get()
        self.assertEqual(quest.expires_at - quest.created_at, timedelta(minutes=30))
        self.assertEqual(UUID(result["id"]), quest.pk)
        self.assertEqual(result["status"], "PENDING")
        self.assertEqual(result["requester"]["id"], str(self.requester.profile.pk))
        for field in ("runner", "runId", "assignmentId", "holdUntil"):
            self.assertIsNone(result[field])
        self.assertNotIn("parcelRef", result)
        self.assertEqual(self.envelope(self.a.get(ASK + "/mine?as=requester")), [result])
        path = f"{ASK}/{quest.pk}"
        detail = self.envelope(self.a.get(path))
        self.assertEqual(detail, {"quest": result, "parcelRef": body["parcelRef"], "canChat": False})
        self.envelope(self.b.get(path), 404, "NOT_FOUND")
        self.assertEqual(self.write(self.a, ASK, body, key=self.key), result)
        self.write(self.a, ASK, body | {"size": "MEDIUM"}, 409, "KEY_REUSED", self.key)
        self.assertEqual(Event.objects.get().action, "ASK")
        self.assertEqual(Replay.objects.count(), 1)
        self.notify.assert_not_called()

    def test_bad_payload_auth_and_csrf(self):
        valid = ask_body(self.gate)
        self.envelope(send(self.client, self.key, valid, ASK), 403, "CSRF")
        for patch_data in ({"size": "LARGE"}, {"prepaid": "true"}, {"authorized": 1},
                           {"prepaid": False}, {"authorized": False}, {"requester": 1},
                           {"runId": None}, {"locationId": 5}, {"parcelRef": "PKG-bad"},
                           {"parcelRef": "PKG-ABCD\n"}, {"parcelRef": "PKG-ABC"}):
            with self.subTest(fields=patch_data):
                self.write(self.a, ASK, valid | patch_data, 400, "INVALID")
        self.assertFalse(Quest.objects.exists())
        self.assertFalse(Replay.objects.exists())

    def test_duplicate_label_duplicate_actor_and_rejected_attempt_quota(self):
        valid = ask_body(self.gate)
        self.write(self.a, ASK, valid, key=self.key)
        self.write(self.b, ASK, valid, 409, "DUPLICATE")
        for i in range(4):
            self.write(self.a, ASK, valid | {"parcelRef": f"PKG-NEXT{i}"}, 409, "DUPLICATE")
        response = send(self.a, uuid4(), valid, ASK)
        self.envelope(response, 429, "LIMITED")
        self.assertIn(int(response["Retry-After"]), range(1, 61))
        self.write(self.a, ASK, valid, key=self.key)
        self.assertEqual(Quest.objects.count(), 1)
        self.assertEqual(Replay.objects.count(), 1)

    def test_location_and_target_validation(self):
        closed = Location.objects.create(name="Closed", enabled=False)
        self.write(self.a, ASK, ask_body(closed), 409, "CLOSED")
        run = self.make_run()
        body = ask_body(self.gate, runId=str(run.pk))
        self.write(self.r, ASK, body, 403, "SELF")
        gate = Location.objects.create(name="Elsewhere")
        self.write(self.a, ASK, body | {"locationId": str(gate.pk)}, 400, "INVALID")
        self.write(self.a, ASK, body | {"runId": str(uuid4())}, 404, "NOT_FOUND")
        Run.objects.update(status=RunStatus.LOCKED)
        self.write(self.a, ASK, body, 409, "CLOSED")
        self.assertFalse(Quest.objects.exists())

    def test_held_earliest_deadline_and_full(self):
        run = self.make_run(capacity=1, expires_at=now() + timedelta(seconds=35))
        body = ask_body(self.gate, runId=str(run.pk))
        result = self.write(self.a, ASK, body)
        self.assertEqual(result["status"], "HELD")
        self.assertEqual(Quest.objects.get().hold_until, run.expires_at)
        self.assertEqual(self.slots(), 0)
        self.write(self.b, ASK, body | {"parcelRef": "PKG-NEXT"}, 409, "FULL")
        self.assertEqual(Quest.objects.count(), 1)
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner")), [result])
        self.notify.assert_called_once_with(
            recipient_id=self.runner.pk, kind="HELD", quest_id=Quest.objects.get().pk
        )

    def test_expired_pending_does_not_block_new_ask(self):
        old = self.make_quest(created_at=now() - timedelta(hours=1), expires_at=now())
        self.write(self.a, ASK, ask_body(self.gate, parcelRef=old.parcel_ref))
        old.refresh_from_db()
        self.assertEqual(old.status, "EXPIRED")
        self.assertEqual(Quest.objects.filter(status="PENDING").count(), 1)


class PingTests(WorkflowCase):
    def test_ping_discovery_roles_history_and_replay(self):
        body = ping_body(self.gate)
        result = self.write(self.r, PING, body, key=self.key)
        run = Run.objects.get()
        self.assertEqual(run.expires_at - run.created_at, timedelta(minutes=10))
        self.assertEqual(result["runner"], {"id": str(self.runner.profile.pk), "alias": "Moon"})
        self.assertEqual((result["available"], result["capacity"], result["status"]), (2, 2, "OPEN"))
        url = f"{PING}?locationId={self.gate.pk}"
        self.assertEqual(self.envelope(self.r.get(url)), [])
        self.assertEqual(self.envelope(self.a.get(url)), [result])
        self.assertEqual(self.envelope(self.r.get(PING + "/mine")), [result])
        self.assertEqual(self.envelope(self.b.get(PING + "/mine")), [])
        self.assertEqual(self.write(self.r, PING, body, key=self.key), result)
        self.write(self.r, PING, body | {"capacity": 1}, 409, "KEY_REUSED", self.key)
        self.assertEqual(Event.objects.get().action, "PING")
        self.write(self.r, ASK, ask_body(self.gate))
        self.assertEqual(self.slots(), 2)

    def test_invalid_quantities_durations_and_locations(self):
        for field, value in (("capacity", 0), ("capacity", 6), ("capacity", True),
                             ("capacity", "2"), ("durationMinutes", 8), ("durationMinutes", 10.0),
                             ("runner", 9), ("available", 2)):
            self.write(self.r, PING, ping_body(self.gate) | {field: value}, 400, "INVALID")
        Location.objects.update(enabled=False)
        self.write(self.r, PING, ping_body(self.gate), 409, "CLOSED")
        self.assertFalse(Run.objects.exists())
        for query in ("", "?locationId=bad", "?locationId=one&locationId=two"):
            self.envelope(self.a.get(PING + query), 400, "INVALID")

    def test_quota_shared_across_sessions_but_separate_from_ask(self):
        body = ping_body(self.gate)
        self.write(self.r, PING, body, key=self.key)
        for _ in range(4):
            self.write(self.r, PING, body, 409, "RUN_EXISTS")
        another = student_client(self.runner)
        response = send(another, uuid4(), body, PING)
        self.envelope(response, 429, "LIMITED")
        self.assertIn(int(response["Retry-After"]), range(1, 61))
        self.write(another, PING, body, key=self.key)
        self.write(another, ASK, ask_body(self.gate))
        self.write(self.a, PING, body)
        self.assertEqual(Run.objects.count(), 2)

    def test_prior_expired_run_reconciled_before_create(self):
        old = self.make_run(created_at=now() - timedelta(minutes=10), expires_at=now())
        self.write(self.r, PING, ping_body(self.gate, capacity=5, durationMinutes=15))
        old.refresh_from_db()
        self.assertEqual(old.status, RunStatus.EXPIRED)
        self.assertIsNotNone(old.ended_at)
        self.assertEqual(self.slots(), 5)

    def test_unresolved_custody_blocks_replacement_run(self):
        old = self.make_run(created_at=now() - timedelta(minutes=10), expires_at=now())
        quest = self.make_quest(run=old, status="COLLECTED")
        Assignment.objects.create(run=old, quest=quest, accepted_at=now() - timedelta(minutes=1),
                                  collected_at=now())
        self.write(self.r, PING, ping_body(self.gate), 409, "RUN_EXISTS")
        old.refresh_from_db()
        self.assertEqual(old.status, "EXPIRED")
        self.assertEqual(Run.objects.count(), 1)
        self.assertFalse(Replay.objects.exists())

    def test_owner_only_candidates_holds_first_no_private_reference(self):
        run = self.make_run()
        held = self.make_quest(run=run, status="HELD", hold_until=now() + timedelta(seconds=40))
        pending = self.make_quest(requester=self.other, parcel_ref="PKG-NEXT")
        self.make_quest(requester=self.runner, parcel_ref="PKG-SELF")
        url = f"{PING}/{run.pk}/candidates"
        self.envelope(self.a.get(url), 404, "NOT_FOUND")
        results = self.envelope(self.r.get(url))
        self.assertEqual([r["id"] for r in results], [str(held.pk), str(pending.pk)])
        self.assertTrue(all("parcelRef" not in r for r in results))
        self.envelope(self.r.get(f"{ASK}/{pending.pk}"), 404, "NOT_FOUND")
        Skip.objects.create(run=run, quest=pending)
        self.assertEqual(self.envelope(self.r.get(url)), [results[0]])
        Run.objects.update(capacity=1)
        self.assertEqual(self.envelope(self.r.get(url)), [results[0]])
        self.assertEqual(self.envelope(self.b.get(f"{PING}?locationId={self.gate.pk}")), [])

    def test_hold_timeout_returns_to_pool_and_releases_one_slot(self):
        run = self.make_run(capacity=1)
        quest = self.make_quest(run=run, status="HELD", created_at=now() - timedelta(minutes=1),
                                hold_until=now())
        path = f"{PING}/{run.pk}/candidates"
        self.assertEqual(self.envelope(self.r.get(path))[0]["status"], "PENDING")
        self.assertEqual(self.envelope(self.r.get(path))[0]["status"], "PENDING")
        self.assertEqual(self.slots(), 1)
        quest.refresh_from_db()
        self.assertIsNone(quest.run_id)
        self.assertIsNone(quest.hold_until)
        self.assertEqual(Event.objects.filter(action="RELEASE").count(), 1)


class AddTests(WorkflowCase):
    def test_open_ask_ping_add_history_and_replay(self):
        ask = self.write(self.a, ASK, ask_body(self.gate), key=self.key)
        ping = self.write(self.r, PING, ping_body(self.gate, capacity=1), key=self.key)
        run, quest = Run.objects.get(), Quest.objects.get()
        self.assertEqual(self.envelope(self.r.get(f"{PING}/{run.pk}/candidates")), [ask])
        accepted = self.write(self.r, accept_url(quest), accept_body(run), 200, key=self.key)
        assignment = Assignment.objects.get()
        self.assertEqual(accepted["status"], "ACCEPTED")
        self.assertEqual(accepted["assignmentId"], str(assignment.pk))
        self.assertEqual(accepted["runner"], ping["runner"])
        self.assertEqual((assignment.run, assignment.quest), (run, quest))
        self.assertEqual(self.slots(), 0)
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner")), [accepted])
        self.assertEqual(self.envelope(self.a.get(ASK + "/mine?as=requester")), [accepted])
        path = f"{ASK}/{quest.pk}"
        for client in (self.a, self.r):
            detail = self.envelope(client.get(path))
            self.assertEqual(detail, {"quest": accepted, "canChat": True, "parcelRef": quest.parcel_ref})
        self.envelope(self.b.get(path), 404, "NOT_FOUND")
        self.assertEqual(self.write(self.r, accept_url(quest), accept_body(run), 200, key=self.key),
                         accepted)
        self.assertEqual(self.write(self.a, ASK, ask_body(self.gate), key=self.key), accepted)
        self.assertEqual(self.write(self.r, PING, ping_body(self.gate, capacity=1),
                                    key=self.key)["available"], 0)
        self.write(self.r, accept_url(quest), accept_body(run, "HELD"), 409, "KEY_REUSED", self.key)
        self.assertEqual(list(Event.objects.order_by("created_at").values_list("action", flat=True)),
                         ["ASK", "PING", "ADD"])
        self.notify.assert_called_once_with(
            recipient_id=self.requester.pk, kind="ACCEPTED", quest_id=quest.pk
        )
        self.assertEqual(Replay.objects.count(), 3)

    def test_valid_hold_converts_at_zero_availability_and_cannot_be_stolen(self):
        run = self.make_run(capacity=1)
        another = self.make_run(runner=self.other)
        held = self.write(self.a, ASK, ask_body(self.gate, runId=str(run.pk)))
        quest = Quest.objects.get()
        self.assertEqual(quest.hold_until - quest.created_at, timedelta(seconds=60))
        self.assertEqual(self.slots(), 2)
        self.write(self.b, accept_url(quest), accept_body(another, "HELD"), 409, "TAKEN")
        self.write(self.r, accept_url(quest), accept_body(run), 409, "INVALID_STATE")
        self.assertEqual(self.envelope(self.r.get(f"{PING}/{run.pk}/candidates")), [held])
        accepted = self.write(self.r, accept_url(quest), accept_body(run, "HELD"), 200)
        self.assertEqual(accepted["runId"], str(run.pk))
        self.assertIsNone(accepted["holdUntil"])
        self.assertEqual(self.slots(), 2)
        self.assertEqual(Assignment.objects.count(), 1)

    def test_expired_hold_rejects_stale_add_and_commits_release(self):
        run = self.make_run(capacity=1)
        quest = self.make_quest(status="HELD", run=run, created_at=now() - timedelta(minutes=2),
                                hold_until=now())
        self.write(self.r, accept_url(quest), accept_body(run, "HELD"), 409, "INVALID_STATE")
        quest.refresh_from_db()
        self.assertEqual(quest.status, QuestStatus.PENDING)
        self.assertIsNone(quest.run_id)
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(Replay.objects.exists())
        self.assertEqual(self.slots(), 1)
        self.write(self.r, accept_url(quest), accept_body(run), 200)

    def test_nonowner_self_wrong_gate_and_malformed_actions(self):
        run = self.make_run()
        quest = self.make_quest()
        self.write(self.b, accept_url(quest), accept_body(run), 404, "NOT_FOUND")
        self.write(self.r, accept_url(quest), accept_body(run, "ACCEPTED"), 400, "INVALID")
        self.write(self.r, accept_url(quest), {"runId": str(run.pk)}, 400, "INVALID")
        Quest.objects.update(requester=self.runner)
        self.write(self.r, accept_url(quest), accept_body(run), 403, "SELF")
        Quest.objects.update(requester=self.requester, location=Location.objects.create(name="Other"))
        self.write(self.r, accept_url(quest), accept_body(run), 400, "INVALID")
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(Replay.objects.exists())

    def test_closed_skipped_frozen_and_disabled(self):
        run = self.make_run(status="LOCKED")
        quest = self.make_quest()
        self.write(self.r, accept_url(quest), accept_body(run), 409, "CLOSED")
        Run.objects.update(status="OPEN")
        Skip.objects.create(run=run, quest=quest)
        self.write(self.r, accept_url(quest), accept_body(run), 409, "INVALID_STATE")
        Quest.objects.update(on_hold=True)
        self.write(self.r, accept_url(quest), accept_body(run), 409, "ON_HOLD")
        Location.objects.update(enabled=False)
        self.write(self.r, accept_url(quest), accept_body(run), 409, "CLOSED")
        self.assertFalse(Assignment.objects.exists())

    def test_expired_quest_and_run_never_accept(self):
        run = self.make_run()
        quest = self.make_quest(created_at=now() - timedelta(hours=1), expires_at=now())
        self.write(self.r, accept_url(quest), accept_body(run), 410, "EXPIRED")
        quest.refresh_from_db()
        self.assertEqual(quest.status, "EXPIRED")
        second = self.make_quest()
        Run.objects.update(created_at=now() - timedelta(minutes=5), expires_at=now())
        self.write(self.r, accept_url(second), accept_body(run), 410, "EXPIRED")
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertFalse(Assignment.objects.exists())

    def test_rollback_when_notify_fails_and_retry_can_succeed(self):
        run = self.make_run(capacity=1)
        quest = self.make_quest()
        self.notify.side_effect = OperationalError("unavailable")
        self.write(self.r, accept_url(quest), accept_body(run), 503, "UNAVAILABLE", self.key)
        quest.refresh_from_db()
        self.assertEqual(quest.status, "PENDING")
        self.assertIsNone(quest.run_id)
        for model in (Assignment, Event, Replay):
            self.assertFalse(model.objects.exists())
        self.assertEqual(self.slots(), 1)
        self.notify.side_effect = None
        self.write(self.r, accept_url(quest), accept_body(run), 200, key=self.key)
        self.assertEqual(self.slots(), 0)

    def test_released_assignment_cannot_be_replayed(self):
        run = self.make_run()
        quest = self.make_quest()
        self.write(self.r, accept_url(quest), accept_body(run), 200, key=self.key)
        Run.objects.update(created_at=now() - timedelta(minutes=10), expires_at=now())
        self.write(self.r, accept_url(quest), accept_body(run), 404, "NOT_FOUND", self.key)
        self.assertIsNotNone(Assignment.objects.get().released_at)
        self.envelope(self.r.get(f"{ASK}/{quest.pk}"), 404, "NOT_FOUND")


class EligibilityTests(WorkflowCase):
    def test_student_membership_required_on_both_sides(self):
        run = self.make_run()
        User.objects.filter(pk=self.runner.pk).update(is_active=False)
        self.assertEqual(self.slots(), 0)
        self.assertEqual(self.envelope(self.a.get(f"{PING}?locationId={self.gate.pk}")), [])
        self.write(self.a, ASK, ask_body(self.gate, runId=str(run.pk)), 409, "CLOSED")
        User.objects.filter(pk=self.runner.pk).update(is_active=True)
        quest = self.make_quest()
        User.objects.filter(pk=self.requester.pk).update(is_staff=True)
        self.assertEqual(self.envelope(self.r.get(f"{PING}/{run.pk}/candidates")), [])
        self.write(self.r, accept_url(quest), accept_body(run), 403, "FORBIDDEN")
        self.assertFalse(Assignment.objects.exists())

    def test_no_detail_or_chat_for_mismatched_assignment(self):
        run = self.make_run()
        quest = self.make_quest(run=run, status="ACCEPTED")
        Assignment.objects.create(quest=quest, run=self.make_run(runner=self.other))
        path = f"{ASK}/{quest.pk}"
        self.envelope(self.r.get(path), 404, "NOT_FOUND")
        self.envelope(self.b.get(path), 404, "NOT_FOUND")
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner")), [])
        detail = self.envelope(self.a.get(path))
        self.assertFalse(detail["canChat"])
        self.assertIsNone(detail["quest"]["assignmentId"])

    def test_candidate_serialization_does_not_fetch_per_student(self):
        run = self.make_run()
        self.make_quest()

        def list_cost(expected):
            with CaptureQueriesContext(connection) as queries:
                items = QuestOutput(workflow_reads.candidates(self.runner, run.pk), many=True).data
                self.assertEqual(len(items), expected)
            return len(queries)

        cost = list_cost(1)
        self.make_quest(requester=self.other, parcel_ref="PKG-HELD", run=run, status="HELD",
                        hold_until=now() + timedelta(seconds=50))
        self.assertEqual(list_cost(2), cost)

    def test_quota_rolls_over_and_rejections_do_not_claim_keys(self):
        body = ask_body(self.gate)
        closed = Location.objects.create(name="Closed", enabled=False)
        for _ in range(5):
            self.write(self.a, ASK, ask_body(closed), 409, "CLOSED", self.key)
        self.write(self.a, ASK, body, 429, "LIMITED", self.key)
        self.assertFalse(Replay.objects.exists())
        LoginWindow.objects.update(attempts=[now() - timedelta(minutes=1)] * 5)
        self.write(self.a, ASK, body, key=self.key)
        self.assertEqual(len(LoginWindow.objects.get().attempts), 1)

    def test_invalid_history_and_no_key_no_effect(self):
        for query in ("", "?as=admin", "?as=requester&as=runner", "?as=runner&user=1"):
            self.envelope(self.a.get(ASK + "/mine" + query), 400, "INVALID")
        self.envelope(self.a.post(ASK, ask_body(self.gate), content_type="application/json"),
                      400, "INVALID")
        self.assertFalse(LoginWindow.objects.exists())
        self.assertFalse(Quest.objects.exists())


class ExpiryTests(WorkflowCase):
    def expired_run(self):
        return self.make_run(created_at=now() - timedelta(minutes=10), expires_at=now())

    def reconcile(self):
        output = StringIO()
        call_command("reconcile_expiry", stdout=output)
        return output.getvalue().strip()

    def test_command_releases_exactly_once_and_honors_quest_deadline(self):
        run = self.expired_run()
        timely = self.make_quest(run=run, status="ACCEPTED")
        overdue = self.make_quest(
            requester=self.other, parcel_ref="PKG-PAST", run=run, status="ACCEPTED",
            created_at=now() - timedelta(minutes=31), expires_at=now(),
        )
        for quest in (timely, overdue):
            Assignment.objects.create(quest=quest, run=run)
        self.assertEqual(self.reconcile(), "Reconciled 3 transitions.")
        self.assertEqual(self.reconcile(), "Reconciled 0 transitions.")
        self.assertEqual(Event.objects.count(), 3)
        self.assertEqual(self.notify.call_count, 3)
        run.refresh_from_db()
        self.assertEqual(run.status, "EXPIRED")
        for quest, status in ((timely, "PENDING"), (overdue, "EXPIRED")):
            quest.refresh_from_db()
            self.assertEqual(quest.status, status)
            self.assertIsNone(quest.run_id)
            self.assertIsNone(quest.hold_until)
            assignment = quest.assignments.get()
            self.assertEqual(assignment.release_reason, "RUN_EXPIRED")
            self.assertEqual(assignment.released_at, run.ended_at)
            self.envelope(self.r.get(f"{ASK}/{quest.pk}"), 404, "NOT_FOUND")
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner")), [])

    def test_expiry_preserves_custody_and_frozen_work(self):
        run = self.expired_run()
        frozen = self.make_quest(run=run, status="ACCEPTED", on_hold=True)
        collected = self.make_quest(requester=self.other, parcel_ref="PKG-KEPT",
                                    run=run, status="COLLECTED")
        Assignment.objects.create(quest=frozen, run=run)
        Assignment.objects.create(quest=collected, run=run, accepted_at=now() - timedelta(minutes=1),
                                  collected_at=now())
        self.assertEqual(self.reconcile(), "Reconciled 1 transitions.")
        self.assertEqual(self.reconcile(), "Reconciled 0 transitions.")
        self.assertEqual(run.quests.count(), 2)
        self.assertEqual(Assignment.objects.filter(released_at=None).count(), 2)
        self.assertFalse(self.envelope(self.r.get(f"{ASK}/{frozen.pk}"))["canChat"])
        self.assertTrue(self.envelope(self.r.get(f"{ASK}/{collected.pk}"))["canChat"])
        self.write(self.r, PING, ping_body(self.gate), 409, "RUN_EXISTS")

    def test_deadline_equality_releases_even_without_worker(self):
        run = self.make_run(capacity=1)
        at = now()
        quest = self.make_quest(run=run, status="HELD", created_at=at - timedelta(minutes=1),
                                hold_until=at)
        with patch("core.expiry.timezone.now", return_value=at):
            self.assertEqual(self.slots(), 1)
            self.write(self.r, accept_url(quest), accept_body(run, "HELD"), 409, "INVALID_STATE")
        quest.refresh_from_db()
        self.assertEqual(quest.status, "PENDING")
        self.assertEqual(Event.objects.get().action, "RELEASE")
