"""Read-only comparisons before promoting a staged WayGrant database."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from bot.services.backup_archive import file_sha256
from bot.services.panel_api_compat import normalize_panel_user
from bot.services.panel_api_contracts import PanelApiOperation
from bot.services.panel_api_service import PanelApiService
from bot.services.panel_identity_match import panel_origin_fingerprint
from bot.services.service_panel_state import matches_service_terms, owns_identity, service_squads
from bot.services.service_usage_sync import RECONCILIATION_ERRORS, usage_counters
from bot.services.user_service_access import service_status
from config.settings import Settings
from db.models import User
from db.service_models import DedicatedExit, ServiceConnection, UserService


class RestoreReviewRequired(ValueError):
    """A staged archive cannot safely replace the configured database."""


@dataclass
class Snapshot:
    # No record contents in the journal, only service IDs, counts and comparison results.
    tables: dict[str, tuple[int, str]]
    services: dict[str, str]

    @property
    def independent(self) -> bool:
        return bool(
            self.tables.keys()
            & {
                "user_services",
                "service_connections",
                "service_orders",
                "service_plans",
                "resource_operations",
                "dedicated_exits",
                "account_operations",
                "account_access_sync",
                "dedicated_exit_audit",
                "node_assets",
                "node_metadata",
                "line_exit_notes",
            }
        )


async def snapshot(connection: AsyncConnection) -> Snapshot:
    """Both databases are fenced against other clients. Compare data, not physical row order."""
    await connection.execute(text("SET LOCAL TIME ZONE 'UTC'"))
    names = await connection.run_sync(lambda conn: inspect(conn).get_table_names(schema="public"))
    tables: dict[str, tuple[int, str]] = {}
    services: dict[str, str] = {}
    quote = connection.dialect.identifier_preparer.quote_identifier
    for name in sorted(set(names) - {"schema_migrations"}):
        key = "r.id" if name == "user_services" else "NULL"
        statement = text(
            f"SELECT {key}, sha256(convert_to(to_jsonb(r)::text,'UTF8')) AS fingerprint "
            f"FROM public.{quote(name)} AS r ORDER BY fingerprint"
        )
        count = 0
        digest = hashlib.sha256()
        async with connection.stream(statement) as rows:
            async for service_id, fingerprint in rows:
                digest.update(fingerprint)
                count += 1
                if service_id:
                    services[str(service_id)] = fingerprint.hex()
        if count:
            tables[name] = count, digest.hexdigest()
    return Snapshot(tables, services)


def differences(source: Snapshot, restored: Snapshot) -> dict[str, object]:
    tables = {
        name: {
            "current": source.tables.get(name, (0, ""))[0],
            "archive": restored.tables.get(name, (0, ""))[0],
        }
        for name in sorted(source.tables.keys() | restored.tables.keys())
        if source.tables.get(name) != restored.tables.get(name)
    }
    current, archived = source.services, restored.services
    return {
        "tables": tables,
        "only_current": sorted(current.keys() - archived.keys()),
        "only_archive": sorted(archived.keys() - current.keys()),
        "changed_services": sorted(
            key for key in current.keys() & archived.keys() if current[key] != archived[key]
        ),
    }


async def _inventory(panel: PanelApiService) -> dict[str, dict[str, object]]:
    version = (await panel.get_panel_api_compatibility(force_refresh=True)).version
    if version not in ("3.4.5", "v3.4.5"):
        raise RestoreReviewRequired("panel_version_unverified")
    rows: dict[str, dict[str, object]] = {}
    previous = 0
    while True:
        params: dict[str, object] = {"size": 1000}
        if previous:
            params["cursor"] = str(previous)
        result = await panel._request(
            "GET",
            "/users/stream",
            operation=PanelApiOperation.USERS_STREAM,
            params=params,
            log_full_response=False,
        )
        data = (
            result.get("response") if isinstance(result, dict) and not result.get("error") else None
        )
        if not isinstance(data, dict) or "nextCursor" not in data:
            raise RestoreReviewRequired("panel_inventory_incomplete")
        users = data.get("users")
        if (
            not isinstance(users, list)
            or len(users) > 1000
            or (previous and not users)
            or len(rows) + len(users) > 1_000_000
        ):
            raise RestoreReviewRequired("panel_inventory_incomplete")
        for value in users:
            row = normalize_panel_user(value)
            identifier = row.get("id") if row else None
            if (
                not row
                or type(identifier) is not int
                or identifier <= previous
                or row.get("uuid") != str(identifier)
                or not isinstance(row.get("username"), str)
                or not row["username"]
                or not isinstance(row.get("description"), str | type(None))
                or row.get("status") not in ("ACTIVE", "DISABLED", "LIMITED", "EXPIRED")
            ):
                raise RestoreReviewRequired("panel_inventory_invalid")
            previous = identifier
            rows[str(identifier)] = {
                key: row.get(key)
                for key in (
                    "uuid",
                    "username",
                    "description",
                    "telegramId",
                    "email",
                    "status",
                    "expireAt",
                    "activeInternalSquads",
                    "externalSquadUuid",
                    "trafficLimitStrategy",
                    "trafficLimitBytes",
                    "userTraffic",
                )
            }
        if data.get("hasMore") is False and data["nextCursor"] is None:
            return rows
        if data.get("hasMore") is not True or not users or data["nextCursor"] != str(previous):
            raise RestoreReviewRequired("panel_inventory_incomplete")


async def check_panel(session: AsyncSession, settings: Settings) -> tuple[dict[str, object], str]:
    panel = PanelApiService(settings)
    try:
        inventory = await _inventory(panel)
    finally:
        await panel.close()
    issues: list[dict[str, str]] = []
    verified = []
    statement = (
        select(UserService, ServiceConnection, User.is_banned, DedicatedExit)
        .outerjoin(ServiceConnection, ServiceConnection.service_id == UserService.id)
        .outerjoin(User, User.user_id == UserService.user_id)
        .outerjoin(DedicatedExit, DedicatedExit.service_id == UserService.id)
    )
    for service, connection, banned, resource in await session.execute(statement):
        if connection is None:
            issues.append({"service": service.id, "reason": "missing_connection"})
            continue
        reference = connection.panel_user_uuid
        if reference is None:
            if connection.state == "ready" or connection.last_error == "panel_identity_unconfirmed":
                issues.append({"service": service.id, "reason": "unconfirmed_identity"})
            continue
        remote = inventory.pop(reference, None)
        if connection.state == "revoked" and connection.revoked_at:
            if remote is not None:
                issues.append({"service": service.id, "reason": "revoked_identity_present"})
            continue
        if not remote or not owns_identity(remote, connection):
            issues.append({"service": service.id, "reason": "missing_or_mismatched_identity"})
            continue
        try:
            raw, lifetime = usage_counters(remote)
        except ValueError:
            issues.append({"service": service.id, "reason": "untrusted_counters"})
            continue
        floor = connection.usage_raw_bytes
        if floor is None:
            floor = (
                connection.usage_total_bytes
                if connection.usage_total_bytes is not None
                else service.used_bytes
            )
        if (
            connection.usage_error in RECONCILIATION_ERRORS
            or raw < floor
            or lifetime - raw != (connection.usage_lifetime_offset or 0)
        ):
            issues.append({"service": service.id, "reason": "counters_regressed_or_reset"})
            continue
        squads = await service_squads(session, service)
        if not squads or not matches_service_terms(remote, service, squads, connection=connection):
            issues.append({"service": service.id, "reason": "terms_changed"})
            continue
        active = service_status(service, connection, resource, banned=bool(banned)) == "active"
        if active != (remote["status"] == "ACTIVE"):
            issues.append({"service": service.id, "reason": "access_changed"})
            continue
        verified.append((reference, remote["description"], remote["status"], raw, lifetime))
    orphans = sum(
        str(row.get("description") or "").startswith(ServiceConnection.PANEL_PREFIXES)
        for row in inventory.values()
    )
    return {"matched": len(verified), "unmapped": orphans, "issues": issues}, _digest(
        sorted(verified)
    )


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def review_restore(
    source: Snapshot,
    candidate: AsyncConnection,
    settings: Settings,
    archive: Path,
    *,
    archive_origin: str | None,
    reset_panel_origin: bool,
) -> dict[str, object]:
    restored = await snapshot(candidate)
    delta = differences(source, restored)
    protected = source.independent or restored.independent
    blocks = []
    if protected and source.tables and delta["tables"]:
        blocks.append("business_data_changed")
    external: dict[str, object] | None = None
    identity_hash = None
    origin = panel_origin_fingerprint(settings.PANEL_API_URL)
    if source.services or restored.services:
        if reset_panel_origin or not origin or panel_origin_fingerprint(archive_origin) != origin:
            blocks.append("panel_origin_changed")
        else:
            try:
                async with AsyncSession(bind=candidate) as session:
                    external, identity_hash = await check_panel(session, settings)
                if external["issues"] or external["unmapped"]:
                    blocks.append("panel_mismatch")
            except RestoreReviewRequired as exc:
                blocks.append(str(exc))
            except Exception:
                blocks.append("panel_review_unavailable")
    approval = _digest(
        [
            await asyncio.to_thread(file_sha256, archive),
            settings.POSTGRES_DB,
            source.tables,
            restored.tables,
            origin,
            identity_hash,
        ]
    )
    return {
        "observed_at": datetime.now(UTC).isoformat(),
        "differences": delta,
        "panel": external,
        "blocks": blocks,
        "approval_required": protected and not source.tables,
        "review_id": None if blocks else approval,
    }
