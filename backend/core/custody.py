"""Assignment-scoped collection, receipt confirmation and handover attempt accounting."""

import hmac
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import ceil
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import APIException, NotFound, Throttled

from .access import LinkChanged, linked_assignments, lock_workflow, owned_quest
from .api import ApiError, unavailable
from .expiry import reconcile_locked
from .models import LIVE_RUNS, Assignment, Handover, Quest, QuestStatus, RunStatus
from .transitions import finish_if_empty, record
from .workflows import _require_locks

LIFETIME = timedelta(minutes=5)
COOLDOWN = timedelta(seconds=30)
BLOCK = timedelta(minutes=10)
MAX_FAILURES = 5


@dataclass(frozen=True)
class IssuedCode:
    code: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class FailedCheck:
    """A durable verification outcome, returned through the transaction before raising."""

    status: int
    retry_until: datetime | None = None

    def error(self) -> APIException:
        if self.status == 429 and self.retry_until is not None:
            return _limited(self.retry_until, timezone.now())
        if self.status == 410:
            return ApiError("CODE_EXPIRED", "Ask the requester for a fresh code.", 410)
        if self.status == 409:
            return ApiError("CODE_INVALID", "Check the handover code.", 409)
        return unavailable()


def _limited(until: datetime, at: datetime) -> Throttled:
    return Throttled(wait=max(0, ceil((until - at).total_seconds())))


def _invalid_state() -> ApiError:
    return ApiError("INVALID_STATE", "Pickup state changed. Refresh the request.", 409)


def _prepare(user: User, q: UUID, *, assignment_id: UUID | None) -> Assignment:
    # Historical linkage is visible on completed replays, never after release or reassignment.
    rows = linked_assignments().filter(quest_id=q)
    if assignment_id is None:
        rows = rows.filter(quest__requester=user)
    else:
        rows = rows.filter(pk=assignment_id, run__runner=user)
    assignment = get_object_or_404(rows)
    lock_workflow(
        user=user, run_ids=[assignment.run_id], quest_ids=[q],
        assignment_ids=[assignment.pk], include_linked=True,
    )
    current = get_object_or_404(
        rows.select_related("quest", "run").defer("quest__parcel_ref"), pk=assignment.pk
    )
    if current.run_id != assignment.run_id:
        raise LinkChanged()
    # Reconcile before the action savepoint so a rejected late collect commits release.
    if reconcile_locked([current.run_id], [q], timezone.now()):
        current = Assignment.objects.select_related("quest", "run").defer("quest__parcel_ref").get(pk=current.pk)
    return current


@sensitive_variables("data")
def prepare_runner(*, user: User, data: dict, resource_id: UUID | None, q: UUID) -> Assignment:
    if resource_id is not None and resource_id != q:
        raise NotFound()
    return _prepare(user, q, assignment_id=data["assignmentId"])


def prepare_issue(*, user: User, data: dict, resource_id: UUID | None, q: UUID) -> Assignment | Quest:
    if resource_id is not None:
        if resource_id != q:
            raise NotFound()
        # Issuance retries only need proof of ownership to refuse redisclosure.
        return owned_quest(user=user, quest_id=q, for_write=True)
    quest = owned_quest(user=user, quest_id=q)
    # Reconcile an overdue uncollected assignment before refusing early issuance.
    # _locked_handover still requires collection under the assignment lock.
    if quest.status not in (QuestStatus.ACCEPTED, QuestStatus.COLLECTED):
        raise _invalid_state()
    return _prepare(user, q, assignment_id=None)


def _event(user: User, assignment: Assignment, request_id: UUID, action: str, *,
           previous: str | None = None, notify: bool = False, reason: str = "") -> None:
    quest = assignment.quest
    record(
        actor_id=user.pk, request_id=request_id, quest_id=quest.pk, run_id=assignment.run_id,
        action=action, old_status=previous or quest.status, new_status=quest.status, reason=reason,
        recipient_id=quest.requester_id if notify else None,
        kind=quest.status, notify_actor=notify and quest.status == QuestStatus.COMPLETED,
    ).save()


