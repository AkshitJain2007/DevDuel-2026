import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


class PublicRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        abstract = True


class Profile(PublicRecord):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    alias = models.CharField(max_length=40)
    is_demo = models.BooleanField(default=False, editable=False)

    class Meta:
        permissions = [("deactivate_student", "Can deactivate a demo student")]

    def __str__(self):
        return self.alias


class Location(PublicRecord):
    name = models.CharField(max_length=100, unique=True)
    enabled = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class RunStatus(models.TextChoices):
    OPEN = "OPEN"
    LOCKED = "LOCKED"
    EXPIRED = "EXPIRED"
    ABORTED = "ABORTED"
    CLOSED = "CLOSED"


LIVE_RUNS = (RunStatus.OPEN, RunStatus.LOCKED)


class Run(PublicRecord):
    runner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                               related_name="runs")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="runs")
    capacity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    status = models.CharField(max_length=8, choices=RunStatus, default=RunStatus.OPEN)
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["location", "status", "expires_at"], name="run_availability"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(capacity__range=(1, 5)), name="run_capacity"),
            models.CheckConstraint(condition=Q(status__in=RunStatus.values), name="run_status"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("created_at")), name="run_expiry"),
            models.CheckConstraint(
                condition=(
                    Q(status__in=LIVE_RUNS, ended_at__isnull=True)
                    | (~Q(status__in=LIVE_RUNS) & Q(ended_at__gte=F("created_at"),
                                                    ended_at__isnull=False))
                ),
                name="run_end_state",
            ),
            models.UniqueConstraint(
                fields=["runner"], condition=Q(status__in=LIVE_RUNS), name="one_live_run"
            ),
        ]


class QuestStatus(models.TextChoices):
    PENDING = "PENDING"
    HELD = "HELD"
    ACCEPTED = "ACCEPTED"
    COLLECTED = "COLLECTED"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class ParcelSize(models.TextChoices):
    SMALL = "SMALL"
    MEDIUM = "MEDIUM"


LIVE_QUESTS = (QuestStatus.PENDING, QuestStatus.HELD, QuestStatus.ACCEPTED, QuestStatus.COLLECTED)
PARCEL_PATTERN = r"^PKG-[A-Z0-9]{4,12}$"


class Quest(PublicRecord):
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                  related_name="quests")
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="quests")
    parcel_ref = models.CharField(max_length=16, validators=[RegexValidator(PARCEL_PATTERN)])
    size = models.CharField(max_length=6, choices=ParcelSize)
    prepaid = models.BooleanField()
    authorized = models.BooleanField()
    status = models.CharField(max_length=9, choices=QuestStatus, default=QuestStatus.PENDING)
    run = models.ForeignKey(Run, null=True, blank=True, on_delete=models.PROTECT,
                            related_name="quests")
    hold_until = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)
    on_hold = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=["location", "status", "expires_at"], name="quest_availability"),
            models.Index(fields=["run", "status"], name="quest_run_status"),
            models.Index(fields=["requester", "updated_at"], name="quest_history"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(status__in=QuestStatus.values), name="quest_status"),
            models.CheckConstraint(condition=Q(size__in=ParcelSize.values), name="quest_size"),
            models.CheckConstraint(condition=Q(parcel_ref__regex=PARCEL_PATTERN), name="quest_label"),
            models.CheckConstraint(condition=Q(prepaid=True, authorized=True), name="quest_permission"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("created_at")), name="quest_expiry"),
            models.CheckConstraint(
                condition=(
                    Q(status=QuestStatus.HELD, run__isnull=False, hold_until__isnull=False,
                      hold_until__gt=F("created_at"), hold_until__lte=F("expires_at"))
                    | Q(status__in=[QuestStatus.ACCEPTED, QuestStatus.COLLECTED, QuestStatus.COMPLETED],
                        run__isnull=False, hold_until__isnull=True)
                    | Q(status__in=[QuestStatus.PENDING, QuestStatus.CANCELLED, QuestStatus.EXPIRED],
                        run__isnull=True, hold_until__isnull=True)
                ),
                name="quest_linkage",
            ),
            models.UniqueConstraint(
                fields=["requester"], condition=Q(status__in=LIVE_QUESTS), name="one_live_quest"
            ),
            models.UniqueConstraint(
                fields=["parcel_ref"], condition=Q(status__in=LIVE_QUESTS), name="one_live_label"
            ),
        ]


