"""Core audit records and the transactional handoff to comms."""

import logging
from datetime import datetime
from uuid import UUID

from django.apps import apps
from django.conf import settings
from django.db import transaction

from .api import unavailable
from .models import Event, QuestStatus, Run, RunStatus

logger = logging.getLogger(__name__)


def record(
    *, actor_id: int | None, action: str, new_status: str, old_status: str = "",
    quest_id: UUID | None = None, run_id: UUID | None = None, request_id: UUID,
    recipient_id: int | None = None, kind: str = "", reason: str = "",
    notify_actor: bool = False, additional_recipient_id: int | None = None,
) -> Event:
    if not transaction.get_connection().in_atomic_block:
        raise unavailable()
    recipients = (recipient_id, actor_id if notify_actor else None, additional_recipient_id)
    for recipient in dict.fromkeys(recipients):
        if recipient is None:
            continue
        from comms.services import notify

        try:
            notify(recipient_id=recipient, kind=kind, quest_id=quest_id)
        except NotImplementedError as exc:
            # Only the exact Phase 1 sentinel is expected before comms is merged.
            # Never absorb exceptions from an installed Notice implementation.
            if (not settings.DEBUG or apps.get_app_config("comms").models.get("notice") is not None
                    or exc.args != ("Notice storage is pending the comms migration.",)):
                raise unavailable() from None
            logger.warning("Comms storage pending. Recording core transition only.")
            # Do not replace a staff decision with the temporary storage marker.
            reason = reason or "NOTICE_PENDING"
    return Event(
        actor_id=actor_id, action=action, old_status=old_status, new_status=new_status,
        quest_id=quest_id, run_id=run_id, request_id=request_id, reason=reason,
    )


def finish_if_empty(run: Run, *, actor_id: int, at: datetime, request_id: UUID) -> None:
    """Caller holds the run lock. Frozen work and collected custody still count."""
    if run.status != RunStatus.LOCKED or run.quests.filter(
        status__in=[QuestStatus.HELD, QuestStatus.ACCEPTED, QuestStatus.COLLECTED]
    ).exists():
        return
    run.status, run.ended_at = RunStatus.CLOSED, at
    run.save(update_fields=["status", "ended_at"])
    record(
        actor_id=actor_id, request_id=request_id, run_id=run.pk, action="CLOSE",
        old_status=RunStatus.LOCKED, new_status=RunStatus.CLOSED,
    ).save()
