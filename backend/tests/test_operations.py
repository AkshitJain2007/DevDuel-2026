import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.exceptions import Throttled

from core.models import Assignment, Location, LoginWindow, Profile, QuestStatus
from core.services import limit_login
from .support import FoundationCase


@override_settings(DEMO_MODE=True, DEBUG=True)
class SeedTests(TestCase):
    def setUp(self):
        credentials = {f"DEMO_{name.upper()}_PASSWORD": secrets.token_urlsafe(24)
                       for name in settings.DEMO_STUDENTS}
        self.environment = patch.dict(os.environ, credentials)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def seed(self):
        output = StringIO()
        call_command("seed_demo", stdout=output)
        return output.getvalue()

    def test_second_run_preserves_credentials_and_existing_location_settings(self):
        output = self.seed()
        self.assertEqual(Profile.objects.filter(is_demo=True).count(), 4)
        self.assertTrue(Location.objects.get(name="Main Gate").enabled)
        user = User.objects.get(username="runner_1")
        self.assertTrue(user.check_password(os.environ["DEMO_RUNNER_1_PASSWORD"]))
        self.assertFalse(os.environ["DEMO_RUNNER_1_PASSWORD"] in output)
        new_password = secrets.token_urlsafe(24)
        user.set_password(new_password)
        user.save()
        Location.objects.filter(name="Main Gate").update(enabled=False)
        self.seed()
        user.refresh_from_db()
        self.assertTrue(user.check_password(new_password))
        self.assertEqual(User.objects.count(), 4)
        self.assertFalse(User.objects.filter(is_staff=True).exists())
        self.assertFalse(User.objects.filter(is_superuser=True).exists())
        self.assertEqual(Location.objects.count(), 3)
        self.assertFalse(Location.objects.get(name="Main Gate").enabled)

    def test_collision_rolls_back_without_adopting_an_existing_user(self):
        User.objects.create_user("requester_2")
        with self.assertRaises(CommandError):
            self.seed()
        self.assertEqual(User.objects.count(), 1)
        self.assertFalse(Profile.objects.exists())

    def test_missing_demo_password_rolls_back(self):
        os.environ.pop("DEMO_REQUESTER_2_PASSWORD")
        with self.assertRaises(CommandError):
            self.seed()
        self.assertFalse(User.objects.exists())

    @override_settings(DEMO_MODE=False)
    def test_demo_mode_required(self):
        with self.assertRaises(CommandError):
            self.seed()
        self.assertFalse(User.objects.exists())

    @override_settings(DEBUG=False)
    def test_hosted_demo_requires_intentional_opt_in_and_demo_mode(self):
        with self.assertRaisesMessage(CommandError, "--allow-production"):
            self.seed()
        with self.settings(DEMO_MODE=False), self.assertRaises(CommandError):
            call_command("seed_demo", "--allow-production", stdout=StringIO())
        self.assertFalse(User.objects.exists())
        call_command("seed_demo", "--allow-production", stdout=StringIO())
        self.assertEqual(Profile.objects.filter(is_demo=True).count(), 4)


class AdminTests(FoundationCase):
    def test_student_has_no_admin_access(self):
        self.client.force_login(self.requester)
        self.assertEqual(self.client.get("/admin/").status_code, 302)

    def test_authorized_operator_can_inspect_but_cannot_change_records(self):
        operator = User.objects.create_user("operator", is_staff=True, is_superuser=True)
        self.client.force_login(operator)
        run = self.make_run()
        quest = self.make_quest(run=run, status=QuestStatus.ACCEPTED)
        assignment = Assignment.objects.create(run=run, quest=quest)
        for obj in (self.requester.profile, self.gate, run, quest, assignment):
            path = f"/admin/core/{obj._meta.model_name}/"
            self.assertEqual(self.client.get(path).status_code, 200)
            detail = self.client.get(f"{path}{obj.pk}/change/")
            self.assertEqual(detail.status_code, 200)
            self.assertNotContains(detail, quest.parcel_ref)
            self.assertNotContains(detail, 'name="_save"')
            csrf = self.client.cookies["csrftoken"].value
            for action in ("add/", f"{obj.pk}/change/", f"{obj.pk}/delete/"):
                response = self.client.post(path + action, {"status": "COMPLETED"},
                                            HTTP_X_CSRFTOKEN=csrf)
                self.assertEqual(response.status_code, 403)
        quest.refresh_from_db()
        self.assertEqual(quest.status, QuestStatus.ACCEPTED)
        for model in (User, Group, LoginWindow):
            self.assertFalse(admin.site.is_registered(model))


class ConcurrentLoginTests(TransactionTestCase):
    def test_six_connections_share_five_attempts(self):
        start = Barrier(6, timeout=15)

        def attempt(number):
            try:
                start.wait()
                limit_login(address=f"192.0.2.{number}", username="concurrent")
            except Throttled:
                return "limited"
            finally:
                connections.close_all()
            return "allowed"

        with ThreadPoolExecutor(max_workers=6) as workers:
            outcomes = list(workers.map(attempt, range(6)))
        self.assertCountEqual(outcomes, ["allowed"] * 5 + ["limited"])
