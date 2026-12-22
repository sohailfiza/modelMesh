"""Resolves ``modelmesh.prompt`` references for the gateway and internal callers.

- A label lookup (``production`` by default) is cached for ``ttl_s``. Moving a label takes
  effect in other processes within that time, and immediately in the process that moved it.
- Published versions never change (a DB trigger enforces it), so their content is cached
  without expiry, bounded in size. Drafts are never cached.
- Only published versions serve gateway traffic. Drafts and archived versions can be used by
  number from prompt tests and evaluation runs.
"""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import InvalidRequestError, NotFoundError
from app.database.models import Prompt, PromptLabel, PromptVersion
from app.gateway.schemas import GenerationParams, PromptRef

DEFAULT_LABEL = "production"
_MAX_VERSIONS_CACHED = 2048


@dataclass(frozen=True, slots=True)
class ResolvedPrompt:
    prompt_id: uuid.UUID
    name: str
    version_id: uuid.UUID
    version: int
    status: str
    template: list[dict[str, Any]]
    variables: dict[str, Any]
    default_model: str | None
    default_params: GenerationParams = field(default_factory=GenerationParams)

    @classmethod
    def from_rows(cls, prompt_name: str, v: PromptVersion) -> ResolvedPrompt:
        return cls(
            prompt_id=v.prompt_id,
            name=prompt_name,
            version_id=v.id,
            version=v.version,
            status=v.status,
            template=v.template,
            variables=v.variables,
            default_model=v.default_model,
            default_params=GenerationParams.model_validate(v.default_params or {}),
        )


class PromptResolver:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], ttl_s: float) -> None:
        self._sessionmaker = sessionmaker
        self._ttl_s = ttl_s
        # (project_id, name, label) -> (fetched_at, version_id)
        self._labels: dict[tuple[uuid.UUID, str, str], tuple[float, uuid.UUID]] = {}
        self._versions: OrderedDict[uuid.UUID, ResolvedPrompt] = OrderedDict()

    def invalidate(self, project_id: uuid.UUID | None = None) -> None:
        if project_id is None:
            self._labels.clear()
            return
        for key in [k for k in self._labels if k[0] == project_id]:
            del self._labels[key]

    def _remember(self, p: ResolvedPrompt) -> ResolvedPrompt:
        if p.status != "draft":
            self._versions[p.version_id] = p
            self._versions.move_to_end(p.version_id)
            while len(self._versions) > _MAX_VERSIONS_CACHED:
                self._versions.popitem(last=False)
        return p

    async def resolve(
        self,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        ref: PromptRef,
        *,
        allow_unpublished: bool = False,
    ) -> ResolvedPrompt:
        if ref.version is not None:
            p = await self._by_number(organization_id, project_id, ref.name, ref.version)
        else:
            p = await self._by_label(organization_id, project_id, ref.name, ref.label)
        if p.status != "published" and not allow_unpublished:
            raise InvalidRequestError(
                f"Prompt '{ref.name}' version {p.version} is {p.status}; gateway traffic can "
                "only use published versions.",
                code="prompt_version_not_published",
                param="modelmesh.prompt.version",
            )
        return p

    async def by_id(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, version_id: uuid.UUID
    ) -> ResolvedPrompt:
        cached = self._versions.get(version_id)
        if cached is not None:
            return cached
        async with self._sessionmaker() as session:
            row = (
                await session.execute(
                    select(Prompt.name, PromptVersion)
                    .join(Prompt, Prompt.id == PromptVersion.prompt_id)
                    .where(
                        PromptVersion.id == version_id,
                        Prompt.organization_id == organization_id,
                        Prompt.project_id == project_id,
                    )
                )
            ).first()
        if row is None:
            raise NotFoundError("Prompt version not found.", code="prompt_not_found")
        return self._remember(ResolvedPrompt.from_rows(row[0], row[1]))

    async def _by_number(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, name: str, number: int
    ) -> ResolvedPrompt:
        async with self._sessionmaker() as session:
            row = (
                await session.execute(
                    select(PromptVersion)
                    .join(Prompt, Prompt.id == PromptVersion.prompt_id)
                    .where(
                        Prompt.organization_id == organization_id,
                        Prompt.project_id == project_id,
                        Prompt.name == name,
                        PromptVersion.version == number,
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            raise NotFoundError(
                f"Prompt '{name}' version {number} not found.",
                code="prompt_not_found",
                param="modelmesh.prompt",
            )
        cached = self._versions.get(row.id)
        return cached or self._remember(ResolvedPrompt.from_rows(name, row))

    async def _by_label(
        self, organization_id: uuid.UUID, project_id: uuid.UUID, name: str, label: str | None
    ) -> ResolvedPrompt:
        label = label or DEFAULT_LABEL
        key = (project_id, name, label)
        hit = self._labels.get(key)
        if hit and time.monotonic() - hit[0] < self._ttl_s:
            cached = self._versions.get(hit[1])
            if cached is not None:
                return cached
        async with self._sessionmaker() as session:
            row = (
                await session.execute(
                    select(PromptVersion)
                    .join(PromptLabel, PromptLabel.prompt_version_id == PromptVersion.id)
                    .join(Prompt, Prompt.id == PromptLabel.prompt_id)
                    .where(
                        Prompt.organization_id == organization_id,
                        Prompt.project_id == project_id,
                        Prompt.name == name,
                        PromptLabel.label == label,
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            raise NotFoundError(
                f"Prompt '{name}' has no version labelled '{label}'.",
                code="prompt_not_found",
                param="modelmesh.prompt",
            )
        self._labels[key] = (time.monotonic(), row.id)
        return self._remember(ResolvedPrompt.from_rows(name, row))
