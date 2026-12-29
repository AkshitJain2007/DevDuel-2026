"""Receipt confirmation tests. Never include the returned code in assertion output."""

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import call, patch
from uuid import uuid4

from django.conf import settings
from django.contrib import admin
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils.timezone import now
from rest_framework.exceptions import NotFound

from core.access import chat_assignment
from core.custody import IssuedCode, _digest
from core.models import Assignment, Event, Handover, Location, Quest, Replay, Run
from .test_mutations import send
from .test_workflows import ASK, PING, WorkflowCase, accept_body, accept_url, ask_body, ping_body


def incorrect(code):
    return str((int(code[0]) + 1) % 10) + code[1:]


class EndToEndTests(WorkflowCase):
    def test_request_through_handover_and_private_history(self):
        quest = self.write(self.a, ASK, ask_body(self.gate))
        self.write(self.r, PING, ping_body(self.gate, capacity=1))
        accepted = self.write(self.r, accept_url(Quest.objects.get()), accept_body(Run.objects.get()), 200)
        path = f"{ASK}/{quest['id']}"
        link = {"assignmentId": accepted["assignmentId"]}
        collect = link | {"authorized": True}
        self.notify.reset_mock()
        collected = self.write(self.r, path + "/collect", collect, 200, key=self.key)
        self.assertEqual(collected["status"], "COLLECTED")
        self.assertEqual(self.slots(), 0)
        self.assertTrue(self.envelope(self.r.get(path))["canChat"])
        self.assertEqual(self.write(self.r, path + "/collect", collect, 200, key=self.key), collected)
        self.notify.assert_called_once_with(
            recipient_id=self.requester.pk, kind="COLLECTED", quest_id=Quest.objects.get().pk
        )
        issued = self.write(self.a, path + "/code", {}, 200, key=self.key)
        self.assertTrue(set(issued) == {"code", "expiresAt"})
        self.assertTrue(issued["expiresAt"].endswith("Z"))
        self.assertEqual(self.notify.call_count, 1)
        self.notify.reset_mock()
        body = link | {"code": issued["code"]}
        result = self.write(self.r, path + "/verify", body, 200, key=self.key)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(result["assignmentId"], link["assignmentId"])
        self.assertEqual(self.write(self.r, path + "/verify", body, 200, key=self.key), result)
        self.assertEqual(self.write(self.r, path + "/collect", collect, 200, key=self.key), result)
        self.write(self.a, path + "/code", {}, 409, "CODE_ALREADY_ISSUED", self.key)
        self.write(self.r, path + "/verify", body, 409, "INVALID_STATE")
        self.write(self.a, path + "/code", {}, 409, "INVALID_STATE")
        self.assertEqual(self.slots(), 1)
        self.assertEqual(Run.objects.get().status, "OPEN")
        assignment = Assignment.objects.get()
        self.assertLessEqual(assignment.collected_at, assignment.completed_at)
        self.assertIsNone(assignment.released_at)
        handover = Handover.objects.get()
        self.assertEqual(assignment.completed_at, handover.used_at)
        self.assertFalse(handover.digest)
        self.assertEqual(self.notify.call_count, 2)
        self.notify.assert_has_calls([
            call(recipient_id=user.pk, kind="COMPLETED", quest_id=assignment.quest_id)
            for user in (self.requester, self.runner)
        ], any_order=True)
        self.assertCountEqual(Event.objects.values_list("action", flat=True),
                              ["ASK", "PING", "ADD", "COLLECT", "ISSUE_CODE", "VERIFY"])
        self.assertEqual(Replay.objects.count(), 6)
        for user, client, role in ((self.requester, self.a, "requester"), (self.runner, self.r, "runner")):
            self.assertEqual(self.envelope(client.get(ASK + "/mine?as=" + role)), [result])
            detail = self.envelope(client.get(path))
            self.assertFalse(detail["canChat"])
            self.assertEqual(detail["parcelRef"], None if role == "runner" else ask_body(self.gate)["parcelRef"])
            with self.assertRaises(NotFound):
                chat_assignment(user=user, quest_id=assignment.quest_id, assignment_id=assignment.pk)
        self.envelope(self.b.get(path), 404, "NOT_FOUND")


