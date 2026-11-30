"""How a command handler reports failure to the worker."""


class RetryableCommandError(Exception):
    """Temporary failure: retry under ``retry-v1``, dead-letter when attempts run out."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PermanentCommandError(Exception):
    """Retrying cannot help: dead-letter now and notify an operator."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DeferCommand(Exception):  # noqa: N818 - control flow, not an error
    """Put the command back without consuming an attempt (for example, forwarding is paused)."""

    def __init__(self, reason: str, seconds: float) -> None:
        super().__init__(reason)
        self.reason = reason
        self.seconds = seconds
