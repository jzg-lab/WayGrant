"""Opt-in worker drill. Real PostgreSQL transactions and polling intervals, simulated Panel."""

import asyncio
import json
import os
from datetime import UTC, datetime
from time import monotonic
from typing import cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import sessionmaker

from bot.services.service_change_sync import ServiceChangeWorker, synchronize_service_change
from bot.services.service_provisioning import provision_service_identity
from bot.services.service_usage_sync import ServiceUsageWorker
from config.service_periods import monthly_period
from db.dal.user_services_dal import activate_service, save_plan
from db.models import User
from db.service_models import ServiceConnection, ServiceUsagePeriod, UserService
from tests.integration.test_user_services_postgres import DATABASE_URL, scenario
from tests.unit.test_service_provisioning import panel_fixture
from tests.unit.test_user_services import sample_terms


@pytest.mark.skipif(
    not DATABASE_URL or os.getenv("WAYGRANT_BACKLOG_DRILL") != "1",
    reason="Requires disposable PostgreSQL and explicit opt-in for 30-second worker intervals",
)
@pytest.mark.parametrize("size", [18, 180])
def test_worker_catch_up_and_monthly_contention(size: int) -> None:
    async def run(factory: async_sessionmaker[AsyncSession]) -> None:
        sessions = cast(sessionmaker, factory)
        panel, users = panel_fixture()
        async with factory.begin() as session:
            session.add_all(User(user_id=i) for i in range(3, size + 1))
            plan = await save_plan(
                session, terms=sample_terms(traffic_rule="monthly"), enabled=True, actor_id=1
            )
            for i in range(1, size + 1):
                await activate_service(
                    session,
                    user_id=i,
                    actor_id=1,
                    plan_id=plan.id,
                    expected_revision=1,
                    idempotency_key=f"activate-{i}",
                )
            services = list(await session.scalars(select(UserService).order_by(UserService.id)))
        assert len(services) == size
        for service in services:
            await provision_service_identity(sessions, service.id, panel)
        async with factory.begin() as session:
            for connection in await session.scalars(select(ServiceConnection)):
                connection.state = "ready"
                connection.usage_attempted_at = None
                remote = users[f"svc_{connection.service_id}"]
                remote["status"] = "ACTIVE"
                remote["userTraffic"] = {"usedTrafficBytes": 900, "lifetimeUsedTrafficBytes": 900}
        worker = ServiceUsageWorker(sessions, panel)
        lookup = panel.get_user_by_uuid_lookup.side_effect
        failed = min(size, 50) // 3

        async def observe(reference: str) -> dict[str, object]:
            nonlocal failed
            if failed:
                failed -= 1
                return {"ok": False}
            response = await lookup(reference)
            assert isinstance(response, dict)
            return response

        panel.get_user_by_uuid_lookup.side_effect = observe
        started = monotonic()
        samples = []
        for attempt in range((size + 49) // 50 + 2):
            if attempt:
                await asyncio.sleep(30)
            await worker.tick()
            async with factory() as session:
                backlog = await session.scalar(
                    select(func.count())
                    .select_from(UserService)
                    .where(UserService.used_bytes != 900)
                )
                errors = await session.scalar(
                    select(func.count())
                    .select_from(ServiceConnection)
                    .where(ServiceConnection.usage_error.is_not(None))
                )
            samples.append([round(monotonic() - started, 3), backlog, errors])
            if not attempt:
                assert errors == min(size, 50) // 3
            if backlog == 0:
                break
        assert backlog == errors == 0
        async with factory.begin() as session:
            for saved in await session.scalars(select(UserService)):
                saved.starts_at = datetime(2024, 1, 31, 4, tzinfo=UTC)
                saved.cycle_started_at, saved.cycle_ends_at = monthly_period(
                    saved.starts_at, saved.starts_at
                )

        by_id = {user["uuid"]: user for user in users.values()}

        async def update(reference: str, values: dict[str, object]) -> dict[str, object]:
            remote = by_id[reference]
            remote.update(values)
            remote["userTraffic"] = {"usedTrafficBytes": 920, "lifetimeUsedTrafficBytes": 920}
            return dict(remote)

        panel.update_user_details_on_panel.side_effect = update
        changes = ServiceChangeWorker(sessions, panel)
        started = monotonic()
        cycles = []
        for attempt in range((size + 49) // 50 + 1):
            if attempt:
                await asyncio.sleep(30)
                await changes.tick()
            else:
                await asyncio.gather(
                    changes.tick(),
                    *(
                        synchronize_service_change(sessions, services[0].id, panel)
                        for _ in range(8)
                    ),
                )
            async with factory() as session:
                closed = await session.scalar(
                    select(func.count())
                    .select_from(ServiceUsagePeriod)
                    .where(
                        ServiceUsagePeriod.confirmed_at.is_not(None),
                        ServiceUsagePeriod.used_bytes == 900,
                    )
                )
            cycles.append([round(monotonic() - started, 3), closed])
            if closed == size:
                break
        assert closed == size
        async with factory() as session:
            assert (
                await session.scalar(select(func.count()).select_from(ServiceUsagePeriod)) == size
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(UserService)
                    .where(UserService.used_bytes == 20)
                )
                == size
            )
            assert not await session.scalar(
                select(ServiceConnection.service_id).where(ServiceConnection.sync_pending.is_(True))
            )
        assert panel.update_user_details_on_panel.await_count == size
        assert all(user["trafficLimitBytes"] == 10900 for user in users.values())
        panel.update_user_status_on_panel.assert_not_awaited()
        print(
            "backlog-report",
            json.dumps(
                {
                    "services": size,
                    "usage_seconds_pending_errors": samples,
                    "month_seconds_closed": cycles,
                    "writes": size,
                }
            ),
        )

    scenario(run)
