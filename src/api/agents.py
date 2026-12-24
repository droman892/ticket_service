"""The names behind the agent ids on tickets.

Separate from /users, which is admin-only and returns email addresses. Any
logged-in user may see who a ticket belongs to (requirements.md §1), so this
returns only what that needs.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import User
from ..repositories import user_repository
from ..schemas.user import AgentResponse
from .deps import get_current_user

router = APIRouter(prefix="/agents", tags=["agents"], dependencies=[Depends(get_current_user)])


@router.get("", response_model=list[AgentResponse])
async def list_agents(session: AsyncSession = Depends(get_session)) -> list[User]:
    return await user_repository.list_agents(session)
