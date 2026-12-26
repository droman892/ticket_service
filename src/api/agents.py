"""The names behind the agent ids on tickets.

Separate from /users, which is admin-only and returns email addresses. Agents
and admins may see who a ticket belongs to (requirements.md §1), so this
returns only what that needs. The roles are named, not "any logged-in user",
so a role added later is refused until someone decides otherwise.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Role, User
from ..repositories import user_repository
from ..schemas.user import AgentResponse
from .deps import require_role

router = APIRouter(prefix="/agents", tags=["agents"], dependencies=[Depends(require_role(Role.AGENT, Role.ADMIN))])


@router.get("", response_model=list[AgentResponse])
async def list_agents(session: AsyncSession = Depends(get_session)) -> list[User]:
    return await user_repository.list_agents(session)
