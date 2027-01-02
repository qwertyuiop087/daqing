"""Telegram flood-control helpers shared by multi-part senders."""
import re

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter


_RETRY_AFTER = re.compile(r"(?:retry after|retry in)\s+([0-9]+)", re.IGNORECASE)


def retry_after_seconds(exc):
    """Return the retry delay for a flood-control error, or None for other errors."""
    if isinstance(exc, TelegramRetryAfter):
        try:
            return max(0, int(exc.retry_after))
        except (TypeError, ValueError):
            return 0
    if isinstance(exc, TelegramBadRequest):
        message = str(getattr(exc, "message", "") or exc)
        if "too many requests" not in message.casefold():
            return None
        match = _RETRY_AFTER.search(message)
        return int(match.group(1)) if match else 5
    return None
