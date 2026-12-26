"""Offline restore entry point; invoked by scripts/restore-backup.sh."""

import argparse
import asyncio
import json
import logging
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from bot.services.backup_restore_review import RestoreReviewRequired, review_restore, snapshot
from bot.services.backup_restore_service import BackupRestoreService
from bot.services.panel_identity_match import panel_origin_fingerprint
from config.settings import Settings, get_settings

logger = logging.getLogger(__name__)
RESTORE_LOCK = 817512404897421340


async def assert_disconnected(
    connection: AsyncConnection, database: str, *, reader_pid: int = -1
) -> None:
    query = text(
        "SELECT DISTINCT backend_type FROM pg_stat_activity "
        "WHERE datname = :database AND pid <> :reader"
    )
    # A new restore can overlap auto-analyze. Wait briefly, but still require zero other sessions.
    for attempt in range(11):
        kinds = set(await connection.scalars(query, {"database": database, "reader": reader_pid}))
        if not kinds:
            return
        if kinds != {"autovacuum worker"} or attempt == 10:
            break
        await asyncio.sleep(0.1)
    raise RuntimeError("Stop backend, worker, migrate and all other database clients first")


async def reset_moved_panel_origins(settings: Settings) -> int:
    """Require the normal identity checks to rebind users after a panel URL change."""
    current_origin = panel_origin_fingerprint(settings.PANEL_API_URL)
    if not current_origin:
        raise ValueError("PANEL_API_URL must be configured before resetting panel origins")
    engine = create_async_engine(settings.DATABASE_URL)
    try:
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    "UPDATE users SET panel_origin = NULL "
                    "WHERE panel_origin IS NOT NULL AND panel_origin <> :current_origin"
                ),
                {"current_origin": current_origin},
            )
            return result.rowcount or 0
    finally:
        await engine.dispose()


