"""Subscription inputs for a single host in Remnawave Panel 3.4.5."""

import re
from ipaddress import ip_address
from typing import Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from bot.app.web.admin_console_resource_schemas import (
    LineSettingOut,
    LineSettingsOut,
    ProtocolOptionOut,
)
from bot.services.protocol_publication import inbound_entry, protocol_type
from bot.services.resource_preview_panel import PreviewHost, PreviewInventory
from db.dal.admin_console_summary_dal import published_certificate

_DOMAIN = re.compile(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}")
_ALPN_NAMES = ("h3", "h2", "http/1.1")
_ALPN = (*_ALPN_NAMES, "h2,http/1.1", "h3,h2,http/1.1", "h3,h2")
_FINGERPRINTS = (
    "randomized",
    "android",
    "firefox",
    "chrome",
    "safari",
    "edge",
    "ios",
    "qq",
    "360",
    "random",
)


def _name(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 253 or "%" in value:
        return None
    if _DOMAIN.fullmatch(value):
        return value
    try:
        return str(ip_address(value))
    except ValueError:
        return None


def _sni(host: PreviewHost, security: str, options: dict[str, object]) -> LineSettingOut:
    # The two host flags take precedence even over an explicit SNI.
    names = options.get("serverNames", []) if security == "reality" else [options.get("serverName")]
    inherited = names[0] if isinstance(names, list) and names else None
    manual = _name(host.sni)
    if host.keepSniBlank is True:
        return LineSettingOut(source="blank", ignored_value=manual, inbound_value=_name(inherited))
    if host.keepSniBlank is not False or type(host.overrideSniFromAddress) is not bool:
        return LineSettingOut(source="unknown")
    if host.overrideSniFromAddress:
        result = LineSettingOut(
            source="address", ignored_value=manual, inbound_value=_name(inherited)
        )
        value: object = host.address
    elif "sni" not in host.model_fields_set:
        return LineSettingOut(source="unknown")
    elif host.sni not in (None, ""):
        result = LineSettingOut(source="host", inbound_value=_name(inherited))
        value = host.sni
    elif not isinstance(names, list):
        return LineSettingOut(source="unknown")
    elif inherited not in (None, ""):
        result = LineSettingOut(source="inbound")
        value = inherited
    elif _DOMAIN.fullmatch(host.address):
        result = LineSettingOut(source="domain")
        value = host.address
    else:
        return LineSettingOut(source="panel")
    if isinstance(value, str) and ("*" in value or "," in value):
        result.dynamic = True
    elif name := _name(value):
        result.value = name
    else:
        return LineSettingOut(source="unknown")
    return result


def _choice(
    host: PreviewHost, options: dict[str, object], key: Literal["alpn", "fingerprint"]
) -> LineSettingOut:
    if key not in host.model_fields_set:
        return LineSettingOut(source="unknown")
    allowed = _ALPN if key == "alpn" else _FINGERPRINTS
    override = host.alpn if key == "alpn" else host.fingerprint
    inherited = options.get(key)
    base = inherited if isinstance(inherited, str) and inherited in allowed else None
    # Inbound lists preserve preference order, unlike the fixed host presets.
    if (
        key == "alpn"
        and isinstance(inherited, list)
        and len(inherited) <= len(_ALPN_NAMES)
        and all(v in _ALPN_NAMES for v in inherited)
        and len(set(inherited)) == len(inherited)
    ):
        base = ",".join(inherited) or None
    if override not in (None, ""):
        if isinstance(override, str) and override in allowed:
            return LineSettingOut(source="host", value=override, inbound_value=base)
    elif base:
        return LineSettingOut(source="inbound", value=base)
    elif key == "alpn" and inherited in (None, "", []):
        return LineSettingOut(source="client")
    elif key == "fingerprint" and inherited is None:
        return LineSettingOut(source="panel", value="chrome")
    return LineSettingOut(source="unknown")


def _security(host: PreviewHost, stream: dict[str, object] | None) -> LineSettingOut:
    if stream is None:
        return LineSettingOut(source="panel", value="none")
    raw = stream.get("security")
    base = raw if isinstance(raw, str) and raw in ("tls", "reality", "none") else None
    if host.securityLayer in ("TLS", "NONE"):
        return LineSettingOut(
            source="host",
            value="tls" if host.securityLayer == "TLS" else "none",
            inbound_value=base,
        )
    if host.securityLayer == "DEFAULT":
        if "security" not in stream:
            return LineSettingOut(source="panel", value="none")
        if base:
            return LineSettingOut(source="inbound", value=base)
    return LineSettingOut(source="unknown")


def _entry(inventory: PreviewInventory, host: PreviewHost) -> dict[str, object] | None:
    matches = [
        (profile, item)
        for profile in inventory.profiles.rows
        for item in profile.inbounds
        if item.uuid == host.inbound.configProfileInboundUuid
    ]
    if len(matches) != 1:
        return None
    profile, item = matches[0]
    if (
        profile.uuid != host.inbound.configProfileUuid
        or item.profileUuid != profile.uuid
        or not item.tag
        or sum(other.tag == item.tag for other in profile.inbounds) != 1
    ):
        return None
    return inbound_entry(profile, item.tag)


async def read_line_settings(
    session: AsyncSession,
    inventory: PreviewInventory,
    choices: list[ProtocolOptionOut],
    host_id: UUID,
) -> LineSettingsOut | None:
    if inventory.version != "3.4.5":
        return None
    host = next((row for row in inventory.hosts.rows if row.uuid == host_id), None)
    if not host or not (entry := _entry(inventory, host)) or not (protocol := protocol_type(entry)):
        return None
    stream = entry.get("streamSettings")
    if stream is not None and not isinstance(stream, dict):
        return None
    network = (stream or {}).get("network", "tcp")
    allowed = (
        ("hysteria",)
        if protocol == "hy2"
        else ("raw", "tcp", "ws", "grpc", "xhttp", "httpupgrade", "kcp")
    )
    if not isinstance(network, str) or network not in allowed:
        return None
    security = _security(host, stream)
    fallback = LineSettingOut(source="not_applicable" if security.value == "none" else "unknown")
    settings = LineSettingsOut(
        host_id=str(host_id),
        protocol=protocol,
        network=LineSettingOut(
            value=network, source="inbound" if stream and "network" in stream else "panel"
        ),
        security=security,
        sni=fallback,
        alpn=LineSettingOut(source="not_applicable") if security.value == "reality" else fallback,
        fingerprint=fallback,
    )
    options = (stream or {}).get(f"{security.value}Settings", {})
    if security.value not in ("tls", "reality") or not isinstance(options, dict):
        return settings
    settings.sni = _sni(host, security.value, options)
    settings.fingerprint = _choice(host, options, "fingerprint")
    if security.value == "tls":
        settings.alpn = _choice(host, options, "alpn")
        digest = inventory.hosts.host_digests.get(settings.host_id)
        if (
            digest
            and len(host.nodes) == 1
            and any(
                option.node_id == str(host.nodes[0])
                and option.security == "tls"
                and settings.host_id in option.host_ids
                for option in choices
            )
        ):
            registration = await published_certificate(
                session, settings.host_id, digest, str(host.nodes[0]), protocol
            )
            if registration:
                settings.certificate_expires_at, settings.certificate_confirmed_at = registration
    return settings
