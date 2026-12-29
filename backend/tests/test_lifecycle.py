"""Lifecycle authorization, transitions and side effects on PostgreSQL."""

from datetime import timedelta
from io import StringIO
from unittest.mock import call, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.utils.timezone import now
from psycopg.errors import DeadlockDetected

from core import expiry
from core.models import Assignment, Event, Handover, Location, Profile, Quest, Replay, Run, Skip
from .test_workflows import ASK, PING, WorkflowCase, accept_body, accept_url, ping_body


def run_url(run, action):
    return f"{PING}/{run.pk}/{action}"


def quest_url(quest, action):
    return f"{ASK}/{quest.pk}/{action}"


def skip_body(run):
    return {"runId": str(run.pk)}


class LifecycleCase(WorkflowCase):
    def hold(self, run, **changes):
        return self.make_quest(**(dict(
            run=run, status="HELD", hold_until=now() + timedelta(seconds=50)
        ) | changes))

    def assigned(self, run, *, collected=False, **changes):
        quest = self.make_quest(run=run, status="COLLECTED" if collected else "ACCEPTED", **changes)
        return Assignment.objects.create(
            quest=quest, run=run, accepted_at=now(), collected_at=now() if collected else None
        )

    def candidates(self, client, run):
        return self.envelope(client.get(run_url(run, "candidates")))


class SkipTests(LifecycleCase):
    def test_skip_rejects_another_gate_ineligible_requester_and_closed_intake(self):
        run = self.make_run()
        quest = self.make_quest(location=Location.objects.create(name="Other gate"))
        path, body = quest_url(quest, "skip"), skip_body(run)
        self.write(self.r, path, body, 400, "INVALID")
        Quest.objects.update(location=self.gate)
        User.objects.filter(pk=self.requester.pk).update(is_active=False)
        self.write(self.r, path, body, 403, "FORBIDDEN")
        Run.objects.update(status="LOCKED")
        self.write(self.r, path, body, 409, "CLOSED")
        self.assertFalse(Skip.objects.exists())
        self.assertFalse(Replay.objects.exists())

    def test_pending_only_excluded_from_one_run_and_replay_loses_visibility(self):
        run = self.make_run()
        other = self.make_run(runner=self.other)
        quest = self.make_quest()
        path, body = quest_url(quest, "skip"), skip_body(run)
        prior = self.candidates(self.r, run)[0]
        self.assertEqual(self.write(self.r, path, body, 200, key=self.key), prior)
        self.assertEqual(self.write(self.r, path, body, 200, key=self.key), prior)
        self.write(self.r, path, skip_body(other), 409, "KEY_REUSED", self.key)
        self.write(self.r, path, body, 409, "INVALID_STATE")
        self.write(self.r, accept_url(quest), accept_body(run), 409, "INVALID_STATE")
        self.assertEqual(self.candidates(self.r, run), [])
        self.assertEqual(self.candidates(self.b, other), [prior])
        self.assertEqual(Skip.objects.get().run_id, run.pk)
        self.assertEqual(Event.objects.get().action, "SKIP")
        self.assertEqual(Replay.objects.count(), 1)
        self.notify.assert_not_called()
        self.write(self.b, accept_url(quest), accept_body(other), 200)
        self.write(self.r, path, body, 404, "NOT_FOUND", self.key)
        self.assertEqual(Assignment.objects.get().run_id, other.pk)
        self.assertEqual(self.slots(), 3)

    def test_own_hold_released_once_even_when_full(self):
        run = self.make_run(capacity=1)
        quest = self.hold(run)
        self.assertEqual(self.slots(), 0)
        path = quest_url(quest, "skip")
        result = self.write(self.r, path, skip_body(run), 200, key=self.key)
        self.assertEqual(result["status"], "PENDING")
        for name in ("holdUntil", "runId", "runner", "assignmentId"):
            self.assertIsNone(result[name])
        self.assertEqual(self.write(self.r, path, skip_body(run), 200, key=self.key), result)
        self.assertEqual(self.slots(), 1)
        self.assertEqual(self.candidates(self.r, run), [])
        self.assertEqual(Event.objects.get().old_status, "HELD")
        self.notify.assert_called_once_with(recipient_id=self.requester.pk, kind="RELEASED", quest_id=quest.pk)

    def test_skip_requires_eligible_preview_and_cannot_steal(self):
        run = self.make_run(capacity=1)
        other = self.make_run(runner=self.other)
        held = self.hold(other)
        path, body = quest_url(held, "skip"), skip_body(run)
        self.write(self.a, path, body, 404, "NOT_FOUND")
        for invalid in ({}, body | {"expectedStatus": "HELD"}, {"runId": "bad"}):
            self.write(self.r, path, invalid, 400, "INVALID")
        self.write(self.r, path, body, 409, "TAKEN")
        self.assertEqual(Quest.objects.get().run_id, other.pk)
        own = self.make_quest(requester=self.runner, parcel_ref="PKG-SELF")
        self.write(self.r, quest_url(own, "skip"), body, 403, "SELF")
        self.assigned(run, requester=self.other, parcel_ref="PKG-FULL")
        Quest.objects.filter(pk=held.pk).update(status="PENDING", run=None, hold_until=None)
        self.write(self.r, path, body, 409, "FULL")
        Quest.objects.filter(pk=held.pk).update(on_hold=True)
        self.write(self.r, path, body, 409, "ON_HOLD")
        self.assertFalse(Skip.objects.exists())
        self.assertFalse(Replay.objects.exists())

    def test_due_hold_is_reconciled_before_skip_and_no_double_notification(self):
        run = self.make_run(capacity=1)
        at = now()
        quest = self.hold(run, created_at=at - timedelta(minutes=1), hold_until=at)
        with patch("core.expiry.timezone.now", return_value=at):
            self.write(self.r, quest_url(quest, "skip"), skip_body(run), 200)
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["RELEASE", "SKIP"])
        self.assertEqual(self.notify.call_count, 1)
        self.assertEqual(self.slots(), 1)

    def test_failed_skip_restores_reservation_and_claim(self):
        run = self.make_run(capacity=1)
        quest = self.hold(run)
        self.notify.side_effect = OperationalError("Offline")
        self.write(self.r, quest_url(quest, "skip"), skip_body(run), 503, "UNAVAILABLE", self.key)
        self.assertEqual(Quest.objects.get().status, "HELD")
        self.assertEqual(self.slots(), 0)
        for model in (Event, Replay, Skip):
            self.assertFalse(model.objects.exists())


