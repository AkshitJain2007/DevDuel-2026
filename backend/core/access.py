"""Visibility filters and transaction-bound write authorization."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypeVar
from uuid import UUID

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import F, Model, Q, QuerySet
from django.db.models.functions import Now
from rest_framework.exceptions import NotFound

from .api import unavailable
from .authentication import is_student
from .models import LIVE_RUNS, Assignment, Quest, QuestStatus, Run


def public_user(user):
    profile = user.profile
    return {"id": str(profile.pk), "alias": profile.alias}


class LinkChanged(Exception):
    """Restart discovery from a fresh transaction, never lock a second run late."""


@dataclass
class _Write:
    actor: User
    locked: bool = False


_write: ContextVar[_Write | None] = ContextVar("pingo_write", default=None)


@contextmanager
def _writing_as(actor: User) -> Iterator[None]:
    """Only mutation dispatch binds a freshly authenticated, locked actor."""
    if _write.get() is not None or not transaction.get_connection().in_atomic_block:
        raise unavailable()
    token = _write.set(_Write(actor))
    try:
        yield
    finally:
        _write.reset(token)


def _require_writer(user: User) -> _Write:
    current = _write.get()
    if current is None or not transaction.get_connection().in_atomic_block:
        raise unavailable()
    if current.actor is not user:
        raise NotFound()
    return current


def _check_user(user: User, for_write: bool) -> None:
    if for_write:
        _require_writer(user)
    if not is_student(user):
        raise NotFound()


def _id(value: UUID | str) -> UUID:
    try:
        return UUID(str(value))
    except ValueError:
        raise NotFound() from None


_Row = TypeVar("_Row")


def _one(rows: QuerySet[Model, _Row]) -> _Row:
    try:
        return rows.get()
    except ObjectDoesNotExist:
        raise NotFound() from None


def lock_workflow(
    *,
    user: User,
    run_ids: Iterable[UUID] = (),
    quest_ids: Iterable[UUID] = (),
    assignment_ids: Iterable[UUID] = (),
    include_linked: bool = False,
) -> None:
    """Lock one complete, previously discovered set. This grants no visibility."""
    current = _require_writer(user)
    if current.locked:
        raise unavailable()
    current.locked = True
    _lock_rows(run_ids, quest_ids, assignment_ids, include_linked=include_linked)


def _lock_rows(run_ids, quest_ids, assignment_ids=(), *, include_linked=False) -> None:
    """Also used by system expiry, which has no request actor."""
    if not transaction.get_connection().in_atomic_block:
        raise unavailable()
    runs = set(run_ids)
    quests = set(quest_ids)
    assignments = set(assignment_ids)
    for model, wanted in ((Run, runs), (Quest, quests), (Assignment, assignments)):
        match = Q(pk__in=wanted)
        # Discover children only after the parent locks. A competing reservation
        # may have committed while we were waiting for a run.
        if include_linked and model is Quest:
            match |= Q(run_id__in=runs, status__in=[QuestStatus.HELD, QuestStatus.ACCEPTED])
        if include_linked and model is Assignment:
            match |= Q(quest_id__in=quests, released_at=None, completed_at=None, returned_at=None)
        rows = model.objects.filter(match).order_by("pk").select_for_update()
        locked = set(rows.values_list("pk", flat=True))
        if not wanted.issubset(locked):
            raise NotFound()
        if model is Quest:
            quests.update(locked)


def owned_run(*, user: User, run_id: UUID | str, for_write: bool = False) -> Run:
    _check_user(user, for_write)
    rows = Run.objects.filter(pk=_id(run_id), runner_id=user.pk)
    if for_write:
        lock_workflow(user=user, run_ids=[_one(rows.values_list("pk", flat=True))])
    return _one(rows)


def owned_quest(*, user: User, quest_id: UUID | str, for_write: bool = False) -> Quest:
    _check_user(user, for_write)
    rows = Quest.objects.filter(pk=_id(quest_id), requester_id=user.pk)
    quest = _one(rows)
    if not for_write:
        return quest
    discovered = quest.run_id
    lock_workflow(user=user, run_ids=[discovered] if discovered else [], quest_ids=[quest.pk])
    quest = _one(rows)
    if quest.run_id != discovered:
        raise LinkChanged()
    return quest


def owned_notice(*, user: User, notices: QuerySet, notice_id: UUID | str) -> Model:
    """Recipient-scoped lookup without a dependency on the teammate's Notice model."""
    current = _require_writer(user)
    if current.locked:
        raise unavailable()
    current.locked = True
    rows = notices.filter(pk=_id(notice_id), recipient_id=user.pk)
    return _one(rows.select_for_update(of=("self",)))


def linked_assignments() -> QuerySet[Assignment]:
    """Exact current or completed linkage. Callers must also scope to a participant."""
    return Assignment.objects.filter(
        Q(quest__status=QuestStatus.ACCEPTED, collected_at=None, completed_at=None)
        | Q(quest__status=QuestStatus.COLLECTED, collected_at__isnull=False, completed_at=None)
        | Q(quest__status=QuestStatus.COMPLETED, completed_at__isnull=False),
        quest__run_id=F("run_id"), quest__location_id=F("run__location_id"), released_at=None, returned_at=None,
    ).exclude(quest__requester_id=F("run__runner_id"))


def chat_assignment(
    *, user: User, quest_id: UUID | str, assignment_id: UUID | str, for_write: bool = False
) -> Assignment:
    """Only an exact, current, undisputed assignment grants access to its thread."""
    _check_user(user, for_write)
    quest_id, assignment_id = _id(quest_id), _id(assignment_id)
    accepted = Q(
        quest__status=QuestStatus.ACCEPTED,
        collected_at__isnull=True,
        run__status__in=LIVE_RUNS,
        run__expires_at__gt=Now(),
    )
    # Run expiry cannot transfer custody or close a collected parcel's thread.
    collected = Q(quest__status=QuestStatus.COLLECTED, collected_at__isnull=False)
    rows = (
        Assignment.objects.select_related("quest", "run")
        .filter(
            Q(quest__requester_id=user.pk) | Q(run__runner_id=user.pk),
            accepted | collected,
            pk=assignment_id,
            quest_id=quest_id,
            quest__run_id=F("run_id"),
            quest__location_id=F("run__location_id"),
            quest__on_hold=False,
            returned_at=None,
            released_at__isnull=True,
            completed_at__isnull=True,
        )
        .exclude(quest__requester_id=F("run__runner_id"))
    )
    if not for_write:
        return _one(rows)

    run_id = _one(rows.values_list("run_id", flat=True))
    lock_workflow(
        user=user, run_ids=[run_id], quest_ids=[quest_id], assignment_ids=[assignment_id]
    )
    # A new statement evaluates Now() and every visibility predicate AFTER lock waits.
    assignment = _one(rows)
    if assignment.run_id != run_id:
        raise LinkChanged()
    return assignment
