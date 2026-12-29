"""Real loopback requests with separate cookies, CSRF rotation and disposable data."""

import secrets
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import LiveServerTestCase, override_settings

from core.models import Assignment, Event, Location, Profile, Quest
from . import smoke_http
from .test_workflows import ask_body, ping_body


@override_settings(DEBUG=True)  # Exercise the development-only comms placeholder.
class StudentHTTPCase(LiveServerTestCase):
    host = "127.0.0.1"

    def login(self, name):
        password = secrets.token_urlsafe(24)
        user = User.objects.create_user(name, password=password)
        profile = Profile.objects.create(user=user, alias="Synthetic", is_demo=True)
        browser = smoke_http.Browser()
        self.assertIsNone(browser.api("auth/session")["user"])
        session = browser.api("auth/login", {"username": name, "password": password})
        self.assertEqual(session["user"]["id"], str(profile.pk))
        self.assertEqual(browser.api("auth/session")["user"], session["user"])
        return browser


@override_settings(DEMO_MODE=True)
class WorkflowHTTP(StudentHTTPCase):
    def test_open_and_reserved_pickups(self):
        self.enterContext(patch.object(smoke_http, "BASE", self.live_server_url + "/api/v1/"))
        gate = Location.objects.create(name="Test Gate")
        a, b, runner = [self.login(name) for name in ("requester_1", "requester_2", "runner_1")]
        self.assertEqual(a.api("locations")[0]["id"], str(gate.pk))
        pending = a.api("quests", ask_body(gate), 201, key=uuid4())
        self.assertEqual(pending["status"], "PENDING")
        run = runner.api("runs", ping_body(gate), 201, key=uuid4())
        run_id = run["id"]
        discover = f"runs?locationId={gate.pk}"
        self.assertEqual(b.api(discover), [run])
        candidates = f"runs/{run_id}/candidates"
        self.assertEqual(a.api(candidates, expected=404), "NOT_FOUND")
        self.assertEqual(runner.api(candidates), [pending])
        self.assertNotIn("parcelRef", pending)
        held = b.api("quests", ask_body(gate, runId=run_id, parcelRef="PKG-HELD1"), 201, key=uuid4())
        self.assertEqual(held["status"], "HELD")
        self.assertEqual(runner.api(candidates), [held, pending])
        self.assertEqual(a.api("locations")[0]["openSlots"], 1)

        for requester, outsider, quest in ((a, b, pending), (b, a, held)):
            path = f"quests/{quest['id']}"
            self.assertEqual(runner.api(path, expected=404), "NOT_FOUND")
            key = uuid4()
            body = {"runId": run_id, "expectedStatus": quest["status"]}
            accepted = runner.api(path + "/accept", body, key=key)
            self.assertEqual(accepted["status"], "ACCEPTED")
            self.assertTrue(accepted["assignmentId"])
            self.assertEqual(runner.api(path + "/accept", body, key=key), accepted)
            self.assertEqual(outsider.api(path, expected=404), "NOT_FOUND")
            self.assertEqual(requester.api("quests/mine?as=requester"), [accepted])
            detail = requester.api(path)
            self.assertTrue(detail["canChat"])
            self.assertEqual(detail, runner.api(path))
            self.assertEqual(a.api("locations")[0]["openSlots"], 0)
        self.assertEqual(a.api(discover), [])
        self.assertEqual(runner.api(candidates), [])
        self.assertEqual(runner.api("runs/mine")[0]["available"], 0)
        self.assertEqual(len(runner.api("quests/mine?as=runner")), 2)
        self.assertEqual(Quest.objects.filter(status="ACCEPTED").count(), 2)
        self.assertEqual(Assignment.objects.count(), 2)
        self.assertEqual(Event.objects.count(), 5)
        for browser in (a, b, runner):
            self.assertIsNone(browser.api("auth/logout", {})["user"])
            self.assertEqual(browser.api("runs/mine", expected=401), "LOGIN_REQUIRED")

    def test_private_handover_over_http(self):
        self.enterContext(patch.object(smoke_http, "BASE", self.live_server_url + "/api/v1/"))
        gate = Location.objects.create(name="Test Gate")
        requester, outsider, runner = [
            self.login(name) for name in ("requester_1", "requester_2", "runner_1")
        ]
        quest = requester.api("quests", ask_body(gate), 201, key=uuid4())
        path = f"quests/{quest['id']}"
        run = runner.api("runs", ping_body(gate, capacity=1), 201, key=uuid4())
        accepted = runner.api(path + "/accept", {
            "runId": run["id"], "expectedStatus": quest["status"],
        }, key=uuid4())
        link = {"assignmentId": accepted["assignmentId"]}
        permission = link | {"authorized": True}
        self.assertEqual(outsider.api(path + "/collect", permission, 404, key=uuid4()), "NOT_FOUND")
        collected = runner.api(path + "/collect", permission, key=uuid4())
        self.assertEqual(collected["status"], "COLLECTED")
        self.assertEqual(requester.api("locations")[0]["openSlots"], 0)
        self.assertEqual(runner.api(path + "/code", {}, 404, key=uuid4()), "NOT_FOUND")
        issue_key = uuid4()
        issued = requester.api(path + "/code", {}, key=issue_key)
        self.assertTrue(set(issued) == {"code", "expiresAt"})
        self.assertTrue(issued["code"].isascii() and issued["code"].isdigit() and len(issued["code"]) == 6)
        self.assertEqual(requester.api(path + "/code", {}, 409, key=issue_key), "CODE_ALREADY_ISSUED")
        confirmation = link | {"code": issued["code"]}
        self.assertEqual(outsider.api(path + "/verify", confirmation, 404, key=uuid4()), "NOT_FOUND")
        verify_key = uuid4()
        completed = runner.api(path + "/verify", confirmation, key=verify_key)
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertTrue("code" not in completed)
        self.assertEqual(runner.api(path + "/verify", confirmation, key=verify_key), completed)
        self.assertEqual(runner.api(path + "/verify", confirmation, 409, key=uuid4()), "INVALID_STATE")
        self.assertEqual(requester.api("locations")[0]["openSlots"], 1)
        self.assertIsNone(runner.api(path)["parcelRef"])
        self.assertFalse(requester.api(path)["canChat"])
        self.assertEqual(outsider.api(path, expected=404), "NOT_FOUND")
        for browser in (requester, runner, outsider):
            self.assertIsNone(browser.api("auth/logout", {})["user"])

    def test_lifecycle_and_handover_after_abort(self):
        self.enterContext(patch.object(smoke_http, "BASE", self.live_server_url + "/api/v1/"))
        gate = Location.objects.create(name="Test Gate")
        a, b, runner = [self.login(name) for name in ("requester_1", "requester_2", "runner_1")]
        run = runner.api("runs", ping_body(gate, capacity=1), 201, key=uuid4())
        rid = run["id"]
        held = a.api("quests", ask_body(gate, runId=rid), 201, key=uuid4())
        path = f"quests/{held['id']}"
        self.assertEqual(b.api(f"runs/{rid}/abort", {}, 404, key=uuid4()), "NOT_FOUND")
        self.assertEqual(a.api("locations")[0]["openSlots"], 0)
        pending = runner.api(path + "/skip", {"runId": rid}, key=uuid4())
        self.assertEqual(pending["status"], "PENDING")
        self.assertEqual(runner.api(f"runs/{rid}/candidates"), [])
        self.assertEqual(a.api("locations")[0]["openSlots"], 1)
        other = b.api("runs", ping_body(gate, capacity=1), 201, key=uuid4())
        self.assertEqual(b.api(f"runs/{other['id']}/candidates"), [pending])
        b.api(path + "/accept", {"runId": other["id"], "expectedStatus": "PENDING"}, key=uuid4())
        self.assertEqual(runner.api(path + "/cancel", {}, 404, key=uuid4()), "NOT_FOUND")
        cancelled = a.api(path + "/cancel", {}, key=uuid4())
        self.assertEqual(cancelled["status"], "CANCELLED")
        self.assertEqual(b.api("quests/mine?as=runner"), [cancelled])
        self.assertEqual(b.api(path, expected=404), "NOT_FOUND")
        self.assertEqual(a.api("locations")[0]["openSlots"], 2)

        quest = b.api("quests", ask_body(gate, parcelRef="PKG-NEXT"), 201, key=uuid4())
        path = f"quests/{quest['id']}"
        accepted = runner.api(path + "/accept", {"runId": rid, "expectedStatus": "PENDING"}, key=uuid4())
        link = {"assignmentId": accepted["assignmentId"]}
        locked = runner.api(f"runs/{rid}/lock", {}, key=uuid4())
        self.assertEqual((locked["status"], locked["available"]), ("LOCKED", 0))
        runner.api(path + "/collect", link | {"authorized": True}, key=uuid4())
        issued = b.api(path + "/code", {}, key=uuid4())
        abort_key = uuid4()
        aborted = runner.api(f"runs/{rid}/abort", {}, key=abort_key)
        self.assertEqual(aborted["status"], "ABORTED")
        self.assertEqual(runner.api(f"runs/{rid}/abort", {}, key=abort_key), aborted)
        self.assertEqual(b.api(path + "/cancel", {}, 409, key=uuid4()), "INVALID_STATE")
        self.assertTrue(runner.api(path)["canChat"])
        completed = runner.api(path + "/verify", link | {"code": issued["code"]}, key=uuid4())
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertFalse(b.api(path)["canChat"])
        self.assertEqual(runner.api("runs/mine"), [aborted])
        self.assertEqual(a.api("locations")[0]["openSlots"], 1)
        for browser in (a, b, runner):
            self.assertIsNone(browser.api("auth/logout", {})["user"])
