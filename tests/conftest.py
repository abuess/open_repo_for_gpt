"""Общие фикстуры. Тесты с БД идут только при TEST_DATABASE_URL (на сервере в контейнере);
чистые тесты (разбор, расчёты) работают без БД."""

from __future__ import annotations

import os

import pytest
import pytest_asyncio

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")


def pytest_collection_modifyitems(config, items):
    if TEST_DB:
        return
    skip = pytest.mark.skip(reason="нет TEST_DATABASE_URL")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)


def pytest_configure(config):
    config.addinivalue_line("markers", "db: тест использует PostgreSQL")


@pytest_asyncio.fixture(scope="session")
async def _engine():
    from app.storage import db
    from app.storage.models import Base

    eng = db.init_engine(TEST_DB)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def clean_db(_engine):
    from sqlalchemy import text

    from app.storage.models import Base

    names = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
    async with _engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    yield _engine
