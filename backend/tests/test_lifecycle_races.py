"""PostgreSQL contention between lifecycle intents and scheduled expiry."""

from datetime import timedelta
from functools import partial
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connection, connections
from django.utils.timezone import now

from core.models import Assignment, Event, Quest, Replay, Run, Skip
from core.services import location_summaries
from .test_lifecycle import quest_url, run_url, skip_body
from .test_mutation_races import worker
from .test_mutations import student_client
from .test_workflow_races import WorkflowRaceCase
from .test_workflows import accept_body, accept_url


def expire(intercept):
    try:
        output = StringIO()
        with connection.execute_wrapper(intercept):
            call_command("reconcile_expiry", batch_size=1, stdout=output)
        return output.getvalue().strip()
    finally:
        connections.close_all()


class LifecycleRaces(WorkflowRaceCase):
    def test_skip_versus_add(self):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-SKIP")
        winner, loser = self.race(
            (self.r, uuid4(), skip_body(run), quest_url(quest, "skip")),
            (self.r, uuid4(), accept_body(run), accept_url(quest)),
        )
        self.assertEqual((winner.status_code, loser.status_code), (200, 409))
        quest.refresh_from_db()
        self.assertEqual(Replay.objects.count(), 1)
        self.assertEqual(Event.objects.count(), 1)
        if quest.status == "ACCEPTED":
            self.assertEqual(loser.json()["error"]["code"], "TAKEN")
            self.assertFalse(Skip.objects.exists())
            self.assertEqual(Assignment.objects.get().run_id, run.pk)
            self.assertEqual(location_summaries()[0]["openSlots"], 0)
        else:
            self.assertEqual(loser.json()["error"]["code"], "INVALID_STATE")
            self.assertEqual((quest.status, quest.run_id), ("PENDING", None))
            self.assertEqual(Skip.objects.get().quest_id, quest.pk)
            self.assertFalse(Assignment.objects.exists())
            self.assertEqual(location_summaries()[0]["openSlots"], 1)

    def test_lock_versus_add_never_accepts_after_intake_closes(self):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-LOCK")
        first, second = self.race(
            (self.r, uuid4(), {}, run_url(run, "lock")),
            (self.r, uuid4(), accept_body(run), accept_url(quest)),
        )
        self.assertEqual(first.status_code, 200)
        run.refresh_from_db()
        quest.refresh_from_db()
        self.assertEqual(location_summaries()[0]["openSlots"], 0)
        self.assertEqual(Event.objects.filter(action="LOCK").count(), 1)
        if second.status_code == 200:
            self.assertEqual((run.status, quest.status), ("LOCKED", "ACCEPTED"))
            self.assertIsNone(Assignment.objects.get().released_at)
            self.assertEqual(Replay.objects.count(), 2)
        else:
            self.assertEqual((second.status_code, second.json()["error"]["code"]), (409, "CLOSED"))
            self.assertEqual((run.status, quest.status), ("CLOSED", "PENDING"))
            self.assertFalse(Assignment.objects.exists())
            self.assertEqual(Replay.objects.count(), 1)

    def test_abort_versus_collection_never_releases_custody(self):
        path, link = self.custody(collected=False)
        first, second = self.race(
            (self.r, uuid4(), {}, run_url(Run.objects.get(), "abort")),
            (self.r, uuid4(), link | {"authorized": True}, path + "/collect"),
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(Run.objects.get().status, "ABORTED")
        self.assertEqual(Event.objects.filter(action="ABORT").count(), 1)
        assignment = Assignment.objects.get()
        if second.status_code == 200:
            self.assertIsNotNone(assignment.collected_at)
            self.assertIsNone(assignment.released_at)
            self.assertEqual(assignment.quest.status, "COLLECTED")
            self.assertEqual(assignment.quest.run_id, assignment.run_id)
        else:
            self.assertEqual((second.status_code, second.json()["error"]["code"]), (404, "NOT_FOUND"))
            self.assertIsNone(assignment.collected_at)
            self.assertIsNotNone(assignment.released_at)
            self.assertEqual((assignment.quest.status, assignment.quest.run_id), ("PENDING", None))
        self.assertEqual(location_summaries()[0]["openSlots"], 0)
        self.notify.assert_called_once()

    def test_cancel_versus_collection_has_one_winner(self):
        path, link = self.custody(collected=False)
        winner, loser = self.race(
            (self.a, uuid4(), {}, path + "/cancel"),
            (self.r, uuid4(), link | {"authorized": True}, path + "/collect"), at_run=True,
        )
        self.assertEqual(winner.status_code, 200)
        assignment = Assignment.objects.get()
        self.assertEqual(assignment.quest.status, winner.json()["data"]["status"])
        if assignment.quest.status == "COLLECTED":
            self.assertEqual((loser.status_code, loser.json()["error"]["code"]), (409, "INVALID_STATE"))
            self.assertIsNotNone(assignment.collected_at)
            self.assertIsNone(assignment.released_at)
            self.assertEqual(location_summaries()[0]["openSlots"], 0)
        else:
            self.assertEqual((loser.status_code, loser.json()["error"]["code"]), (404, "NOT_FOUND"))
            self.assertEqual(assignment.quest.status, "CANCELLED")
            self.assertIsNone(assignment.collected_at)
            self.assertEqual(assignment.release_reason, "CANCELLED")
            self.assertEqual(location_summaries()[0]["openSlots"], 1)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(Replay.objects.count(), 1)
        self.notify.assert_called_once()

    def test_identical_aborts_release_once(self):
        self.custody(collected=False)
        intent = (self.r, uuid4(), {}, run_url(Run.objects.get(), "abort"))
        first, second = self.race(intent, intent)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first.json()["data"], second.json()["data"])
        self.assertEqual(Run.objects.get().status, "ABORTED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertEqual(Assignment.objects.get().release_reason, "RUN_ABORTED")
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["ABORT", "RELEASE"])
        self.assertEqual(Replay.objects.count(), 1)
        self.notify.assert_called_once()

    def test_expiry_versus_acceptance_at_run_deadline(self):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-LATE")
        add = partial(worker, student_client(self.r), uuid4(), accept_body(run), accept_url(quest))
        with patch("core.expiry.timezone.now", return_value=run.expires_at):
            _, response = self.parallel([expire, add])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (410, "EXPIRED"))
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(Replay.objects.exists())
        self.assertEqual(Event.objects.get().action, "EXPIRE_RUN")
        self.assertEqual(location_summaries()[0]["openSlots"], 0)
        self.notify.assert_called_once()

    def test_hold_deadline_versus_stale_add_restores_one_slot(self):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-LATE")
        quest.status, quest.run = "HELD", run
        quest.hold_until = now() + timedelta(seconds=30)
        quest.save()
        add = partial(worker, student_client(self.r), uuid4(), accept_body(run, "HELD"), accept_url(quest))
        with patch("core.expiry.timezone.now", return_value=quest.hold_until):
            _, response = self.parallel([expire, add])
        self.assertEqual((response.status_code, response.json()["error"]["code"]), (409, "INVALID_STATE"))
        quest.refresh_from_db()
        self.assertEqual((quest.status, quest.run_id, quest.hold_until), ("PENDING", None, None))
        self.assertEqual(location_summaries()[0]["openSlots"], 1)
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(Replay.objects.exists())
        self.assertEqual(Event.objects.get().action, "RELEASE")
        self.notify.assert_called_once()

    def test_expiry_versus_collection_at_run_deadline(self):
        path, link = self.custody(collected=False)
        collect = partial(worker, student_client(self.r), uuid4(), link | {"authorized": True}, path + "/collect")
        cutoff = Run.objects.get().expires_at
        with patch("core.expiry.timezone.now", return_value=cutoff):
            _, response = self.parallel([expire, collect])
        self.assertIn((response.status_code, response.json()["error"]["code"]),
                      {(410, "EXPIRED"), (404, "NOT_FOUND")})
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertEqual(Assignment.objects.get().released_at, cutoff)
        self.assertIsNone(Assignment.objects.get().collected_at)
        self.assertFalse(Replay.objects.exists())
        self.assertCountEqual(Event.objects.values_list("action", flat=True), ["EXPIRE_RUN", "RELEASE"])
        self.assertEqual(self.notify.call_count, 2)

    def test_concurrent_commands_mixed_work_reconciles_once(self):
        self.custody(collected=False)
        run = Run.objects.get()
        run.capacity = 3
        run.save()
        held = self.pending(self.b, "PKG-HOLD")
        held.status, held.run, held.hold_until = "HELD", run, run.expires_at
        held.save()
        kept = self.pending(self.s, "PKG-KEPT")
        kept.status, kept.run = "COLLECTED", run
        kept.save()
        Assignment.objects.create(quest=kept, run=run, accepted_at=now(), collected_at=now())
        with patch("core.expiry.timezone.now", return_value=run.expires_at):
            results = self.parallel([expire, expire])
        self.assertCountEqual(results, ["Reconciled 3 transitions.", "Reconciled 0 transitions."])
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.filter(run=None, status="PENDING", hold_until=None).count(), 2)
        self.assertEqual(run.quests.get().pk, kept.pk)
        self.assertEqual(Assignment.objects.filter(released_at=run.expires_at).count(), 1)
        self.assertIsNone(Assignment.objects.get(quest=kept).released_at)
        self.assertEqual(Event.objects.count(), 3)
        self.assertEqual(self.notify.call_count, 3)
        self.assertEqual(location_summaries()[0]["openSlots"], 0)