async def _restore_database(
    settings: Settings,
    archive_name: str,
    suffix: str,
    *,
    reset_panel_origin: bool = False,
    review_only: bool = False,
    approved_review: str | None = None,
) -> dict[str, object]:
    from bot.plugins.extensions.backups import (
        initialize_backup_extensions,
        restore_archive_extensions,
    )

    initialize_backup_extensions(settings)
    service = BackupRestoreService(settings)
    archive = service.archive_path_for_name(archive_name)
    service._validate_archive_for_restore(archive)
    info = service.inspect_archive(archive)
    if not info.has_database:
        raise ValueError("Archive does not contain a database dump")
    original = settings.POSTGRES_DB
    if original in {"postgres", "template0", "template1"}:
        raise ValueError("System databases cannot be restore targets")
    candidate = f"minishop_restore_{suffix}"
    previous = f"minishop_previous_{suffix}"
    admin_settings = settings.model_copy(update={"POSTGRES_DB": "postgres"})
    engine = create_async_engine(admin_settings.DATABASE_URL, isolation_level="AUTOCOMMIT")
    source_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    backup_dir = service.backup_dir()
    journal_path = backup_dir / f"restore-{suffix}.json"
    tariffs = await asyncio.to_thread(
        lambda: Path(settings.TARIFFS_CONFIG_PATH).expanduser().resolve()
    )
    old_tariffs = backup_dir / f"restore-{suffix}-tariffs.json"
    had_tariffs = tariffs.is_file()
    replaced_tariffs = False
    switched = False
    fenced = False
    journal: dict[str, object] = {
        "archive": archive_name,
        "database": original,
        "candidate_database": candidate,
        "previous_database": previous,
        "tariffs_path": str(tariffs),
        "previous_tariffs": str(old_tariffs) if had_tariffs and not review_only else None,
        "state": "preparing",
    }

    def save_state(state: str) -> None:
        journal["state"] = state
        with tempfile.NamedTemporaryFile(
            mode="w", dir=backup_dir, delete=False, encoding="utf-8"
        ) as temporary:
            json.dump(journal, temporary, indent=2)
        Path(temporary.name).replace(journal_path)

    try:
        async with engine.connect() as connection:
            quote = connection.dialect.identifier_preparer.quote
            locked = await connection.scalar(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": RESTORE_LOCK}
            )
            if not locked:
                raise RuntimeError("Another offline restore is running")
            source_oid = await connection.scalar(
                text("SELECT oid FROM pg_database WHERE datname = :name"), {"name": original}
            )
            try:
                if source_oid is None:
                    raise ValueError("Configured database does not exist")
                journal["source_database_oid"] = source_oid
                await assert_disconnected(connection, original)
                if had_tariffs and not review_only:
                    shutil.copy2(tariffs, old_tariffs)
                save_state("preparing")
                async with source_engine.connect() as reader:
                    await reader.execute(text("SET TRANSACTION READ ONLY"))
                    pid = await reader.scalar(text("SELECT pg_backend_pid()"))
                    await connection.exec_driver_sql(
                        f"ALTER DATABASE {quote(original)} ALLOW_CONNECTIONS false"
                    )
                    fenced = True
                    await assert_disconnected(connection, original, reader_pid=pid)
                    current = await snapshot(reader)
                await assert_disconnected(connection, original)
                await connection.exec_driver_sql(
                    f"CREATE DATABASE {quote(candidate)} TEMPLATE template0"
                )
                save_state("restoring")
                with tempfile.TemporaryDirectory(prefix="restore-config-", dir=backup_dir) as tmp:
                    staged_tariffs = Path(tmp) / "tariffs.json"
                    if had_tariffs:
                        shutil.copy2(tariffs, staged_tariffs)
                    target = settings.model_copy(
                        update={
                            "POSTGRES_DB": candidate,
                            "TARIFFS_CONFIG_PATH": str(staged_tariffs),
                        }
                    )
                    result = await BackupRestoreService(target).restore_archive(
                        archive_name,
                        restore_database=True,
                        restore_compose=False,
                        restore_extension_files=False,
                    )
                    journal["migrations_applied"] = result.database_migrations_applied
                    if reset_panel_origin:
                        journal["panel_origins_reset"] = await reset_moved_panel_origins(target)
                    candidate_engine = create_async_engine(target.DATABASE_URL, poolclass=NullPool)
                    try:
                        async with candidate_engine.connect() as reader:
                            await reader.execute(text("SET TRANSACTION READ ONLY"))
                            pid = await reader.scalar(text("SELECT pg_backend_pid()"))
                            await connection.exec_driver_sql(
                                f"ALTER DATABASE {quote(candidate)} ALLOW_CONNECTIONS false"
                            )
                            await assert_disconnected(connection, candidate, reader_pid=pid)
                            review = await review_restore(
                                current,
                                reader,
                                settings,
                                archive,
                                archive_origin=info.manifest.get("panel_origin_url"),
                                reset_panel_origin=reset_panel_origin,
                            )
                    finally:
                        await candidate_engine.dispose()
                    await assert_disconnected(connection, candidate)
                    journal["review"] = review
                    if (
                        review_only
                        or review["blocks"]
                        or (
                            (approved_review is not None or review["approval_required"])
                            and approved_review != review["review_id"]
                        )
                    ):
                        await connection.exec_driver_sql(
                            f"ALTER DATABASE {quote(original)} ALLOW_CONNECTIONS true"
                        )
                        fenced = False
                        await connection.exec_driver_sql(f"DROP DATABASE {quote(candidate)}")
                        if review_only:
                            save_state("reviewed")
                            return {**journal, "journal": str(journal_path)}
                        raise RestoreReviewRequired(
                            "Database switch blocked. Check restore review " + suffix
                        )
                    save_state("validated")
                    # Prepare the file on its destination filesystem for an atomic replace.
                    if staged_tariffs.is_file():
                        tariffs.parent.mkdir(parents=True, exist_ok=True)
                        staged_destination = tariffs.with_name(f".{tariffs.name}.{suffix}")
                        shutil.copy2(staged_tariffs, staged_destination)
                        staged_destination.replace(tariffs)
                        replaced_tariffs = True
                    await connection.commit()
                    await connection.execution_options(isolation_level="READ COMMITTED")
                    save_state("switching")
                    # Both renames commit together; there is no half-switched database name.
                    async with connection.begin():
                        await connection.exec_driver_sql(
                            f"ALTER DATABASE {quote(original)} RENAME TO {quote(previous)}"
                        )
                        await connection.exec_driver_sql(
                            f"ALTER DATABASE {quote(candidate)} RENAME TO {quote(original)}"
                        )
                        await connection.exec_driver_sql(
                            f"ALTER DATABASE {quote(original)} ALLOW_CONNECTIONS true"
                        )
                    switched = True
                    save_state("restoring_extension_files")
                    await asyncio.to_thread(
                        restore_archive_extensions,
                        archive,
                        themes_dir=Path(settings.WEBAPP_THEMES_DIR),
                    )
                    save_state("completed")
            except BaseException:
                if not switched:
                    await connection.rollback()
                    await connection.execution_options(isolation_level="AUTOCOMMIT")
                    current_oid = await connection.scalar(
                        text("SELECT oid FROM pg_database WHERE datname = :name"),
                        {"name": original},
                    )
                    if current_oid != source_oid:
                        # COMMIT may have succeeded even when its acknowledgement was lost.
                        # Never put the old tariff file over the newly promoted database.
                        save_state("recovery_required")
                        raise
                    if replaced_tariffs:
                        if had_tariffs:
                            shutil.copy2(old_tariffs, tariffs)
                        else:
                            tariffs.unlink(missing_ok=True)
                    if fenced:
                        await connection.exec_driver_sql(
                            f"ALTER DATABASE {quote(original)} ALLOW_CONNECTIONS true"
                        )
                    save_state("failed")
                else:
                    save_state("recovery_required")
                raise
            finally:
                await connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": RESTORE_LOCK}
                )
    finally:
        await source_engine.dispose()
        await engine.dispose()
    return {**journal, "journal": str(journal_path)}


