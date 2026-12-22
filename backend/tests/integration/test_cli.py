from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import cli
from app.core.settings import get_settings
from app.database.models import Membership, Organization, User
from tests.conftest import TEST_DATABASE_URL, TEST_REDIS_URL


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setenv("MODELMESH_ADMIN_PASSWORD", "a-long-enough-password")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("cli_env")
async def test_create_admin_with_org(app: FastAPI, session: AsyncSession) -> None:
    assert await cli._create_admin("Root@Example.com", "Acme") == 0
    user = await session.scalar(select(User).where(User.email == "root@example.com"))
    assert user is not None
    assert user.is_platform_admin
    org = await session.scalar(select(Organization).where(Organization.slug == "acme"))
    assert org is not None
    role = await session.scalar(select(Membership.role).where(Membership.user_id == user.id))
    assert role == "owner"
    # Second run refuses to overwrite.
    assert await cli._create_admin("root@example.com", None) == 1


@pytest.mark.usefixtures("cli_env")
async def test_create_admin_rejects_short_password(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODELMESH_ADMIN_PASSWORD", "short")
    assert await cli._create_admin("x@example.com", None) == 2


@pytest.mark.usefixtures("cli_env")
async def test_sync_catalog_is_idempotent(app: FastAPI, session: AsyncSession) -> None:
    from app.database.models import LLMModel, ModelPricing, Provider

    assert await cli._sync_catalog() == 0
    providers = (await session.scalars(select(Provider.slug))).all()
    assert set(providers) == {"openai", "anthropic", "gemini", "mock"}
    models = len((await session.scalars(select(LLMModel))).all())
    prices = len((await session.scalars(select(ModelPricing))).all())
    # Every model is priced; gemini-3.8-flash seeds two versions (an introductory price and the
    # announced standard price that takes over at a fixed date).
    assert prices == models + 1
    gemini = (
        await session.scalars(
            select(ModelPricing)
            .join(LLMModel, LLMModel.id == ModelPricing.model_id)
            .where(LLMModel.name == "gemini-3.8-flash")
            .order_by(ModelPricing.version)
        )
    ).all()
    assert [p.version for p in gemini] == [1, 2]
    assert gemini[0].effective_to == gemini[1].effective_from
    assert gemini[1].effective_to is None
    assert all(p.source_url and p.as_of for p in gemini)
    # An admin edit survives a re-sync, and nothing is duplicated.
    echo = await session.scalar(select(LLMModel).where(LLMModel.name == "echo"))
    assert echo is not None
    echo.status = "disabled"
    await session.commit()
    assert await cli._sync_catalog() == 0
    session.expire_all()
    assert len((await session.scalars(select(LLMModel))).all()) == models
    assert (
        await session.scalar(select(LLMModel.status).where(LLMModel.name == "echo")) == "disabled"
    )


@pytest.mark.usefixtures("cli_env")
async def test_budgets_maintenance_command(
    app: FastAPI, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli._budgets_maintenance() == 0
    assert "reservations expired" in capsys.readouterr().out
