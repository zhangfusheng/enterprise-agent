"""Request handed to the data-query worker."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PlayerSelector(BaseModel):
    """A single exact selector. Account, tenant and game scope come from the worker."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    player_id: str | None = Field(default=None, pattern=r"^P[0-9]{5}$")
    nickname: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def one_selector(self) -> "PlayerSelector":
        if (self.player_id is None) == (self.nickname is None):
            raise ValueError("supply exactly one player ID or nickname")
        return self


class DataQueryRequest(BaseModel):
    """A question plus at most one untrusted candidate.

    The candidate is absent when the worker must resolve the question or ask
    the model to propose one. Server scope is not a field here.
    """

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1)
    candidate: dict[str, Any] | None = None
    fact: dict[str, Any] | None = None
    diagnosis: dict[str, Any] | None = None
    player: PlayerSelector | None = None

    @model_validator(mode="after")
    def one_body(self) -> "DataQueryRequest":
        if sum(body is not None for body in (self.candidate, self.fact, self.diagnosis, self.player)) > 1:
            raise ValueError("only one query body is allowed")
        return self
