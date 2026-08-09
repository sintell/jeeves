from __future__ import annotations

import json
import socket
import textwrap
from pathlib import Path

import pytest

from jeeves_core.core.config import IssueSourceConfig
from jeeves_core.issues.identity import (
    IssueProviderRef,
    issue_identity_key,
    local_issue_provider_ref,
)
from jeeves_core.issues.locks import (
    ActionableIssueLocksError,
    IssueLockConflict,
    IssueLockManager,
    IssueLockOwner,
)
from jeeves_core.providers.selection import (
    find_next_issue_with_lock,
    planned_issue_snapshot,
)


def write_issue(path: Path, content: str) -> Path:
    path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return path


def make_provider_ref(
    *,
    provider_name: str,
    provider_source: str,
    native_issue_id: str,
    display_ref: str,
) -> IssueProviderRef:
    return IssueProviderRef(
        provider_name=provider_name,
        provider_source=provider_source,
        native_issue_id=native_issue_id,
        stable_key=f"{provider_source}#{native_issue_id}",
        display_ref=display_ref,
    )


def test_issue_lock_acquire_writes_expected_metadata(tmp_path: Path) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    issue_file = write_issue(tmp_path / "030-issue.md", "# Issue 30: Add locking\n")
    owner = IssueLockOwner.for_run(
        run_id="run-123",
        artifact_path=tmp_path / "run-manifest.json",
    )

    lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Add locking",
        owner=owner,
    )

    payload = json.loads(lease.lock_path.read_text(encoding="utf-8"))
    assert payload == {
        "issue_id": issue_identity_key(issue_file, "Add locking"),
        "issue_file": str(issue_file.resolve()),
        "issue_title": "Add locking",
        "run_id": "run-123",
        "process_id": owner.process_id,
        "hostname": owner.hostname,
        "started_at": owner.started_at,
        "artifact_path": str((tmp_path / "run-manifest.json").resolve()),
    }


def test_issue_lock_refuses_second_active_owner(tmp_path: Path) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    issue_file = write_issue(tmp_path / "030-issue.md", "# Issue 30: Add locking\n")
    first_owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    second_owner = IssueLockOwner.for_run(
        run_id="run-2",
        artifact_path=tmp_path / "run-2-manifest.json",
    )
    manager.acquire(issue_file=issue_file, issue_title="Add locking", owner=first_owner)

    with pytest.raises(IssueLockConflict) as error:
        manager.acquire(
            issue_file=issue_file,
            issue_title="Add locking",
            owner=second_owner,
        )

    assert error.value.record is not None
    assert error.value.record.run_id == "run-1"
    assert error.value.stale_reason is None


def test_issue_lock_writes_provider_identity_metadata_when_available(
    tmp_path: Path,
) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    issue_file = write_issue(tmp_path / "030-issue.md", "# Issue 30: Add locking\n")
    issue_ref = make_provider_ref(
        provider_name="local",
        provider_source=str(issue_file.resolve()),
        native_issue_id="# Issue 30: Add locking",
        display_ref="030-issue.md#Issue-30",
    )
    owner = IssueLockOwner.for_run(
        run_id="run-123",
        artifact_path=tmp_path / "run-manifest.json",
    )

    lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Add locking",
        owner=owner,
        issue_ref=issue_ref,
        source_url="https://example.test/issues/30",
    )

    payload = json.loads(lease.lock_path.read_text(encoding="utf-8"))
    assert payload["issue_id"] == issue_identity_key(
        issue_file,
        "Add locking",
        issue_ref=issue_ref,
    )
    assert payload["provider_ref"] == {
        "provider_name": "local",
        "provider_source": str(issue_file.resolve()),
        "native_issue_id": "# Issue 30: Add locking",
        "stable_key": f"{issue_file.resolve()}## Issue 30: Add locking",
        "display_ref": "030-issue.md#Issue-30",
    }
    assert payload["display_ref"] == "030-issue.md#Issue-30"
    assert payload["source_url"] == "https://example.test/issues/30"