class RunLifecycleTests(LifecycleCase):
    def test_owners_only_and_strict_empty_body(self):
        run = self.make_run()
        quest = self.make_quest()
        for path, owner in ((run_url(run, "lock"), self.r), (run_url(run, "abort"), self.r),
                            (quest_url(quest, "cancel"), self.a)):
            self.write(self.b, path, {}, 404, "NOT_FOUND")
            self.write(owner, path, {"status": "CLOSED"}, 400, "INVALID")
            self.write(self.client, path, {}, 403, "CSRF")
            self.envelope(owner.post(path, {}, content_type="application/json"), 400, "INVALID")
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(Event.objects.exists())
        self.assertEqual(Run.objects.get().status, "OPEN")
        self.assertEqual(Quest.objects.get().status, "PENDING")

    def test_lock_releases_only_holds_and_collection_remains_possible(self):
        run = self.make_run()
        held = self.hold(run)
        accepted = self.assigned(run, requester=self.other, parcel_ref="PKG-NEXT")
        path = run_url(run, "lock")
        locked = self.write(self.r, path, {}, 200, key=self.key)
        self.assertEqual((locked["status"], locked["available"]), ("LOCKED", 0))
        self.assertEqual(self.write(self.r, path, {}, 200, key=self.key), locked)
        self.write(self.r, path, {}, 409, "INVALID_STATE")
        self.write(self.r, accept_url(held), accept_body(run), 409, "CLOSED")
        self.envelope(self.r.get(run_url(run, "candidates")), 409, "CLOSED")
        self.assertEqual(self.slots(), 0)
        self.assertEqual(Run.objects.get().expires_at, run.expires_at)
        self.assertIsNone(Run.objects.get().ended_at)
        held.refresh_from_db()
        self.assertEqual(held.status, "PENDING")
        self.assertIsNone(held.run_id)
        self.assertIsNone(Assignment.objects.get().released_at)
        self.notify.assert_called_once_with(recipient_id=self.requester.pk, kind="RELEASED", quest_id=held.pk)
        self.write(self.r, quest_url(accepted.quest, "collect"),
                   {"assignmentId": str(accepted.pk), "authorized": True}, 200)
        self.assertIsNotNone(Assignment.objects.get().collected_at)

    def test_lock_ends_when_no_work_remains(self):
        run = self.make_run()
        self.hold(run)
        result = self.write(self.r, run_url(run, "lock"), {}, 200)
        self.assertEqual(result["status"], "CLOSED")
        self.assertIsNotNone(Run.objects.get().ended_at)
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["LOCK", "RELEASE", "CLOSE"])
        self.write(self.r, run_url(run, "abort"), {}, 409, "INVALID_STATE")

    def test_abort_mixed_load_retains_custody_and_history(self):
        third = User.objects.create_user("runner_2")
        Profile.objects.create(user=third, alias="Synthetic", is_demo=True)
        run = self.make_run(capacity=3)
        held = self.hold(run)
        old = self.assigned(run, requester=self.other, parcel_ref="PKG-NEXT")
        kept = self.assigned(run, requester=third, parcel_ref="PKG-KEPT", collected=True)
        path = run_url(run, "abort")
        result = self.write(self.r, path, {}, 200, key=self.key)
        self.assertEqual((result["status"], result["available"]), ("ABORTED", 0))
        self.assertEqual(self.write(self.r, path, {}, 200, key=self.key), result)
        self.write(self.r, path, {}, 409, "INVALID_STATE")
        self.write(self.r, run_url(run, "lock"), {}, 409, "INVALID_STATE")
        for quest in (held, old.quest):
            quest.refresh_from_db()
            self.assertEqual(quest.status, "PENDING")
            self.assertIsNone(quest.run_id)
            self.assertIsNone(quest.hold_until)
        old.refresh_from_db()
        kept.refresh_from_db()
        self.assertEqual(old.release_reason, "RUN_ABORTED")
        self.assertEqual(old.released_at, Run.objects.get().ended_at)
        self.assertIsNone(kept.released_at)
        self.assertEqual(run.quests.get().pk, kept.quest_id)
        self.assertEqual(Assignment.objects.count(), 2)
        self.assertEqual(self.notify.call_count, 2)
        self.notify.assert_has_calls([
            call(recipient_id=q.requester_id, kind="RELEASED", quest_id=q.pk) for q in (held, old.quest)
        ], any_order=True)
        self.assertEqual(Event.objects.filter(action="RELEASE").count(), 2)
        self.assertEqual(self.slots(), 0)
        self.write(self.r, PING, ping_body(self.gate), 409, "RUN_EXISTS")
        self.envelope(self.r.get(f"{ASK}/{old.quest_id}"), 404, "NOT_FOUND")

    def test_abort_locked_at_quest_cutoff_expires_only_unprotected_work(self):
        run = self.make_run()
        at = now() + timedelta(minutes=1)
        due = self.assigned(run, created_at=at - timedelta(minutes=30), expires_at=at)
        frozen = self.assigned(run, requester=self.other, parcel_ref="PKG-HELD", on_hold=True)
        self.write(self.r, run_url(run, "lock"), {}, 200, key=self.key)
        with patch("core.expiry.timezone.now", return_value=at):
            self.write(self.r, run_url(run, "abort"), {}, 200)
        self.assertEqual(Quest.objects.get(pk=due.quest_id).status, "EXPIRED")
        self.assertEqual(Assignment.objects.get(pk=due.pk).released_at, at)
        self.assertIsNone(Assignment.objects.get(pk=frozen.pk).released_at)
        self.assertEqual(run.quests.get().pk, frozen.quest_id)
        self.assertEqual(self.write(self.r, run_url(run, "lock"), {}, 200, key=self.key)["status"], "ABORTED")
        self.notify.assert_called_once_with(recipient_id=self.requester.pk, kind="EXPIRED", quest_id=due.quest_id)

    def test_partial_abort_failure_rolls_back_all_work(self):
        run = self.make_run()
        self.hold(run)
        self.assigned(run, requester=self.other, parcel_ref="PKG-NEXT")
        self.notify.side_effect = [None, OperationalError("Offline")]
        path = run_url(run, "abort")
        self.write(self.r, path, {}, 503, "UNAVAILABLE", self.key)
        self.assertEqual(Run.objects.get().status, "OPEN")
        self.assertCountEqual(run.quests.values_list("status", flat=True), ["ACCEPTED", "HELD"])
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(Event.objects.exists())
        self.notify.side_effect = None
        self.write(self.r, path, {}, 200, key=self.key)
        self.assertEqual(Event.objects.count(), 3)

    def test_run_deadline_equality_commits_housekeeping_despite_abort_error(self):
        run = self.make_run()
        self.assigned(run)
        with patch("core.expiry.timezone.now", return_value=run.expires_at):
            for action in ("abort", "lock"):
                self.write(self.r, run_url(run, action), {}, 410, "EXPIRED")
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Assignment.objects.get().released_at, run.expires_at)
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertFalse(Replay.objects.exists())
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["EXPIRE_RUN", "RELEASE"])


