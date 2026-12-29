import re
import secrets
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import OperationalError
from django.test import Client, override_settings
from django.utils.timezone import now
from drf_spectacular.generators import SchemaGenerator

from core.models import LoginWindow
from .support import API, LOCATIONS, LOGIN, LOGOUT, SESSION, FoundationCase


class PublicApiTests(FoundationCase):
    def test_health_uses_postgres_even_with_invalid_cookie(self):
        self.client.cookies["sessionid"] = "not-a-real-session"
        with self.assertNumQueries(1):
            result = self.envelope(self.client.get(API + "health"))
        self.assertEqual(result, {"ok": True})

    def test_database_failure_is_sanitized(self):
        with patch("core.views.connection.cursor", side_effect=OperationalError("private diagnostics")):
            response = self.client.get(API + "health")
        self.envelope(response, 503, "UNAVAILABLE")
        self.assertNotIn(b"diagnostics", response.content)

    def test_documented_operations_belong_to_the_shared_contract(self):
        root = Path(__file__).resolve().parents[2]
        source = (root / "backend/CONTRACT.md").read_bytes()
        self.assertEqual(source, (root / "frontend/CONTRACT.md").read_bytes())
        # Normalize parameter names so e.g. {q} and {quest_id} denote the same path.
        contract = re.sub(r"\{\w+\}", "{}", source.decode())
        operations = set(re.findall(r"^\|(GET|POST) (/[^| ]+)", contract, re.M))
        paths = SchemaGenerator().get_schema(public=True)["paths"]
        for path, methods in paths.items():
            relative = re.sub(r"\{\w+\}", "{}", path.removeprefix("/api/v1"))
            for method in methods:
                self.assertIn((method.upper(), relative), operations)

    def test_schema_has_foundation_methods_and_session_auth(self):
        schema = SchemaGenerator().get_schema(public=True)
        paths = schema["paths"]
        for path in (API + "health", SESSION, LOCATIONS):
            self.assertEqual(list(paths[path]), ["get"])
        for path in (LOGIN, LOGOUT):
            self.assertEqual(list(paths[path]), ["post"])
        self.assertEqual(paths[LOCATIONS]["get"]["security"], [{"cookieAuth": []}])
        login = paths[LOGIN]["post"]
        self.assertIn("Retry-After", login["responses"]["429"]["headers"])
        self.assertEqual(login["parameters"][0]["name"], "X-CSRFToken")
        self.assertIn("503", paths[API + "health"]["get"]["responses"])

    def test_unknown_route_and_wrong_method_are_json(self):
        self.envelope(self.client.get(API + "missing"), 404, "NOT_FOUND")
        self.envelope(self.client.get(API + "health/"), 404, "NOT_FOUND")
        self.envelope(self.client.get(LOGIN), 405, "INVALID")