async def restore(
    settings: Settings,
    archive_name: str,
    *,
    operation_id: str | None = None,
    reset_panel_origin: bool = False,
    review_only: bool = False,
    approved_review: str | None = None,
) -> dict[str, object]:
    """Stage signed packages before migrations, then restore or roll them back."""
    from bot.plugins.package_backup import prepare_package_restore
    from bot.plugins.packages import package_root

    suffix = operation_id or uuid.uuid4().hex[:16]
    if not suffix.isascii() or not suffix.isalnum() or len(suffix) > 32:
        raise ValueError("Invalid restore operation ID")
    service = BackupRestoreService(settings)
    archive_path = service.archive_path_for_name(archive_name)
    service._validate_archive_for_restore(archive_path)
    backup_dir = service.backup_dir()
    if (backup_dir / f"restore-{suffix}.json").exists():
        raise RuntimeError("Restore operation ID is already in use")
    root = package_root()
    previous_store = backup_dir / f"restore-{suffix}-plugin-store"
    installed = False
    with tempfile.TemporaryDirectory(prefix="restore-packages-", dir=backup_dir) as staging_name:
        with zipfile.ZipFile(archive_path) as archive:
            prepared = prepare_package_restore(archive, Path(staging_name))
        if prepared is not None and not review_only:
            if previous_store.exists():
                raise RuntimeError("Previous plugin store snapshot already exists")
            root.parent.mkdir(parents=True, exist_ok=True)
            if root.exists():
                root.rename(previous_store)
            try:
                prepared.rename(root)
                installed = True
            except BaseException:
                if previous_store.exists():
                    previous_store.rename(root)
                raise
        try:
            result = await _restore_database(
                settings,
                archive_name,
                suffix,
                reset_panel_origin=reset_panel_origin,
                review_only=review_only,
                approved_review=approved_review,
            )
        except BaseException:
            journal_path = backup_dir / f"restore-{suffix}.json"
            recovery_required = False
            if journal_path.exists():
                try:
                    recovery_required = (
                        json.loads(journal_path.read_text(encoding="utf-8")).get("state")
                        == "recovery_required"
                    )
                except (OSError, ValueError):
                    recovery_required = True
            if installed and not recovery_required:
                shutil.rmtree(root)
                if previous_store.exists():
                    previous_store.rename(root)
            raise
    if installed:
        result["previous_plugin_store"] = str(previous_store) if previous_store.exists() else None
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", help="Archive filename in BACKUP_DIR")
    parser.add_argument("--check", action="store_true", help="Validate archive without changes")
    parser.add_argument("--operation-id", help="Hexadecimal ID for the restore journal")
    parser.add_argument("--reset-panel-origin", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--review-only", action="store_true", help="Compare a staged database without switching"
    )
    mode.add_argument("--approved-review", help="Require this exact clean review before promoting")
    args = parser.parse_args()
    settings = get_settings()
    if args.check:
        service = BackupRestoreService(settings)
        path = service.archive_path_for_name(args.archive)
        service._validate_archive_for_restore(path)
        if not service.inspect_archive(path).has_database:
            raise ValueError("Archive does not contain a database dump")
        print("Archive integrity verified")
    else:
        print(
            json.dumps(
                asyncio.run(
                    restore(
                        settings,
                        args.archive,
                        operation_id=args.operation_id,
                        reset_panel_origin=args.reset_panel_origin,
                        review_only=args.review_only,
                        approved_review=args.approved_review,
                    )
                ),
                indent=2,
            )
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
