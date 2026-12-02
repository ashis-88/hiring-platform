"""Source-provider failure categories.

The categories decide what the caller does: authentication failures disable the provider,
unavailability is retried later, a missing resource or a rejected request is permanent, and a
mapping failure quarantines the record.

Every error also carries an :class:`ErrorClass` (V2 task 13, design §12.1 "error classifier"), the
four-way classification the connector ports promise: ``retryable``, ``permanent``, ``quota`` and
``auth``. :func:`classify` maps any exception to one of them, so health and certification
evidence record the same vocabulary whatever raised.
"""

from enum import StrEnum


class ErrorClass(StrEnum):
    RETRYABLE = "retryable"
    PERMANENT = "permanent"
    QUOTA = "quota"
    AUTH = "auth"


class ProviderError(Exception):
    """Base class. Messages never contain credentials or candidate data."""

    error_class: ErrorClass = ErrorClass.PERMANENT
    #: Short stable code for health and evidence (``http_503``, ``timeout``, ...). Never a message.
    code: str = "provider_error"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ProviderAuthError(ProviderError):
    """The partner rejected our credentials (401/403)."""

    error_class = ErrorClass.AUTH
    code = "auth_rejected"


class ProviderUnavailableError(ProviderError):
    """Timeouts, connection errors, 429 or 5xx persisted through every retry."""

    error_class = ErrorClass.RETRYABLE
    code = "unavailable"


class ProviderQuotaError(ProviderUnavailableError):
    """The partner (429) or our own per-tenant budget refused the call.

    A subclass of :class:`ProviderUnavailableError`, so every existing caller already treats it as
    "retry later". ``retry_after_seconds`` is when the budget allows the next call.
    """

    error_class = ErrorClass.QUOTA
    code = "quota_exhausted"

    def __init__(
        self,
        message: str = "",
        *,
        retry_after_seconds: float | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, code=code)
        self.retry_after_seconds = retry_after_seconds


class ProviderNotFoundError(ProviderError):
    """The partner reports the profile or resume does not exist (404)."""

    error_class = ErrorClass.PERMANENT
    code = "not_found"


class ProviderRequestError(ProviderError):
    """The partner rejected the request as invalid (other 4xx). Retrying will not help."""

    error_class = ErrorClass.PERMANENT
    code = "request_rejected"


class MappingError(ProviderError):
    """A partner payload could not be converted to ``sourced-candidate-v1``."""

    error_class = ErrorClass.PERMANENT
    code = "mapping_failed"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class WebhookPayloadError(ProviderError):
    """An authenticated webhook body is not in the partner's documented shape."""

    error_class = ErrorClass.PERMANENT
    code = "webhook_payload_invalid"


def classify(exc: BaseException) -> ErrorClass:
    """The error class of any exception a connector call can raise.

    Anything that is not a :class:`ProviderError` (a bug, an unexpected library error) is
    ``permanent``: retrying unknown failures hides them.
    """

    if isinstance(exc, ProviderError):
        return exc.error_class
    return ErrorClass.PERMANENT
