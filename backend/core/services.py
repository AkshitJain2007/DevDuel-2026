from datetime import timedelta
from math import ceil

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Case, Count, F, IntegerField, Prefetch, Q, When
from django.db.models.functions import Greatest, Now
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import Throttled

from .models import Location, LoginWindow, QuestStatus, Run, RunStatus

ATTEMPT_PERIOD = timedelta(minutes=1)
ATTEMPT_LIMIT = 5


@transaction.atomic
def limit_login(*, address: str, username: str):
    """Lock IP first, then username. Never trust client-supplied forwarding headers."""
    for scope, value in (("ip", address), ("user", username.casefold())):
        limit_attempt(f"login.{scope}", value)


def limit_attempt(scope: str, value: str) -> None:
    """Charge a five-per-minute window in the caller's transaction."""
    key = salted_hmac(scope, value, algorithm="sha256").hexdigest()
    window, _ = LoginWindow.objects.select_for_update().get_or_create(pk=key)
    now = timezone.now()
    attempts = [t for t in window.attempts if t > now - ATTEMPT_PERIOD]
    if len(attempts) >= ATTEMPT_LIMIT:
        raise Throttled(wait=ceil((attempts[0] + ATTEMPT_PERIOD - now).total_seconds()))
    window.attempts = [*attempts, now]
    window.save(update_fields=["attempts"])


def eligible_students():
    """Mirror student authorization when listing another participant's offers."""
    if not settings.DEMO_MODE:
        return User.objects.none()
    return User.objects.filter(
        username__in=settings.DEMO_STUDENTS, is_active=True, is_staff=False,
        is_superuser=False, profile__is_demo=True,
    )


def with_availability(runs, at=None):
    clock = at if at is not None else Now()
    occupied = Q(quests__status__in=[QuestStatus.ACCEPTED, QuestStatus.COLLECTED]) | Q(
        quests__status=QuestStatus.HELD, quests__hold_until__gt=clock, quests__expires_at__gt=clock
    )
    slots = Greatest(F("capacity") - Count("quests", filter=occupied), 0)
    return runs.annotate(free=Case(
        When(status=RunStatus.OPEN, expires_at__gt=clock, location__enabled=True,
             runner__in=eligible_students(), then=slots),
        default=0, output_field=IntegerField(),
    ))


def location_summaries():
    """Read-only snapshot. Expired holds stop consuming capacity even before cleanup."""
    available = with_availability(
        Run.objects.filter(status=RunStatus.OPEN, expires_at__gt=Now())
        .only("id", "location_id", "capacity")
    ).filter(free__gt=0)
    locations = (
        Location.objects.filter(enabled=True)
        .order_by("-created_at", "-id")
        .prefetch_related(Prefetch("runs", queryset=available, to_attr="available_runs"))[:100]
    )
    return [
        {
            "id": str(loc.pk),
            "name": loc.name,
            "openRuns": len(loc.available_runs),
            "openSlots": sum(run.free for run in loc.available_runs),
        }
        for loc in locations
    ]