class CancelTests(LifecycleCase):
    def test_pending_cancellation_is_private_and_idempotent(self):
        quest = self.make_quest()
        path = quest_url(quest, "cancel")
        self.write(self.r, path, {}, 404, "NOT_FOUND")
        result = self.write(self.a, path, {}, 200, key=self.key)
        self.assertEqual(result["status"], "CANCELLED")
        self.assertEqual(self.write(self.a, path, {}, 200, key=self.key), result)
        self.write(self.a, path, {"actor": "self"}, 409, "KEY_REUSED", self.key)
        self.write(self.a, path, {}, 409, "INVALID_STATE")
        self.assertEqual(Event.objects.get().action, "CANCEL")
        self.assertEqual(Replay.objects.count(), 1)
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner")), [])
        self.notify.assert_not_called()

    def test_held_cancellation_releases_slot_once(self):
        run = self.make_run(capacity=1)
        quest = self.hold(run)
        path = quest_url(quest, "cancel")
        self.assertEqual(self.slots(), 0)
        for _ in range(2):
            result = self.write(self.a, path, {}, 200, key=self.key)
            self.assertIsNone(result["runId"])
            self.assertIsNone(result["holdUntil"])
            self.assertEqual(self.slots(), 1)
        self.notify.assert_called_once_with(recipient_id=self.runner.pk, kind="CANCELLED", quest_id=quest.pk)
        self.assertFalse(Assignment.objects.exists())
        self.assertEqual(self.candidates(self.r, run), [])

    def test_accepted_cancellation_closes_assignment_keeps_history_only(self):
        run = self.make_run(capacity=1)
        quest = self.make_quest()
        self.write(self.r, accept_url(quest), accept_body(run), 200, key=self.key)
        self.notify.reset_mock()
        self.write(self.r, quest_url(quest, "cancel"), {}, 404, "NOT_FOUND")
        result = self.write(self.a, quest_url(quest, "cancel"), {}, 200)
        self.assertEqual(result["status"], "CANCELLED")
        for key in ("assignmentId", "runId", "runner", "holdUntil"):
            self.assertIsNone(result[key])
        self.assertEqual(self.envelope(self.r.get(ASK + "/mine?as=runner")), [result])
        self.envelope(self.r.get(f"{ASK}/{quest.pk}"), 404, "NOT_FOUND")
        self.write(self.r, accept_url(quest), accept_body(run), 404, "NOT_FOUND", self.key)
        assignment = Assignment.objects.get()
        self.assertEqual(assignment.release_reason, "CANCELLED")
        self.assertIsNotNone(assignment.released_at)
        self.assertIsNone(assignment.completed_at)
        self.assertEqual(self.slots(), 1)
        self.notify.assert_called_once_with(recipient_id=self.runner.pk, kind="CANCELLED", quest_id=quest.pk)

    def test_frozen_work_preserved_and_last_cancellation_closes_locked_run(self):
        run = self.make_run(status="LOCKED")
        assignment = self.assigned(run, on_hold=True)
        path = quest_url(assignment.quest, "cancel")
        self.write(self.a, path, {}, 409, "ON_HOLD")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertEqual(Run.objects.get().status, "LOCKED")
        Quest.objects.update(on_hold=False)
        self.write(self.a, path, {}, 200)
        self.assertEqual(Run.objects.get().status, "CLOSED")
        self.assertEqual(Run.objects.get().ended_at, Assignment.objects.get().released_at)
        self.assertEqual(Event.objects.filter(action="CLOSE").count(), 1)

    def test_no_cancellation_after_collection_and_handover_survives_abort(self):
        run = self.make_run(capacity=1)
        assignment = self.assigned(run, collected=True)
        quest = assignment.quest
        issued = self.write(self.a, quest_url(quest, "code"), {}, 200)
        generation = Handover.objects.get().generation
        self.write(self.r, run_url(run, "abort"), {}, 200)
        self.write(self.a, quest_url(quest, "cancel"), {}, 409, "INVALID_STATE")
        self.assertEqual(Handover.objects.get().generation, generation)
        self.assertTrue(self.envelope(self.r.get(f"{ASK}/{quest.pk}"))["canChat"])
        self.write(self.r, quest_url(quest, "verify"),
                   {"assignmentId": str(assignment.pk), "code": issued["code"]}, 200)
        self.write(self.a, quest_url(quest, "cancel"), {}, 409, "INVALID_STATE")
        self.assertEqual(Quest.objects.get().status, "COMPLETED")
        self.assertEqual(Run.objects.get().status, "ABORTED")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertIsNotNone(Handover.objects.get().used_at)
        self.assertEqual(self.slots(), 0)

    def test_cancellation_failure_restores_chat_capacity_and_assignment(self):
        run = self.make_run(capacity=1)
        assignment = self.assigned(run)
        self.notify.side_effect = OperationalError("Offline")
        self.write(self.a, quest_url(assignment.quest, "cancel"), {}, 503, "UNAVAILABLE")
        self.assertEqual(self.slots(), 0)
        self.assertEqual(Quest.objects.get().status, "ACCEPTED")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertTrue(self.envelope(self.r.get(f"{ASK}/{assignment.quest_id}"))["canChat"])
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(Event.objects.exists())

    def test_expired_request_cannot_be_cancelled_and_cleanup_commits(self):
        quest = self.make_quest()
        with patch("core.expiry.timezone.now", return_value=quest.expires_at):
            self.write(self.a, quest_url(quest, "cancel"), {}, 410, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "EXPIRED")
        self.assertEqual(Event.objects.get().action, "EXPIRE_QUEST")
        self.assertFalse(Replay.objects.exists())


