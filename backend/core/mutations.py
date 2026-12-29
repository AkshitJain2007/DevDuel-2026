"""Transactional POST dispatch. No request bodies or response snapshots in Replay."""

import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from math import ceil
from typing import TypeVar
from uuid import UUID

from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Model
from django.db.models.functions import Now
from django.http import Http404
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import APIException, NotAuthenticated, NotFound, Throttled
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from .access import LinkChanged, _writing_as, chat_assignment, owned_notice
from .api import ApiError, ok, unavailable
from .authentication import StudentSessionAuthentication, is_student
from .custody import FailedCheck, IssuedCode
from .models import Assignment, Replay
from .serializers import StrictInputSerializer
from .services import limit_attempt
from .workflow_serializers import Issuance

RETENTION = timedelta(hours=24)
SEND_LIMITS = {"chat": (20, timedelta(minutes=1)), "report": (3, timedelta(hours=1))}
ACTIONS = {"ask", "ping", "add", "collect", "code", "verify", "skip", "lock", "abort", "cancel", "report"}
_Result = TypeVar("_Result")
CONFLICTS = {
    "one_live_run": ("RUN_EXISTS", "You already have a live run."),
    "one_live_quest": ("DUPLICATE", "You already have a live request."),
    "one_live_label": ("DUPLICATE", "That parcel label is unavailable."),
    "one_active_assignment": ("TAKEN", "This request has already been accepted."),
    "one_skip_per_run_quest": ("INVALID_STATE", "Already skipped on this run."),
    "one_open_report": ("DUPLICATE", "This request already has an open report."),
}


@dataclass(frozen=True)
class _Intent:
    key: UUID
    digest: str
    scope: str
    status: int


@sensitive_variables()
def _intent(request: Request, scope: str, status: int) -> _Intent:
    value = request.headers.get("Idempotency-Key", "")
    try:
        key = UUID(value)
        if str(key) != value.lower():
            raise ValueError
    except ValueError:
        raise ApiError(
            "INVALID", "A UUID Idempotency-Key is required.", 400,
            {"Idempotency-Key": "Supply a UUID for this intent."},
        ) from None
    if not isinstance(request.data, dict):
        raise ApiError("INVALID", "Expected a JSON object.", 400)
    try:
        body = json.dumps(request.data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError):
        raise ApiError("INVALID", "Invalid JSON body.", 400) from None
    # Never leave a bare hash or even a cross-intent equality oracle for short codes.
    salt = "pingo.replay.v1"
    if scope == "verify":
        salt = f"pingo.replay.verify.v1.{request.user.pk}.{key}.{request.path_info}"
    digest = salted_hmac(salt, body, algorithm="sha256").hexdigest()
    return _Intent(key, digest, scope, status)


def _locked_actor(request: Request) -> User:
    # NO KEY UPDATE serializes each actor's quota without blocking foreign keys
    # from another participant's concurrent transaction.
    actor = (
        User.objects.select_related("profile")
        .select_for_update(no_key=True)
        .filter(pk=request.user.pk, profile__is_demo=True)
        .first()
    )
    if not is_student(actor):
        raise NotAuthenticated()
    session = Session.objects.select_for_update().filter(
        pk=request.session.session_key, expire_date__gt=Now()
    ).first()
    if not session or session.expire_date <= timezone.now():
        raise NotAuthenticated()
    auth = session.get_decoded()
    if auth.get(SESSION_KEY) != str(actor.pk) or not constant_time_compare(
        auth.get(HASH_SESSION_KEY, ""), actor.get_session_auth_hash()
    ):
        raise NotAuthenticated()
    return actor


def _limit_committed(actor: User, scope: str) -> None:
    # The actor lock protects this count across paths and across browser sessions.
    # Only committed sends count. Retries, denials and rollbacks add no sends.
    limit, period = SEND_LIMITS[scope]
    now = timezone.now()
    recent = Replay.objects.filter(
        actor=actor, scope=scope, status=201, created_at__gt=now - period
    ).order_by("-created_at").values_list("created_at", flat=True)
    cutoff = next(iter(recent[limit - 1:limit]), None)
    if cutoff is not None:
        raise Throttled(wait=ceil((cutoff + period - now).total_seconds()))


