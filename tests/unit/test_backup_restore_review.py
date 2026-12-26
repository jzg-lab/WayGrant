"""Review rejects uncertain ownership, earlier writes, stale counters and incomplete inventories."""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from scripts.restore_backup import assert_disconnected
from sqlalchemy.orm import sessionmaker

from bot.services.backup_restore_review import (
    RestoreReviewRequired,
    Snapshot,
    _inventory,
    check_panel,
    differences,
)
from bot.services.service_provisioning import provision_service_identity
from config.settings import Settings
from db.service_models import ServiceConnection, UserService
from tests.unit.test_service_provisioning import panel_fixture
from tests.unit.test_user_services import ServiceDatabaseTestCase


def test_diff_surfaces_deletion_addition_and_same_size_edits_without_values() -> None:
    before = Snapshot(
        {"user_services": (2, "privateA"), "users": (1, "privateB")}, {"a": "1", "b": "2"}
    )
    after = Snapshot(
        {"user_services": (2, "privateC"), "users": (1, "privateD")}, {"a": "2", "c": "3"}
    )
    delta = differences(before, after)
    assert before.independent and after.independent
    assert delta == {
        "tables": {
            "user_services": {"current": 2, "archive": 2},
            "users": {"current": 1, "archive": 1},
        },
        "only_current": ["b"],
        "only_archive": ["c"],
        "changed_services": ["a"],
    }
    assert "private" not in json.dumps(delta)


def _page(*users: dict[str, object], cursor: str | None = None) -> dict[str, object]:
    return {"response": {"users": list(users), "hasMore": cursor is not None, "nextCursor": cursor}}


class BackupRestoreReviewTests(ServiceDatabaseTestCase):
    async def test_only_autoanalyze_can_drain_and_never_bypasses_the_connection_guard(self) -> None:
        database = AsyncMock()
        maintenance = ["autovacuum worker"]
        with patch("scripts.restore_backup.asyncio.sleep", new_callable=AsyncMock) as wait:
            database.scalars.side_effect = [maintenance, []]
            await assert_disconnected(database, "demo", reader_pid=10)
            wait.assert_awaited_once()
            assert database.scalars.await_args.args[1] == {"database": "demo", "reader": 10}
            wait.reset_mock()
            database.scalars.side_effect = None
            for other in ("client backend", None, "logical replication worker"):
                database.scalars.return_value = [*maintenance, other]
                with pytest.raises(RuntimeError, match="Stop backend"):
                    await assert_disconnected(database, "demo")
            wait.assert_not_awaited()
            database.scalars.return_value = maintenance
            with pytest.raises(RuntimeError, match="Stop backend"):
                await assert_disconnected(database, "demo")
            assert wait.await_count == 10

    async def test_uncached_stream_requires_ordered_numeric_ids_and_explicit_end(self) -> None:
        panel, _ = panel_fixture()
        user = {"id": 1, "username": "svc", "status": "DISABLED", "subscriptionUrl": "never-log"}
        panel.get_panel_api_compatibility.return_value = SimpleNamespace(version="3.4.5")
        panel._request.side_effect = [_page(user, cursor="1"), _page({**user, "id": 2})]
        rows = await _inventory(panel)
        assert list(rows) == ["1", "2"] and "never-log" not in str(rows)
        assert panel._request.await_args_list[-1].kwargs["params"] == {"cursor": "1", "size": 1000}
        assert all(c.args == ("GET", "/users/stream") for c in panel._request.await_args_list)
        for pages in (
            [_page(user, cursor="1"), _page(user)],
            [_page(user, cursor="2")],
            [_page({**user, "id": True})],
            [_page(user, cursor="1"), _page()],
            [_page({**user, "uuid": "2"})],
            [{"response": {"users": [], "hasMore": False}}],
            [{"response": {"users": [], "hasMore": False, "nextCursor": "1"}}],
            [{"error": True, "status_code": 403}],
        ):
            panel._request.side_effect = pages
            with pytest.raises(RestoreReviewRequired):
                await _inventory(panel)
        panel.get_panel_api_compatibility.return_value = SimpleNamespace(version="unknown")
        with pytest.raises(RestoreReviewRequired, match="panel_version_unverified"):
            await _inventory(panel)

    async def test_restore_only_observes_legacy_and_new_identities_and_refuses_drift(self) -> None:
        svc, _, _ = await self.activate()
        panel, users = panel_fixture()
        await provision_service_identity(cast(sessionmaker, self.sessions), svc.id, panel)
        remote = {
            **users[f"svc_{svc.id}"],
            "id": 1,
            "subscriptionUrl": "private",
            "userTraffic": {"usedTrafficBytes": 8, "lifetimeUsedTrafficBytes": 8},
        }
        panel.get_panel_api_compatibility.return_value = SimpleNamespace(version="3.4.5")
        async with self.sessions.begin() as session:
            saved = await session.get(UserService, svc.id)
            connection = await session.get(ServiceConnection, svc.id)
            assert saved and connection
            saved.desired_status = "paused"
            connection.state = "ready"
            connection.usage_raw_bytes = 7
            connection.usage_total_bytes = saved.used_bytes = 7
        panel.reset_mock()

        async def review(*rows: dict[str, object]) -> dict[str, object]:
            panel._request.return_value = _page(*rows)
            async with self.sessions() as session:
                with patch(
                    "bot.services.backup_restore_review.PanelApiService", return_value=panel
                ):
                    result, _ = await check_panel(session, AsyncMock(spec=Settings))
                assert isinstance(result, dict) and "private" not in json.dumps(result)
                return result

        for prefix in ServiceConnection.PANEL_PREFIXES:
            assert await review({**remote, "description": prefix + svc.id}) == {
                "matched": 1,
                "issues": [],
                "unmapped": 0,
            }
        for change, reason in (
            ({"status": "ACTIVE"}, "access_changed"),
            ({"activeInternalSquads": []}, "terms_changed"),
            ({"trafficLimitBytes": 9999}, "terms_changed"),
            ({"description": "other"}, "missing_or_mismatched_identity"),
            ({"email": "private@example.test"}, "missing_or_mismatched_identity"),
            ({"userTraffic": None}, "untrusted_counters"),
            (
                {"userTraffic": {"usedTrafficBytes": 6, "lifetimeUsedTrafficBytes": 6}},
                "counters_regressed_or_reset",
            ),
            (
                {"userTraffic": {"usedTrafficBytes": 10, "lifetimeUsedTrafficBytes": 17}},
                "counters_regressed_or_reset",
            ),
        ):
            assert (await review({**remote, **change}))["issues"] == [
                {"service": svc.id, "reason": reason}
            ]
        assert (await review())["issues"]
        assert (await review(remote, {**remote, "id": 2, "uuid": "2"}))["unmapped"] == 1
        panel.update_user_details_on_panel.assert_not_awaited()
        panel.update_user_status_on_panel.assert_not_awaited()
        panel.create_panel_user.assert_not_awaited()
        panel.delete_user_from_panel.assert_not_awaited()
        async with self.sessions() as session:
            saved = await session.get(UserService, svc.id)
            assert saved and saved.used_bytes == 7 and saved.desired_status == "paused"


