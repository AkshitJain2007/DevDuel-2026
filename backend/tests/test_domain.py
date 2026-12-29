from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.utils.timezone import now
from rest_framework.exceptions import NotFound

from core.access import chat_assignment, public_user
from core.api import ApiError, mutation
from core.models import Assignment, Location, QuestStatus, RunStatus
from core.services import location_summaries
from .support import LOCATIONS, FoundationCase


class LocationTests(FoundationCase):
    def test_login_required(self):
        self.envelope(self.client.get(LOCATIONS), 401, "LOGIN_REQUIRED")

    def test_disabled_excluded_and_empty_enabled_location_returned(self):
        Location.objects.create(name="Closed gate", enabled=False)
        self.client.force_login(self.requester)
        data = self.envelope(self.client.get(LOCATIONS))
        self.assertEqual(data, [{"id": str(self.gate.id), "name": "Gate",
                                 "openRuns": 0, "openSlots": 0}])

    def test_available_slots_ignore_stale_holds_and_expired_and_locked_runs(self):
        self.client.force_login(self.requester)
        current = now()
        first = self.make_run(capacity=3)
        second = self.make_run(runner=self.other, capacity=2)
        self.make_run(runner=self.requester, status=RunStatus.LOCKED)
        self.make_run(runner=User.objects.create_user("past"),
                      created_at=current - timedelta(minutes=10), expires_at=current)
        self.make_quest(run=first, status=QuestStatus.HELD,
                        hold_until=current + timedelta(seconds=45))
        self.make_quest(run=second, status=QuestStatus.HELD, requester=self.runner,
                        parcel_ref="PKG-PAST", created_at=current - timedelta(minutes=2),
                        hold_until=current)
        data = self.envelope(self.client.get(LOCATIONS))
        self.assertEqual(data, [{"id": str(self.gate.pk), "name": self.gate.name,
                                 "openRuns": 2, "openSlots": 4}])

    def test_accepted_and_collected_consume_slots_after_quest_deadline(self):
        current = now()
        run = self.make_run(capacity=2)
        for user, status, label in ((self.requester, QuestStatus.ACCEPTED, "PKG-ABCD"),
                                    (self.other, QuestStatus.COLLECTED, "PKG-EFGH")):
            quest = self.make_quest(run=run, status=status, requester=user, parcel_ref=label,
                                    created_at=current - timedelta(minutes=31), expires_at=current)
            assignment = Assignment.objects.create(quest=quest, run=run)
            if status == QuestStatus.COLLECTED:
                assignment.collected_at = now()
                assignment.save()
        summary = location_summaries()[0]
        self.assertEqual((summary["openRuns"], summary["openSlots"]), (0, 0))
        assignment.completed_at = now()
        assignment.save()
        quest.status = QuestStatus.COMPLETED
        quest.save()
        summary = location_summaries()[0]
        self.assertEqual((summary["openRuns"], summary["openSlots"]), (1, 1))

    def test_many_locations_use_two_queries_and_cap_at_newest_hundred(self):
        Location.objects.bulk_create([Location(name=f"Desk {i}") for i in range(101)])
        self.make_run()
        with self.assertNumQueries(2):
            results = location_summaries()
        self.assertEqual(len(results), 100)
        self.assertNotIn("Gate", [result["name"] for result in results])


