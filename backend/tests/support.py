import secrets
from datetime import datetime, timedelta, timezone

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.utils.timezone import now

from core.models import Location, Profile, Quest, Run

API = "/api/v1/"
SESSION = API + "auth/session"
LOGIN = API + "auth/login"
LOGOUT = API + "auth/logout"
LOCATIONS = API + "locations"


@override_settings(DEMO_MODE=True)
class FoundationCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = secrets.token_urlsafe(24)
        cls.requester = User.objects.create_user("requester_1", password=cls.password)
        cls.runner = User.objects.create_user("runner_1")
        cls.other = User.objects.create_user("requester_2")
        for user, alias in ((cls.requester, "Sun"), (cls.runner, "Moon"), (cls.other, "Star")):
            Profile.objects.create(user=user, alias=alias, is_demo=True)
        cls.gate = Location.objects.create(name="Gate")

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)

    def make_run(self, **changes):
        values = dict(runner=self.runner, location=self.gate, capacity=2,
                      expires_at=now() + timedelta(minutes=10))
        return Run.objects.create(**(values | changes))

    def make_quest(self, **changes):
        values = dict(requester=self.requester, location=self.gate, parcel_ref="PKG-TEST",
                      size="SMALL", prepaid=True, authorized=True,
                      expires_at=now() + timedelta(minutes=30))
        return Quest.objects.create(**(values | changes))

    def envelope(self, response, status=200, error=None):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Content-Type"], "application/json")
        body = response.json()
        key = "error" if error else "data"
        self.assertEqual(set(body), {key, "serverTime"})
        self.assertTrue(body["serverTime"].endswith("Z"))
        self.assertEqual(datetime.fromisoformat(body["serverTime"]).tzinfo, timezone.utc)
        if error:
            self.assertEqual(set(body[key]), {"code", "message", "fields"})
            self.assertEqual(body[key]["code"], error)
            self.assertIsInstance(body[key]["message"], str)
            self.assertIsInstance(body[key]["fields"], dict)
            self.assertTrue(all(isinstance(v, str) for v in body[key]["fields"].values()))
        return body[key]

    def bootstrap(self):
        return self.envelope(self.client.get(SESSION))["csrfToken"]

    def post(self, url, data, token, **extra):
        return self.client.post(url, data, content_type="application/json",
                                HTTP_X_CSRFTOKEN=token, **extra)

    def credentials(self):
        return {"username": self.requester.username, "password": self.password}

    def login(self):
        return self.envelope(self.post(LOGIN, self.credentials(), self.bootstrap()))
