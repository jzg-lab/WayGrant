"""Full offline promotion using pg_dump and pg_restore on newly created loopback databases."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from scripts.restore_backup import restore
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot.services.backup_restore_db import create_missing_tables_and_migrate
from bot.services.backup_restore_review import RestoreReviewRequired
from bot.services.backup_worker import BackupWorker
from config.theme_packages.registry import read_registry
from db.dal.user_services_dal import save_plan
from db.models import User
from db.service_models import ServicePlan
from tests.integration.test_backup_worker import _settings
from tests.integration.test_user_services_postgres import DATABASE_URL
from tests.unit.test_theme_packages import install, ready
from tests.unit.test_user_services import sample_terms


@pytest.mark.skipif(
    not DATABASE_URL or os.getenv("WAYGRANT_RESTORE_DRILL") != "1",
    reason="Requires disposable loopback PostgreSQL with CREATEDB and local PostgreSQL tools",
)
def test_review_then_switch_rechecks_writes_and_retains_previous_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MINISHOP_PLUGIN_STORE", str(tmp_path / "plugins"))
    url = make_url(DATABASE_URL)
    assert url.drivername == "postgresql+asyncpg" and url.host in {"127.0.0.1", "localhost", "::1"}
    assert url.port and url.username and url.password and not url.query
    name = "wg_drill_" + uuid4().hex
    settings = _settings(
        tmp_path,
        tmp_path / "compose",
        POSTGRES_HOST=url.host,
        POSTGRES_PORT=url.port,
        POSTGRES_USER=url.username,
        POSTGRES_PASSWORD=url.password,
        POSTGRES_DB=name,
        BACKUP_COMPOSE_ENABLED=False,
        PANEL_API_URL=None,
    )

    async def exercise() -> None:
        admin = create_async_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        engine = create_async_engine(settings.DATABASE_URL)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        created = []
        try:
            async with admin.connect() as connection:
                await connection.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
                created.append(name)
            async with engine.begin() as conn:
                await conn.run_sync(create_missing_tables_and_migrate, settings)
            async with sessions.begin() as session:
                session.add(User(user_id=1))
                await session.flush()
                plan = await save_plan(session, terms=sample_terms(), enabled=True, actor_id=1)
            await engine.dispose()
            worker = BackupWorker(settings, None)
            archive = (await worker.create_backup(force_database=True)).archive_path.name
            async with engine.connect():
                with pytest.raises(RuntimeError, match="Stop backend"):
                    await restore(settings, archive, review_only=True)
            await engine.dispose()
            result = await restore(settings, archive, review_only=True)
            review = result["review"]
            assert (
                result["state"] == "reviewed" and isinstance(review, dict) and not review["blocks"]
            )
            approval = review["review_id"]
            assert isinstance(approval, str)
            with pytest.raises(RestoreReviewRequired):
                await restore(settings, archive, approved_review="0" * 64)
            async with sessions.begin() as session:
                saved = await session.get(ServicePlan, plan.id)
                assert saved and saved.enabled
                saved.enabled = False
            await engine.dispose()
            with pytest.raises(RestoreReviewRequired):
                await restore(settings, archive, approved_review=approval)
            rejected = (await restore(settings, archive, review_only=True))["review"]
            assert isinstance(rejected, dict) and rejected["blocks"] == ["business_data_changed"]
            async with sessions() as session:
                assert await session.scalar(select(ServicePlan.enabled)) is False
            await engine.dispose()
            themes = Path(settings.WEBAPP_THEMES_DIR)
            install(themes, ready(themes))
            generation = read_registry(themes).generation
            fresh = (await worker.create_backup(force_database=True)).archive_path.name
            reviewed = (await restore(settings, fresh, review_only=True))["review"]
            assert isinstance(reviewed, dict) and isinstance(reviewed["review_id"], str)
            assert read_registry(themes).generation == generation
            assert not (themes / "_restore").exists()
            suffix = uuid4().hex
            switched = await restore(
                settings, fresh, operation_id=suffix, approved_review=reviewed["review_id"]
            )
            previous = "minishop_previous_" + suffix
            created.append(previous)
            published = read_registry(themes)
            assert "ocean" in published.entries and published.generation == generation + 1
            assert len(list((themes / "_restore").iterdir())) == 1
            assert switched["state"] == "completed" and switched["previous_database"] == previous
            async with admin.connect() as connection:
                former = await connection.scalar(
                    text("SELECT oid FROM pg_database WHERE datname=:name AND NOT datallowconn"),
                    {"name": previous},
                )
                assert former == switched["source_database_oid"]
            async with sessions() as session:
                assert await session.scalar(select(ServicePlan.enabled)) is False
        finally:
            await engine.dispose()
            try:
                async with admin.connect() as connection:
                    for database in created:
                        await connection.exec_driver_sql(f'DROP DATABASE "{database}"')
            finally:
                await admin.dispose()

    asyncio.run(exercise())
