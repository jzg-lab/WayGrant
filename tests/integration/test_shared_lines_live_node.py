"""F02/F04/F07: A and C share a monthly plan, A and B share an owner."""

from __future__ import annotations

import asyncio
import logging
import os
from urllib.parse import urlsplit

import pytest

from bot.services.panel_api_contracts import PanelApiOperation
from tests.integration.test_node_onboarding_live_node import (
    PREVIEW,
    OnboardingScenario,
    run_onboarding,
    string,
)
from tests.support.exit_replacement_live_node import ExitNode, ledger_totals
from tests.support.node_onboarding_live_node import (
    checked,
    json_object,
    require_onboarding_environment,
    subscription_client,
    subscription_outbound,
)


class SharedLines(OnboardingScenario):
    async def prepare_services(self) -> ExitNode:
        await self.client.start_server()
        await self.infrastructure()
        other = self.root.companion
        assert other is not None
        for node in (self.root, other):
            await self.onboard(node)
        assert await self.root.internal_ip() != await other.internal_ip()
        await self.activate(self.root, 1, rule="monthly")
        await self.activate(other, 1)
        a, _ = await self.saved(0)
        await self.activate(self.root, 3, plan={"id": a.plan_id, "revision": 1})
        assert len(set(self.services)) == 3
        await self.http(
            "GET", f"/api/services/{self.services[2]}/subscription", actor=1, status=404
        )
        await self.http(
            "GET", f"/api/services/{self.services[0]}/subscription", actor=3, status=404
        )
        # Visibility alone cannot grant the second inbound.
        await self.resource_change(
            other,
            {
                "operation": "host_update",
                "target_id": other.host_id,
                "patch": {
                    "group_mode": "ALLOW_ONLY",
                    "group_ids": [other.squad_id, self.root.squad_id],
                },
            },
        )
        return other

    async def authorize_second_line(self, other: ExitNode, enabled: bool) -> None:
        inbound_ids = [string(self.root.state["onboarding_inbound"])]
        if enabled:
            inbound_ids.append(string(other.state["onboarding_inbound"]))
        change: dict[str, object] = {
            "operation": "group_inbounds",
            "target_id": self.root.squad_id,
            "inbound_ids": inbound_ids,
        }
        preview = await self.http("POST", PREVIEW, {"change": change})
        # B shares a node that may reload, but its authorized lines must not change.
        direct, reload = json_object(preview["direct"]), json_object(preview["possible_reload"])
        services = direct["services"]
        assert isinstance(services, list)
        assert {json_object(item)["service_id"] for item in services} == {
            self.services[0],
            self.services[2],
        }
        assert direct["customer_ids"] == [1, 3]
        indirect = reload["services"]
        assert isinstance(indirect, list)
        assert [json_object(item)["service_id"] for item in indirect] == [self.services[1]]
        assert preview["affected_service_ids"] == sorted(self.services)
        assert preview["affected_customer_ids"] == [1, 3]
        await self.resource_change(self.root, change, preview=preview)
        self.report(
            "added" if enabled else "removed",
            {
                "direct_services": ["A", "C"],
                "possible_reload": ["B"],
                "distinct_customers": 2,
                "operation": self.operation_ids[-1],
            },
        )

    async def targets(self, other: ExitNode) -> list[tuple[str, str]]:
        return [
            await self.subscription_target(index, node, owner)
            for index, (node, owner) in enumerate(((self.root, 1), (other, 1), (self.root, 3)))
        ]

    async def lines(self, index: int, expected: list[ExitNode]) -> dict[str, dict[str, object]]:
        remote = await self.remote(index)
        result = await self.panel._request(
            "GET",
            f"/subscriptions/by-id/{int(string(remote['uuid']))}",
            operation=PanelApiOperation.SUBSCRIPTION_BY_ID,
            log_full_response=False,
        )
        body = json_object(json_object(result)["response"])
        user = json_object(body.get("user"))
        checked(
            user.get("shortUuid") == remote.get("shortUuid")
            and user.get("username") == remote.get("username"),
            "foreign_subscription",
        )
        hosts = {node.prefix + "-node" for node in expected}
        links = body["links"]
        checked(
            isinstance(links, list) and len(links) == len(hosts), "unexpected_subscription_size"
        )
        assert isinstance(links, list)
        rows: dict[str, dict[str, object]] = {}
        for item in links:
            link = string(item)
            host = urlsplit(link).hostname
            checked(host in hosts and host not in rows, "unexpected_subscription_line")
            assert host
            rows[host] = subscription_outbound(
                link.encode(),
                "text/plain",
                host=host,
                port=12080,
                identity=string(remote["vlessUuid"]),
            )
        return rows

    async def exercise(self) -> None:
        other = await self.prepare_services()
        first = self.root
        initial = await self.targets(other)
        checked(
            len({url for url, _ in initial}) == len({key for _, key in initial}) == 3,
            "identity_collision",
        )
        for index, node in enumerate((first, other, first)):
            await self.lines(index, [node])
        await self.authorize_second_line(other, True)
        checked(await self.targets(other) == initial, "links_changed_on_grant")
        a = await self.lines(0, [first, other])
        b = await self.lines(1, [other])
        await self.lines(2, [first, other])
        ports = [
            await subscription_client(node, a[node.prefix + "-node"]) for node in (first, other)
        ]
        b_port = await subscription_client(other, b[other.prefix + "-node"])
        token = self.services[0]
        await asyncio.gather(
            first.exchange(ports[0], token, b"U", 32768),
            other.exchange(ports[1], token, b"D", 49152),
        )
        rows = await first.ledger(token)
        assert len(rows) == 2
        amounts = []
        for node in (first, other):
            peer = await node.internal_ip()
            amounts.append(
                ledger_totals([row for row in rows if row["peer"] == peer], expected_peer=peer)
            )
        assert amounts == [(32789, 1), (21, 49152)]
        total = sum(up + down for up, down in amounts)
        await self.meter(0, total)
        await self.meter(1, 0)
        await self.meter(2, 0)
        publication = await self.http("GET", f"/api/admin/console/services/{token}/publication")
        assert publication["subscription_generated"] and publication["identity"] == "confirmed"
        assert publication["data_plane_verified"] is False
        assert publication["operation"] and publication["request_history"] in (
            "unknown",
            "observed",
            "denied",
        )
        delivery = json_object(publication["subscription"])
        assert delivery["availability"] == "available" and delivery["total"] == 2
        assert delivery["matched_host_ids"] == sorted((first.host_id, other.host_id))
        self.report(
            "diagnosis",
            {"matched": 2, "history": publication["request_history"], "data_plane_inferred": False},
        )
        self.report(
            "concurrent_known_payload", {"by_node": amounts, "service_totals": [total, 0, 0]}
        )
        # A group update can reload the second core before B's next stats poll.
        await other.exchange(b_port, self.services[1], b"U", 4096)
        await other.exchange(b_port, self.services[1], b"D", 4096)
        pending = ledger_totals(
            await other.ledger(self.services[1]), expected_peer=await other.internal_ip()
        )
        assert pending == (4138, 4097)
        await self.authorize_second_line(other, False)
        checked(await self.targets(other) == initial, "links_changed_on_revoke")
        for index, node in enumerate((first, other, first)):
            await self.lines(index, [node])
        await other.rejected(ports[1], self.services[2])
        await first.exchange(ports[0], token, b"P")
        await other.exchange(b_port, self.services[1], b"P")
        await self.meter(0, total + 37)
        await self.meter(1, sum(pending) + 37)
        self.report("B_across_reload", {"before": sum(pending), "combined": sum(pending) + 37})
        await self.meter(2, 0)
        self.report("after_revoke", {"A": 1, "B": 1, "C": 1, "cached_second_line_rejected": True})


@pytest.mark.skipif(
    os.environ.get("QA_SERVICE_OPERATIONS_LIVE_NODE") != "1",
    reason="Requires exclusive local Node slot",
)
@pytest.mark.filterwarnings(
    "ignore:It is recommended to use web.RequestKey: aiohttp.web_exceptions.NotAppKeyWarning"
)
def test_shared_service_cross_node_metering_and_visibility() -> None:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(
            run_onboarding(
                require_onboarding_environment(),
                scenario_type=SharedLines,
                scope="isolated VLESS A/C shared plan, B independent",
            )
        )
    finally:
        logging.disable(previous)
