"""Server-owned data grants, resolved again for each execution context."""
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class DataGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tenant_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    authorized_game_ids: list[str]

    @field_validator("authorized_game_ids")
    @classmethod
    def valid_games(cls, games: list[str]) -> list[str]:
        if any(not game.strip() for game in games):
            raise ValueError("game IDs must not be blank")
        return sorted(set(games))


class DataAccessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    grants: list[DataGrant] = Field(default_factory=list)


def authorized_games(path: Path, tenant_id: str, user_id: str) -> tuple[str, ...]:
    # Missing configuration denies access. Invalid configuration fails closed.
    if not path.exists():
        return ()
    config = DataAccessConfig.model_validate(yaml.safe_load(path.read_text()) or {})
    matches = [g for g in config.grants if (g.tenant_id, g.user_id) == (tenant_id, user_id)]
    if len(matches) > 1:
        raise ValueError("duplicate data access grant")
    return tuple(matches[0].authorized_game_ids) if matches else ()
