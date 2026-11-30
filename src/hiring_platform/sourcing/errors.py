"""Source-provider failure categories.

The categories decide what the caller does: authentication failures disable the provider,
unavailability is retried later, a missing resource or a rejected request is permanent, and a
mapping failure quarantines the record.
"""


class ProviderError(Exception):
    """Base class. Messages never contain credentials or candidate data."""


class ProviderAuthError(ProviderError):
    """The partner rejected our credentials (401/403)."""


class ProviderUnavailableError(ProviderError):
    """Timeouts, connection errors, 429 or 5xx persisted through every retry."""


class ProviderNotFoundError(ProviderError):
    """The partner reports the profile or resume does not exist (404)."""


class ProviderRequestError(ProviderError):
    """The partner rejected the request as invalid (other 4xx). Retrying will not help."""


class MappingError(ProviderError):
    """A partner payload could not be converted to ``sourced-candidate-v1``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class WebhookPayloadError(ProviderError):
    """An authenticated webhook body is not in the partner's documented shape."""
