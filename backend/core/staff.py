"""Single-record decisions invoked by the restricted Django admin actions."""

import re
from uuid import UUID, uuid4

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from .access import _lock_rows, linked_assignments
from .expiry import end_assignments, reconcile_locked
from .models import Event, Handover, QuestStatus, Report, Resolution
from .mutations import retry_transaction
from .transitions import finish_if_empty, record

RESOLVE = ("core.view_report", "core.resolve_report")
DEACTIVATE = ("core.view_profile", "core.deactivate_student")


def _check_note(value: str) -> None:
    if re.search(r"@|://|PKG-[A-Z0-9]{4,12}|(?:\d[ -]?){6}|\b(?:password|otp|pin|token)\b", value, re.I):
        raise ValidationError("Omit parcel labels, contact details, links, codes and credentials.")


class ReasonForm(forms.Form):
    reason = forms.CharField(
        max_length=240, validators=[_check_note],
        help_text="Give a short operational reason. Omit personal details and secrets.",
    )


class ResolutionForm(ReasonForm):
    outcome = forms.ChoiceField(
        choices=[("", "Choose an outcome"), *Resolution.choices],
        error_messages={"invalid_choice": "Select a listed outcome."},
    )
    verified_uncollected = forms.ChoiceField(
        required=False, choices=[("", "Not applicable"), ("yes", "I verified no collection took place")],
        error_messages={"invalid_choice": "Select a listed confirmation."},
    )
    evidence = forms.CharField(
        required=False, max_length=160, validators=[_check_note],
        help_text="For return or delivery only. Record a non-sensitive evidence reference.",
    )

    def clean(self):
        values = super().clean()
        outcome = values.get("outcome")
        if (outcome == Resolution.CANCEL) != (values.get("verified_uncollected") == "yes"):
            self.add_error("verified_uncollected", "Confirm non-collection only when cancelling.")
        if (outcome in (Resolution.RETURN, Resolution.DELIVER)) != bool(values.get("evidence")):
            self.add_error("evidence", "Return and delivery require an evidence reference.")
        return values


def permitted(user: User, permissions: tuple[str, ...]) -> bool:
    return bool(user.is_active and user.is_staff and user.has_perms(permissions))


def _operator(pk: int, permissions: tuple[str, ...]) -> User:
    # Load fresh user and permission caches, including after domain lock waits.
    actor = User.objects.select_for_update(no_key=True).filter(pk=pk).first()
    if actor is None or not permitted(actor, permissions):
        raise PermissionDenied
    return actor


def resolve_report(actor: User, report_id: UUID, form: ResolutionForm) -> None:
    if not isinstance(form, ResolutionForm) or not form.is_valid():
        raise ValidationError("A complete resolution is required.")
    retry_transaction(lambda: _resolve(actor.pk, report_id, form.cleaned_data))


@transaction.atomic(durable=True)
def _resolve(actor_id: int, report_id: UUID, decision: dict) -> None:
    _operator(actor_id, RESOLVE)
    initial = Report.objects.filter(pk=report_id, resolved_at=None).values_list(
        "quest_id", "assignment_id", "assignment__run_id"
    ).first()
    if not initial:
        raise ValidationError("This report is no longer open.")
    q, assignment_id, run_id = initial
    _lock_rows([run_id], [q], [assignment_id], include_linked=True)
    Handover.objects.select_for_update().filter(assignment_id=assignment_id).first()
    report = Report.objects.select_for_update().filter(
        pk=report_id, quest_id=q, assignment_id=assignment_id, resolved_at=None
    ).first()
    operator = _operator(actor_id, RESOLVE)
    assignment = linked_assignments().select_related("quest", "run").filter(
        pk=assignment_id, run_id=run_id, quest_id=q, quest__on_hold=True
    ).first()
    if not report or not assignment:
        raise ValidationError("The report or assignment has changed. Refresh before acting.")
    quest, run = assignment.quest, assignment.run
    previous = quest.status
    if report.opened_status != previous or report.reporter_id not in (quest.requester_id, run.runner_id):
        raise ValidationError("The reported pickup has changed.")
    outcome = decision["outcome"]
    if outcome == Resolution.CANCEL and previous != QuestStatus.ACCEPTED:
        raise ValidationError("Only verified uncollected work can be cancelled.")
    if outcome in (Resolution.RETURN, Resolution.DELIVER) and previous != QuestStatus.COLLECTED:
        raise ValidationError("Manual custody closure requires a collected pickup.")

    at = timezone.now()
    # Intake still ends when due. Keep the subject protected until the decision is applied.
    if reconcile_locked([run_id], [q], at):
        run.refresh_from_db()
    report.resolution = outcome
    report.resolution_reason = decision["reason"]
    report.verified_uncollected = decision["verified_uncollected"] == "yes"
    report.evidence = decision["evidence"]
    report.resolved_by = operator
    report.resolved_at = at
    report.save(update_fields=[
        "resolution", "resolution_reason", "verified_uncollected", "evidence", "resolved_by", "resolved_at"
    ])

    quest.on_hold = False
    if outcome == Resolution.CANCEL:
        end_assignments([quest], at, "CANCELLED")
        quest.status, quest.run = QuestStatus.CANCELLED, None
    elif outcome == Resolution.RETURN:
        # Keep the physical collection history. Neither ordinary release nor delivery occurred.
        assignment.returned_at = at
        assignment.save(update_fields=["returned_at"])
        quest.status, quest.run = QuestStatus.CANCELLED, None
    elif outcome == Resolution.DELIVER:
        assignment.completed_at = at
        assignment.save(update_fields=["completed_at"])
        quest.status = QuestStatus.COMPLETED
    quest.save(update_fields=["on_hold", "status", "run", "updated_at"])
    if outcome == Resolution.DISMISS:
        reconcile_locked([run_id], [q], at)
        quest.refresh_from_db()
    finish_if_empty(run, actor_id=operator.pk, at=at, request_id=report.pk)
    record(
        actor_id=operator.pk, action="STAFF_RESOLVED", old_status=previous, new_status=quest.status,
        reason=outcome, request_id=report.pk, quest_id=q, run_id=run_id,
        recipient_id=quest.requester_id, additional_recipient_id=run.runner_id, kind="RESOLVED",
    ).save()


def deactivate_student(actor: User, profile_id: UUID, form: ReasonForm) -> None:
    if not isinstance(form, ReasonForm) or not form.is_valid():
        raise ValidationError("A reason is required.")
    retry_transaction(lambda: _deactivate(actor.pk, profile_id, form.cleaned_data["reason"]))


@transaction.atomic(durable=True)
def _deactivate(actor_id: int, profile_id: UUID, reason: str) -> None:
    _operator(actor_id, DEACTIVATE)
    student = User.objects.select_for_update(no_key=True).filter(
        profile__pk=profile_id, profile__is_demo=True, username__in=settings.DEMO_STUDENTS,
        is_active=True, is_staff=False, is_superuser=False,
    ).first()
    if not student:
        raise ValidationError("Select an active demo student.")
    operator = _operator(actor_id, DEACTIVATE)
    student.is_active = False
    student.save(update_fields=["is_active"])
    Event.objects.create(
        actor=operator, profile_id=profile_id, action="DEACTIVATE", reason=reason,
        old_status="ACTIVE", new_status="INACTIVE", request_id=uuid4(),
    )
