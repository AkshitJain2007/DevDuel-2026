"""Comms owns Notice persistence. Calls must participate in the caller's transaction."""


def notify(*, recipient_id, kind, quest_id=None):
    """Insert one Notice for an internal User PK and optional Quest UUID."""
    raise NotImplementedError("Notice storage is pending the comms migration.")
