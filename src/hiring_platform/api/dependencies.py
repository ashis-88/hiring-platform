"""Request dependencies: container access, authentication and role guards.

The tenant always comes from the authenticated principal. No route accepts a tenant from the
request body or query string.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request

from hiring_platform.api.errors import forbidden, unauthenticated
from hiring_platform.container import ApplicationContainer
from hiring_platform.domain.enums import Role
from hiring_platform.security.api_keys import Principal


def get_container(request: Request) -> ApplicationContainer:
    container: ApplicationContainer = request.app.state.container
    return container


ContainerDep = Annotated[ApplicationContainer, Depends(get_container)]


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def get_principal(request: Request, container: ContainerDep) -> Principal:
    principal = await container.authenticator.authenticate(_bearer_token(request))
    if principal is None:
        raise unauthenticated()
    request.state.principal = principal
    return principal


def require_role(*roles: Role) -> Callable[..., Awaitable[Principal]]:
    """Dependency allowing the listed roles. ``admin`` is always allowed."""

    allowed = frozenset(roles)

    async def guard(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if not principal.has_any_role(allowed):
            raise forbidden()
        return principal

    return guard


RecruiterPrincipal = Annotated[Principal, Depends(require_role(Role.RECRUITER))]
OperatorPrincipal = Annotated[Principal, Depends(require_role(Role.OPERATOR))]
