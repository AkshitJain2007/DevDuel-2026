"""Contend at the first common PostgreSQL lock, using independent HTTP sessions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from threading import Barrier, Event as ThreadEvent
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils.timezone import now

from core.models import Assignment, Event, Handover, Location, LoginWindow, Profile, Quest, Replay, Run
from core.services import location_summaries
from .test_custody import incorrect
from .test_mutation_races import worker
from .test_mutations import send, student_client
from .test_workflows import ASK, PING, accept_body, accept_url, ask_body, ping_body


@override_settings(DEMO_MODE=True)
class WorkflowRaceCase(TransactionTestCase):
    def setUp(self):
        self.notify = self.enterContext(patch("comms.services.notify"))
        self.gate = Location.objects.create(name="Gate")
        self.a, self.b, self.r, self.s = [
            User.objects.create_user(name)
            for name in ("requester_1", "requester_2", "runner_1", "runner_2")
        ]
        for user in (self.a, self.b, self.r, self.s):
            Profile.objects.create(user=user, alias="Synthetic", is_demo=True)

    def offer(self, runner):
        return Run.objects.create(
            runner=runner, location=self.gate, capacity=1, expires_at=now() + timedelta(minutes=10)
        )

    def pending(self, user, label):
        return Quest.objects.create(
            requester=user, location=self.gate, parcel_ref=label, size="SMALL",
            prepaid=True, authorized=True, expires_at=now() + timedelta(minutes=30),
        )

    def custody(self, *, collected=True):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-SAFE1")
        quest.status = "COLLECTED" if collected else "ACCEPTED"
        quest.run = run
        quest.save()
        assignment = Assignment.objects.create(
            quest=quest, run=run, accepted_at=now(), collected_at=now() if collected else None
        )
        return f"{ASK}/{quest.pk}", {"assignmentId": str(assignment.pk)}

    def parallel(self, jobs, *, at_run=True):
        self.assertEqual(connection.vendor, "postgresql")
        barrier = Barrier(2, timeout=10)
        pids = set()

        def intercept(execute, sql, params, many, context):
            # On a linkage retry the backend has already passed the barrier.
            pid = context["connection"].connection.info.backend_pid
            target = ('FROM "core_run"' in sql and 'FOR UPDATE' in sql) if at_run else (
                sql.startswith('INSERT INTO "core_replay"')
            )
            if target and pid not in pids:
                pids.add(pid)
                barrier.wait()
            return execute(sql, params, many, context)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(job, intercept) for job in jobs]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(len(pids), 2)
        return results

    def race(self, left, right, *, at_run=False):
        jobs = [
            partial(worker, student_client(user), key, body, path)
            for user, key, body, path in (left, right)
        ]
        responses = self.parallel(jobs, at_run=at_run)
        return sorted(responses, key=lambda response: response.status_code)

    def assert_conflict(self, pair, success, conflict):
        self.assertEqual([r.status_code for r in pair], [success, 409])
        self.assertEqual(pair[1].json()["error"]["code"], conflict)
        self.assertEqual(Replay.objects.count(), 1)
        self.assertEqual(Event.objects.count(), 1)
        return pair[0].json()["data"]


class WorkflowRaces(WorkflowRaceCase):
    def test_two_requesters_last_reservation(self):
        run = self.offer(self.r)
        body = ask_body(self.gate, runId=str(run.pk))
        pair = self.race(
            (self.a, uuid4(), body, ASK),
            (self.b, uuid4(), body | {"parcelRef": "PKG-OPEN2"}, ASK), at_run=True,
        )
        winner = self.assert_conflict(pair, 201, "FULL")
        quest = Quest.objects.get()
        self.assertEqual((str(quest.pk), quest.status, quest.run), (winner["id"], "HELD", run))
        self.assertGreater(quest.hold_until, now())
        self.assertFalse(Assignment.objects.exists())
        self.assertEqual(location_summaries()[0]["openSlots"], 0)
        self.notify.assert_called_once()

    def test_two_runners_same_pending_quest(self):
        first, second = self.offer(self.r), self.offer(self.s)
        quest = self.pending(self.a, "PKG-RACE1")
        path = accept_url(quest)
        pair = self.race(
            (self.r, uuid4(), accept_body(first), path),
            (self.s, uuid4(), accept_body(second), path), at_run=True,
        )
        winner = self.assert_conflict(pair, 200, "TAKEN")
        quest.refresh_from_db()
        assignment = Assignment.objects.get()
        self.assertEqual((assignment.quest_id, assignment.run_id), (quest.pk, quest.run_id))
        self.assertEqual((quest.status, str(quest.run_id)), ("ACCEPTED", winner["runId"]))
        self.assertEqual(str(assignment.pk), winner["assignmentId"])
        loser = Run.objects.exclude(pk=quest.run_id).get()
        self.assertEqual((loser.status, loser.capacity), ("OPEN", 1))
        self.assertFalse(loser.quests.exists())
        self.assertEqual(location_summaries()[0]["openSlots"], 1)
        self.notify.assert_called_once()

    def test_two_adds_last_slot_across_runner_sessions(self):
        run = self.offer(self.r)
        first, second = self.pending(self.a, "PKG-RACE1"), self.pending(self.b, "PKG-RACE2")
        pair = self.race(
            (self.r, uuid4(), accept_body(run), accept_url(first)),
            (self.r, uuid4(), accept_body(run), accept_url(second)),
        )
        winner = self.assert_conflict(pair, 200, "FULL")
        self.assertEqual(str(Assignment.objects.get().quest_id), winner["id"])
        self.assertEqual(Quest.objects.filter(status="PENDING", run=None).count(), 1)
        self.assertEqual(run.quests.get().status, "ACCEPTED")
        self.assertEqual(location_summaries()[0]["openSlots"], 0)

    def test_reservation_and_add_cannot_both_use_last_slot(self):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-RACE1")
        pair = self.race(
            (self.r, uuid4(), accept_body(run), accept_url(quest)),
            (self.b, uuid4(), ask_body(self.gate, runId=str(run.pk)), ASK), at_run=True,
        )
        status = pair[0].status_code
        self.assertIn(status, (200, 201))
        winner = self.assert_conflict(pair, status, "FULL")
        self.assertEqual(str(run.quests.get().pk), winner["id"])
        self.assertEqual(Assignment.objects.count(), int(status == 200))
        self.assertEqual(location_summaries()[0]["openSlots"], 0)

    def test_duplicate_ping_one_effect_and_one_attempt(self):
        request = (self.r, uuid4(), ping_body(self.gate), PING)
        first, second = self.race(request, request)
        self.assertEqual([first.status_code, second.status_code], [201, 201])
        self.assertEqual(first.json()["data"], second.json()["data"])
        self.assertEqual(len(LoginWindow.objects.get().attempts), 1)
        for model in (Run, Replay, Event):
            self.assertEqual(model.objects.count(), 1)

    def test_distinct_actors_duplicate_reference(self):
        body = ask_body(self.gate)
        pair = self.race((self.a, uuid4(), body, ASK), (self.b, uuid4(), body, ASK))
        winner = self.assert_conflict(pair, 201, "DUPLICATE")
        self.assertEqual(str(Quest.objects.get().pk), winner["id"])
        self.assertEqual(LoginWindow.objects.count(), 2)

    def test_last_ping_attempt_shared_by_concurrent_sessions(self):
        client = student_client(self.r)
        closed = Location.objects.create(name="Closed", enabled=False)
        for _ in range(4):
            self.assertEqual(send(client, uuid4(), ping_body(closed), PING).status_code, 409)
        body = ping_body(self.gate)
        winner, limited = self.race((self.r, uuid4(), body, PING), (self.r, uuid4(), body, PING))
        self.assertEqual((winner.status_code, limited.status_code), (201, 429))
        self.assertEqual(limited.json()["error"]["code"], "LIMITED")
        self.assertEqual(len(LoginWindow.objects.get().attempts), 5)
        self.assertEqual(Run.objects.count(), 1)
        self.assertEqual(Replay.objects.count(), 1)

    def test_add_rechecks_cutoff_after_waiting_for_run(self):
        run = self.offer(self.r)
        quest = self.pending(self.a, "PKG-RACE1")
        client = student_client(self.r)
        waiting = ThreadEvent()

        def intercept(execute, sql, params, many, context):
            if 'FROM "core_run"' in sql and "FOR UPDATE" in sql:
                waiting.set()
            return execute(sql, params, many, context)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Run.objects.select_for_update().get(pk=run.pk)
                future = pool.submit(
                    worker, client, uuid4(), accept_body(run), accept_url(quest), intercept
                )
                self.assertTrue(waiting.wait(10))
                Run.objects.filter(pk=run.pk).update(expires_at=now())
            response = future.result(timeout=15)
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json()["error"]["code"], "EXPIRED")
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertEqual(Event.objects.get().action, "EXPIRE_RUN")
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(Replay.objects.exists())

    def issued(self):
        path, link = self.custody()
        response = send(student_client(self.a), uuid4(), {}, path + "/code")
        self.assertEqual(response.status_code, 200)
        return path, link | {"code": response.json()["data"]["code"]}

    def assert_completed_once(self):
        assignment = Assignment.objects.get()
        self.assertIsNotNone(assignment.completed_at)
        self.assertEqual(assignment.completed_at, Handover.objects.get().used_at)
        self.assertFalse(Handover.objects.get().digest)
        self.assertEqual(Event.objects.filter(action="VERIFY").count(), 1)
        self.assertEqual(Replay.objects.filter(scope="verify", status=200).count(), 1)
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(Quest.objects.get().status, "COMPLETED")
        self.assertEqual(location_summaries()[0]["openSlots"], 1)

    def test_simultaneous_collection_persists_one_transfer(self):
        path, link = self.custody(collected=False)
        body = link | {"authorized": True}
        pair = self.race(
            (self.r, uuid4(), body, path + "/collect"), (self.r, uuid4(), body, path + "/collect")
        )
        self.assert_conflict(pair, 200, "INVALID_STATE")
        self.assertEqual(Quest.objects.get().status, "COLLECTED")
        self.assertIsNotNone(Assignment.objects.get().collected_at)
        self.assertEqual(location_summaries()[0]["openSlots"], 0)
        self.notify.assert_called_once()

    def test_identical_issuance_returns_plaintext_once(self):
        path, _ = self.custody()
        request = (self.a, uuid4(), {}, path + "/code")
        success, conflict = self.race(request, request)
        self.assert_conflict((success, conflict), 200, "CODE_ALREADY_ISSUED")
        self.assertTrue(success.json()["data"]["code"] not in str(conflict.json()["error"]))
        self.assertEqual(Handover.objects.count(), 1)
        self.notify.assert_not_called()

    def test_independent_issuance_keys_enforce_one_cooldown(self):
        path, _ = self.custody()
        winner, limited = self.race(
            (self.a, uuid4(), {}, path + "/code"), (self.a, uuid4(), {}, path + "/code")
        )
        self.assertEqual((winner.status_code, limited.status_code), (200, 429))
        self.assertEqual(limited.json()["error"]["code"], "LIMITED")
        self.assertEqual(Handover.objects.count(), 1)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(Replay.objects.count(), 1)

    def test_distinct_verification_keys_cannot_complete_twice(self):
        path, body = self.issued()
        first, second = self.race(
            (self.r, uuid4(), body, path + "/verify"), (self.r, uuid4(), body, path + "/verify")
        )
        self.assertEqual((first.status_code, second.status_code), (200, 409))
        self.assertEqual(second.json()["error"]["code"], "INVALID_STATE")
        self.assert_completed_once()

    def test_identical_successful_verifications_complete_once(self):
        path, body = self.issued()
        request = (self.r, uuid4(), body, path + "/verify")
        first, second = self.race(request, request)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first.json()["data"], second.json()["data"])
        self.assert_completed_once()

    def test_concurrent_wrong_retries_pay_once(self):
        path, body = self.issued()
        body["code"] = incorrect(body["code"])
        request = (self.r, uuid4(), body, path + "/verify")
        for response in self.race(request, request):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["error"]["code"], "CODE_INVALID")
        self.assertEqual(Handover.objects.get().failed_count, 1)
        self.assertEqual(Event.objects.filter(action="VERIFY_FAILED").count(), 1)
        self.assertEqual(Replay.objects.filter(scope="verify").count(), 1)
        self.notify.assert_not_called()

    def test_fifth_error_and_valid_verification_serialize(self):
        path, body = self.issued()
        Handover.objects.update(failed_count=4)
        wrong = body | {"code": incorrect(body["code"])}
        first, second = self.race(
            (self.r, uuid4(), wrong, path + "/verify"), (self.r, uuid4(), body, path + "/verify")
        )
        if first.status_code == 200:
            self.assertEqual(second.status_code, 409)
            self.assertEqual(second.json()["error"]["code"], "INVALID_STATE")
            self.assert_completed_once()
        else:
            self.assertEqual((first.status_code, second.status_code), (429, 429))
            self.assertEqual(Handover.objects.get().failed_count, 5)
            self.assertIsNotNone(Handover.objects.get().blocked_until)
            self.assertEqual(Quest.objects.get().status, "COLLECTED")
            self.assertIsNone(Assignment.objects.get().completed_at)
            self.notify.assert_not_called()

    def test_reissue_versus_verify_has_one_winner_under_run_lock(self):
        path, body = self.issued()
        generation = Handover.objects.get().generation
        with patch("core.custody.timezone.now", return_value=now() + timedelta(seconds=31)):
            success, rejected = self.race(
                (self.a, uuid4(), {}, path + "/code"),
                (self.r, uuid4(), body, path + "/verify"), at_run=True,
            )
        self.assertEqual((success.status_code, rejected.status_code), (200, 409))
        if "code" in success.json()["data"]:
            self.assertEqual(rejected.json()["error"]["code"], "CODE_INVALID")
            self.assertNotEqual(Handover.objects.get().generation, generation)
            self.assertEqual(Handover.objects.get().failed_count, 1)
            self.assertIsNone(Assignment.objects.get().completed_at)
            self.assertEqual(Quest.objects.get().status, "COLLECTED")
            self.notify.assert_not_called()
        else:
            self.assertEqual(rejected.json()["error"]["code"], "INVALID_STATE")
            self.assertEqual(Handover.objects.get().generation, generation)
            self.assert_completed_once()

    def test_verification_rechecks_hold_after_waiting_for_quest(self):
        path, body = self.issued()
        client = student_client(self.r)
        waiting = ThreadEvent()

        def intercept(execute, sql, params, many, context):
            if 'FROM "core_quest"' in sql and 'FOR UPDATE' in sql:
                waiting.set()
            return execute(sql, params, many, context)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                quest = Quest.objects.select_for_update().get()
                future = pool.submit(worker, client, uuid4(), body, path + "/verify", intercept)
                self.assertTrue(waiting.wait(10))
                Quest.objects.filter(pk=quest.pk).update(on_hold=True)
            response = future.result(timeout=15)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "ON_HOLD")
        self.assertFalse(Handover.objects.get().digest)
        self.assertEqual(Quest.objects.get().status, "COLLECTED")
        self.assertIsNone(Assignment.objects.get().completed_at)
        self.assertFalse(Replay.objects.filter(scope="verify").exists())
        self.notify.assert_not_called()