class CustodyCase(WorkflowCase):
    def setUp(self):
        super().setUp()
        self.run = self.make_run(capacity=1)
        self.quest = self.make_quest(status="ACCEPTED", run=self.run)
        self.assignment = Assignment.objects.create(quest=self.quest, run=self.run)
        self.link = {"assignmentId": str(self.assignment.pk)}
        self.permission = self.link | {"authorized": True}
        self.path = f"{ASK}/{self.quest.pk}"
        self.collect = self.path + "/collect"
        self.issue = self.path + "/code"
        self.verify = self.path + "/verify"
        self.at = now()

    def pickup(self):
        self.write(self.r, self.collect, self.permission, 200)

    def generate(self, key=None):
        return self.write(self.a, self.issue, {}, 200, key=key)["code"]

    def check(self, code, status=200, error=None, key=None):
        return self.write(self.r, self.verify, self.link | {"code": code}, status, error, key)

    def clock(self, seconds):
        return patch("core.custody.timezone.now", return_value=self.at + timedelta(seconds=seconds))


class CollectionTests(CustodyCase):
    def test_strict_collection_assignment_and_ownership(self):
        for client in (self.a, self.b):
            self.write(client, self.collect, self.permission, 404, "NOT_FOUND")
        for data in (self.link, self.permission | {"authorized": False},
                     self.permission | {"authorized": 1}, self.permission | {"authorized": "true"},
                     self.permission | {"assignmentId": 7}, self.permission | {"actor": "runner"}):
            self.write(self.r, self.collect, data, 400, "INVALID")
        self.write(self.r, self.collect, self.permission | {"assignmentId": str(uuid4())}, 404, "NOT_FOUND")
        self.write(self.a, self.issue, {}, 409, "INVALID_STATE")
        self.check("0" * 6, 409, "INVALID_STATE")
        self.assertFalse(Replay.objects.exists())
        self.assertFalse(Event.objects.exists())
        self.assertFalse(Handover.objects.exists())
        self.assertIsNone(Assignment.objects.get().collected_at)
        self.notify.assert_not_called()

    def test_prior_released_assignment_cannot_collect_or_replay(self):
        Assignment.objects.update(released_at=now(), release_reason="RUN_EXPIRED")
        current = Assignment.objects.create(quest=self.quest, run=self.run)
        self.write(self.r, self.collect, self.permission, 404, "NOT_FOUND")
        self.write(self.r, self.collect, self.permission | {"assignmentId": str(current.pk)}, 200)
        self.write(self.r, self.collect, self.permission, 404, "NOT_FOUND")
        self.assertIsNone(Assignment.objects.get(pk=self.assignment.pk).collected_at)
        self.assertEqual(Assignment.objects.count(), 2)

    def test_duplicate_collection_and_dispute(self):
        Quest.objects.update(on_hold=True)
        self.write(self.r, self.collect, self.permission, 409, "ON_HOLD")
        Quest.objects.update(on_hold=False)
        self.write(self.r, self.collect, self.permission, 200, key=self.key)
        original = Assignment.objects.get().collected_at
        self.write(self.r, self.collect, self.permission, 409, "INVALID_STATE")
        self.write(self.r, self.collect, self.permission | {"authorized": False}, 409, "KEY_REUSED", self.key)
        self.assertEqual(Assignment.objects.get().collected_at, original)
        self.assertEqual(Event.objects.count(), 1)

    def test_run_cutoff_releases_uncollected_work(self):
        with self.clock(600):
            self.write(self.r, self.collect, self.permission, 410, "EXPIRED")
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertEqual(Quest.objects.get().status, "PENDING")
        self.assertIsNotNone(Assignment.objects.get().released_at)
        self.assertFalse(Replay.objects.exists())

    def test_locked_run_accepts_collection_and_closes_only_when_empty(self):
        Run.objects.update(status="LOCKED", capacity=2)
        Quest.objects.update(created_at=self.at - timedelta(hours=1), expires_at=self.at)
        second = self.make_quest(requester=self.other, run=self.run, status="ACCEPTED",
                                 parcel_ref="PKG-NEXT")
        other = Assignment.objects.create(quest=second, run=self.run)
        self.pickup()
        self.check(self.generate())
        self.assertEqual(Run.objects.get().status, "LOCKED")
        path = f"{ASK}/{second.pk}"
        link = {"assignmentId": str(other.pk)}
        self.write(self.r, path + "/collect", link | {"authorized": True}, 200)
        issued = self.write(self.b, path + "/code", {}, 200)
        self.write(self.r, path + "/verify", link | {"code": issued["code"]}, 200)
        self.assertEqual(Run.objects.get().status, "CLOSED")
        self.assertEqual(Run.objects.get().ended_at, Assignment.objects.get(pk=other.pk).completed_at)
        self.assertEqual(Event.objects.filter(action="CLOSE").count(), 1)

    def test_expiry_and_location_disable_preserve_custody_until_completion(self):
        self.pickup()
        Location.objects.update(enabled=False)
        with self.clock(601):
            call_command("reconcile_expiry", verbosity=0, stdout=StringIO())
            self.assertEqual(Run.objects.get().status, "EXPIRED")
            self.assertEqual(Quest.objects.get().status, "COLLECTED")
            self.assertIsNone(Assignment.objects.get().released_at)
            self.assertTrue(self.envelope(self.r.get(self.path))["canChat"])
            self.check(self.generate())
        self.assertEqual(Quest.objects.get().status, "COMPLETED")
        self.assertEqual(Run.objects.get().status, "EXPIRED")
        self.assertIsNone(Assignment.objects.get().released_at)

    def test_collection_notification_failure_rolls_everything_back(self):
        self.notify.side_effect = OperationalError("Offline")
        self.write(self.r, self.collect, self.permission, 503, "UNAVAILABLE", self.key)
        self.assertEqual(Quest.objects.get().status, "ACCEPTED")
        self.assertIsNone(Assignment.objects.get().collected_at)
        self.assertFalse(Event.objects.exists())
        self.assertFalse(Replay.objects.exists())
        self.notify.side_effect = None
        self.write(self.r, self.collect, self.permission, 200, key=self.key)