class Assignment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quest = models.ForeignKey(Quest, on_delete=models.PROTECT, related_name="assignments")
    run = models.ForeignKey(Run, on_delete=models.PROTECT, related_name="assignments")
    accepted_at = models.DateTimeField(default=timezone.now)
    collected_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    returned_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(max_length=40, blank=True)

    class Meta:
        indexes = [models.Index(fields=["run", "released_at"], name="assignment_run_release")]
        constraints = [
            models.UniqueConstraint(
                fields=["quest"], condition=Q(
                    released_at__isnull=True, completed_at__isnull=True, returned_at__isnull=True
                ),
                name="one_active_assignment",
            ),
            models.CheckConstraint(
                condition=Q(returned_at__isnull=True) | Q(
                    collected_at__isnull=False, returned_at__gte=F("collected_at"),
                    released_at__isnull=True, completed_at__isnull=True,
                ),
                name="return_after_collection_only",
            ),
            models.CheckConstraint(
                condition=Q(collected_at__isnull=True) | Q(collected_at__gte=F("accepted_at")),
                name="collection_after_accept",
            ),
            models.CheckConstraint(
                condition=Q(completed_at__isnull=True)
                | Q(collected_at__isnull=False, completed_at__gte=F("collected_at")),
                name="completion_after_collection",
            ),
            models.CheckConstraint(
                condition=(
                    Q(released_at__isnull=True, release_reason="")
                    | (Q(released_at__isnull=False, released_at__gte=F("accepted_at"),
                         collected_at__isnull=True, completed_at__isnull=True)
                       & ~Q(release_reason=""))
                ),
                name="release_before_collection_only",
            ),
        ]


class Handover(PublicRecord):
    """One replaceable generation per assignment. Invalidating it keeps the attempt budget."""

    assignment = models.OneToOneField(Assignment, on_delete=models.PROTECT, related_name="handover")
    generation = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    digest = models.CharField(max_length=64, editable=False)
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    failed_count = models.PositiveSmallIntegerField(default=0)
    blocked_until = models.DateTimeField(null=True, blank=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(expires_at=F("issued_at") + timedelta(minutes=5)),
                name="handover_lifetime",
            ),
            models.CheckConstraint(
                condition=Q(failed_count__lt=5, blocked_until__isnull=True)
                | Q(failed_count=5, blocked_until__isnull=False),
                name="handover_attempt_window",
            ),
            models.CheckConstraint(
                condition=Q(digest="") | Q(digest__regex=r"^[0-9a-f]{64}$"),
                name="handover_digest_format",
            ),
            models.CheckConstraint(
                condition=Q(used_at__isnull=True)
                | Q(digest="", used_at__gte=F("issued_at"), used_at__lt=F("expires_at")),
                name="handover_consumed",
            ),
        ]


class LoginWindow(models.Model):
    """Rolling login, Ask and Ping windows shared across workers. Keys are scoped digests."""

    key = models.CharField(primary_key=True, max_length=64)
    attempts = ArrayField(models.DateTimeField(), size=5, default=list)


class Replay(PublicRecord):
    """One transaction claims an intent and records only its public resource and status."""

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    method = models.CharField(max_length=8)
    path = models.CharField(max_length=255)
    key = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    scope = models.CharField(max_length=32)
    status = models.PositiveSmallIntegerField(null=True)
    resource_id = models.UUIDField(null=True)
    retry_until = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["actor", "method", "path", "key"], name="unique_mutation_intent"
            ),
            models.CheckConstraint(
                condition=(
                    Q(status__isnull=True, resource_id__isnull=True)
                    | Q(status__isnull=False, status__in=[200, 201], resource_id__isnull=False)
                    | Q(scope="verify", status__isnull=False, status__in=[409, 410, 429],
                        resource_id__isnull=False)
                ),
                name="replay_outcome_pair",
            ),
            models.CheckConstraint(
                condition=Q(status=429, status__isnull=False, retry_until__isnull=False)
                | (~Q(status=429) & Q(retry_until__isnull=True)),
                name="replay_throttle_deadline",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__gt=F("created_at")), name="replay_expiry"
            ),
        ]
        indexes = [
            models.Index(fields=["actor", "scope", "created_at"], name="replay_actor_window"),
        ]


