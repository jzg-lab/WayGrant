"""F02/F04, A16: opt-in real Panel, one isolated Node and two original TCP streams."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
from sqlalchemy import select

from bot.services.service_change_sync import synchronize_service_change
from bot.services.service_deletion import delete_service
from bot.services.service_reconciliation import observe_reset_usage
from bot.services.service_usage_sync import synchronize_service_usage
from config.service_changes import ServiceChange
from config.service_periods import SERVICE_TIMEZONE, monthly_period
from db.dal.service_changes_dal import change_service
from db.dal.user_services_dal import activate_service
from db.service_models import ServiceUsagePeriod, UserService
from tests.integration.test_service_operations_live_node import LiveScenario
from tests.integration.test_service_operations_same_source import (
    SameSourceNode,
    StreamObservation,
    assert_continuing,
    assert_healthy,
    read_stream,
    run_same_source_regression,
    sibling_rights,
)
from tests.support.service_operations_live_node import eventually

pytestmark = pytest.mark.skipif(
    os.environ.get("QA_SERVICE_OPERATIONS_LIVE_NODE") != "1",
    reason="Requires exclusive local real Node evidence slot",
)


async def synchronize(case: LiveScenario) -> None:
    await synchronize_service_change(case.sessions, case.services[0], case.panel)


async def reset_once(case: LiveScenario) -> None:
    before, connection = await case.saved(0)
    assert before.used_bytes >= before.quota_bytes
    assert before.cycle_ends_at and connection.usage_total_bytes == before.used_bytes

    async def reset() -> tuple[str, bool]:
        async with case.factory.begin() as session:
            _, order, duplicate = await change_service(
                session,
                service_id=before.id,
                user_id=1,
                actor_id=2,
                expected_revision=before.revision,
                idempotency_key="limit-reset",
                change=ServiceChange(
                    action="reset_usage", expected_cycle_ends_at=before.cycle_ends_at
                ),
                observe_reset=partial(observe_reset_usage, case.panel),
            )
            return order.id, duplicate

    results = await asyncio.gather(reset(), reset())
    assert len({order for order, _ in results}) == 1 and sum(dup for _, dup in results) == 1
    await synchronize(case)
    service, current = await case.saved(0)
    assert service.used_bytes == 0 and service.revision == before.revision + 1
    assert service.cycle_ends_at == before.cycle_ends_at and current.usage_total_bytes is not None
    assert (await case.remote(0))[
        "trafficLimitBytes"
    ] == current.usage_total_bytes + service.quota_bytes
    await eventually(partial(case.fixture.transfer, case.fixture.ports[0]))


async def exercise_limit(case: LiveScenario, node: SameSourceNode, *, action: str) -> None:
    evidence: dict[str, object] = {"action": action}
    node.evidence["limit"] = evidence
    service, connection = await case.saved(0)
    assert connection.panel_user_uuid
    if action == "expiry":
        # Compress only the test entitlement. Panel and the worker use their real clocks.
        deadline = datetime.now(UTC) + timedelta(seconds=7)
        async with case.factory.begin() as session:
            row = await session.get(UserService, service.id)
            assert row
            row.expires_at = deadline
        await synchronize(case)
        assert (await case.remote(0))["status"] == "ACTIVE"
    before = await node.source_health()
    assert_healthy(before)
    rights = await sibling_rights(case)
    target, sibling = StreamObservation(), StreamObservation()
    async with AsyncExitStack() as stack:
        tasks: list[asyncio.Task[None]] = []
        for index, observation in ((1, sibling), (0, target)):
            reader, writer = await asyncio.wait_for(node.tunnel(node.ports[index]), 5)
            stack.callback(writer.close)
            writer.write(b"S" + (2400).to_bytes(4, "big"))
            await writer.drain()
            started = asyncio.Event()
            task = asyncio.create_task(read_stream(reader, observation, started))
            tasks.append(task)
            stack.callback(task.cancel)
            await asyncio.wait_for(started.wait(), 5)
        requested = time.monotonic()
        assert not any(task.done() for task in tasks)
        if action == "delete":
            assert await delete_service(
                case.sessions,
                case.panel,
                service_id=service.id,
                user_id=1,
                actor_id=2,
                expected_revision=service.revision,
            )
            async with case.factory() as session:
                assert await session.get(UserService, service.id) is None
            assert (await case.panel.get_user_by_uuid_lookup(connection.panel_user_uuid)).get(
                "not_found"
            ) is True
            boundary = requested
        elif action == "expiry":
            remaining = (deadline - datetime.now(UTC)).total_seconds()
            assert remaining > 0
            boundary = time.monotonic() + remaining
            await asyncio.sleep(remaining)
            await synchronize(case)
        else:
            assert action == "quota"
            # One 5+1024 byte preparation transfer and the 5-byte stream header.
            initial = 5 + 1024 + 5
            async with asyncio.timeout(36):
                while target.received + initial < service.quota_bytes:
                    assert not tasks[1].done()
                    await asyncio.sleep(0.01)
                boundary = time.monotonic()
                # Observe the real Panel limit first. Then exercise the worker explicitly if needed.
                await asyncio.wait({tasks[1]}, timeout=30)
                if not tasks[1].done():
                    await synchronize(case)
        await asyncio.wait_for(tasks[1], 12)
        ended = target.observer_ended_monotonic
        assert ended is not None and target.outcome == "eof" and ended >= boundary - 0.05
        evidence.update(
            received_bytes=target.received,
            elapsed_from_boundary_seconds=round(ended - boundary, 3),
            reason=target.outcome,
        )
        await node.blocked(node.ports[0])
        if action != "delete":
            await synchronize(case)
            assert (await case.remote(0))["status"] in {"DISABLED", "EXPIRED", "LIMITED"}
        after_bytes = sibling.received
        await asyncio.sleep(2)
        assert await node.transfer(node.ports[1])
        assert await sibling_rights(case) == rights
        assert await node.source_health() == before
        evidence.update(
            sibling_status=sibling.outcome, sibling_later_bytes=sibling.received - after_bytes
        )
        assert_continuing(
            sibling,
            done=tasks[0].done(),
            after_bytes=after_bytes,
            requested_at=requested,
            checked_at=time.monotonic(),
        )
    await asyncio.gather(*tasks, return_exceptions=True)
    if action == "quota":
        expected = initial + target.received
        evidence["expected"] = expected

        async def metered() -> bool:
            await synchronize_service_usage(case.sessions, service.id, case.panel)
            current, _ = await case.saved(0)
            evidence["used"] = current.used_bytes
            used = current.used_bytes
            assert isinstance(used, int) and used <= expected
            return used == expected

        await eventually(metered)
        current, _ = await case.saved(0)
        evidence.update(
            quota=service.quota_bytes,
            used=current.used_bytes,
            extra=current.used_bytes - service.quota_bytes,
        )
        await reset_once(case)
        evidence["reset"] = "one order, one allowance, original configuration works"
    if action == "expiry":
        renewal = await case.change(0, "renew", "after-expiry")
        await case.synchronize(0, renewal)
        await eventually(partial(node.transfer, node.ports[0]))
    node.evidence["verdict"] = "isolation_observed"


@pytest.mark.parametrize("action", ("quota", "expiry", "delete"))
def test_real_single_service_limits(action: str) -> None:
    run_same_source_regression(
        partial(exercise_limit, action=action),
        first_quota=131072 if action == "quota" else 64 * 1024 * 1024,
    )


async def exercise_cutover(case: LiveScenario, node: SameSourceNode) -> None:
    service, binding = await case.saved(0)
    other_rights = await sibling_rights(case)

    async def renew() -> tuple[str, bool]:
        async with case.factory.begin() as session:
            current, order, duplicate = await activate_service(
                session,
                user_id=1,
                actor_id=2,
                plan_id=service.plan_id,
                expected_revision=1,
                idempotency_key="early-renew",
            )
            assert current.id == service.id and order.kind == "renew"
            return order.id, duplicate

    receipts = await asyncio.gather(renew(), renew())
    assert len({key for key, _ in receipts}) == 1 and sum(dup for _, dup in receipts) == 1
    await synchronize(case)
    renewed, current = await case.saved(0)
    assert renewed.revision == service.revision + 1
    assert renewed.expires_at == service.expires_at + timedelta(days=90)
    assert renewed.cycle_ends_at == service.cycle_ends_at
    assert current.panel_user_uuid == binding.panel_user_uuid and not current.sync_pending
    assert (await case.remote(0))["trafficLimitBytes"] == service.quota_bytes

    # Move only this test row to the previous period of a real January 31 Beijing anchor.
    anchor = datetime(2024, 1, 31, 0, 30, tzinfo=SERVICE_TIMEZONE)
    start, end = monthly_period(anchor, datetime.now(UTC))
    previous, boundary = monthly_period(anchor, start - timedelta(seconds=1))
    assert boundary == start
    stream = StreamObservation()
    reader, writer = await node.tunnel(node.ports[0])
    started = asyncio.Event()
    observer = asyncio.create_task(read_stream(reader, stream, started))
    try:
        writer.write(b"S" + (2400).to_bytes(4, "big"))
        await writer.drain()
        await asyncio.wait_for(started.wait(), 5)

        async def metered() -> bool:
            await synchronize_service_usage(case.sessions, service.id, case.panel)
            row, _ = await case.saved(0)
            used = row.used_bytes
            assert isinstance(used, int)
            return used > 1029

        await eventually(metered, seconds=45)
        async with case.factory.begin() as session:
            row = await session.get(UserService, service.id)
            assert row
            row.starts_at = anchor
            row.cycle_started_at = previous
            row.cycle_ends_at = boundary
        requested = time.monotonic()
        await asyncio.gather(*(synchronize(case) for _ in range(4)))
        after = stream.received
        await asyncio.sleep(1)
        assert_continuing(
            stream,
            done=observer.done(),
            after_bytes=after,
            requested_at=requested,
            checked_at=time.monotonic(),
        )
        async with case.factory() as session:
            period = (
                await session.scalars(
                    select(ServiceUsagePeriod).where(ServiceUsagePeriod.service_id == service.id)
                )
            ).one()
            assert period.confirmed_at and period.cutover_bytes == period.used_bytes > 1029
        saved, counter = await case.saved(0)
        assert (saved.cycle_started_at, saved.cycle_ends_at) == (start, end)
        assert counter.cycle_cutover_bytes is None and not counter.sync_pending
        assert saved.used_bytes + period.cutover_bytes == counter.usage_total_bytes
        limit = (await case.remote(0))["trafficLimitBytes"]
        assert limit == period.cutover_bytes + service.quota_bytes
        assert await sibling_rights(case) == other_rights
        node.evidence.update(
            verdict="one renewal and one monthly cutover",
            monthly={
                "replays": 4,
                "cutover": period.cutover_bytes,
                "absolute_limit": limit,
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "original_stream_additional_bytes": stream.received - after,
            },
        )
    finally:
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)
        writer.close()
        await writer.wait_closed()


def test_real_renewal_and_concurrent_monthly_retries_during_transfer() -> None:
    run_same_source_regression(exercise_cutover)
