"""Closed vocabularies shared across the service.

Every value here is also enforced by a CHECK constraint in the database, so a new member needs a
migration as well as a code change.
"""

from enum import StrEnum
from typing import Literal

type Environment = Literal["local", "test", "staging", "production"]
type Backend = Literal["local", "injected"]

PRODUCTION_LIKE_ENVIRONMENTS: frozenset[str] = frozenset({"staging", "production"})


class Role(StrEnum):
    RECRUITER = "recruiter"
    OPERATOR = "operator"
    ADMIN = "admin"


class SourceProvider(StrEnum):
    NAUKRI = "naukri"
    LINKEDIN = "linkedin"


class JobStatus(StrEnum):
    DRAFT = "draft"
    OPEN = "open"
    CLOSED = "closed"


class ForwardingMode(StrEnum):
    MANUAL_APPROVAL = "manual_approval"
    AUTO = "auto"


class SkillKind(StrEnum):
    REQUIRED = "required"
    PREFERRED = "preferred"


class ApplicationStatus(StrEnum):
    EXCLUDED = "excluded"
    INCOMPLETE = "incomplete"
    READY = "ready"
    APPROVED = "approved"
    FORWARDING = "forwarding"
    FORWARDED = "forwarded"
    FORWARD_REJECTED = "forward_rejected"
    FORWARD_FAILED = "forward_failed"


class ReceivedVia(StrEnum):
    PUSH = "push"
    PULL = "pull"


class RawRecordStatus(StrEnum):
    RECEIVED = "received"
    PROCESSED = "processed"
    QUARANTINED = "quarantined"


class SourcingRunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PROVIDER_AUTH_FAILED = "provider_auth_failed"


class SourcingRunTrigger(StrEnum):
    SCHEDULED = "scheduled"
    MANUAL = "manual"


class ContactKind(StrEnum):
    EMAIL = "email"
    PHONE = "phone"


class DuplicateFlagStatus(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    DISTINCT = "distinct"


class CVStatus(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class OutboxStatus(StrEnum):
    PENDING = "pending"
    LEASED = "leased"
    COMPLETED = "completed"
    DEAD_LETTERED = "dead_lettered"


class StatusEventStatus(StrEnum):
    """Processing outcome of a stored Outreach_Service status event."""

    RECEIVED = "received"
    PROCESSED = "processed"
    IGNORED = "ignored"
    UNMATCHED = "unmatched"


class InterviewState(StrEnum):
    SCHEDULED = "scheduled"
    PREPARED = "prepared"
    STARTING = "starting"
    IN_PROGRESS = "in_progress"
    AWAITING_REPORT = "awaiting_report"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


TERMINAL_INTERVIEW_STATES: frozenset[InterviewState] = frozenset(
    {
        InterviewState.COMPLETED,
        InterviewState.FAILED,
        InterviewState.CANCELLED,
        InterviewState.SUPERSEDED,
    }
)
# States in which the Interview_Agent has not been asked to start, so a reschedule or an
# unscheduled event may still replace or cancel the interview.
UNSTARTED_INTERVIEW_STATES: frozenset[InterviewState] = frozenset(
    {InterviewState.SCHEDULED, InterviewState.PREPARED}
)