@sensitive_variables("data")
def _authorize(
    view: APIView, scope: str, actor: User, data: dict, kwargs: dict, resource_id: UUID | None
) -> Model:
    if scope == "chat":
        if "q" not in kwargs or "assignmentId" not in data:
            raise unavailable()
        return chat_assignment(
            user=actor, quest_id=kwargs["q"], assignment_id=data["assignmentId"], for_write=True
        )
    if scope == "notice.read":
        if "n" not in kwargs or not hasattr(view, "notice_queryset"):
            raise unavailable()
        return owned_notice(user=actor, notices=view.notice_queryset, notice_id=kwargs["n"])
    if not callable(getattr(view, "authorize_mutation", None)):
        raise unavailable()
    access = view.authorize_mutation(user=actor, data=data, resource_id=resource_id, **kwargs)
    if not isinstance(access, Model):
        raise unavailable()
    return access


def _present(
    view: APIView, actor: User, access: Model, resource_id: UUID, status: int
) -> Response:
    data = view.mutation_data(user=actor, access=access, resource_id=resource_id)
    if not isinstance(data, dict) or str(data.get("id")) != str(resource_id):
        raise unavailable()
    # Only public resource representations are supported. Never cache a response.
    if data.keys() & {"code", "password", "csrfToken"}:
        raise unavailable()
    # Evaluate any lazy serializer values before releasing locks or committing.
    return ok(json.loads(JSONRenderer().render(data)), status=status)


@transaction.atomic(durable=True)
@sensitive_variables()
def _attempt(
    view: APIView, handler: Callable, request: Request, kwargs: dict, intent: _Intent
) -> Response | APIException:
    # get_or_create uses a savepoint for the unique insert race. Its fallback
    # SELECT retains FOR UPDATE on a concurrent winner.
    record, created = Replay.objects.select_for_update().get_or_create(
        actor_id=request.user.pk,
        method=request.method,
        path=request.path_info,
        key=intent.key,
        defaults={
            "scope": intent.scope,
            "fingerprint": intent.digest,
            "expires_at": timezone.now() + RETENTION,
        },
    )
    actor = _locked_actor(request)
    request.user = actor
    replaying = not created and record.expires_at > timezone.now()
    if replaying:
        if not constant_time_compare(record.fingerprint, intent.digest):
            raise ApiError("KEY_REUSED", "This key was used for another request.", 409)
        if record.scope != intent.scope or not record.resource_id or not record.status:
            raise unavailable()

    form = view.serializer_class(data=request.data, context={"request": request})
    form.is_valid(raise_exception=True)
    data = form.validated_data
    if not replaying and intent.scope in ("ask", "ping"):
        limit_attempt(f"workflow.{intent.scope}", str(actor.pk))

    with _writing_as(actor):
        prior = record.resource_id if replaying else None
        if intent.scope not in ACTIONS:
            access = _authorize(view, intent.scope, actor, data, kwargs, prior)
            return _apply(view, handler, request, kwargs, intent, data, access, record, replaying)
        try:
            # Only authorization and expiry housekeeping precede the write savepoint.
            with transaction.atomic():
                access = _authorize(view, intent.scope, actor, data, kwargs, prior)
            with transaction.atomic():
                return _apply(view, handler, request, kwargs, intent, data, access, record, replaying)
        except (Http404, APIException, IntegrityError) as exc:
            if isinstance(exc, Http404):
                exc = NotFound()
            if isinstance(exc, IntegrityError):
                exc = _conflict(exc)
            if not 400 <= exc.status_code < 500:
                raise
            # Preserve the charged attempt and due transitions on domain rejections.
            # Failed intents do not consume keys or commit any partial action.
            if created:
                record.delete()
            return exc


def _conflict(exc: IntegrityError) -> ApiError:
    diagnostic = getattr(exc.__cause__, "diag", None)
    conflict = CONFLICTS.get(getattr(diagnostic, "constraint_name", None))
    if not conflict:
        raise exc
    return ApiError(*conflict, status=409)