@pytest.mark.parametrize(
    ("first_ref", "second_ref"),
    [
        (
            make_provider_ref(
                provider_name="github",
                provider_source="antki/jeeves",
                native_issue_id="71",
                display_ref="github:antki/jeeves#71",
            ),
            make_provider_ref(
                provider_name="github",
                provider_source="antki/jeeves",
                native_issue_id="72",
                display_ref="github:antki/jeeves#72",
            ),
        ),
        (
            make_provider_ref(
                provider_name="forgejo",
                provider_source="forge.example/antki/jeeves",
                native_issue_id="71",
                display_ref="forgejo:antki/jeeves#71",
            ),
            make_provider_ref(
                provider_name="forgejo",
                provider_source="forge.example/antki/jeeves",
                native_issue_id="72",
                display_ref="forgejo:antki/jeeves#72",
            ),
        ),
        (
            make_provider_ref(
                provider_name="jira",
                provider_source="https://jira.example.test",
                native_issue_id="OPS-71",
                display_ref="jira:OPS-71",
            ),
            make_provider_ref(
                provider_name="jira",
                provider_source="https://jira.example.test",
                native_issue_id="OPS-72",
                display_ref="jira:OPS-72",
            ),
        ),
    ],
)
def test_issue_lock_keys_provider_backed_issues_by_provider_identity(
    tmp_path: Path,
    first_ref: IssueProviderRef,
    second_ref: IssueProviderRef,
) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    issue_file = write_issue(tmp_path / "issues.md", "# Issue 30: Duplicate title\n")
    first_owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    second_owner = IssueLockOwner.for_run(
        run_id="run-2",
        artifact_path=tmp_path / "run-2-manifest.json",
    )

    first_lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Duplicate title",
        owner=first_owner,
        issue_ref=first_ref,
    )
    second_lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Duplicate title",
        owner=second_owner,
        issue_ref=second_ref,
    )

    assert first_lease.lock_path != second_lease.lock_path
    assert (
        manager.inspect_conflict(
            issue_file=issue_file,
            issue_title="Duplicate title",
            owner=second_owner,
            issue_ref=first_ref,
        )
        is not None
    )
    assert manager.release(first_lease) is True
    assert manager.release(second_lease) is True


def test_issue_lock_release_removes_owned_lock(tmp_path: Path) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    issue_file = write_issue(tmp_path / "030-issue.md", "# Issue 30: Add locking\n")
    owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-manifest.json",
    )
    lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Add locking",
        owner=owner,
    )

    assert manager.release(lease) is True
    assert not lease.lock_path.exists()


