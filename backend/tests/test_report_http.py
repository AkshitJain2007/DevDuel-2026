"""Loopback student sessions and a disposable staff login, exercising actual admin forms."""

import re
import secrets
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request
from uuid import uuid4

from django.test import override_settings

from core.models import Assignment, Event, Handover, Location, Report
from . import smoke_http
from .test_reports import REPORTS, REPORT_BODY, operator
from .test_workflow_http import StudentHTTPCase
from .test_workflows import ask_body, ping_body


@override_settings(DEMO_MODE=True)
class ReportHTTP(StudentHTTPCase):
    def admin_page(self, path, data=None, expected=200):
        request = Request(self.live_server_url + path, data=urlencode(data).encode() if data else None)
        try:
            response = self.console.http.open(request, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            self.assertEqual(response.status, expected)
            return response.read().decode()

    def csrf(self, page):
        match = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page)
        self.assertTrue(bool(match))
        return match.group(1)

    def test_report_and_staff_return_without_disclosure(self):
        self.enterContext(patch.object(smoke_http, "BASE", self.live_server_url + "/api/v1/"))
        gate = Location.objects.create(name="Test gate")
        a, b, runner = [self.login(name) for name in ("requester_1", "requester_2", "runner_1")]
        quest = a.api("quests", ask_body(gate), 201, key=uuid4())
        run = runner.api("runs", ping_body(gate, capacity=1), 201, key=uuid4())
        path = f"quests/{quest['id']}"
        accepted = runner.api(path + "/accept", {
            "runId": run["id"], "expectedStatus": "PENDING"
        }, key=uuid4())
        link = {"assignmentId": accepted["assignmentId"]}
        runner.api(path + "/collect", link | {"authorized": True}, key=uuid4())
        issued = a.api(path + "/code", {}, key=uuid4())
        self.assertEqual(b.api(path + "/report", REPORT_BODY, 404, key=uuid4()), "NOT_FOUND")
        key = uuid4()
        report = a.api(path + "/report", REPORT_BODY, 201, key=key)
        self.assertEqual(set(report), {"id", "status"})
        self.assertEqual(report["status"], "OPEN")
        self.assertEqual(a.api(path + "/report", REPORT_BODY, 201, key=key), report)
        self.assertTrue(runner.api(path)["quest"]["onHold"])
        self.assertFalse(a.api(path)["canChat"])
        self.assertEqual(runner.api(path + "/verify", link | {"code": issued["code"]}, 409,
                                    key=uuid4()), "ON_HOLD")

        self.console = smoke_http.Browser()
        actor = operator()
        password = secrets.token_urlsafe(24)
        actor.set_password(password)
        actor.save(update_fields=["password"])
        page = self.admin_page("/admin/login/")
        self.admin_page("/admin/login/", {
            "username": actor.username, "password": password, "csrfmiddlewaretoken": self.csrf(page),
            "next": REPORTS,
        }, 302)
        queue = self.admin_page(REPORTS + "?state=open")
        self.assertIn(report["id"], queue)
        selection = {"action": "resolve_report", "_selected_action": report["id"]}
        form = self.admin_page(REPORTS, selection | {"index": "0", "csrfmiddlewaretoken": self.csrf(queue)})
        self.assertTrue("Confirm decision" in form)
        self.assertTrue(ask_body(gate)["parcelRef"] not in form)
        self.assertTrue(issued["code"] not in form)
        self.admin_page(REPORTS, selection | {
            "confirm": "yes", "outcome": "RETURN", "reason": "Physical return confirmed",
            "evidence": "Gate log R-A", "csrfmiddlewaretoken": self.csrf(form),
        }, 302)
        self.assertNotIn(report["id"], self.admin_page(REPORTS + "?state=open"))
        self.assertEqual(Report.objects.get().resolved_by_id, actor.pk)
        self.assertEqual(Event.objects.filter(action="STAFF_RESOLVED").count(), 1)
        self.assertIsNotNone(Assignment.objects.get().returned_at)
        self.assertIsNone(Assignment.objects.get().completed_at)
        self.assertFalse(Handover.objects.get().digest)
        self.assertEqual(a.api(path)["quest"]["status"], "CANCELLED")
        self.assertEqual(runner.api(path, expected=404), "NOT_FOUND")
        self.assertEqual(a.api("locations")[0]["openSlots"], 1)
        for client in (a, b, runner):
            self.assertIsNone(client.api("auth/logout", {})["user"])
