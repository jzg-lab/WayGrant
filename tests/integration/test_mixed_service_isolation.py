"""Same isolated source, VLESS and TLS HY2 in one disposable Node. No public traffic."""

import os
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from bot.services.panel_api_service import PanelApiService
from tests.integration.test_service_limits_live_node import exercise_limit
from tests.integration.test_service_operations_same_source import (
    SameSourceNode,
    object_rows,
    run_same_source_regression,
)
from tests.support.node_onboarding_live_node import private_bytes, tls_material
from tests.support.service_operations_live_node import object_dict


class MixedNode(SameSourceNode):
    def __init__(self, panel: PanelApiService, pair: tuple[str, str]) -> None:
        super().__init__(panel)
        self.pair = pair
        self.evidence["protocols"] = pair

    def profile_config(self) -> dict[str, object]:
        config = super().profile_config()
        inbounds = config["inbounds"]
        assert isinstance(inbounds, list)
        inbounds.append(
            {
                "tag": "UC2_HY2",
                "protocol": "hysteria",
                "port": 12081,
                "settings": {"version": 2, "clients": []},
                "streamSettings": {
                    "network": "hysteria",
                    "security": "tls",
                    "hysteriaSettings": {"version": 2},
                    "tlsSettings": {
                        "certificates": [
                            {"certificateFile": "/tmp/server.pem", "keyFile": "/tmp/server.key"}
                        ]
                    },
                },
            }
        )
        for rule in object_rows(object_dict(config["routing"])["rules"]):
            rule["inboundTag"] = ["UC2_VLESS", "UC2_HY2"]
        return config

    async def container(
        self, suffix: str, image: str, *args: str, command: tuple[str, ...] = ()
    ) -> str:
        name = await super().container(suffix, image, *args, command=command)
        if suffix == "node":
            material = tls_material()
            self.ca = material.ca.decode("ascii").splitlines()
            with TemporaryDirectory(dir=self.directory) as root:
                for filename, payload in (
                    ("server.pem", material.certificate),
                    ("server.key", material.key),
                ):
                    path = Path(root) / filename
                    private_bytes(path, payload)
                    await self.docker("cp", str(path), name + ":/tmp/" + filename)
        return name

    def client_config(self, identity: str) -> dict[str, object]:
        config = super().client_config(identity)
        if self.pair[len(self.ports)] == "hy2":
            config["outbounds"] = [
                {
                    "protocol": "hysteria",
                    "settings": {"version": 2, "address": self.prefix + "-node", "port": 12081},
                    "streamSettings": {
                        "network": "hysteria",
                        "security": "tls",
                        "hysteriaSettings": {"version": 2, "auth": identity},
                        "tlsSettings": {
                            "serverName": "127.0.0.1",
                            "disableSystemRoot": True,
                            "certificates": [{"usage": "verify", "certificate": self.ca}],
                        },
                    },
                }
            ]
        return config


@pytest.mark.skipif(
    os.environ.get("QA_SERVICE_OPERATIONS_LIVE_NODE") != "1"
    or os.environ.get("QA_SERVICE_OPERATIONS_MIXED") != "1",
    reason="Requires exclusive local mixed-inbound slot and TLS-capable clients",
)
@pytest.mark.parametrize("action", ["pause", "expiry", "delete", "quota"])
@pytest.mark.parametrize(
    "pair",
    [("hy2", "hy2"), ("vless", "hy2"), ("hy2", "vless"), ("vless", "vless")],
    ids=["hh", "vh", "hv", "vv"],
)
def test_real_mixed_same_source(pair: tuple[str, str], action: str) -> None:
    run_same_source_regression(
        None if action == "pause" else partial(exercise_limit, action=action),
        node_factory=partial(MixedNode, pair=pair),
        first_quota=131072 if action == "quota" else 64 * 1024 * 1024,
    )