class HandoverTests(CustodyCase):
    def setUp(self):
        super().setUp()
        self.pickup()
        self.at = now()
        self.notify.reset_mock()

    def test_requester_only_runner_only_exact_assignment_and_strict_digits(self):
        for client in (self.r, self.b):
            self.write(client, self.issue, {}, 404, "NOT_FOUND")
        self.write(self.a, self.issue, self.link, 400, "INVALID")
        self.assertFalse(Handover.objects.exists())
        self.check("0" * 6, 409, "INVALID_STATE")
        code = self.generate()
        body = self.link | {"code": code}
        for client in (self.a, self.b):
            self.write(client, self.verify, body, 404, "NOT_FOUND")
        self.write(self.r, self.verify, body | {"assignmentId": str(uuid4())}, 404, "NOT_FOUND")
        for bad in (None, False, 10**5, "", "0" * 5, "0" * 7, "a" * 6, "８" * 6, code + "\n", " " + code):
            self.check(bad, 400, "INVALID")
        self.write(self.r, self.verify, self.link, 400, "INVALID")
        self.write(self.r, self.verify, body | {"unknown": True}, 400, "INVALID")
        self.assertEqual(Handover.objects.get().failed_count, 0)
        self.assertFalse(Replay.objects.filter(scope="verify").exists())
        self.notify.assert_not_called()

    def test_session_csrf_and_intent_required_before_issuance(self):
        self.envelope(send(self.client, self.key, {}, self.issue), 403, "CSRF")
        token = self.bootstrap()
        self.envelope(self.post(self.issue, {}, token, HTTP_IDEMPOTENCY_KEY=str(self.key)),
                      401, "LOGIN_REQUIRED")
        self.envelope(self.a.post(self.issue, {}, content_type="application/json"), 400, "INVALID")
        self.assertFalse(Handover.objects.exists())
        self.assertFalse(Replay.objects.filter(scope="code").exists())

    def test_failed_issuance_leaves_no_generation_or_replay_and_no_secret_in_sql(self):
        with patch("core.custody._event", side_effect=OperationalError("Offline")):
            self.write(self.a, self.issue, {}, 503, "UNAVAILABLE", self.key)
        self.assertFalse(Handover.objects.exists())
        self.assertFalse(Replay.objects.filter(scope="code").exists())
        sample = secrets.randbelow(1_000_000)
        expected = str(sample).zfill(6)

        def check_sql(execute, sql, params, many, context):
            for value in params or ():
                if isinstance(value, str) and (value == expected or f'"{expected}"' in value):
                    self.fail("Unexpected plaintext in a database parameter")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(check_sql):
            with patch("core.custody.secrets.randbelow", return_value=sample):
                self.assertTrue(self.generate(self.key) == expected)
            self.check(expected)

    def test_aborted_run_keeps_collected_custody_and_original_end_state(self):
        end = now()
        Run.objects.update(status="ABORTED", ended_at=end)
        self.check(self.generate())
        run = Run.objects.get()
        self.assertEqual((run.status, run.ended_at), ("ABORTED", end))
        self.assertEqual(Quest.objects.get().status, "COMPLETED")
        self.assertEqual(self.slots(), 0)

    def test_leading_zero_digest_binding_and_secret_non_disclosure(self):
        with patch("core.custody.secrets.randbelow", return_value=secrets.randbelow(100_000)) as draw:
            code = self.generate(self.key)
            draw.assert_called_once_with(1_000_000)
            denial = send(self.a, self.key, {}, self.issue)
            self.envelope(denial, 409, "CODE_ALREADY_ISSUED")
            self.assertTrue(code not in str(denial.json()["error"]))
            self.assertEqual(draw.call_count, 1)
        self.assertTrue(len(code) == 6 and code.startswith("0") and code.isascii() and code.isdigit())
        row = Handover.objects.get()
        message = self.assignment.pk.bytes + row.generation.bytes + code.encode("ascii")
        self.assertTrue(hmac.compare_digest(
            row.digest, hmac.new(settings.HANDOVER_SECRET.encode(), message, hashlib.sha256).hexdigest()
        ))
        self.assertNotEqual(row.digest, _digest(uuid4(), row.generation, code))
        self.assertNotEqual(row.digest, _digest(self.assignment.pk, uuid4(), code))
        self.assertNotIn(Handover, admin.site._registry)
        self.assertTrue(code not in repr(IssuedCode(code, row.expires_at)))
        self.assertTrue("code" not in {f.name for f in Handover._meta.fields})
        self.assertTrue("code" not in {f.name for f in Replay._meta.fields})
        self.notify.assert_not_called()
        self.check(code)
        self.assertTrue(all("code" not in c.kwargs for c in self.notify.call_args_list))
        for event in Event.objects.all():
            self.assertTrue(code not in (event.action, event.reason, event.old_status, event.new_status))
        self.assertFalse(Handover.objects.get().digest)
        self.assertTrue("code" not in self.envelope(self.a.get(self.path)))

    def test_replay_conflicts_and_intent_specific_keyed_fingerprints(self):
        code = self.generate(self.key)
        self.write(self.a, self.issue, {"retry": True}, 409, "KEY_REUSED", self.key)
        wrong = incorrect(code)
        self.check(wrong, 409, "CODE_INVALID", self.key)
        self.check(wrong, 409, "CODE_INVALID", self.key)
        self.check(code, 409, "KEY_REUSED", self.key)
        self.check(wrong, 409, "CODE_INVALID")
        records = Replay.objects.filter(scope="verify")
        self.assertEqual(records.count(), 2)
        self.assertEqual(len(set(records.values_list("fingerprint", flat=True))), 2)
        body = json.dumps(self.link | {"code": wrong}, sort_keys=True, separators=(",", ":"))
        for replay in records:
            self.assertTrue(len(replay.fingerprint) == 64)
            self.assertFalse(hmac.compare_digest(replay.fingerprint, hashlib.sha256(body.encode()).hexdigest()))
        self.assertEqual(Handover.objects.get().failed_count, 2)
        self.assertEqual(Event.objects.filter(action="VERIFY_FAILED").count(), 2)
        self.check(code)
        self.check(wrong, 409, "CODE_INVALID", self.key)
        self.assertEqual(Handover.objects.get().failed_count, 2)

    def test_cooldown_equality_replaces_generation_and_invalidates_previous_value(self):
        with self.clock(0):
            first = self.generate(self.key)
        prior = Handover.objects.get()
        with self.clock(29.999):
            response = send(self.a, uuid4(), {}, self.issue)
            self.envelope(response, 429, "LIMITED")
            self.assertEqual(response["Retry-After"], "1")
        with self.clock(30):
            with patch("core.custody.secrets.randbelow", side_effect=[int(first), int(incorrect(first))]):
                fresh = self.generate()
            current = Handover.objects.get()
            self.assertTrue(first != fresh)
            self.assertNotEqual(current.generation, prior.generation)
            self.assertEqual(current.pk, prior.pk)
            self.assertEqual(current.issued_at, self.at + timedelta(seconds=30))
            self.assertEqual(current.expires_at, self.at + timedelta(seconds=330))
            self.write(self.a, self.issue, {}, 409, "CODE_ALREADY_ISSUED", self.key)
            self.check(first, 409, "CODE_INVALID")
            self.check(fresh)

    def test_expiry_equality_and_replay_after_reissue(self):
        with self.clock(0):
            issued = self.write(self.a, self.issue, {}, 200)
            self.assertEqual(datetime.fromisoformat(issued["expiresAt"]), self.at + timedelta(minutes=5))
        with self.clock(300):
            self.check(issued["code"], 410, "CODE_EXPIRED", self.key)
            fresh = self.generate()
            self.check(issued["code"], 410, "CODE_EXPIRED", self.key)
            self.assertEqual(Handover.objects.get().failed_count, 0)
        with self.clock(599.999):
            self.check(fresh)

    def test_failure_budget_survives_regeneration_and_block_ends_at_equality(self):
        with self.clock(0):
            first = self.generate()
            for _ in range(4):
                self.check(incorrect(first), 409, "CODE_INVALID")
        with self.clock(30):
            second = self.generate()
            self.assertEqual(Handover.objects.get().failed_count, 4)
            body = self.link | {"code": incorrect(second)}
            response = send(self.r, self.key, body, self.verify)
            self.envelope(response, 429, "LIMITED")
            self.assertEqual(response["Retry-After"], "600")
            self.check(second, 429, "LIMITED")
        with self.clock(60):
            self.generate()
            repeated = send(self.r, self.key, body, self.verify)
            self.envelope(repeated, 429, "LIMITED")
            self.assertEqual(repeated["Retry-After"], "570")
            self.check(second, 409, "KEY_REUSED", self.key)
            locked = Handover.objects.get()
            self.assertEqual(locked.failed_count, 5)
            self.assertEqual(locked.blocked_until, self.at + timedelta(seconds=630))
        with self.clock(629.999):
            fresh = self.generate()
            self.check(fresh, 429, "LIMITED")
        with self.clock(630):
            expired = send(self.r, self.key, body, self.verify)
            self.envelope(expired, 429, "LIMITED")
            self.assertEqual(expired["Retry-After"], "0")
            self.check(incorrect(fresh), 409, "CODE_INVALID")
            current = Handover.objects.get()
            self.assertIsNone(current.blocked_until)
            self.assertEqual(current.failed_count, 1)
            self.check(fresh)
        self.assertEqual(Event.objects.filter(action="VERIFY_FAILED").count(), 6)

    def test_dispute_immediately_revokes_generation_even_if_lifted(self):
        with self.clock(0):
            code = self.generate()
            self.check(incorrect(code), 409, "CODE_INVALID")
            Quest.objects.update(on_hold=True)
            self.assertFalse(Handover.objects.get().digest)
            self.write(self.a, self.issue, {}, 409, "ON_HOLD")
            self.check(code, 409, "ON_HOLD")
            self.assertFalse(self.envelope(self.r.get(self.path))["canChat"])
            Quest.objects.update(on_hold=False)
            self.check(code, 410, "CODE_EXPIRED")
        with self.clock(30):
            fresh = self.generate()
            self.assertEqual(Handover.objects.get().failed_count, 1)
            self.check(fresh)

    def test_assignment_and_runner_changes_revoke_and_reauthorize(self):
        with self.clock(0):
            code = self.generate()
            self.check(incorrect(code), 409, "CODE_INVALID", self.key)
            replacement = self.make_run(runner=self.other)
            Assignment.objects.update(run=replacement)
            self.assertFalse(Handover.objects.get().digest)
            self.check(incorrect(code), 404, "NOT_FOUND", self.key)
            Assignment.objects.update(run=self.run)
            self.check(code, 410, "CODE_EXPIRED")
        with self.clock(30):
            fresh = self.generate()
            Run.objects.filter(pk=self.run.pk).update(runner=self.requester)
            self.assertFalse(Handover.objects.get().digest)
            self.check(fresh, 404, "NOT_FOUND")

    def test_completion_rollback_restores_generation_and_custody(self):
        code = self.generate()
        self.notify.side_effect = [None, OperationalError("Notification storage failed")]
        self.check(code, 503, "UNAVAILABLE", self.key)
        self.assertIsNone(Assignment.objects.get().completed_at)
        self.assertIsNone(Handover.objects.get().used_at)
        self.assertTrue(Handover.objects.get().digest)
        self.assertEqual(Quest.objects.get().status, "COLLECTED")
        self.assertFalse(Event.objects.filter(action="VERIFY").exists())
        self.assertFalse(Replay.objects.filter(scope="verify").exists())
        self.assertEqual(self.slots(), 0)
        self.notify.side_effect = None
        self.check(code, key=self.key)
        self.assertEqual(self.slots(), 1)

    def test_handover_constraints_and_failure_rollback(self):
        code = self.generate()
        row = Handover.objects.get()
        for changes in ({"failed_count": 5}, {"failed_count": 6}, {"digest": "unsafe"},
                        {"used_at": now()}, {"blocked_until": now()}, {"expires_at": row.issued_at}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Handover.objects.update(**changes)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Handover.objects.create(assignment=self.assignment, digest=row.digest,
                                    issued_at=row.issued_at, expires_at=row.expires_at)
        with patch("core.custody._event", side_effect=OperationalError("Offline")):
            self.check(incorrect(code), 503, "UNAVAILABLE", self.key)
        self.assertEqual(Handover.objects.get().failed_count, 0)
        self.assertFalse(Replay.objects.filter(scope="verify").exists())
        self.check(incorrect(code), 409, "CODE_INVALID", self.key)
        self.assertEqual(Handover.objects.get().failed_count, 1)