class SessionTests(FoundationCase):
    def test_bootstrap_sets_csrf_cookie_without_an_account(self):
        data = self.envelope(self.client.get(SESSION))
        self.assertEqual(set(data), {"user", "csrfToken"})
        self.assertIsNone(data["user"])
        self.assertTrue(data["csrfToken"])
        self.assertIn("csrftoken", self.client.cookies)
        self.assertNotIn("sessionid", self.client.cookies)

    def test_login_exposes_only_public_identity_and_resumes(self):
        data = self.login()
        self.assertEqual(set(data), {"user", "csrfToken"})
        self.assertEqual(set(data["user"]), {"id", "alias"})
        self.assertEqual(uuid.UUID(data["user"]["id"]), self.requester.profile.pk)
        self.assertEqual(data["user"]["alias"], "Sun")
        self.assertEqual(self.envelope(self.client.get(SESSION))["user"], data["user"])
        cookie = self.client.cookies["sessionid"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")

    def test_missing_wrong_and_cross_origin_csrf(self):
        payload = self.credentials()
        self.envelope(self.client.post(LOGIN, payload, content_type="application/json"), 403, "CSRF")
        token = self.bootstrap()
        for bad in ("", "x" * 64):
            self.envelope(self.post(LOGIN, payload, bad), 403, "CSRF")
        self.envelope(self.post(LOGIN, payload, token, HTTP_ORIGIN="https://foreign.invalid"),
                      403, "CSRF")
        self.assertFalse(LoginWindow.objects.exists())

    def test_login_rotates_anonymous_and_same_user_sessions(self):
        old_session = self.client.session
        old_session["test"] = 1
        old_session.save()
        token = self.bootstrap()
        data = self.envelope(self.post(LOGIN, self.credentials(), token))
        first = self.client.session.session_key
        self.assertFalse(first == old_session.session_key)
        self.assertFalse(Session.objects.filter(pk=old_session.session_key).exists())
        self.envelope(self.post(LOGOUT, {}, token), 403, "CSRF")
        self.envelope(self.post(LOGIN, self.credentials(), data["csrfToken"]))
        self.assertFalse(first == self.client.session.session_key)
        self.assertFalse(Session.objects.filter(pk=first).exists())

    def test_logout_revokes_copied_cookie_and_can_log_in_again(self):
        token = self.login()["csrfToken"]
        other = Client(enforce_csrf_checks=True)
        other.cookies["sessionid"] = self.client.cookies["sessionid"].value
        self.envelope(other.get(LOCATIONS))
        self.envelope(self.post(LOGOUT, {}, ""), 403, "CSRF")
        data = self.envelope(self.post(LOGOUT, {}, token))
        self.assertIsNone(data["user"])
        self.envelope(other.get(LOCATIONS), 401, "LOGIN_REQUIRED")
        self.envelope(self.client.get(LOCATIONS), 401, "LOGIN_REQUIRED")
        self.envelope(self.post(LOGIN, self.credentials(), token), 403, "CSRF")
        self.envelope(self.post(LOGIN, self.credentials(), data["csrfToken"]))

    def test_invalid_password_and_unknown_account_are_indistinguishable(self):
        token = self.bootstrap()
        errors = []
        for username in (self.requester.username, "missing"):
            data = {"username": username, "password": secrets.token_urlsafe(18)}
            errors.append(self.envelope(self.post(LOGIN, data, token), 401, "LOGIN_REQUIRED"))
        self.assertEqual(errors[0], errors[1])
        self.assertIsNone(self.client.get(SESSION).json()["data"]["user"])

    def test_staff_and_unseeded_logins_denied_even_with_valid_password(self):
        token = self.bootstrap()
        self.requester.is_staff = True
        self.requester.save()
        unknown = User.objects.create_user("unseeded", password=self.password)
        for account in (self.requester, unknown):
            data = {"username": account.username, "password": self.password}
            self.envelope(self.post(LOGIN, data, token), 401, "LOGIN_REQUIRED")
            self.client.force_login(account)
            self.envelope(self.client.get(LOCATIONS), 401, "LOGIN_REQUIRED")
            self.assertIsNone(self.client.get(SESSION).json()["data"]["user"])

    @override_settings(DEMO_MODE=False)
    def test_demo_off_denies_login_and_existing_session(self):
        self.envelope(self.post(LOGIN, self.credentials(), self.bootstrap()), 401, "LOGIN_REQUIRED")
        self.client.force_login(self.requester)
        self.envelope(self.client.get(LOCATIONS), 401, "LOGIN_REQUIRED")

    def test_invalid_json_types_and_unknown_fields(self):
        token = self.bootstrap()
        for payload in ([], {"username": 4}, {}, self.credentials() | {"isStaff": True},
                        self.credentials() | {"password": 123}, "{bad"):
            self.envelope(self.post(LOGIN, payload, token), 400, "INVALID")
        self.envelope(self.post(LOGOUT, {"user": "someone"}, token), 400, "INVALID")
        self.assertFalse(LoginWindow.objects.exists())

    def test_login_ip_limit_ignores_spoofed_headers_and_expires(self):
        token = self.bootstrap()
        start = now()
        with patch("core.services.timezone.now", return_value=start):
            for i in range(5):
                data = {"username": f"student{i}", "password": self.password}
                self.envelope(self.post(LOGIN, data, token, HTTP_X_FORWARDED_FOR=f"192.0.2.{i}"),
                              401, "LOGIN_REQUIRED")
            response = self.post(LOGIN, self.credentials(), token, HTTP_X_FORWARDED_FOR="192.0.2.9")
            self.envelope(response, 429, "LIMITED")
            self.assertEqual(response["Retry-After"], "60")
        with patch("core.services.timezone.now", return_value=start + timedelta(seconds=60)):
            self.envelope(self.post(LOGIN, self.credentials(), token))

    def test_login_username_limit_across_addresses(self):
        token = self.bootstrap()
        for i in range(5):
            self.envelope(self.post(LOGIN, {"username": "missing", "password": self.password},
                                    token, REMOTE_ADDR=f"192.0.2.{i}"), 401, "LOGIN_REQUIRED")
        response = self.post(LOGIN, {"username": "MISSING", "password": self.password},
                             token, REMOTE_ADDR="192.0.2.8")
        self.envelope(response, 429, "LIMITED")
        self.assertIn(int(response["Retry-After"]), range(1, 61))
