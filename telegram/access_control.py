"""Access control and idempotency helpers for the Telegram gateway."""

from __future__ import annotations

from collections.abc import Iterable


def is_user_authorized(
    user_id: int | None,
    allowed_user_ids: Iterable[int],
) -> bool:
    """Return True only when user_id is a valid integer in a non-empty allowlist."""
    if user_id is None or isinstance(user_id, bool):
        return False

    allowed = {
        uid for uid in allowed_user_ids if isinstance(uid, int) and not isinstance(uid, bool)
    }
    if not allowed:
        return False

    return user_id in allowed


def make_idempotency_key(chat_id: int, message_id: int) -> str:
    """Build a deterministic idempotency key for a Telegram chat message."""
    return f"tg:{chat_id}:{message_id}"