@sensitive_variables()
def _apply(
    view: APIView, handler: Callable, request: Request, kwargs: dict, intent: _Intent,
    data: dict, access: Model, record: Replay, replaying: bool,
) -> Response | APIException:
    actor = request.user
    # Keep reconciliation outside this savepoint even for a disputed pickup.
    # Issuance replay only authorizes the requester to receive a denial.
    if intent.scope in {"collect", "verify", "code"} and isinstance(access, Assignment) and access.quest.on_hold:
        raise ApiError("ON_HOLD", "This request is on hold.", 409)
    if replaying:
        if intent.scope == "code":
            raise ApiError("CODE_ALREADY_ISSUED", "The code was already issued.", 409)
        if intent.scope == "verify" and record.status != 200:
            return FailedCheck(record.status, record.retry_until).error()
        result = _present(view, actor, access, record.resource_id, record.status)
        # Accidental writes or on_commit hooks in a reader cannot escape.
        transaction.set_rollback(True)
        return result
    if intent.scope in SEND_LIMITS:
        _limit_committed(actor, intent.scope)
    outcome = handler(view, request, data=data, access=access, **kwargs)
    record.status, record.retry_until = intent.status, None
    if intent.scope == "code":
        if not isinstance(access, Assignment) or not isinstance(outcome, IssuedCode):
            raise unavailable()
        resource_id = access.quest_id
        # This is the only plaintext response path. It is unreachable on replay.
        result = ok(Issuance(outcome).data)
    elif intent.scope == "verify" and isinstance(outcome, FailedCheck):
        resource_id = access.quest_id
        record.status, record.retry_until = outcome.status, outcome.retry_until
        # Raising inside the savepoint would discard both the failure and its key.
        result = outcome.error()
    else:
        resource_id = outcome
        if not isinstance(resource_id, UUID):
            raise unavailable()
        if intent.scope == "notice.read" and resource_id != access.pk:
            raise unavailable()
        result = _present(view, actor, access, resource_id, intent.status)
    record.scope = intent.scope
    record.fingerprint = intent.digest
    record.resource_id = resource_id
    record.created_at = timezone.now()
    record.expires_at = record.created_at + RETENTION
    record.save()
    return result


def execute(
    view: APIView, handler: Callable, request: Request, kwargs: dict, scope: str, status: int
) -> Response:
    if request.method != "POST" or scope not in {"chat", "notice.read", "workflow", *ACTIONS}:
        raise unavailable()
    if (scope == "chat" and status != 201) or (scope == "notice.read" and status != 200):
        raise unavailable()
    if not isinstance(request.successful_authenticator, StudentSessionAuthentication):
        raise NotAuthenticated()
    if not is_student(request.user):
        raise NotAuthenticated()
    if scope in ACTIONS and status != (201 if scope in {"ask", "ping", "report"} else 200):
        raise unavailable()
    if status not in (200, 201) or (scope != "code" and not callable(getattr(view, "mutation_data", None))):
        raise unavailable()
    serializer = getattr(view, "serializer_class", None)
    if not isinstance(serializer, type) or not issubclass(serializer, StrictInputSerializer):
        raise unavailable()

    intent = _intent(request, scope, status)
    original = request.user

    def dispatch() -> Response:
        try:
            result = _attempt(view, handler, request, kwargs, intent)
            if isinstance(result, APIException):
                raise result
            return result
        except IntegrityError as exc:
            raise _conflict(exc) from None
        finally:
            request.user = original

    return retry_transaction(dispatch)


def retry_transaction(operation: Callable[[], _Result]) -> _Result:
    """Restart only outside the failed transaction, including on expiry batches."""
    for attempt in range(3):
        try:
            return operation()
        except OperationalError as exc:
            if getattr(exc.__cause__, "sqlstate", None) not in ("40P01", "40001"):
                raise
        except LinkChanged:
            pass  # Re-discover the entire lock set outside the failed transaction.
        if attempt < 2:
            time.sleep(random.uniform(0.005, 0.025) * (attempt + 1))
    raise unavailable()