class Skip(PublicRecord):
    """A runner's exclusion applies only to this run and quest."""

    run = models.ForeignKey(Run, on_delete=models.PROTECT, related_name="skips")
    quest = models.ForeignKey(Quest, on_delete=models.PROTECT, related_name="skips")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["run", "quest"], name="one_skip_per_run_quest")
        ]


class ReportReason(models.TextChoices):
    UNRESPONSIVE = "UNRESPONSIVE"
    UNSAFE = "UNSAFE"
    WRONG_PARCEL = "WRONG_PARCEL"


class Resolution(models.TextChoices):
    DISMISS = "DISMISS", "Dismiss and recheck deadlines"
    CANCEL = "CANCEL", "Cancel verified uncollected work"
    RETURN = "RETURN", "Close after documented return"
    DELIVER = "DELIVER", "Close after documented delivery"


class Report(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quest = models.ForeignKey(Quest, on_delete=models.PROTECT, related_name="reports")
    assignment = models.ForeignKey(Assignment, on_delete=models.PROTECT, related_name="reports")
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="reports")
    reason = models.CharField(max_length=12, choices=ReportReason)
    opened_at = models.DateTimeField(default=timezone.now)
    opened_status = models.CharField(max_length=9, choices=QuestStatus)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT,
                                    related_name="resolved_reports")
    resolved_at = models.DateTimeField(null=True)
    resolution = models.CharField(max_length=7, choices=Resolution, blank=True)
    resolution_reason = models.CharField(max_length=240, blank=True)
    evidence = models.CharField(max_length=160, blank=True)
    verified_uncollected = models.BooleanField(default=False)

    class Meta:
        permissions = [("resolve_report", "Can resolve one reported pickup")]
        indexes = [models.Index(fields=["resolved_at", "opened_at"], name="report_queue")]
        constraints = [
            models.UniqueConstraint(fields=["quest"], condition=Q(resolved_at=None),
                                    name="one_open_report"),
            models.CheckConstraint(condition=Q(reason__in=ReportReason.values), name="report_reason"),
            models.CheckConstraint(
                condition=Q(opened_status__in=[QuestStatus.ACCEPTED, QuestStatus.COLLECTED, QuestStatus.COMPLETED]),
                name="report_eligible_state",
            ),
            models.CheckConstraint(
                condition=Q(resolved_at=None, resolved_by=None, resolution="", resolution_reason="",
                            evidence="", verified_uncollected=False)
                | (
                    Q(resolved_at__isnull=False, resolved_by__isnull=False, resolved_at__gte=F("opened_at"),
                      resolution_reason__regex=r"\S")
                    & (
                        Q(resolution=Resolution.DISMISS, evidence="", verified_uncollected=False)
                        | Q(resolution=Resolution.CANCEL, opened_status=QuestStatus.ACCEPTED,
                            evidence="", verified_uncollected=True)
                        | Q(resolution__in=[Resolution.RETURN, Resolution.DELIVER],
                            opened_status=QuestStatus.COLLECTED, evidence__regex=r"\S",
                            verified_uncollected=False)
                    )
                ),
                name="report_resolution_complete",
            ),
        ]


class Event(PublicRecord):
    """Append-only core transition history. System expiry has no actor."""

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    run = models.ForeignKey(Run, null=True, on_delete=models.PROTECT)
    quest = models.ForeignKey(Quest, null=True, on_delete=models.PROTECT)
    profile = models.ForeignKey(Profile, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=24)
    old_status = models.CharField(max_length=9, blank=True)
    new_status = models.CharField(max_length=9)
    reason = models.CharField(max_length=240, blank=True)
    request_id = models.UUIDField(default=uuid.uuid4)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(run__isnull=False) | Q(quest__isnull=False)
                | Q(profile__isnull=False, actor__isnull=False, action="DEACTIVATE", reason__regex=r"\S"),
                name="event_has_subject",
            )
        ]
