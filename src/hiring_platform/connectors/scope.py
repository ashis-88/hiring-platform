"""The tenant a connector call is made for.

Job-board contracts and credentials are held by the tenant (LD-19), and quota budgets and health
are kept per tenant, but the source-provider port predates tenants and takes none. Callers that
reach a partner (the sourcing poller, the CV fetcher, reconciliation, job post sync, the
certification harness) bind the tenant with :func:`tenant_scope`; partner connectors refuse to make
a network call without one, so a forgotten scope fails closed instead of using another tenant's
credentials or budget.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

from hiring_platform.sourcing.errors import ProviderRequestError

_current_tenant: ContextVar[UUID | None] = ContextVar("connector_tenant", default=None)


@contextmanager
def tenant_scope(tenant_id: UUID) -> Iterator[UUID]:
    token = _current_tenant.set(tenant_id)
    try:
        yield tenant_id
    finally:
        _current_tenant.reset(token)


def current_tenant() -> UUID | None:
    return _current_tenant.get()


def require_tenant() -> UUID:
    tenant_id = _current_tenant.get()
    if tenant_id is None:
        raise ProviderRequestError(
            "partner connector called without a tenant scope", code="no_tenant_scope"
        )
    return tenant_id
