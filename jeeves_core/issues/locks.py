from __future__ import annotations

import errno
import json
import os
import re
import socket
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
    issue_provider_ref_from_mapping,
    issue_provider_ref_to_dict,
    normalized_issue_file,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "issue"


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        if error.errno == errno.EPERM:
            return True
        raise
    return True


@dataclass(frozen=True)
class IssueLockRecord:
    issue_id: str
    issue_file: str
    issue_title: str
    provider_ref: IssueProviderRef | None
    display_ref: str | None
    source_url: str | None
    run_id: str
    process_id: int
    hostname: str
    started_at: str
    artifact_path: str

    @property
    def display_label(self) -> str:
        return self.display_ref or self.issue_title or self.issue_file or self.issue_id


@dataclass(frozen=True)
class IssueLockOwner:
    run_id: str
    artifact_path: Path
    process_id: int
    hostname: str
    started_at: str

    @classmethod
    def for_run(cls, *, run_id: str, artifact_path: Path) -> "IssueLockOwner":
        return cls(
            run_id=run_id,
            artifact_path=artifact_path.resolve(),
            process_id=os.getpid(),
            hostname=socket.gethostname(),
            started_at=_utc_now(),
        )


@dataclass(frozen=True)
class IssueLockConflict(Exception):
    lock_path: Path
    record: IssueLockRecord | None
    reason: str
    stale_reason: str | None = None


@dataclass(frozen=True)
class IssueLockLease:
    lock_path: Path
    record: IssueLockRecord


@dataclass(frozen=True)
class InspectedIssueLock:
    lock_path: Path
    record: IssueLockRecord | None
    stale_reason: str | None
    artifact_path: Path | None


@dataclass(frozen=True)
class ActionableIssueLocksError(Exception):
    conflicts: tuple[IssueLockConflict, ...]


