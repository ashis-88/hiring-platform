"""Expected failures raised by services and rendered by the API's error envelope."""

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FieldError:
    location: tuple[str | int, ...]
    code: str
    message: str


class DomainError(Exception):
    """An expected failure that is safe to show to the caller."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        status_code: int,
        retryable: bool = False,
        errors: Sequence[FieldError] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.errors = tuple(errors) if errors else None
        self.headers = headers


def not_found(what: str) -> DomainError:
    return DomainError(code="not_found", message=f"The {what} does not exist.", status_code=404)


def conflict(code: str, message: str) -> DomainError:
    return DomainError(code=code, message=message, status_code=409)


def invalid(
    errors: Sequence[FieldError], message: str = "The request is not valid."
) -> DomainError:
    return DomainError(code="validation_failed", message=message, status_code=422, errors=errors)