def collect(user: User, assignment: Assignment, request_id: UUID) -> UUID:
    _require_locks(user)
    quest, run = assignment.quest, assignment.run
    at = timezone.now()
    if run.runner_id != user.pk:
        raise NotFound()
    if assignment.collected_at is not None or assignment.completed_at is not None:
        raise _invalid_state()
    if run.status == RunStatus.EXPIRED or at >= run.expires_at:
        raise ApiError("EXPIRED", "The collection deadline has passed.", 410)
    if run.status not in LIVE_RUNS:
        raise ApiError("CLOSED", "This run is closed.", 409)
    if quest.status != QuestStatus.ACCEPTED or assignment.released_at is not None:
        raise _invalid_state()
    if not (quest.prepaid and quest.authorized):
        raise ApiError("FORBIDDEN", "Pickup permission is required.", 403)
    assignment.collected_at = at
    assignment.save(update_fields=["collected_at"])
    quest.status = QuestStatus.COLLECTED
    quest.save(update_fields=["status", "updated_at"])
    _event(user, assignment, request_id, "COLLECT", previous=QuestStatus.ACCEPTED, notify=True)
    return quest.pk


def _locked_handover(assignment: Assignment) -> Handover | None:
    if (assignment.quest.status != QuestStatus.COLLECTED or assignment.collected_at is None
            or assignment.completed_at is not None or assignment.released_at is not None):
        raise _invalid_state()
    # Assignment is already locked, including when no generation has been issued yet.
    return Handover.objects.select_for_update().filter(assignment=assignment).first()


@sensitive_variables()
def _digest(assignment_id: UUID, generation: UUID, code: str) -> str:
    payload = assignment_id.bytes + generation.bytes + code.encode("ascii")
    return hmac.new(settings.HANDOVER_SECRET.encode(), payload, "sha256").hexdigest()


@sensitive_variables()
def issue(user: User, assignment: Assignment, request_id: UUID) -> IssuedCode:
    _require_locks(user)
    if assignment.quest.requester_id != user.pk:
        raise NotFound()
    previous = _locked_handover(assignment)
    at = timezone.now()
    if previous:
        if previous.used_at is not None:
            raise _invalid_state()
        if at < previous.issued_at + COOLDOWN:
            raise _limited(previous.issued_at + COOLDOWN, at)
    # Discard a random repeat of the immediately preceding live value.
    for _ in range(3):
        code = f"{secrets.randbelow(1_000_000):06d}"
        if not previous or not hmac.compare_digest(
            previous.digest, _digest(assignment.pk, previous.generation, code)
        ):
            break
    else:
        raise unavailable()
    handover = previous or Handover(assignment=assignment)
    handover.generation = uuid4()
    handover.issued_at = at
    handover.expires_at = at + LIFETIME
    handover.digest = _digest(assignment.pk, handover.generation, code)
    handover.save()
    _event(user, assignment, request_id, "ISSUE_CODE")
    return IssuedCode(code, handover.expires_at)


@sensitive_variables()
def verify(user: User, assignment: Assignment, code: str, request_id: UUID) -> UUID | FailedCheck:
    _require_locks(user)
    if assignment.run.runner_id != user.pk:
        raise NotFound()
    handover = _locked_handover(assignment)
    if not handover or handover.used_at is not None:
        raise _invalid_state()
    at = timezone.now()
    if handover.blocked_until and at < handover.blocked_until:
        return FailedCheck(429, handover.blocked_until)
    if at >= handover.expires_at or not handover.digest:
        return FailedCheck(410)
    if not hmac.compare_digest(handover.digest, _digest(assignment.pk, handover.generation, code)):
        if handover.blocked_until:
            handover.blocked_until = None
            handover.failed_count = 0
        handover.failed_count += 1
        if handover.failed_count == MAX_FAILURES:
            handover.blocked_until = at + BLOCK
        handover.save(update_fields=["failed_count", "blocked_until"])
        _event(user, assignment, request_id, "VERIFY_FAILED")
        return FailedCheck(429, handover.blocked_until) if handover.blocked_until else FailedCheck(409)
    handover.used_at = at
    handover.digest = ""
    handover.save(update_fields=["used_at", "digest"])
    return _complete(user, assignment, at, request_id)


def _complete(user: User, assignment: Assignment, at: datetime, request_id: UUID) -> UUID:
    quest, run = assignment.quest, assignment.run
    assignment.completed_at = at
    assignment.save(update_fields=["completed_at"])
    quest.status = QuestStatus.COMPLETED
    quest.save(update_fields=["status", "updated_at"])
    _event(user, assignment, request_id, "VERIFY", previous=QuestStatus.COLLECTED, notify=True)
    finish_if_empty(run, actor_id=user.pk, at=at, request_id=request_id)
    return quest.pk