def test_issue_lock_reports_stale_metadata_without_stealing(tmp_path: Path) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    issue_file = write_issue(tmp_path / "030-issue.md", "# Issue 30: Add locking\n")
    lock_path = manager.lock_path_for_issue(issue_file, "Add locking")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps(
            {
                "issue_id": issue_identity_key(issue_file, "Add locking"),
                "issue_file": str(issue_file.resolve()),
                "issue_title": "Add locking",
                "run_id": "run-stale",
                "process_id": 999999,
                "hostname": socket.gethostname(),
                "started_at": "2026-07-26T00:00:00+00:00",
                "artifact_path": str((tmp_path / "missing-manifest.json").resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    owner = IssueLockOwner.for_run(
        run_id="run-2",
        artifact_path=tmp_path / "run-2-manifest.json",
    )

    with pytest.raises(IssueLockConflict) as error:
        manager.acquire(issue_file=issue_file, issue_title="Add locking", owner=owner)

    assert error.value.stale_reason is not None
    assert "remove it manually" in error.value.stale_reason
    assert lock_path.exists()


def test_issue_lock_inventory_lists_paths_deterministically(tmp_path: Path) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    manager.lock_dir.mkdir(parents=True, exist_ok=True)
    second = manager.lock_dir / "b-second.lock.json"
    first = manager.lock_dir / "a-first.lock.json"
    second.write_text("{}\n", encoding="utf-8")
    first.write_text("{}\n", encoding="utf-8")

    assert manager.list_lock_paths() == (first, second)


def test_issue_lock_inventory_reports_active_and_stale_same_host_records(
    tmp_path: Path,
) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    active_issue = write_issue(tmp_path / "030-active.md", "# Issue 30: Active lock\n")
    stale_issue = write_issue(tmp_path / "031-stale.md", "# Issue 31: Stale lock\n")
    owner = IssueLockOwner.for_run(
        run_id="run-active",
        artifact_path=tmp_path / "active-manifest.json",
    )
    active_lease = manager.acquire(
        issue_file=active_issue,
        issue_title="Active lock",
        owner=owner,
    )
    stale_lock_path = manager.lock_path_for_issue(stale_issue, "Stale lock")
    stale_lock_path.write_text(
        json.dumps(
            {
                "issue_id": issue_identity_key(stale_issue, "Stale lock"),
                "issue_file": str(stale_issue.resolve()),
                "issue_title": "Stale lock",
                "run_id": "run-stale",
                "process_id": 999999,
                "hostname": socket.gethostname(),
                "started_at": "2026-07-26T00:00:00+00:00",
                "artifact_path": str((tmp_path / "stale-manifest.json").resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    inventory = manager.inventory()

    assert [entry.lock_path for entry in inventory] == [
        active_lease.lock_path,
        stale_lock_path,
    ]
    assert inventory[0].record == active_lease.record
    assert inventory[0].stale_reason is None
    assert inventory[0].artifact_path == owner.artifact_path
    assert inventory[1].record is not None
    assert inventory[1].record.run_id == "run-stale"
    assert inventory[1].artifact_path == (tmp_path / "stale-manifest.json").resolve()
    assert inventory[1].stale_reason is not None
    assert "recorded process is not running on this host" in inventory[1].stale_reason
    assert stale_lock_path.exists()


def test_issue_lock_inventory_marks_invalid_lock_for_manual_action(
    tmp_path: Path,
) -> None:
    manager = IssueLockManager(tmp_path / "locks")
    manager.lock_dir.mkdir(parents=True, exist_ok=True)
    invalid_lock = manager.lock_dir / "invalid.lock.json"
    invalid_lock.write_text("{not-json}\n", encoding="utf-8")

    inventory = manager.inventory()

    assert len(inventory) == 1
    assert inventory[0].lock_path == invalid_lock
    assert inventory[0].record is None
    assert inventory[0].artifact_path is None
    assert inventory[0].stale_reason == "lock file is unreadable or invalid"


def test_issue_lock_inventory_returns_empty_when_lock_directory_missing(
    tmp_path: Path,
) -> None:
    manager = IssueLockManager(tmp_path / "missing-locks")

    assert manager.list_lock_paths() == ()
    assert manager.inventory() == ()


def test_find_next_issue_with_lock_skips_locked_issue(tmp_path: Path) -> None:
    issues_file = write_issue(
        tmp_path / "issues.md",
        """
        # Issue 30: Locked first

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] First task

        # Issue 31: Available second

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Second task
        """,
    )
    manager = IssueLockManager(tmp_path / "locks")
    first_owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    selector_owner = IssueLockOwner.for_run(
        run_id="run-2",
        artifact_path=tmp_path / "run-2-manifest.json",
    )
    manager.acquire(
        issue_file=issues_file,
        issue_title="Locked first",
        owner=first_owner,
    )

    selection = find_next_issue_with_lock(
        IssueSourceConfig(issues_file, None),
        lock_manager=manager,
        owner=selector_owner,
    )

    assert selection is not None
    assert selection.text.startswith("# Issue 31: Available second\n")
    assert selection.lock is not None
    assert selection.ref is not None
    assert selection.ref.issue_file == issues_file.resolve()
    assert selection.ref.heading == "# Issue 31: Available second"
    assert selection.ref.title == "Available second"
    assert selection.issue_ref == local_issue_provider_ref(
        issues_file, "# Issue 31: Available second"
    )


def test_find_next_issue_with_lock_refuses_when_all_actionable_issues_are_locked(
    tmp_path: Path,
) -> None:
    issues_file = write_issue(
        tmp_path / "issues.md",
        """
        # Issue 30: Locked first

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] First task
        """,
    )
    manager = IssueLockManager(tmp_path / "locks")
    first_owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    selector_owner = IssueLockOwner.for_run(
        run_id="run-2",
        artifact_path=tmp_path / "run-2-manifest.json",
    )
    manager.acquire(
        issue_file=issues_file,
        issue_title="Locked first",
        owner=first_owner,
    )

    with pytest.raises(ActionableIssueLocksError) as error:
        find_next_issue_with_lock(
            IssueSourceConfig(issues_file, None),
            lock_manager=manager,
            owner=selector_owner,
        )

    assert len(error.value.conflicts) == 1
    assert "issue lock exists" in error.value.conflicts[0].reason


def test_planned_issue_snapshot_skips_locked_issue_for_other_run(
    tmp_path: Path,
) -> None:
    issues_file = write_issue(
        tmp_path / "issues.md",
        """
        # Issue 30: Locked first

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] First task

        # Issue 31: Available second

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Second task
        """,
    )
    manager = IssueLockManager(tmp_path / "locks")
    first_owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    snapshot_owner = IssueLockOwner.for_run(
        run_id="run-2",
        artifact_path=tmp_path / "run-2-manifest.json",
    )
    manager.acquire(
        issue_file=issues_file,
        issue_title="Locked first",
        owner=first_owner,
    )

    planned = planned_issue_snapshot(
        IssueSourceConfig(issues_file, None),
        limit=2,
        lock_manager=manager,
        owner=snapshot_owner,
    )

    assert [entry.heading for entry in planned] == ["# Issue 31: Available second"]


def test_planned_issue_snapshot_keeps_issue_locked_by_same_run(tmp_path: Path) -> None:
    issues_file = write_issue(
        tmp_path / "issues.md",
        """
        # Issue 30: Resume locked issue

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] First task

        # Issue 31: Available second

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Second task
        """,
    )
    manager = IssueLockManager(tmp_path / "locks")
    owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    manager.acquire(
        issue_file=issues_file,
        issue_title="Resume locked issue",
        owner=owner,
    )

    planned = planned_issue_snapshot(
        IssueSourceConfig(issues_file, None),
        limit=2,
        lock_manager=manager,
        owner=owner,
    )

    assert [entry.heading for entry in planned] == [
        "# Issue 30: Resume locked issue",
        "# Issue 31: Available second",
    ]
    assert planned[0].ref is not None
    assert planned[0].ref.issue_file == issues_file.resolve()
    assert planned[0].ref.heading == "# Issue 30: Resume locked issue"
    assert planned[0].ref.title == "Resume locked issue"


def test_planned_issue_snapshot_refreshes_new_directory_issue_during_active_run(
    tmp_path: Path,
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    active_issue = write_issue(
        issues_dir / "030-active.md",
        """
        # Issue 30: Active task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Active task
        """,
    )
    manager = IssueLockManager(tmp_path / "locks")
    owner = IssueLockOwner.for_run(
        run_id="run-1",
        artifact_path=tmp_path / "run-1-manifest.json",
    )
    manager.acquire(
        issue_file=active_issue,
        issue_title="Active task",
        owner=owner,
    )

    initial_planned = planned_issue_snapshot(
        IssueSourceConfig(None, issues_dir),
        limit=5,
        lock_manager=manager,
        owner=owner,
    )

    assert [entry.heading for entry in initial_planned] == ["# Issue 30: Active task"]

    new_issue = write_issue(
        issues_dir / "031-new.md",
        """
        # Issue 31: New backlog task

        - **Status**: Open
        - **Acceptance criteria**:
          - [ ] Pick me without restart
        """,
    )

    refreshed_planned = planned_issue_snapshot(
        IssueSourceConfig(None, issues_dir),
        limit=5,
        lock_manager=manager,
        owner=owner,
    )
    selection = find_next_issue_with_lock(
        IssueSourceConfig(None, issues_dir),
        lock_manager=manager,
        owner=IssueLockOwner.for_run(
            run_id="run-2",
            artifact_path=tmp_path / "run-2-manifest.json",
        ),
    )

    assert [entry.heading for entry in refreshed_planned] == [
        "# Issue 30: Active task",
        "# Issue 31: New backlog task",
    ]
    assert selection is not None
    assert selection.issue_file == new_issue
    assert selection.text.startswith("# Issue 31: New backlog task\n")
    assert selection.lock is not None
    manager.release(selection.lock)