class ExpiryBatchTests(LifecycleCase):
    def reconcile(self, size):
        output = StringIO()
        call_command("reconcile_expiry", batch_size=size, stdout=output)
        return output.getvalue().strip()

    def test_bounded_pages_do_not_skip_rows_as_membership_changes(self):
        at = now()
        users = [self.requester, self.runner, self.other]
        for user in users:
            self.make_run(runner=user, created_at=at - timedelta(minutes=10), expires_at=at)
        for i, user in enumerate(users):
            self.make_quest(requester=user, parcel_ref=f"PKG-DEMO{i}",
                            created_at=at - timedelta(minutes=30), expires_at=at)
        with patch("core.expiry._batch", wraps=expiry._batch) as batch:
            self.assertEqual(self.reconcile(2), "Reconciled 6 transitions.")
            self.assertEqual([len(runs) + len(quests) for (runs, quests), _ in batch.call_args_list],
                             [2, 1, 2, 1])
        self.assertEqual(self.reconcile(1), "Reconciled 0 transitions.")
        self.assertEqual(Run.objects.filter(status="EXPIRED").count(), 3)
        self.assertEqual(Quest.objects.filter(status="EXPIRED").count(), 3)
        self.assertEqual(Event.objects.count(), 6)
        self.assertEqual(self.notify.call_count, 6)
        with self.assertRaises(CommandError):
            self.reconcile(0)

    def test_due_run_reconciliation_on_collected_detail_preserves_link(self):
        run = self.make_run(created_at=now() - timedelta(minutes=10), expires_at=now())
        assignment = self.assigned(run, collected=True)
        detail = self.envelope(self.r.get(f"{ASK}/{assignment.quest_id}"))
        self.assertTrue(detail["canChat"])
        self.assertEqual(detail["quest"]["assignmentId"], str(assignment.pk))
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertEqual(self.reconcile(1), "Reconciled 0 transitions.")

    def test_expiry_batch_failure_is_atomic_and_retryable(self):
        run = self.make_run(created_at=now() - timedelta(minutes=10), expires_at=now())
        self.assigned(run)
        self.notify.side_effect = [None, OperationalError("Offline")]
        with self.assertRaises(OperationalError):
            self.reconcile(1)
        self.assertEqual(Run.objects.get().status, "OPEN")
        self.assertEqual(Quest.objects.get().status, "ACCEPTED")
        self.assertIsNone(Assignment.objects.get().released_at)
        self.assertFalse(Event.objects.exists())
        self.notify.side_effect = None
        self.assertEqual(self.reconcile(1), "Reconciled 2 transitions.")
        self.assertEqual(self.reconcile(1), "Reconciled 0 transitions.")

    def test_transient_conflict_retries_the_batch_outside_its_transaction(self):
        run = self.make_run(created_at=now() - timedelta(minutes=10), expires_at=now())
        self.assigned(run)
        conflict = OperationalError("Transient failure")
        conflict.__cause__ = DeadlockDetected()
        self.notify.side_effect = [None, conflict, None, None]
        with patch("core.mutations.time.sleep") as backoff:
            self.assertEqual(self.reconcile(1), "Reconciled 2 transitions.")
        backoff.assert_called_once()
        self.assertEqual(Assignment.objects.get().release_reason, "RUN_EXPIRED")
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["EXPIRE_RUN", "RELEASE"])
        self.assertEqual(self.reconcile(1), "Reconciled 0 transitions.")
