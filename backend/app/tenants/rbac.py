from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    VIEWER = "viewer"
    DEVELOPER = "developer"
    ADMIN = "admin"
    OWNER = "owner"

    @property
    def rank(self) -> int:
        return _RANK[self]

    def at_least(self, other: Role) -> bool:
        return self.rank >= other.rank


_RANK = {Role.VIEWER: 0, Role.DEVELOPER: 1, Role.ADMIN: 2, Role.OWNER: 3}


class ApiKeyScope(StrEnum):
    CHAT = "chat"
    MODELS_READ = "models:read"
    USAGE_READ = "usage:read"
    DEBUG = "debug"


DEFAULT_API_KEY_SCOPES = (ApiKeyScope.CHAT, ApiKeyScope.MODELS_READ, ApiKeyScope.USAGE_READ)
