"""Test-only DRF handlers use Location rows as observable effects. No public routes."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import F
from django.test import Client, override_settings
from django.urls import include, path
from django.utils.timezone import now
from psycopg.errors import DeadlockDetected
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.views import APIView

from core.access import LinkChanged, lock_workflow, owned_quest, owned_run
from core.api import ApiError, mutation
from core.models import Assignment, Location, Profile, QuestStatus, Replay, Run, RunStatus
from core.serializers import StrictInputSerializer
from .support import API, SESSION, FoundationCase


class Input(StrictInputSerializer):
    value = serializers.CharField(max_length=50)
    details = serializers.DictField(required=False)


class ChatInput(StrictInputSerializer):
    assignmentId = serializers.UUIDField()
    body = serializers.CharField(max_length=300)


def effect() -> UUID:
    return Location.objects.create(name=f"effect-{uuid4()}").pk


class Probe(APIView):
    serializer_class = Input

    def authorize_mutation(self, *, user, data, resource_id, **kwargs):
        return user.profile

    @mutation("workflow", status=201)
    def post(self, request, *, data, access, **kwargs):
        return effect()

    def mutation_data(self, *, user, access, resource_id):
        resource = Location.objects.get(pk=resource_id)
        return {"id": str(resource.pk), "name": resource.name}


class RunProbe(Probe):
    def authorize_mutation(self, *, user, data, resource_id, r):
        return owned_run(user=user, run_id=r, for_write=True)


class QuestProbe(Probe):
    def authorize_mutation(self, *, user, data, resource_id, q):
        return owned_quest(user=user, quest_id=q, for_write=True)


class ChatProbe(Probe):
    serializer_class = ChatInput

    @mutation("chat")
    def post(self, request, q, *, data, access):
        assert access.pk == data["assignmentId"] and access.quest_id == q
        assert request.user.pk in (access.run.runner_id, access.quest.requester_id)
        return effect()


class RecipientProbe(APIView):
    # Exercise the recipient FK interface without adding a comms model.
    notice_queryset = Profile.objects.annotate(recipient_id=F("user_id"))
    serializer_class = StrictInputSerializer

    @mutation("notice.read")
    def post(self, request, n, *, data, access):
        effect()
        return access.pk

    def mutation_data(self, *, user, access, resource_id):
        return {"id": str(access.pk)}


urlpatterns = [
    path("api/v1/probe", Probe.as_view()),
    path("api/v1/second", Probe.as_view()),
    path("api/v1/run/<uuid:r>", RunProbe.as_view()),
    path("api/v1/quest/<uuid:q>", QuestProbe.as_view()),
    path("api/v1/thread/<uuid:q>", ChatProbe.as_view()),
    path("api/v1/recipient/<uuid:n>", RecipientProbe.as_view()),
    path("", include("config.urls")),
]


def student_client(user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    token = client.get(SESSION).json()["data"]["csrfToken"]
    client.defaults["HTTP_X_CSRFTOKEN"] = token
    return client


PROBE = API + "probe"


def send(client, key, data, url=PROBE):
    return client.post(url, data, content_type="application/json", HTTP_IDEMPOTENCY_KEY=str(key))


def effects():
    return Location.objects.filter(name__startswith="effect-")


@override_settings(ROOT_URLCONF=__name__)
class ReplayTests(FoundationCase):
    def setUp(self):
        super().setUp()
        self.client = student_client(self.requester)
        self.key = uuid4()
        self.body = {"value": "synthetic private text", "details": {"a": 1, "b": 2}}

    def test_anonymous_csrf_and_invalid_key_cannot_claim(self):
        anonymous = Client(enforce_csrf_checks=True)
        anonymous.defaults["HTTP_X_CSRFTOKEN"] = anonymous.get(SESSION).json()["data"]["csrfToken"]
        self.envelope(send(anonymous, self.key, self.body), 401, "LOGIN_REQUIRED")
        for key in ("", "invalid", self.key.hex, f"{{{self.key}}}"):
            self.envelope(send(self.client, key, self.body), 400, "INVALID")
        self.envelope(send(self.client, self.key, self.body | {"user": self.other.pk}), 400, "INVALID")
        self.envelope(send(self.client, self.key, []), 400, "INVALID")
        del self.client.defaults["HTTP_X_CSRFTOKEN"]
        self.envelope(send(self.client, self.key, self.body), 403, "CSRF")
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_identical_retries_reauthorize_and_rebuild_without_storing_payload(self):
        result = self.envelope(send(self.client, self.key, self.body), 201)
        record = Replay.objects.get()
        self.assertEqual(record.actor_id, self.requester.pk)
        self.assertEqual(record.resource_id, UUID(result["id"]))
        self.assertEqual(record.expires_at - record.created_at, timedelta(hours=24))
        self.assertEqual(len(record.fingerprint), 64)
        self.assertNotIn(self.body["value"], str(vars(record)))
        self.assertNotIn(result["name"], str(vars(record)))
        reordered = {"details": {"b": 2, "a": 1}, "value": self.body["value"]}
        response = send(self.client, str(self.key).upper(), reordered)
        self.assertEqual(self.envelope(response, 201), result)
        self.assertEqual(effects().count(), 1)
        self.assertEqual(Replay.objects.get().expires_at, record.expires_at)
        with patch.object(Probe, "authorize_mutation", side_effect=NotFound()):
            self.envelope(send(self.client, self.key, self.body), 404, "NOT_FOUND")
        self.assertEqual(effects().count(), 1)

    def test_conflict_uses_original_json_and_does_not_replace_first_effect(self):
        saved = self.envelope(send(self.client, self.key, self.body), 201)
        for changed in ({"value": "different"}, {"value": self.body["value"] + " "},
                        {"details": {"b": 2, "a": True}}):
            self.envelope(send(self.client, self.key, self.body | changed), 409, "KEY_REUSED")
        self.assertEqual(self.envelope(send(self.client, self.key, self.body), 201), saved)
        self.assertEqual(effects().count(), 1)

    def test_scope_is_actor_method_path_and_key(self):
        other = student_client(self.other)
        for client, key, url in (
            (self.client, self.key, PROBE), (other, self.key, PROBE),
            (self.client, self.key, API + "second"), (self.client, uuid4(), PROBE),
        ):
            self.envelope(send(client, key, self.body, url), 201)
        self.assertEqual(Replay.objects.count(), 4)
        self.assertEqual(effects().count(), 4)
        self.assertEqual(set(Replay.objects.values_list("method", flat=True)), {"POST"})

    def test_expiry_allows_a_fresh_intent_without_extending_old_replays(self):
        first = self.envelope(send(self.client, self.key, self.body), 201)
        cutoff = now()
        Replay.objects.update(created_at=cutoff - timedelta(hours=24), expires_at=cutoff)
        second = self.envelope(send(self.client, self.key, {"value": "fresh"}), 201)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(effects().count(), 2)
        self.assertEqual(Replay.objects.count(), 1)

    def test_error_after_writes_rolls_back_every_effect_and_allows_retry(self):
        def fail(**kwargs):
            effect()
            raise ApiError("INVALID_STATE", "Cannot complete the mutation.", 409)

        with patch.object(Probe, "mutation_data", side_effect=fail):
            self.envelope(send(self.client, self.key, self.body), 409, "INVALID_STATE")
        self.assertFalse(effects().exists())
        self.assertFalse(Replay.objects.exists())
        self.envelope(send(self.client, self.key, self.body), 201)
        self.assertEqual(effects().count(), 1)

    def test_secret_or_mismatched_representation_never_commits(self):
        for bad in ({"id": str(uuid4())}, {"code": "private"}):
            def invalid(**kwargs):
                return {"id": str(kwargs["resource_id"])} | bad

            with patch.object(Probe, "mutation_data", side_effect=invalid):
                self.envelope(send(self.client, self.key, self.body), 503, "UNAVAILABLE")
        self.assertFalse(effects().exists())
        self.assertFalse(Replay.objects.exists())

    def test_accidental_replay_writes_are_discarded(self):
        result = self.envelope(send(self.client, self.key, self.body), 201)

        def reader(**kwargs):
            effect()
            return result

        with patch.object(Probe, "mutation_data", side_effect=reader):
            self.assertEqual(self.envelope(send(self.client, self.key, self.body), 201), result)
        self.assertEqual(effects().count(), 1)

    def test_link_rediscovery_has_bounded_retries_and_no_partial_effect(self):
        with patch("core.mutations.time.sleep"), patch.object(
            Probe, "mutation_data", side_effect=LinkChanged()
        ) as reader:
            self.envelope(send(self.client, self.key, self.body), 503, "UNAVAILABLE")
        self.assertEqual(reader.call_count, 3)
        self.assertFalse(effects().exists())
        self.assertFalse(Replay.objects.exists())

    def test_cleanup_preserves_live_rows_and_is_idempotent(self):
        self.envelope(send(self.client, self.key, self.body), 201)
        self.envelope(send(self.client, uuid4(), self.body), 201)
        Replay.objects.filter(key=self.key).update(
            created_at=now() - timedelta(hours=25), expires_at=now()
        )
        for _ in range(2):
            call_command("purge_replays", stdout=StringIO())
        self.assertNotEqual(Replay.objects.get().key, self.key)
        self.assertEqual(effects().count(), 2)

    def test_failed_attempt_preserves_expired_record_until_success(self):
        self.envelope(send(self.client, self.key, self.body), 201)
        Replay.objects.update(created_at=now() - timedelta(hours=25), expires_at=now())
        before = Replay.objects.values().get()
        with patch.object(Probe, "mutation_data", side_effect=NotFound()):
            self.envelope(send(self.client, self.key, {"value": "second"}), 404, "NOT_FOUND")
        self.assertEqual(Replay.objects.values().get(), before)
        self.assertEqual(effects().count(), 1)

    def test_deadlock_rolls_back_then_retries_from_scratch(self):
        attempted = []

        def deadlock_once(**kwargs):
            attempted.append(kwargs["resource_id"])
            if len(attempted) == 1:
                raise OperationalError() from DeadlockDetected()
            return {"id": str(kwargs["resource_id"])}

        with patch("core.mutations.time.sleep"), patch.object(
            Probe, "mutation_data", side_effect=deadlock_once
        ):
            result = self.envelope(send(self.client, self.key, self.body), 201)
        self.assertEqual(len(attempted), 2)
        self.assertEqual(str(attempted[1]), result["id"])
        self.assertEqual(effects().get().pk, attempted[1])
        self.assertEqual(Replay.objects.get().resource_id, attempted[1])

    def test_real_unique_violation_maps_after_rollback(self):
        self.make_run()

        def conflict(**kwargs):
            self.make_run()

        with patch.object(Probe, "mutation_data", side_effect=conflict):
            self.envelope(send(self.client, self.key, self.body), 409, "RUN_EXISTS")
        self.assertFalse(effects().exists())
        self.assertFalse(Replay.objects.exists())
        self.assertEqual(Run.objects.count(), 1)

    def test_no_authorizer_fails_closed(self):
        with patch.object(Probe, "authorize_mutation", None):
            self.envelope(send(self.client, self.key, self.body), 503, "UNAVAILABLE")
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_unique_intent_and_outcome_pair_are_database_constraints(self):
        self.envelope(send(self.client, self.key, self.body), 201)
        row = Replay.objects.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            row.pk = uuid4()
            row.save(force_insert=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Replay.objects.update(resource_id=None)


@override_settings(ROOT_URLCONF=__name__)
class WriteAccessTests(FoundationCase):
    def setUp(self):
        super().setUp()
        self.client = student_client(self.requester)
        self.run = self.make_run()
        self.quest = self.make_quest(status=QuestStatus.ACCEPTED, run=self.run)
        self.assignment = Assignment.objects.create(run=self.run, quest=self.quest)
        self.path = f"{API}thread/{self.quest.pk}"
        self.key = uuid4()
        self.body = {"assignmentId": str(self.assignment.pk), "body": "private test body"}

    def test_owner_and_outsider_for_runs_quests_and_recipient(self):
        runner = student_client(self.runner)
        for url, owner, outsider, payload in (
            (f"{API}run/{self.run.pk}", runner, self.client, {"value": "one"}),
            (f"{API}quest/{self.quest.pk}", self.client, runner, {"value": "two"}),
            (f"{API}recipient/{self.requester.profile.pk}", self.client, runner, {}),
        ):
            self.envelope(send(outsider, self.key, payload, url), 404, "NOT_FOUND")
            expected = 201 if payload else 200
            first = self.envelope(send(owner, self.key, payload, url), expected)
            self.assertEqual(self.envelope(send(owner, self.key, payload, url), expected), first)
        self.assertEqual(effects().count(), 3)

    def test_bulk_locks_in_table_and_primary_key_order(self):
        other = self.make_run(runner=self.other)
        seen = []

        def authorize(*, user, **kwargs):
            lock_workflow(
                user=user, run_ids=sorted([self.run.pk, other.pk], reverse=True),
                quest_ids=[self.quest.pk], assignment_ids=[self.assignment.pk],
            )
            return user.profile

        def capture(execute, sql, params, many, context):
            for table in ("core_run", "core_quest", "core_assignment"):
                if f'FROM "{table}"' in sql and "FOR UPDATE" in sql:
                    self.assertIn("ORDER BY", sql)
                    self.assertIn("ASC", sql)
                    seen.append(table)
            return execute(sql, params, many, context)

        with patch.object(Probe, "authorize_mutation", side_effect=authorize):
            with connection.execute_wrapper(capture):
                self.envelope(send(self.client, self.key, {"value": "test"}), 201)
        self.assertEqual(seen, ["core_run", "core_quest", "core_assignment"])

    def test_locking_more_rows_after_initial_set_rolls_back(self):
        def authorize(*, user, **kwargs):
            lock_workflow(user=user, quest_ids=[self.quest.pk])
            lock_workflow(user=user, run_ids=[self.run.pk])
            return user.profile

        with patch.object(Probe, "authorize_mutation", side_effect=authorize):
            self.envelope(send(self.client, self.key, {"value": "test"}), 503, "UNAVAILABLE")
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(effects().exists())

    def test_direct_writes_and_forged_writer_are_rejected(self):
        with self.assertRaises(ApiError):
            owned_run(user=self.runner, run_id=self.run.pk, for_write=True)
        with self.assertRaises(ApiError):
            lock_workflow(user=self.runner, run_ids=[self.run.pk])

        def forged(**kwargs):
            return owned_run(user=self.runner, run_id=self.run.pk, for_write=True)

        with patch.object(Probe, "authorize_mutation", side_effect=forged):
            self.envelope(send(self.client, self.key, {"value": "bad"}), 404, "NOT_FOUND")
        self.assertFalse(Replay.objects.exists())

    def test_current_participants_only_and_exact_pair(self):
        outsider = student_client(self.other)
        self.envelope(send(outsider, self.key, self.body, self.path), 404, "NOT_FOUND")
        for path, body in ((self.path, self.body | {"assignmentId": str(uuid4())}),
                           (API + "thread/" + str(uuid4()), self.body)):
            self.envelope(send(self.client, self.key, body, path), 404, "NOT_FOUND")
        for client in (self.client, student_client(self.runner)):
            self.envelope(send(client, self.key, self.body, self.path), 201)
        self.assertEqual(effects().count(), 2)

    def test_replay_after_hold_release_or_replacement_does_not_reveal_data(self):
        self.envelope(send(self.client, self.key, self.body, self.path), 201)
        self.quest.on_hold = True
        self.quest.save()
        self.envelope(send(self.client, self.key, self.body, self.path), 404, "NOT_FOUND")
        self.assignment.released_at = now()
        self.assignment.release_reason = "ABORT"
        self.assignment.save()
        self.quest.on_hold = False
        self.quest.run = self.make_run(runner=self.other)
        self.quest.save()
        Assignment.objects.create(run=self.quest.run, quest=self.quest)
        self.envelope(send(self.client, self.key, self.body, self.path), 404, "NOT_FOUND")
        self.assertEqual(effects().count(), 1)

    def test_locked_run_expiry_and_collected_custody(self):
        self.run.status = RunStatus.LOCKED
        self.run.save()
        self.envelope(send(self.client, self.key, self.body, self.path), 201)
        Run.objects.update(created_at=now() - timedelta(minutes=10), expires_at=now())
        self.envelope(send(self.client, self.key, self.body, self.path), 404, "NOT_FOUND")
        self.quest.status = QuestStatus.COLLECTED
        self.quest.save()
        self.assignment.collected_at = now()
        self.assignment.save()
        self.envelope(send(self.client, self.key, self.body, self.path), 201)
        self.assignment.completed_at = now()
        self.assignment.save()
        self.envelope(send(self.client, self.key, self.body, self.path), 404, "NOT_FOUND")
        self.assertEqual(effects().count(), 1)

    def test_disabled_student_cannot_replay(self):
        self.envelope(send(self.client, self.key, self.body, self.path), 201)
        User.objects.filter(pk=self.requester.pk).update(is_active=False)
        self.envelope(send(self.client, self.key, self.body, self.path), 401, "LOGIN_REQUIRED")

    def test_chat_limit_is_shared_across_sessions_and_retries_do_not_consume_it(self):
        first = self.envelope(send(self.client, self.key, self.body, self.path), 201)
        for _ in range(19):
            self.envelope(send(self.client, uuid4(), self.body, self.path), 201)
        other = student_client(self.requester)
        limited = send(other, uuid4(), self.body, self.path)
        self.envelope(limited, 429, "LIMITED")
        self.assertIn(int(limited["Retry-After"]), range(1, 61))
        self.assertEqual(self.envelope(send(other, self.key, self.body, self.path), 201), first)
        self.assertEqual(effects().count(), 20)
        self.assertEqual(Replay.objects.count(), 20)
        Replay.objects.update(created_at=now() - timedelta(minutes=1))
        self.envelope(send(other, uuid4(), self.body, self.path), 201)
