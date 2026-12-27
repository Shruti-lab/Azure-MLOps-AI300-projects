"""Production-only access control and rate limiting.

Dev has no users: no auth, no limits, one document folder (docs_dir). Everything in
this file does nothing unless ENVIRONMENT=production.

Production callers:
- the chat bot sends X-Access-Code (shared secret) and X-User-Id (the user's id in
  the chat app, e.g. "tg-123456789"). The bot is trusted to name the user; it already
  authenticated them with the chat platform.
- Event Grid sends X-Event-Secret with blob-created events.
- Telegram sends X-Telegram-Bot-Api-Secret-Token with every webhook call.
"""

import hmac
import re
import threading
import time
from collections import defaultdict, deque
from typing import Annotated

from fastapi import Depends, Header, HTTPException
from pydantic import SecretStr

from src.config import settings
from src.db.models import OWNER_PATTERN


class RateLimiter:
    """Sliding-window limiter, per process.

    With several App Service instances each one counts on its own, so the real limit
    is (limit x instances). Good enough to stop one user running up the bill; use
    API Management or Redis if you need an exact global limit.
    """

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window_seconds: int) -> None:
        if limit == 0:  # 0 = off
            return
        now = time.monotonic()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] >= window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                retry_after = int(window_seconds - (now - hits[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests, try again later",
                    headers={"Retry-After": str(retry_after)},
                )
            hits.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


def _matches(provided: str | None, expected: SecretStr | None) -> bool:
    if not provided or expected is None:
        return False
    # constant-time comparison: no timing hint about how much of the code matched
    return hmac.compare_digest(provided.encode(), expected.get_secret_value().encode())


def authenticate(
    x_access_code: Annotated[str | None, Header()] = None,
    x_user_id: Annotated[str | None, Header()] = None,
) -> str | None:
    """Return the caller's user id (production) or None (dev: no users)."""
    if not settings.is_production:
        return None
    if not _matches(x_access_code, settings.access_code):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not x_user_id or not re.fullmatch(OWNER_PATTERN, x_user_id):
        raise HTTPException(status_code=400, detail="Invalid user id")
    limiter.check(f"{x_user_id}:any", settings.rate_limit_per_minute, 60)
    return x_user_id


def authenticate_upload(owner: Annotated[str | None, Depends(authenticate)]) -> str:
    """Like authenticate, plus the stricter upload limit. Uploads exist only in production."""
    if owner is None:
        raise HTTPException(status_code=404, detail="Not found")
    limiter.check(f"{owner}:upload", settings.upload_limit_per_hour, 3600)
    return owner


def check_event_secret(x_event_secret: str | None) -> None:
    """Event Grid webhook only exists in production and needs its own secret."""
    if not settings.is_production:
        raise HTTPException(status_code=404, detail="Not found")
    if not _matches(x_event_secret, settings.event_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")


def check_telegram_secret(secret_token: str | None) -> None:
    """Telegram webhook: only exists in production, and only when the bot is set up.

    Telegram sends the secret given in setWebhook as X-Telegram-Bot-Api-Secret-Token.
    """
    if not settings.telegram_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    if not _matches(secret_token, settings.telegram_webhook_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