class IssueLockManager:
    def __init__(self, lock_dir: Path) -> None:
        self._lock_dir = lock_dir.resolve()

    @property
    def lock_dir(self) -> Path:
        return self._lock_dir

    def lock_path_for_issue(
        self,
        issue_file: Path,
        issue_title: str,
        *,
        issue_ref: IssueProviderRef | None = None,
    ) -> Path:
        digest = issue_identity_key(issue_file, issue_title, issue_ref=issue_ref)[:16]
        slug_source = issue_ref.display_ref if issue_ref is not None else issue_title
        slug = _slugify(slug_source)[:48]
        return self._lock_dir / f"{slug}-{digest}.lock.json"

    def acquire(
        self,
        *,
        issue_file: Path,
        issue_title: str,
        owner: IssueLockOwner,
        issue_ref: IssueProviderRef | None = None,
        source_url: str | None = None,
    ) -> IssueLockLease:
        self._lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.lock_path_for_issue(
            issue_file, issue_title, issue_ref=issue_ref
        )
        record = IssueLockRecord(
            issue_id=issue_identity_key(issue_file, issue_title, issue_ref=issue_ref),
            issue_file=normalized_issue_file(issue_file),
            issue_title=issue_title,
            provider_ref=issue_ref,
            display_ref=(issue_ref.display_ref if issue_ref is not None else None),
            source_url=source_url,
            run_id=owner.run_id,
            process_id=owner.process_id,
            hostname=owner.hostname,
            started_at=owner.started_at,
            artifact_path=str(owner.artifact_path.resolve()),
        )
        payload = json.dumps(self._record_payload(record), indent=2) + "\n"
        try:
            with lock_path.open("x", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            self._fsync_directory(lock_path.parent)
        except FileExistsError:
            existing = self.read(lock_path)
            if existing is not None and existing.run_id == owner.run_id:
                return IssueLockLease(lock_path=lock_path, record=existing)
            stale_reason = self.stale_reason(existing)
            raise IssueLockConflict(
                lock_path=lock_path,
                record=existing,
                reason=self._conflict_message(lock_path, existing, stale_reason),
                stale_reason=stale_reason,
            )
        return IssueLockLease(lock_path=lock_path, record=record)

    def release(self, lease: IssueLockLease) -> bool:
        current = self.read(lease.lock_path)
        if current is None or current.run_id != lease.record.run_id:
            return False
        lease.lock_path.unlink(missing_ok=True)
        self._fsync_directory(lease.lock_path.parent)
        return True

    def read(self, lock_path: Path) -> IssueLockRecord | None:
        try:
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        issue_file = payload.get("issue_file")
        issue_id = payload.get("issue_id")
        issue_title = payload.get("issue_title")
        provider_ref = issue_provider_ref_from_mapping(payload.get("provider_ref"))
        display_ref = payload.get("display_ref")
        source_url = payload.get("source_url")
        run_id = payload.get("run_id")
        process_id = payload.get("process_id")
        hostname = payload.get("hostname")
        started_at = payload.get("started_at")
        artifact_path = payload.get("artifact_path")
        if not (
            isinstance(issue_id, str)
            and bool(issue_id)
            and isinstance(issue_file, str)
            and isinstance(issue_title, str)
            and (display_ref is None or isinstance(display_ref, str))
            and (source_url is None or isinstance(source_url, str))
            and isinstance(run_id, str)
            and isinstance(process_id, int)
            and isinstance(hostname, str)
            and isinstance(started_at, str)
            and isinstance(artifact_path, str)
        ):
            return None
        return IssueLockRecord(
            issue_id=issue_id,
            issue_file=issue_file,
            issue_title=issue_title,
            provider_ref=provider_ref,
            display_ref=display_ref if isinstance(display_ref, str) else None,
            source_url=source_url if isinstance(source_url, str) else None,
            run_id=run_id,
            process_id=process_id,
            hostname=hostname,
            started_at=started_at,
            artifact_path=artifact_path,
        )

    def list_lock_paths(self) -> tuple[Path, ...]:
        if not self._lock_dir.exists():
            return ()
        return tuple(
            sorted(
                path for path in self._lock_dir.glob("*.lock.json") if path.is_file()
            )
        )

    def inspect_lock(self, lock_path: Path) -> InspectedIssueLock:
        record = self.read(lock_path)
        artifact_path = Path(record.artifact_path) if record is not None else None
        return InspectedIssueLock(
            lock_path=lock_path,
            record=record,
            stale_reason=self.stale_reason(record),
            artifact_path=artifact_path,
        )

    def inventory(self) -> tuple[InspectedIssueLock, ...]:
        return tuple(
            self.inspect_lock(lock_path) for lock_path in self.list_lock_paths()
        )

    def inspect_conflict(
        self,
        *,
        issue_file: Path,
        issue_title: str,
        owner: IssueLockOwner | None = None,
        issue_ref: IssueProviderRef | None = None,
    ) -> IssueLockConflict | None:
        lock_path = self.lock_path_for_issue(
            issue_file, issue_title, issue_ref=issue_ref
        )
        if not lock_path.exists():
            return None
        record = self.read(lock_path)
        if owner is not None and record is not None and record.run_id == owner.run_id:
            return None
        stale_reason = self.stale_reason(record)
        return IssueLockConflict(
            lock_path=lock_path,
            record=record,
            reason=self._conflict_message(lock_path, record, stale_reason),
            stale_reason=stale_reason,
        )

    def stale_reason(self, record: IssueLockRecord | None) -> str | None:
        if record is None:
            return "lock file is unreadable or invalid"
        current_hostname = socket.gethostname()
        if record.hostname == current_hostname:
            if _pid_exists(record.process_id):
                return None
            return (
                "recorded process is not running on this host; inspect the lock and "
                "remove it manually before retrying"
            )
        artifact_path = Path(record.artifact_path)
        if not artifact_path.exists():
            return (
                "recorded artifact path is missing; inspect the lock and remove it "
                "manually before retrying"
            )
        try:
            payload = json.loads(artifact_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        status = payload.get("status")
        finished_at = payload.get("finished_at")
        if status == "completed" and isinstance(finished_at, str) and finished_at:
            return (
                "recorded run already completed; inspect the lock and remove it "
                "manually before retrying"
            )
        return None

    def _conflict_message(
        self,
        lock_path: Path,
        record: IssueLockRecord | None,
        stale_reason: str | None,
    ) -> str:
        if record is None:
            owner = "unknown owner"
        else:
            owner = (
                f"{record.display_label} run {record.run_id} "
                f"pid {record.process_id} host {record.hostname} "
                f"started {record.started_at}"
            )
        message = f"issue lock exists at {lock_path} for {owner}"
        if stale_reason is not None:
            return f"{message}; possible stale lock: {stale_reason}"
        return message

    def _record_payload(self, record: IssueLockRecord) -> dict[str, object]:
        payload = asdict(record)
        if record.provider_ref is not None:
            payload["provider_ref"] = issue_provider_ref_to_dict(record.provider_ref)
        else:
            payload.pop("provider_ref", None)
        if record.display_ref is None:
            payload.pop("display_ref", None)
        if record.source_url is None:
            payload.pop("source_url", None)
        return payload

    def _fsync_directory(self, directory: Path) -> None:
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