class IntegrityTests(FoundationCase):
    def test_database_requires_valid_run_capacity_status_and_deadline(self):
        for invalid in ({"capacity": 0}, {"capacity": 6}, {"status": "MISSING"},
                        {"expires_at": now() - timedelta(minutes=1)},
                        {"status": RunStatus.CLOSED}, {"ended_at": now()}):
            with self.subTest(invalid=invalid), self.assertRaises(IntegrityError), transaction.atomic():
                self.make_run(**invalid)

    def test_only_one_open_or_locked_run_per_runner(self):
        run = self.make_run(status=RunStatus.LOCKED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_run()
        run.status = RunStatus.CLOSED
        run.ended_at = now()
        run.save()
        self.make_run()

    def test_quest_consent_synthetic_reference_and_enums(self):
        for invalid in ({"prepaid": False}, {"authorized": False}, {"parcel_ref": "invalid"},
                        {"status": "OTHER"}, {"size": "LARGE"}):
            with self.subTest(invalid=invalid), self.assertRaises(IntegrityError), transaction.atomic():
                self.make_quest(**invalid)

    def test_hold_and_assignment_linkage_constraints(self):
        run = self.make_run()
        for invalid in ({"run": run}, {"status": QuestStatus.HELD, "run": run},
                        {"status": QuestStatus.HELD, "hold_until": now() + timedelta(seconds=5)},
                        {"status": QuestStatus.HELD, "run": run,
                         "hold_until": now() + timedelta(minutes=40)},
                        {"status": QuestStatus.ACCEPTED}, {"status": QuestStatus.COLLECTED},
                        {"status": QuestStatus.CANCELLED, "run": run}):
            with self.subTest(invalid=invalid), self.assertRaises(IntegrityError), transaction.atomic():
                self.make_quest(**invalid)

    def test_live_quest_uniqueness_per_requester_and_label(self):
        original = self.make_quest()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_quest(parcel_ref="PKG-NEXT")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_quest(requester=self.other)
        original.status = QuestStatus.CANCELLED
        original.save()
        self.make_quest()

    def test_one_active_assignment_and_protected_history(self):
        run = self.make_run()
        quest = self.make_quest(run=run, status=QuestStatus.ACCEPTED)
        assignment = Assignment.objects.create(run=run, quest=quest)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Assignment.objects.create(run=run, quest=quest)
        assignment.released_at = now()
        assignment.release_reason = "ABORT"
        assignment.save()
        Assignment.objects.create(run=run, quest=quest)
        self.assertEqual(quest.assignments.count(), 2)
        for obj in (quest, run, self.gate, self.runner):
            with self.assertRaises(ProtectedError):
                obj.delete()

    def test_assignment_chronology_and_release_requirements(self):
        run = self.make_run()
        quest = self.make_quest(run=run, status=QuestStatus.ACCEPTED)
        current = now()
        for invalid in ({"completed_at": current}, {"collected_at": run.created_at},
                        {"released_at": current}, {"release_reason": "ABORT"},
                        {"collected_at": current, "released_at": current, "release_reason": "ABORT"}):
            with self.subTest(invalid=invalid), self.assertRaises(IntegrityError), transaction.atomic():
                Assignment.objects.create(run=run, quest=quest, accepted_at=current, **invalid)

    def test_public_ids_are_uuids_and_both_roles_are_possible(self):
        run = self.make_run(runner=self.requester)
        quest = self.make_quest()
        for obj in (self.gate, self.requester.profile, run, quest, Assignment()):
            self.assertIsInstance(obj.pk, UUID)
        self.assertEqual(public_user(self.requester),
                         {"id": str(self.requester.profile.pk), "alias": "Sun"})


class AccessTests(FoundationCase):
    def setUp(self):
        super().setUp()
        self.run = self.make_run()
        self.quest = self.make_quest(run=self.run, status=QuestStatus.ACCEPTED)
        self.assignment = Assignment.objects.create(run=self.run, quest=self.quest)
        self.ids = {"assignment_id": self.assignment.id, "quest_id": self.quest.id}

    def test_only_participants_can_resolve_exact_pair(self):
        for user in (self.runner, self.requester):
            self.assertEqual(chat_assignment(user=user, **self.ids), self.assignment)
        with self.assertRaises(NotFound):
            chat_assignment(user=self.other, **self.ids)
        for invalid in ({"assignment_id": uuid4()}, {"quest_id": uuid4()}, {"quest_id": "bad"}):
            with self.assertRaises(NotFound):
                chat_assignment(user=self.requester, **(self.ids | invalid))

    def test_dispute_and_terminal_states_are_invisible(self):
        self.quest.on_hold = True
        self.quest.save()
        with self.assertRaises(NotFound):
            chat_assignment(user=self.runner, **self.ids)
        self.quest.on_hold = False
        self.quest.status = QuestStatus.COMPLETED
        self.quest.save()
        with self.assertRaises(NotFound):
            chat_assignment(user=self.requester, **self.ids)

    def test_replacement_runner_cannot_read_previous_attempt(self):
        self.assignment.released_at = now()
        self.assignment.release_reason = "ABORT"
        self.assignment.save()
        replacement = self.make_run(runner=self.other)
        self.quest.run = replacement
        self.quest.save()
        active = Assignment.objects.create(quest=self.quest, run=replacement)
        for user in (self.runner, self.other, self.requester):
            with self.assertRaises(NotFound):
                chat_assignment(user=user, **self.ids)
        with self.assertRaises(NotFound):
            chat_assignment(user=self.runner, quest_id=self.quest.pk, assignment_id=active.pk)

    def test_expired_run_blocks_accepted_but_preserves_collected_chat(self):
        self.run.created_at = now() - timedelta(minutes=10)
        self.run.expires_at = now()
        self.run.save()
        with self.assertRaises(NotFound):
            chat_assignment(user=self.runner, **self.ids)
        self.quest.status = QuestStatus.COLLECTED
        self.quest.save()
        self.assignment.collected_at = now()
        self.assignment.save()
        self.assertEqual(chat_assignment(user=self.runner, **self.ids), self.assignment)

    def test_future_writes_never_execute(self):
        @mutation("test")
        def write():
            self.fail("Write executed without replay protection")

        with self.assertRaises(ApiError) as blocked:
            write()
        self.assertEqual(blocked.exception.status_code, 503)
        with self.assertRaises(ApiError):
            chat_assignment(user=self.runner, for_write=True, **self.ids)
