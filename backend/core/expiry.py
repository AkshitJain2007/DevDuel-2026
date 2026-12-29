"""Expiry is shared by reads, the command and the already locked write path."""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from .access import _lock_rows
from .api import unavailable
from .models import LIVE_RUNS, Assignment, Event, Quest, QuestStatus, Run, RunStatus
from .transitions import record


def _due(at: datetime) -> Q:
    return (
        Q(status=QuestStatus.PENDING, expires_at__lte=at)
        | (Q(status=QuestStatus.HELD) & (
            Q(hold_until__lte=at) | Q(expires_at__lte=at) | Q(run__expires_at__lte=at)
            | ~Q(run__status=RunStatus.OPEN)
        ))
        | (Q(status=QuestStatus.ACCEPTED) & (
            Q(run__expires_at__lte=at) | ~Q(run__status__in=LIVE_RUNS)
        ))
    )


def reconcile_locked(run_ids: Collection[UUID], quest_ids: Collection[UUID], at: datetime) -> int:
    """Caller locked runs and their linked work. Leave disputed and collected work alone."""
    if not transaction.get_connection().in_atomic_block:
        raise unavailable()
    events = []
    request_id = uuid4()
    expired = list(Run.objects.filter(pk__in=run_ids, status__in=LIVE_RUNS, expires_at__lte=at))
    for run in expired:
        events.append(record(
            actor_id=None, action="EXPIRE_RUN", old_status=run.status, new_status=RunStatus.EXPIRED,
            run_id=run.pk, request_id=request_id, recipient_id=run.runner_id, kind="RUN_ENDED",
        ))
    if expired:
        Run.objects.filter(pk__in=[r.pk for r in expired]).update(status=RunStatus.EXPIRED, ended_at=at)

    # Ignore any discovery that moved outside this lock set. A writer will retry
    # from discovery if it needs that new linkage.
    subjects = Q(pk__in=quest_ids, run__isnull=True) | Q(run_id__in=run_ids)
    due = (
        Quest.objects.filter(subjects, _due(at), on_hold=False)
        .only("requester_id", "run_id", "status", "expires_at", "on_hold")
        .annotate(parent_status=F("run__status"))
    )
    # A dismissed hold can outlive an abort. Preserve why the assignment actually ended.
    aborted, elapsed = [], []
    for quest in due:
        (aborted if quest.parent_status == RunStatus.ABORTED else elapsed).append(quest)
    if events:
        Event.objects.bulk_create(events)
    return (
        len(events)
        + release_locked(aborted, at, request_id=request_id, reason="RUN_ABORTED")
        + release_locked(elapsed, at, request_id=request_id, reason="RUN_EXPIRED")
    )


def end_assignments(quests: list[Quest], at: datetime, reason: str) -> None:
    """Release only matching, uncollected work. Inconsistent custody fails closed."""
    if not transaction.get_connection().in_atomic_block:
        raise unavailable()
    expected = {q.pk: (q.run_id, None) for q in quests if q.status == QuestStatus.ACCEPTED}
    active = Assignment.objects.filter(
        quest_id__in=[q.pk for q in quests], released_at=None, completed_at=None, returned_at=None
    )
    actual = {pk: (run, collected) for pk, run, collected in active.values_list(
        "quest_id", "run_id", "collected_at"
    )}
    if actual != expected:
        raise unavailable()
    if expected:
        active.update(released_at=at, release_reason=reason)


def release_locked(
    quests: list[Quest], at: datetime, *, request_id: UUID, reason: str,
    actor_id: int | None = None, action: str = "RELEASE",
) -> int:
    """Return locked requests to the pool or expire them, with one event per transition."""
    if not quests:
        return 0
    for quest in quests:
        if quest.on_hold or quest.status not in (QuestStatus.PENDING, QuestStatus.HELD, QuestStatus.ACCEPTED):
            raise unavailable()
    end_assignments(quests, at, reason)
    events = []
    for quest in quests:
        old = quest.status
        expired = quest.expires_at <= at
        quest.status = QuestStatus.EXPIRED if expired else QuestStatus.PENDING
        events.append(record(
            actor_id=actor_id, action="EXPIRE_QUEST" if expired else action,
            old_status=old, new_status=quest.status, quest_id=quest.pk, run_id=quest.run_id,
            request_id=request_id, recipient_id=quest.requester_id,
            kind="EXPIRED" if expired else "RELEASED",
        ))
        quest.run_id = quest.hold_until = None
        quest.updated_at = at
    Quest.objects.bulk_update(quests, ["status", "run", "hold_until", "updated_at"])
    Event.objects.bulk_create(events)
    return len(events)


@transaction.atomic
def _batch(run_ids: set[UUID], unlinked: list[UUID]) -> int:
    _lock_rows(run_ids, unlinked, include_linked=True)
    return reconcile_locked(run_ids, unlinked, timezone.now())


def _pages(rows: QuerySet, size: int):
    """Page by immutable UUID since each batch changes membership in the due set."""
    ordered = rows.order_by("pk")
    while page := list(ordered[:size]):
        yield page
        if len(page) < size:
            break
        ordered = rows.filter(pk__gt=page[-1][0]).order_by("pk")


def reconcile_due(
    *, runs: QuerySet[Run] | None = None, quests: QuerySet[Quest] | None = None,
    batch_size: int = 100,
) -> int:
    """Bound discovery and commits. Recheck under locks even for overlapping invocations."""
    from .mutations import retry_transaction

    at = timezone.now()
    count = 0
    if runs is not None:
        due_runs = runs.filter(status__in=LIVE_RUNS, expires_at__lte=at).values_list("pk")
        for page in _pages(due_runs, batch_size):
            parents = {pk for (pk,) in page}
            count += retry_transaction(lambda: _batch(parents, []))
    if quests is not None:
        # Even a frozen or collected quest can belong to a run whose intake must end.
        expired_parent = Q(
            status__in=[QuestStatus.HELD, QuestStatus.ACCEPTED, QuestStatus.COLLECTED],
            run__status__in=LIVE_RUNS, run__expires_at__lte=at,
        )
        due = quests.filter((_due(at) & Q(on_hold=False)) | expired_parent).values_list("pk", "run_id")
        for page in _pages(due, batch_size):
            parents = {run_id for _, run_id in page if run_id is not None}
            pending = [pk for pk, run_id in page if run_id is None]
            count += retry_transaction(lambda: _batch(parents, pending))
    return count
