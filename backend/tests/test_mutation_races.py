"""Force overlapping PostgreSQL statements without timing-dependent sleeps."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils.timezone import now

from core.api import ApiError
from core.models import Assignment, Location, Profile, Quest, QuestStatus, Replay, Run
from .support import API
from .test_mutations import PROBE, Probe, effects, send, student_client


def worker(client, key, body, path, intercept):
    try:
        with connection.execute_wrapper(intercept):
            return send(client, key, body, path)
    finally:
        connections.close_all()


@override_settings(DEMO_MODE=True, ROOT_URLCONF="tests.test_mutations")
class MutationRaces(TransactionTestCase):
    def setUp(self):
        self.student = User.objects.create_user("requester_1")
        self.runner = User.objects.create_user("runner_1")
        for user in (self.student, self.runner):
            Profile.objects.create(user=user, alias="Synthetic", is_demo=True)
        gate = Location.objects.create(name="Gate")
        self.run = Run.objects.create(
            location=gate, runner=self.runner, capacity=2, expires_at=now() + timedelta(minutes=5)
        )
        self.quest = Quest.objects.create(
            location=gate, requester=self.student, status=QuestStatus.ACCEPTED,
            run=self.run, parcel_ref="PKG-RACE", size="SMALL", authorized=True, prepaid=True,
            expires_at=now() + timedelta(minutes=20),
        )
        self.assignment = Assignment.objects.create(quest=self.quest, run=self.run)
        self.chat = f"{API}thread/{self.quest.pk}"
        self.message = {"assignmentId": str(self.assignment.pk), "body": "test"}
        self.key = uuid4()

    def race(self, requests, path=PROBE):
        ready = Barrier(2, timeout=10)
        backend_pids = set()

        def at_insert(execute, sql, params, many, context):
            # Neither transaction can see a Replay when it performs its first SELECT.
            if sql.startswith('INSERT INTO "core_replay"'):
                backend_pids.add(context["connection"].connection.info.backend_pid)
                ready.wait()
            return execute(sql, params, many, context)

        clients = [student_client(self.student) for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(worker, client, key, body, path, at_insert)
                for client, (key, body) in zip(clients, requests, strict=True)
            ]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(len(backend_pids), 2)
        return results

    def test_simultaneous_identical_requests_commit_once(self):
        first, second = self.race([(self.key, self.message)] * 2, self.chat)
        self.assertEqual([first.status_code, second.status_code], [201, 201])
        self.assertEqual(first.json()["data"], second.json()["data"])
        self.assertEqual(Replay.objects.count(), 1)
        self.assertEqual(effects().count(), 1)

    def test_simultaneous_different_bodies_one_winner_and_one_conflict(self):
        responses = self.race([(self.key, {"value": value}) for value in ("one", "two")])
        self.assertCountEqual([r.status_code for r in responses], [201, 409])
        conflict = next(r for r in responses if r.status_code == 409)
        self.assertEqual(conflict.json()["error"]["code"], "KEY_REUSED")
        self.assertEqual(Replay.objects.count(), 1)
        self.assertEqual(effects().count(), 1)

    def test_waiter_can_claim_after_first_transaction_rolls_back(self):
        failed = Event()

        def present(**kwargs):
            if not failed.is_set():
                failed.set()
                raise ApiError("INVALID_STATE", "Test rollback.", 409)
            return {"id": str(kwargs["resource_id"])}

        with patch.object(Probe, "mutation_data", side_effect=present):
            responses = self.race([(self.key, {"value": "same"})] * 2)
        self.assertCountEqual([r.status_code for r in responses], [201, 409])
        self.assertEqual(effects().get().pk, Replay.objects.get().resource_id)

    def test_distinct_intents_serialize_at_last_chat_allowance(self):
        Replay.objects.bulk_create([
            Replay(actor=self.student, scope="chat", method="POST", path=f"/prior/{i}",
                   key=uuid4(), fingerprint="x" * 64, status=201, resource_id=uuid4(),
                   expires_at=now() + timedelta(hours=24))
            for i in range(19)
        ])
        responses = self.race([(uuid4(), self.message) for _ in range(2)], self.chat)
        self.assertCountEqual([r.status_code for r in responses], [201, 429])
        self.assertEqual(Replay.objects.count(), 20)
        self.assertEqual(effects().count(), 1)

    def waiting_request(self, row, change, *, path=None, body=None, user=None):
        """Hold a row, let a request discover the old state, change it before unlocking."""
        client = student_client(user or self.student)
        waiting = Event()

        def at_lock(execute, sql, params, many, context):
            if f'FROM "{row._meta.db_table}"' in sql and "FOR " in sql and "UPDATE" in sql:
                waiting.set()
            return execute(sql, params, many, context)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                type(row).objects.select_for_update().get(pk=row.pk)
                pending = pool.submit(
                    worker, client, self.key, body or self.message, path or self.chat, at_lock
                )
                self.assertTrue(waiting.wait(timeout=10), "Expected lock was never requested")
                change()
            return pending.result(timeout=15)

    def test_deactivation_during_actor_lock_wait_revokes_access(self):
        response = self.waiting_request(
            self.student, lambda: User.objects.filter(pk=self.student.pk).update(is_active=False)
        )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_session_revoked_after_authentication_cannot_commit(self):
        # Only waiting_request's client has an active session in this test.
        response = self.waiting_request(
            self.student, lambda: Session.objects.all().delete()
        )
        self.assertEqual(response.status_code, 401)
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_changed_quest_link_restarts_discovery_and_authorization(self):
        def unlink():
            Assignment.objects.filter(pk=self.assignment.pk).update(
                released_at=now(), release_reason="ABORT"
            )
            Quest.objects.filter(pk=self.quest.pk).update(run=None, status=QuestStatus.PENDING)

        with patch("core.mutations.time.sleep") as retry:
            response = self.waiting_request(
                self.run, unlink, path=f"{API}quest/{self.quest.pk}", body={"value": "test"}
            )
        self.assertEqual(response.status_code, 201)
        retry.assert_called_once()
        self.assertEqual(effects().get().pk, Replay.objects.get().resource_id)

    def test_ownership_change_during_run_lock_wait_is_rechecked(self):
        other = User.objects.create_user("runner_2")
        response = self.waiting_request(
            self.run, lambda: Run.objects.filter(pk=self.run.pk).update(runner=other),
            path=f"{API}run/{self.run.pk}", body={"value": "test"}, user=self.runner,
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_release_during_assignment_lock_wait_blocks_even_replay(self):
        first = send(student_client(self.student), self.key, self.message, self.chat)
        self.assertEqual(first.status_code, 201)
        response = self.waiting_request(
            self.assignment, lambda: Assignment.objects.filter(pk=self.assignment.pk).update(
                released_at=now(), release_reason="ABORT"
            ),
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "NOT_FOUND")
        self.assertEqual(effects().count(), 1)

    def test_quest_frozen_while_waiting_never_allows_effect(self):
        response = self.waiting_request(
            self.quest, lambda: Quest.objects.filter(pk=self.quest.pk).update(on_hold=True)
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_expiry_during_run_lock_wait_uses_fresh_time(self):
        def expire():
            Run.objects.filter(pk=self.run.pk).update(
                created_at=now() - timedelta(minutes=10), expires_at=now()
            )

        response = self.waiting_request(self.run, expire)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())
