"""Typed request bodies for the API server routes.

``PUT /v1/config`` intentionally stays a free-form ``dict`` — it is a dynamic
mapping driven by ``_FLAT_TO_NESTED``.
"""

from pydantic import BaseModel


class RenameSessionBody(BaseModel):
    name: str = ""


class SetWorkspaceBody(BaseModel):
    path: str = ""
    permission: str | None = None


class ModeBody(BaseModel):
    mode: str = ""


class ModelBody(BaseModel):
    model: str = ""
    name: str = ""
    actual: str | None = None
    tier: str | None = None


class TierBody(BaseModel):
    tier: str = "large"


class ToggleBody(BaseModel):
    enabled: bool | None = None

    model_config = {"extra": "forbid"}


class ServerBody(BaseModel):
    name: str = ""
    url: str = ""


class ServerModelBody(BaseModel):
    model: str = ""


class SessionPurgeBody(BaseModel):
    server: str | None = None


class CreateProfileBody(BaseModel):
    name: str = ""
