import os

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import Location, Profile


class Command(BaseCommand):
    help = "Create missing synthetic students and locations. Never reset existing passwords."

    def add_arguments(self, parser):
        parser.add_argument(
            "--allow-production", action="store_true",
            help="Explicitly authorize seeding an approved hosted demo when DEBUG is off.",
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEMO_MODE:
            raise CommandError("Set DEMO_MODE=true to seed synthetic accounts.")
        if not settings.DEBUG and not options["allow_production"]:
            raise CommandError("Refusing non-development seeding without --allow-production.")
        User = get_user_model()
        students = locations = 0
        for username, alias in settings.DEMO_STUDENTS.items():
            user = User.objects.filter(username=username).first()
            if user is not None:
                if (
                    user.is_staff or user.is_superuser
                    or not Profile.objects.filter(user=user, is_demo=True).exists()
                ):
                    raise CommandError("Demo username collision. No accounts were changed.")
                continue
            name = f"DEMO_{username.upper()}_PASSWORD"
            password = os.environ.get(name, "")
            if len(password) < 16:
                raise CommandError(f"Supply a random password of at least 16 characters in {name}.")
            user = User.objects.create_user(username=username, password=password)
            Profile.objects.create(user=user, alias=alias, is_demo=True)
            students += 1
        for name in ("Main Gate", "North Parcel Desk", "Hostel Pickup Point"):
            _, created = Location.objects.get_or_create(name=name)
            locations += int(created)
        self.stdout.write(f"Created {students} synthetic students and {locations} locations.")