@pytest.mark.parametrize(
    ("options", "fail", "steps", "code"),
    [
        ([], "", "check stop restore up", 0),
        (["--review-only"], "", "check stop restore", 0),
        (["--approved-review", "a" * 64], "", "check stop restore up", 0),
        (["--approved-review", "bad"], "", "", 2),
        ([], "check", "check", 1),
        ([], "restore", "check stop restore", 1),
        ([], "up", "check stop restore up stop", 1),
    ],
)
def test_restore_script_only_restarts_after_a_successful_switch(
    tmp_path: Path, options: list[str], fail: str, steps: str, code: int
) -> None:
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("Offline maintenance requires Bash")
    script = Path(__file__).resolve().parents[2] / "scripts/restore-backup.sh"
    for name, stub in (
        ("flock", "exit 0"),
        (
            "docker",
            'printf "%s\\n" "$*" >> calls\n'
            'case "$*" in *--check*) s=check;; *restore_backup*) s=restore;; *) s=$4;; esac\n'
            'test "$s" != "$FAIL"',
        ),
    ):
        path = tmp_path / name
        path.write_text("#!/bin/sh\n" + stub + "\n")
        path.chmod(0o700)
    result = subprocess.run(
        [bash, str(script), "test.zip", *options, "-f", "test.yml"],
        cwd=tmp_path,
        env={"PATH": str(tmp_path), "FAIL": fail},
        capture_output=True,
    )
    assert result.returncode == code, result.stderr
    calls = tmp_path / "calls"
    commands = {
        "check": "run --rm --no-deps backend python -m scripts.restore_backup --check -- test.zip",
        "stop": "stop --timeout 60 backend worker",
        "restore": " ".join(
            ["run --rm --no-deps backend python -m scripts.restore_backup", *options, "-- test.zip"]
        ),
        "up": "up -d --no-deps --wait backend worker",
    }
    expected = ["compose -f test.yml " + commands[step] for step in steps.split()]
    if len(expected) >= 2:
        expected[1] += " migrate"
    assert (calls.read_text().splitlines() if calls.exists() else []) == expected
