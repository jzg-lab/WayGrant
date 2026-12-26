"""Last backup attempt on the shared volume. No path, archive name or exception text."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, ValidationError

from config.theme_packages.paths import atomic_model

logger = logging.getLogger(__name__)
STATUS_FILE = ".backup-status.json"


class BackupStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["started", "failed", "created", "delivery_failed", "archive_only"]
    attempted_at: AwareDatetime
    last_dump_at: AwareDatetime | None


def read_backup_status(folder: str) -> BackupStatus | None:
    path = Path(folder).expanduser() / STATUS_FILE
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2048:
            return None
        status = BackupStatus.model_validate_json(path.read_bytes())
        if status.attempted_at > datetime.now(UTC) or (
            status.last_dump_at and status.last_dump_at > datetime.now(UTC)
        ):
            return None
        return status
    except (OSError, ValidationError):
        return None


def write_backup_status(folder: str, status: BackupStatus) -> None:
    try:
        atomic_model(Path(folder).expanduser() / STATUS_FILE, status)
    except OSError:
        logger.warning("Backup result could not be recorded on the shared volume")
