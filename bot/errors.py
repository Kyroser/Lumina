"""Typed exceptions shared by every Lumina module.

The pipeline decides what to do from the exception TYPE, never from string
matching (except a few intentional pattern checks inside the Bot API adapter):

* ConfigError          -> configuration problem, abort with a clear message
* PlatformError.kind   -> how one platform send failed (see subclasses)
* GeoBlockedError      -> the runner's IP is probably blocked by the platform;
                          the pipeline falls back to an "assisted pack"
"""

from __future__ import annotations


class BotError(Exception):
    """Base class for all expected Lumina errors."""


class ConfigError(BotError):
    """Invalid or missing configuration. Always fatal for the current run."""


class StateError(BotError):
    """State / queue file could not be loaded or migrated."""


class SourceError(BotError):
    """One data source failed. The pipeline keeps going (used from Part 2)."""


class LLMError(BotError):
    """An LLM provider returned an unusable answer (used from Part 2)."""


class AdminError(BotError):
    """Admin chat transport failed."""


# ---------------------------------------------------------------------------
# Platform publishing errors
# ---------------------------------------------------------------------------
class PlatformError(BotError):
    """A send to a platform failed in a classified way.

    kind:
      transient   - network hiccup / 5xx, safe to retry later
      rate_limit  - 429 with retry_after
      format      - the payload was rejected (bad HTML, caption too long...)
      auth        - token / admin rights / chat membership problem
      config      - wrong base URL, missing channel id, ...
      geo_blocked - connection failure or 403-style block page
    """

    kind = "unknown"
    retryable = False

    def __init__(self, message: str, *, detail: str = "", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.detail = detail
        self.retry_after = retry_after


class TransientError(PlatformError):
    kind = "transient"
    retryable = True


class RateLimitedError(TransientError):
    kind = "rate_limit"

    def __init__(self, message: str, *, retry_after: float | None = None, detail: str = "") -> None:
        super().__init__(message, detail=detail, retry_after=retry_after)
        self.retry_after = retry_after


class FormatError(PlatformError):
    kind = "format"


class AuthError(PlatformError):
    kind = "auth"


class PlatformConfigError(PlatformError):
    kind = "config"


class PartialSendError(PlatformError):
    """A multi-part send (X thread) failed after some parts were published.

    Never retried automatically because the published parts already exist.
    """

    kind = "partial"
    retryable = False


class GeoBlockedError(PlatformError):
    kind = "geo_blocked"

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message, detail=detail)
