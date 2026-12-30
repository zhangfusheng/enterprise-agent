from fastapi import APIRouter, Depends

from apps.api.dependencies import identity
from enterprise_agent.bootstrap.settings import get_settings
from enterprise_agent.contracts.context import IdentityContext
from enterprise_agent.governance.data_access import authorized_games

router = APIRouter(prefix="/api/v1", tags=["identity"])


@router.get("/me")
def current_identity(settings=Depends(get_settings), user: IdentityContext = Depends(identity)):
    games = authorized_games(settings.data_access_config, user.tenant_id, user.user_id)
    return {
        "tenant_id": user.tenant_id,
        "user_id": user.user_id,
        "auth_source": user.auth_source,
        "is_authenticated": user.is_authenticated,
        "scopes": sorted(user.scopes),
        "data_query": {"enabled": bool(games), "authorized_game_ids": games},
    }
