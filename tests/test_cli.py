from __future__ import annotations

import importlib.util
import io
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import pytest

import jeeves_core.cli.main as cli_module
import jeeves_core.execution.loop as loop_module
import jeeves_core.execution.quality_gates as quality_gates_module
from jeeves_core.cli.main import (
    BackendCancellationHandle,
    MissingTuiDependencyError,
    StartupRecoveryQueue,
    TuiPlannedTaskRefresher,
    main,
    parse_args,
    run_with_tui,
    validate_config,
    validate_runtime_issue_source_support,
)
from jeeves_core.core.config import (
    BudgetConfig,
    Config,
    ForgejoIssueSourceConfig,
    GitHubIssueSourceConfig,
    IssueSourceConfig,
    JiraIssueSourceConfig,
    OpenCodeConfig,
    OpenCodeModelOverrides,
    PullRequestProviderConfig,
    RuntimeConfig,
)
from jeeves_core.core.errors import (
    FailureDetails,
    JeevesExit,
    die,
    internal_harness_error_message,
)
from jeeves_core.core.observer import (
    NO_OP_HARNESS_OBSERVER,
    HarnessEvent,
    HarnessObserver,
    emit_observer_event,
    utc_timestamp,
)
from jeeves_core.core.reports import UsageTotals
from jeeves_core.core.terminal import suppress_terminal_output
from jeeves_core.execution.agent import opencode as opencode_module
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.contexts import GitRuntimeContext
from jeeves_core.execution.loop import (
    InterruptedRunError,
    build_stage_artifact_path,
    run_iteration,
    run_loop,
)
from jeeves_core.issues.identity import IssueProviderRef, issue_identity_key
from jeeves_core.issues.locks import IssueLockManager, IssueLockOwner
from jeeves_core.issues.tracker import (
    SYNTHETIC_ACCEPTANCE_TEXT,
    AcceptanceCriterionItem,
    AcceptanceCriterionRecord,
    IssueClaimResult,
    IssueLifecycle,
    IssueLifecycleError,
    IssueSelection,
    IssueWorkContext,
    parse_issue_text,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.http import ProviderHttpError
from jeeves_core.ui.state import TuiSessionStateStore

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
JEEVES_SPEC = importlib.util.spec_from_file_location("jeeves", REPO_ROOT / "jeeves.py")
assert JEEVES_SPEC is not None
assert JEEVES_SPEC.loader is not None
jeeves = importlib.util.module_from_spec(JEEVES_SPEC)
sys.modules["jeeves"] = jeeves
JEEVES_SPEC.loader.exec_module(jeeves)


@pytest.fixture(autouse=True)
def bypass_postconditions(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    monkeypatch.setattr(
        loop_module,
        "validate_stage_postconditions",
        lambda **_kwargs: [],
    )
    yield


@pytest.fixture(autouse=True)
def isolate_cli_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Path]:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    yield tmp_path


def make_config(
    *,
    issues_file: Path | None,
    issues_dir: Path | None,
    iterations: int | None = None,
    max_issue_cycles: int = 1,
    model: str = "openai/gpt-5.4",
    debug: bool = False,
    keep_temp: bool = False,
    display_mode: str = "auto",
    dry_run: bool = False,
    dry_run_artifact_dir: Path | None = None,
    resume_manifest: Path | None = None,
    planning_enabled: bool = True,
    allow_large_no_planning: bool = False,
    publish_result: bool = False,
    budgets: BudgetConfig | None = None,
    quality_gates: tuple[str, ...] = (),
    redaction_patterns: tuple[str, ...] = (),
    model_overrides: OpenCodeModelOverrides | None = None,
) -> Config:
    return Config(
        issue_source=IssueSourceConfig(
            issues_file=issues_file,
            issues_dir=issues_dir,
            publish_result=publish_result,
        ),
        runtime=RuntimeConfig(
            iterations=iterations,
            max_issue_cycles=max_issue_cycles,
            planning_enabled=planning_enabled,
            allow_large_no_planning=allow_large_no_planning,
            debug=debug,
            keep_temp=keep_temp,
            display_mode=cast(Any, display_mode),
            dry_run=dry_run,
            dry_run_artifact_dir=dry_run_artifact_dir,
            resume_manifest=resume_manifest,
            budgets=budgets or BudgetConfig(),
            quality_gates=quality_gates,
            redaction_patterns=redaction_patterns,
        ),
        opencode=OpenCodeConfig(
            model=model,
            model_overrides=model_overrides or OpenCodeModelOverrides(),
        ),
    )


def patch_git_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    repository_root: Path,
    branch: str,
    commit: str,
) -> None:
    def current_git_repository_root(_cwd: Path | None = None) -> Path:
        del _cwd
        return repository_root

    def current_git_branch(_cwd: Path | None = None) -> str:
        del _cwd
        return branch

    def current_git_commit(_cwd: Path | None = None) -> str:
        del _cwd
        return commit

    def resolve_repository_commit(_repository_root: Path, candidate: str) -> str | None:
        del _repository_root
        return candidate

    def invoke_reader(
        reader: Callable[..., str | Path], cwd: Path | None
    ) -> str | Path:
        return reader(cwd)

    def read_current_context(cwd: Path | None = None) -> tuple[str, str]:
        return current_git_branch(cwd), current_git_commit(cwd)

    git_runtime = GitRuntimeContext(
        read_current_context=read_current_context,
        resolve_repository_commit=resolve_repository_commit,
        current_branch=current_git_branch,
        current_commit=current_git_commit,
        current_repository_root=current_git_repository_root,
        invoke_reader=invoke_reader,
    )
    monkeypatch.setattr(loop_module, "build_git_runtime", lambda: git_runtime)


def stage_attempt_dir(
    root: Path, iteration_number: int, stage_slug: str, *, attempt_number: int = 1
) -> Path:
    name = f"iteration-{iteration_number:03d}-{stage_slug}"
    if attempt_number > 1:
        name += f"-attempt-{attempt_number:02d}"
    return root / name


def stage_attempt_artifact(
    root: Path,
    iteration_number: int,
    stage_slug: str,
    file_name: str,
    *,
    attempt_number: int = 1,
) -> Path:
    return stage_attempt_dir(
        root,
        iteration_number,
        stage_slug,
        attempt_number=attempt_number,
    ) / file_name


def relative_stage_attempt_artifact(
    iteration_number: int,
    stage_slug: str,
    file_name: str,
    *,
    attempt_number: int = 1,
) -> str:
    return str(
        stage_attempt_artifact(
            Path("."),
            iteration_number,
            stage_slug,
            file_name,
            attempt_number=attempt_number,
        )
    )


@dataclass(frozen=True)
class ResumableIssueSourceConfig(IssueSourceConfig):
    completion_marker: Path | None = None
    expected_manifest_path: Path | None = None
    provider_token: str | None = None

    def resume_issue_lifecycle(self, resumed_manifest: RunManifest) -> IssueLifecycle:
        if self.expected_manifest_path is not None:
            assert resumed_manifest.path == self.expected_manifest_path

        def complete() -> None:
            if self.completion_marker is not None:
                lines = ["complete"]
                if self.provider_token is not None:
                    lines.append(self.provider_token)
                self.completion_marker.write_text(
                    "\n".join(lines) + "\n", encoding="utf-8"
                )

        return IssueLifecycle(complete=complete)


def read_manifest(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "run-manifest.json").read_text(encoding="utf-8"))


def write_provider_config(tmp_path: Path, payload: dict[str, Any]) -> Path:
    config_path = tmp_path / "jeeves.json"
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    return config_path


def interrupt_idle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        lambda **_kwargs: (_ for _ in ()).throw(InterruptedRunError()),
    )


def test_internal_harness_error_message_includes_exception_type() -> None:
    assert internal_harness_error_message(KeyError("planning")) == (
        "internal harness error: KeyError: 'planning'"
    )


def write_stale_lock(
    *,
    lock_path: Path,
    issue_file: Path,
    issue_title: str,
    run_id: str,
    artifact_path: Path,
) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps(
            {
                "issue_id": issue_identity_key(issue_file, issue_title),
                "issue_file": str(issue_file.resolve()),
                "issue_title": issue_title,
                "run_id": run_id,
                "process_id": 999999,
                "hostname": socket.gethostname(),
                "started_at": "2026-07-26T00:00:00+00:00",
                "artifact_path": str(artifact_path.resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )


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


def create_resume_manifest(
    *,
    tmp_path: Path,
    artifact_dir: Path,
    issue_file: Path,
    issue_title: str,
    command_line_inputs: list[str] | None = None,
    issue_lock: object | None = None,
    max_issue_cycles: int = 1,
) -> tuple[RunManifest, int]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=command_line_inputs or ["--issues-file", str(issue_file)],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title=issue_title,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        max_issue_cycles=max_issue_cycles,
        issue_lock=cast(Any, issue_lock),
    )
    return manifest, issue_index


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        cwd=cwd,
        text=True,
    )
    return result.stdout.strip()


def make_github_resume_config(
    *,
    resume_manifest: Path,
    token_env: str = "JEEVES_TEST_GITHUB_TOKEN",
) -> Config:
    return Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(
                repo="acme/widgets",
                eligibility_labels=("ready",),
                claim_label="jeeves/in-progress",
                done_label="jeeves/done",
                token_env=token_env,
            ),
        ),
        runtime=RuntimeConfig(
            iterations=1,
            keep_temp=True,
            resume_manifest=resume_manifest,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )


def make_jira_resume_config(
    *,
    resume_manifest: Path,
    token_env: str = "JEEVES_TEST_JIRA_TOKEN",
) -> Config:
    return Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            jira=JiraIssueSourceConfig(
                base_url="https://jira.example.com",
                jql="project = APP",
                eligibility_labels=("ready",),
                claim_label="jeeves-in-progress",
                done_label="jeeves-done",
                token_env=token_env,
            ),
        ),
        runtime=RuntimeConfig(
            iterations=1,
            keep_temp=True,
            resume_manifest=resume_manifest,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )


def create_remote_resume_manifest(
    *,
    tmp_path: Path,
    artifact_dir: Path,
    issue_ref: IssueProviderRef,
    issue_text: str,
) -> tuple[RunManifest, int, Path]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    workfile = artifact_dir / "materialized-issue.md"
    workfile.write_text(issue_text, encoding="utf-8")
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "github-main": {
                    "kind": "github",
                    "repo": "acme/widgets",
                    "eligibility_labels": ["ready"],
                }
            }
        },
    )
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--config", str(config_path), "--provider", "github-main"],
        repository_root=tmp_path,
    )
    issue_heading, issue_title = loop_module.issue_heading_title(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=workfile,
        issue_provider_type="github",
        issue_source_ref=issue_ref.display_ref,
        issue_title=issue_title,
        issue_ref=issue_ref,
        source_url=f"https://github.example/{issue_ref.display_ref}",
        issue_heading=issue_heading,
        provider_name=issue_ref.provider_name,
        provider_issue_id=issue_ref.stable_key,
        provider_issue_ref=issue_ref.display_ref,
        source_label=f"GitHub {issue_ref.display_ref}",
        workfile_path=workfile,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        acceptance_criteria_items=parse_issue_text(
            issue_text
        ).acceptance_criteria_items,
    )
    return manifest, issue_index, workfile


def test_run_manifest_keeps_previous_json_when_atomic_replace_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = RunManifest(tmp_path, cwd=tmp_path, command_line_inputs=[])
    original_manifest = read_manifest(tmp_path)
    path_type = type(tmp_path)
    original_replace = path_type.replace
    temp_paths: list[Path] = []

    def interrupting_replace(path: Path, target: Path) -> Path:
        if target == tmp_path / "run-manifest.json":
            temp_paths.append(path)
            raise KeyboardInterrupt
        return original_replace(path, target)

    monkeypatch.setattr(path_type, "replace", interrupting_replace)

    with pytest.raises(KeyboardInterrupt):
        manifest.record_completed_iterations(1)

    assert read_manifest(tmp_path) == original_manifest
    assert temp_paths
    assert all(not path.exists() for path in temp_paths)


def test_run_manifest_fsyncs_parent_directory_after_atomic_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = RunManifest(tmp_path, cwd=tmp_path, command_line_inputs=[])
    events: list[tuple[str, int | str]] = []
    path_type = type(tmp_path)
    original_replace = path_type.replace
    real_open = os.open
    real_fsync = os.fsync
    real_close = os.close

    def tracking_replace(path: Path, target: Path) -> Path:
        if target == tmp_path / "run-manifest.json":
            events.append(("replace", str(target)))
        return original_replace(path, target)

    def tracking_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
    ) -> int:
        fd = real_open(path, flags)
        path_string = os.fspath(path)
        if isinstance(path_string, str) and Path(path_string) == tmp_path:
            events.append(("open", fd))
        return fd

    def tracking_fsync(fd: int) -> None:
        events.append(("fsync", fd))
        real_fsync(fd)

    def tracking_close(fd: int) -> None:
        events.append(("close", fd))
        real_close(fd)

    monkeypatch.setattr(path_type, "replace", tracking_replace)
    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "fsync", tracking_fsync)
    monkeypatch.setattr(os, "close", tracking_close)

    manifest.record_completed_iterations(1)

    replace_index = next(
        index for index, event in enumerate(events) if event[0] == "replace"
    )
    directory_open_index = next(
        index for index, event in enumerate(events) if event[0] == "open"
    )
    directory_fd = events[directory_open_index][1]

    assert replace_index < directory_open_index
    assert ("fsync", directory_fd) in events[directory_open_index + 1 :]
    assert ("close", directory_fd) in events[directory_open_index + 1 :]


def test_run_manifest_records_single_issue_as_one_task_group(tmp_path: Path) -> None:
    issue_file = tmp_path / "131-issue.md"
    issue_file.write_text("# Issue 131: Group model\n", encoding="utf-8")
    manifest = RunManifest(tmp_path, cwd=tmp_path, command_line_inputs=[])

    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Group model",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        acceptance_criteria_items=(
            AcceptanceCriterionItem(text="Store acceptance on task", checked=False),
        ),
    )
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=tmp_path / "prompt.md",
        raw_output=tmp_path / "output.txt",
    )

    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    issue_group = cast(dict[str, Any], issue_entry["issue_group"])
    atomic_tasks = cast(list[dict[str, Any]], issue_group["atomic_tasks"])
    task_entry = atomic_tasks[0]

    assert issue_group["parent_issue_id"] == issue_entry["issue_id"]
    assert issue_group["parent_issue_title"] == "Group model"
    assert issue_group["current_atomic_task_id"] == issue_entry["issue_id"]
    assert [task["atomic_task_id"] for task in atomic_tasks] == [
        issue_entry["issue_id"]
    ]
    assert task_entry["order"] == 1
    assert task_entry["body_workfile_path"] == "131-issue.md"
    assert task_entry["acceptance_state"][0]["text"] == "Store acceptance on task"
    assert task_entry["current_issue_cycle"] == 1
    assert task_entry["max_issue_cycles"] == 1
    assert task_entry["pipeline_cursor"]["atomic_task_id"] == issue_entry["issue_id"]
    assert task_entry["stages"][0]["stage_name"] == "implementation"
    assert task_entry["commit_metadata"] == {
        "commit_hash": None,
        "commit_branch": None,
        "commit_changed_files": [],
        "commit_message": None,
        "commit_artifact_paths": {},
    }


def test_run_manifest_loads_multi_task_group_payload(tmp_path: Path) -> None:
    issue_file = tmp_path / "131-issue.md"
    issue_file.write_text("# Issue 131: Group model\n", encoding="utf-8")
    manifest = RunManifest(tmp_path, cwd=tmp_path, command_line_inputs=[])
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Group model",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    issue_entry = manifest.selected_issues[issue_index]
    issue_group = cast(dict[str, Any], issue_entry["issue_group"])
    atomic_tasks = cast(list[dict[str, Any]], issue_group["atomic_tasks"])
    second_task = dict(atomic_tasks[0])
    second_task.update(
        {
            "atomic_task_id": "task-002",
            "order": 2,
            "issue_title": "Second task",
            "body_workfile_path": "task-002.md",
            "acceptance_state": [],
            "current_issue_cycle": 2,
            "max_issue_cycles": 3,
            "pipeline_cursor": {
                "issue_id": issue_entry["issue_id"],
                "group_id": issue_group["group_id"],
                "atomic_task_id": "task-002",
                "issue_file": "task-002.md",
                "cycle_number": 2,
                "stage_name": "review",
                "status": "running",
                "attempt_number": 1,
            },
            "stages": [{"stage_name": "review"}],
            "commit_metadata": {"commit_hash": "def456"},
        }
    )
    atomic_tasks.append(second_task)
    issue_group["current_atomic_task_id"] = "task-002"
    manifest.record_completed_iterations(0)

    loaded = RunManifest.load(manifest.path)
    group_model = loaded.issue_group_model(issue_index)
    cursor = loaded.pipeline_cursor(issue_index)

    assert [task.atomic_task_id for task in group_model.atomic_tasks] == [
        issue_entry["issue_id"],
        "task-002",
    ]
    assert [task.order for task in group_model.atomic_tasks] == [1, 2]
    assert group_model.current_atomic_task_id == "task-002"
    assert group_model.atomic_tasks[1].title == "Second task"
    assert group_model.atomic_tasks[1].current_cycle == 2
    assert group_model.atomic_tasks[1].max_cycles == 3
    assert group_model.atomic_tasks[1].stage_records == ({"stage_name": "review"},)
    assert group_model.atomic_tasks[1].commit_metadata == {"commit_hash": "def456"}
    assert cursor is not None
    assert cursor.atomic_task_id == "task-002"


def test_help_output() -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "jeeves.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0
    assert "Run opencode against incomplete issues" in result.stdout
    assert "--config" in result.stdout
    assert "--provider" in result.stdout
    assert "--github-repo" not in result.stdout
    normalized_stdout = " ".join(result.stdout.split())
    assert "does not imply editing remote issue bodies" in normalized_stdout


def test_package_module_help_output() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "jeeves_core.cli", "--help"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Run opencode against incomplete issues" in result.stdout


def test_cli_module_import_does_not_require_textual() -> None:
    script = "\n".join(
        [
            "import builtins",
            "original_import = builtins.__import__",
            "def blocked_import(name, *args, **kwargs):",
            "    if name == 'textual' or name.startswith('textual.'):",
            "        raise ModuleNotFoundError(",
            "            \"No module named 'textual'\", name='textual'",
            "        )",
            "    return original_import(name, *args, **kwargs)",
            "builtins.__import__ = blocked_import",
            "import jeeves_core.cli.main",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_parse_args_supports_legacy_positional_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")

    config = parse_args(["docs/issues.md"])

    assert config.issues_file == Path("docs/issues.md")
    assert config.issues_dir is None
    assert config.iterations is None
    assert config.model == "openai/gpt-5.4"
    assert config.debug is False
    assert config.keep_temp is False
    assert config.issue_source == IssueSourceConfig(
        issues_file=Path("docs/issues.md"),
        issues_dir=None,
    )
    assert config.runtime == RuntimeConfig(
        debug=False,
        keep_temp=False,
        budgets=BudgetConfig(),
        quality_gates=(),
    )
    assert config.opencode == OpenCodeConfig(model="openai/gpt-5.4")


def test_parse_args_reads_max_issue_cycles_separately_from_iterations() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--max-issue-cycles",
            "4",
        ]
    )

    assert config.runtime.iterations is None
    assert config.runtime.max_issue_cycles == 4
    assert config.runtime.planning_enabled is True


def test_parse_args_supports_no_planning() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--no-planning",
        ]
    )

    assert config.runtime.planning_enabled is False


def test_parse_args_supports_large_no_planning_override() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--no-planning",
            "--allow-large-no-planning",
        ]
    )

    assert config.runtime.planning_enabled is False
    assert config.runtime.allow_large_no_planning is True


def test_public_config_supports_flat_constructor_without_iterations() -> None:
    config = Config(
        issues_file=Path("docs/issues.md"),
        model="test-model",
        debug=True,
        keep_temp=True,
    )

    assert config.issue_source == IssueSourceConfig(
        issues_file=Path("docs/issues.md"),
        issues_dir=None,
    )
    assert config.runtime == RuntimeConfig(
        debug=True,
        keep_temp=True,
        budgets=BudgetConfig(),
        quality_gates=(),
    )
    assert config.opencode == OpenCodeConfig(model="test-model")


def test_public_config_supports_positional_constructor_without_iterations() -> None:
    config = Config(
        Path("docs/issues.md"),
        None,
        None,
        "test-model",
        True,
        True,
    )

    assert config.issue_source == IssueSourceConfig(
        issues_file=Path("docs/issues.md"),
        issues_dir=None,
    )
    assert config.runtime == RuntimeConfig(
        debug=True,
        keep_temp=True,
        budgets=BudgetConfig(),
        quality_gates=(),
    )
    assert config.opencode == OpenCodeConfig(model="test-model")


def test_parse_args_supports_issues_file_flag_form() -> None:
    config = parse_args(["--issues-file", "docs/issues.md"])

    assert config.issues_file == Path("docs/issues.md")
    assert config.issues_dir is None
    assert config.iterations is None


def test_parse_args_supports_issues_dir_flag_form() -> None:
    config = parse_args(["--issues-dir", "docs/issues"])

    assert config.issues_file is None
    assert config.issues_dir == Path("docs/issues")
    assert config.iterations is None


def test_parse_args_supports_config_provider_form(tmp_path: Path) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "opencode": {
                "model": "openai/gpt-5.5",
                "implementation": "openai/gpt-5.4-mini",
            },
            "providers": {
                "github-main": {
                    "kind": "github",
                    "repo": "acme/widgets",
                    "eligibility_labels": ["ready", "backend"],
                    "claim_label": "custom/claim",
                    "done_label": "custom/done",
                    "publish_result": True,
                    "token_env": "ACME_GITHUB_TOKEN",
                }
            }
        },
    )

    config = parse_args(["--config", str(config_path), "--provider", "github-main"])

    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready", "backend"),
            claim_label="custom/claim",
            done_label="custom/done",
            publish_result=True,
            token_env="ACME_GITHUB_TOKEN",
        ),
    )
    assert config.opencode == OpenCodeConfig(
        model="openai/gpt-5.5",
        model_overrides=OpenCodeModelOverrides(
            implementation="openai/gpt-5.4-mini"
        ),
    )
    assert config.pull_request_provider is None


def test_parse_args_supports_independent_pull_request_provider_from_config(
    tmp_path: Path,
) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "jira-main": {
                    "kind": "jira",
                    "base_url": "https://jira.example.com",
                    "jql": "project = APP AND status = 'Ready'",
                }
            },
            "pull_request_providers": {
                "github-prs": {
                    "kind": "github",
                    "repo": "acme/widgets",
                    "base_branch": "main",
                    "token_env": "ACME_GITHUB_TOKEN",
                }
            },
        },
    )

    config = parse_args(
        [
            "--config",
            str(config_path),
            "--provider",
            "jira-main",
            "--pr-provider",
            "github-prs",
        ]
    )

    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        jira=JiraIssueSourceConfig(
            base_url="https://jira.example.com",
            jql="project = APP AND status = 'Ready'",
        ),
    )
    assert config.pull_request_provider == PullRequestProviderConfig(
        kind="github",
        repo="acme/widgets",
        base_branch="main",
        token_env="ACME_GITHUB_TOKEN",
        api_base_url="https://api.github.com",
    )


def test_parse_args_supports_forgejo_provider_from_config(tmp_path: Path) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "forgejo-main": {
                    "kind": "forgejo",
                    "base_url": "https://forgejo.example.com",
                    "repo": "acme/widgets",
                    "eligibility_labels": ["ready", "ops"],
                    "publish_result": True,
                }
            }
        },
    )

    config = parse_args(["--config", str(config_path), "--provider", "forgejo-main"])

    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        forgejo=ForgejoIssueSourceConfig(
            base_url="https://forgejo.example.com",
            repo="acme/widgets",
            eligibility_labels=("ready", "ops"),
            publish_result=True,
        ),
    )


def test_parse_args_supports_jira_provider_from_config(tmp_path: Path) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "jira-main": {
                    "kind": "jira",
                    "base_url": "https://jira.example.com",
                    "jql": "project = APP AND status = 'Ready'",
                    "eligibility_labels": ["backend", "ready"],
                    "publish_result": True,
                    "username_env": "JIRA_USER",
                    "token_env": "JIRA_SECRET",
                }
            }
        },
    )

    config = parse_args(["--config", str(config_path), "--provider", "jira-main"])

    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        jira=JiraIssueSourceConfig(
            base_url="https://jira.example.com",
            jql="project = APP AND status = 'Ready'",
            eligibility_labels=("backend", "ready"),
            publish_result=True,
            username_env="JIRA_USER",
            token_env="JIRA_SECRET",
        ),
    )


def test_parse_args_supports_local_providers_from_config(tmp_path: Path) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "file-main": {
                    "kind": "local_file",
                    "issues_file": "docs/issue.md",
                    "publish_result": True,
                },
                "dir-main": {"kind": "local_dir", "issues_dir": "docs/issues"},
            }
        },
    )

    file_config = parse_args(["--config", str(config_path), "--provider", "file-main"])
    dir_config = parse_args(["--config", str(config_path), "--provider", "dir-main"])

    assert file_config.issue_source == IssueSourceConfig(
        issues_file=(tmp_path / "docs" / "issue.md").resolve(),
        issues_dir=None,
        publish_result=True,
    )
    assert dir_config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=(tmp_path / "docs" / "issues").resolve(),
    )


def test_parse_args_supports_optional_flags_and_model() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--model",
            "test-model",
            "--debug",
            "--keep-temp",
        ]
    )

    assert config.model == "test-model"
    assert config.debug is True
    assert config.keep_temp is True
    assert config.runtime.display_mode == "auto"


def test_parse_args_supports_tui_flag() -> None:
    config = parse_args(["--issues-file", "docs/issues.md", "--tui"])

    assert config.runtime.display_mode == "tui"


def test_parse_args_supports_no_tui_flag() -> None:
    config = parse_args(["--issues-file", "docs/issues.md", "--no-tui"])

    assert config.runtime.display_mode == "plain"


def test_parse_args_rejects_conflicting_display_mode_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(
            [
                "--issues-file",
                "docs/issues.md",
                "--tui",
                "--no-tui",
            ]
        )

    assert excinfo.value.code == 2
    assert "not allowed with argument --tui" in capsys.readouterr().err


def test_runtime_config_auto_display_mode_falls_back_when_stdout_not_tty() -> None:
    runtime = RuntimeConfig(
        debug=False,
        keep_temp=False,
    )

    assert runtime.display_mode == "auto"
    assert runtime.resolved_display_mode(stdout_isatty=False) == "plain"


def test_runtime_config_auto_display_mode_can_resolve_to_tui_on_tty() -> None:
    runtime = RuntimeConfig(
        debug=False,
        keep_temp=False,
    )

    assert runtime.resolved_display_mode(stdout_isatty=True) == "tui"


def test_main_routes_display_mode_before_starting_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
    )
    routes: list[str] = []

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_plain_startup_recovery_if_needed",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)

    def fake_plain(_config: Config, **_kwargs: object) -> int:
        routes.append("plain")
        return 0

    def fake_tui(_config: Config, **_kwargs: object) -> int:
        routes.append("tui")
        return 0

    monkeypatch.setattr("jeeves_core.cli.main._run_configured_main", fake_plain)
    monkeypatch.setattr("jeeves_core.cli.main.run_with_tui", fake_tui)

    assert main(["ignored"]) == 0
    assert routes == ["plain"]


def test_main_routes_to_tui_when_display_mode_resolves_interactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
    )
    routes: list[str] = []

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_plain_startup_recovery_if_needed",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    def fake_plain(_config: Config, **_kwargs: object) -> int:
        routes.append("plain")
        return 0

    def fake_tui(_config: Config, **_kwargs: object) -> int:
        routes.append("tui")
        return 0

    monkeypatch.setattr("jeeves_core.cli.main._run_configured_main", fake_plain)
    monkeypatch.setattr("jeeves_core.cli.main.run_with_tui", fake_tui)

    assert main(["ignored"]) == 0
    assert routes == ["tui"]


def test_auto_tui_falls_back_to_plain_when_textual_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
    )
    routes: list[str] = []

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    def fake_tui(_config: Config, **_kwargs: object) -> int:
        routes.append("tui")
        raise MissingTuiDependencyError

    def fake_plain(_config: Config, **_kwargs: object) -> int:
        routes.append("plain")
        return 0

    monkeypatch.setattr("jeeves_core.cli.main.run_with_tui", fake_tui)
    monkeypatch.setattr("jeeves_core.cli.main._run_configured_main", fake_plain)
    monkeypatch.setattr(
        "jeeves_core.cli.main.auto_resume_startup_issue_locks",
        lambda *_args, **_kwargs: routes.append("recover"),
    )

    assert main(["ignored"]) == 0
    assert routes == ["tui", "recover", "plain"]
    assert (
        "jeeves: Textual is not installed; falling back to plain output"
        in capsys.readouterr().err
    )


def test_run_configured_main_refuses_large_no_planning_before_backend_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    issue_file = tmp_path / "152-large.md"
    issue_file.write_text(
        "# Issue 152: Large no-planning run\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        + "".join(f"  - [ ] Criterion {index}\n" for index in range(1, 9)),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        planning_enabled=False,
    )

    def fail_backend(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("backend must not start for blocked large --no-planning")

    monkeypatch.setattr(cli_module, "OpenCodeBackend", fail_backend)

    with pytest.raises(SystemExit) as excinfo:
        cli_module._run_configured_main(config, observer=CollectingObserver())

    assert excinfo.value.code == 1
    stderr = capsys.readouterr().err
    assert "risky_no_planning" in stderr
    assert "remove --no-planning" in stderr
    assert "--allow-large-no-planning" in stderr


def test_run_configured_main_allows_large_no_planning_with_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    issue_file = tmp_path / "152-large-override.md"
    issue_file.write_text(
        "# Issue 152: Large no-planning override\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        + "".join(f"  - [ ] Criterion {index}\n" for index in range(1, 9)),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        planning_enabled=False,
        allow_large_no_planning=True,
    )

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> Any:
            return type("Backend", (), {})()

        def __exit__(self, *_args: object) -> Literal[False]:
            return False

    monkeypatch.setattr(cli_module, "OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(cli_module, "run_loop", lambda *_args, **_kwargs: 0)

    assert cli_module._run_configured_main(config, observer=CollectingObserver()) == 0


def test_run_configured_main_allows_small_no_planning_without_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    issue_file = tmp_path / "152-small.md"
    issue_file.write_text(
        "# Issue 152: Small no-planning run\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] One small task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        planning_enabled=False,
    )

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> Any:
            return type("Backend", (), {})()

        def __exit__(self, *_args: object) -> Literal[False]:
            return False

    monkeypatch.setattr(cli_module, "OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(cli_module, "run_loop", lambda *_args, **_kwargs: 0)

    assert cli_module._run_configured_main(config, observer=CollectingObserver()) == 0
    assert "risky_no_planning" not in capsys.readouterr().err


def test_preview_large_no_planning_risk_skips_resume_runs(tmp_path: Path) -> None:
    issue_file = tmp_path / "152-resume.md"
    issue_file.write_text(
        "# Issue 152: Resume large no-planning run\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        + "".join(f"  - [ ] Criterion {index}\n" for index in range(1, 9)),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        planning_enabled=False,
        resume_manifest=tmp_path / "resume.json",
    )

    assert (
        loop_module.preview_large_no_planning_risk(
            config,
            repository_root=tmp_path,
        )
        is None
    )


def test_preview_large_no_planning_risk_skips_existing_manifest_context(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "152-startup-recovery.md"
    issue_file.write_text(
        "# Issue 152: Startup recovery large no-planning run\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        + "".join(f"  - [ ] Criterion {index}\n" for index in range(1, 9)),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        planning_enabled=False,
    )
    manifest, _issue_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "artifacts",
        issue_file=issue_file,
        issue_title="Startup recovery large no-planning run",
    )

    assert (
        loop_module.preview_large_no_planning_risk(
            config,
            repository_root=tmp_path,
            manifest=manifest,
        )
        is None
    )


def test_run_with_tui_shows_large_no_planning_risk_before_worker_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    issue_file = tmp_path / "152-tui.md"
    issue_file.write_text(
        "# Issue 152: TUI risky no-planning run\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        + "".join(f"  - [ ] Criterion {index}\n" for index in range(1, 9)),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
        planning_enabled=False,
    )
    startup_message: str | None = None

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        nonlocal startup_message
        assert state_store is not None
        startup_message = state_store.state.status_message

        def run_once(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            app.request_quit()
            assert app._exit_event.wait(timeout=5)

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_once,
        )

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        lambda *_args, **_kwargs: 0,
    )

    assert (
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=[],
        )
        == 0
    )
    assert startup_message is not None
    assert "remove --no-planning" in startup_message
    assert "--allow-large-no-planning" in startup_message


def test_main_uses_isolated_repository_root_for_startup_recovery_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text("# Issue 30: Isolated root\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
    )
    observed_roots: list[Path] = []

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)

    def fake_stale_startup_issue_locks(repository_root: Path) -> tuple[object, ...]:
        observed_roots.append(repository_root)
        if repository_root == REPO_ROOT:
            raise AssertionError("startup recovery touched real workspace root")
        return ()

    monkeypatch.setattr(
        "jeeves_core.cli.main._stale_startup_issue_locks",
        fake_stale_startup_issue_locks,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        lambda *_args, **_kwargs: 0,
    )

    assert main(["ignored"]) == 0
    assert observed_roots == [tmp_path]


def test_forced_tui_reports_missing_textual_dependency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)

    def fake_tui(_config: Config, **_kwargs: object) -> int:
        raise MissingTuiDependencyError

    monkeypatch.setattr("jeeves_core.cli.main.run_with_tui", fake_tui)

    def fail_plain(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("plain mode should not run for explicit --tui")

    monkeypatch.setattr("jeeves_core.cli.main._run_configured_main", fail_plain)

    with pytest.raises(SystemExit) as excinfo:
        main(["ignored"])

    assert excinfo.value.code == 1
    assert (
        "jeeves: missing_dependency: Textual is required for TUI mode"
        in capsys.readouterr().err
    )


def test_runtime_config_rejects_invalid_display_mode() -> None:
    with pytest.raises(ValueError, match="display_mode must be one of"):
        RuntimeConfig(
            iterations=1,
            debug=False,
            keep_temp=False,
            display_mode=cast(Any, "loud"),
        )


def test_config_rejects_invalid_display_mode() -> None:
    with pytest.raises(ValueError, match="display_mode must be one of"):
        Config(
            issues_file=Path("docs/issues.md"),
            iterations=1,
            display_mode=cast(Any, "loud"),
        )


def test_parse_args_supports_dry_run_flags() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--dry-run",
            "--dry-run-artifact-dir",
            "tmp/preview",
        ]
    )

    assert config.runtime.dry_run is True
    assert config.runtime.dry_run_artifact_dir == Path("tmp/preview")


def test_parse_args_supports_budget_flags() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--max-stage-tokens",
            "100",
            "--max-run-tokens",
            "250",
            "--max-stage-cost",
            "0.25",
            "--max-run-cost",
            "0.5",
            "--token-price-per-million",
            "3.5",
        ]
    )

    assert config.runtime.budgets == BudgetConfig(
        max_stage_tokens=100,
        max_run_tokens=250,
        max_stage_cost=0.25,
        max_run_cost=0.5,
        token_price_per_million=3.5,
    )


def test_parse_args_supports_quality_gate_flags() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--quality-gate",
            "poetry run pytest",
            "--quality-gate",
            "poetry run ruff check .",
        ]
    )

    assert config.runtime.quality_gates == (
        "poetry run pytest",
        "poetry run ruff check .",
    )


def test_parse_args_supports_quality_gates_file(tmp_path: Path) -> None:
    quality_gates_file = tmp_path / "quality-gates.txt"
    quality_gates_file.write_text(
        "# comment\npoetry run pytest\n\npoetry run mypy\n",
        encoding="utf-8",
    )

    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--quality-gates-file",
            str(quality_gates_file),
        ]
    )

    assert config.runtime.quality_gates == (
        "poetry run pytest",
        "poetry run mypy",
    )


def test_parse_args_supports_redaction_patterns() -> None:
    config = parse_args(
        [
            "--issues-file",
            "docs/issues.md",
            "--redaction-pattern",
            "TOPSECRET-[0-9]+",
            "--redaction-pattern",
            "internal-[a-z]+",
        ]
    )

    assert config.runtime.redaction_patterns == (
        "TOPSECRET-[0-9]+",
        "internal-[a-z]+",
    )


def test_parse_args_supports_resume_manifest_form(tmp_path: Path) -> None:
    issue_file = tmp_path / "docs" / "issues.md"
    issue_file.parent.mkdir()
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=["--issues-file", "docs/issues.md"],
        repository_root=tmp_path,
    )

    config = parse_args(["--resume", str(manifest.path)])

    assert config.issues_file == issue_file
    assert config.iterations is None
    assert config.runtime.resume_manifest == manifest.path


def test_parse_args_resume_rejects_legacy_positional_manifest_inputs(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "docs" / "issues.md"
    issue_file.parent.mkdir()
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=["docs/issues.md", "instructions.md", "2"],
        repository_root=tmp_path,
    )

    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--resume", str(manifest.path)])

    assert excinfo.value.code == 2


def test_parse_args_resume_replays_remote_provider_inputs(tmp_path: Path) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "github-main": {
                    "kind": "github",
                    "repo": "acme/widgets",
                    "eligibility_labels": ["ready", "backend"],
                    "token_env": "ACME_GITHUB_TOKEN",
                }
            }
        },
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--config",
            str(config_path),
            "--provider",
            "github-main",
        ],
        repository_root=tmp_path,
    )

    config = parse_args(["--resume", str(manifest.path)])

    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready", "backend"),
            token_env="ACME_GITHUB_TOKEN",
        ),
    )


def test_parse_args_resume_dry_run_replays_remote_provider_inputs(
    tmp_path: Path,
) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "jira-main": {
                    "kind": "jira",
                    "base_url": "https://jira.example.com",
                    "jql": "project = APP",
                    "eligibility_labels": ["ready"],
                }
            }
        },
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--config",
            str(config_path),
            "--provider",
            "jira-main",
        ],
        repository_root=tmp_path,
    )

    config = parse_args(["--resume", str(manifest.path), "--dry-run"])

    assert config.runtime.dry_run is True
    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        jira=JiraIssueSourceConfig(
            base_url="https://jira.example.com",
            jql="project = APP",
            eligibility_labels=("ready",),
        ),
    )


def test_parse_args_resume_uses_serialized_issue_source_when_config_file_is_gone(
    tmp_path: Path,
) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "github-main": {
                    "kind": "github",
                    "repo": "acme/widgets",
                    "eligibility_labels": ["ready", "backend"],
                    "token_env": "ACME_GITHUB_TOKEN",
                }
            }
        },
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--config",
            str(config_path),
            "--provider",
            "github-main",
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_source_config(
        IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(
                repo="acme/widgets",
                eligibility_labels=("ready", "backend"),
                token_env="ACME_GITHUB_TOKEN",
            ),
        )
    )
    manifest.record_opencode_config(
        OpenCodeConfig(
            model="openai/gpt-5.5",
            model_overrides=OpenCodeModelOverrides(review="openai/o3"),
        )
    )
    config_path.unlink()

    config = parse_args(["--resume", str(manifest.path)])

    assert config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready", "backend"),
            token_env="ACME_GITHUB_TOKEN",
        ),
    )
    assert config.opencode == OpenCodeConfig(
        model="openai/gpt-5.5",
        model_overrides=OpenCodeModelOverrides(review="openai/o3"),
    )


@pytest.mark.parametrize(
    ("command_line_inputs", "expected_issue_source"),
    [
        (
            [
                "--github-repo",
                "acme/widgets",
                "--github-label",
                "ready",
                "--github-label",
                "backend",
                "--github-token-env",
                "ACME_GITHUB_TOKEN",
            ],
            IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                github=GitHubIssueSourceConfig(
                    repo="acme/widgets",
                    eligibility_labels=("ready", "backend"),
                    token_env="ACME_GITHUB_TOKEN",
                ),
            ),
        ),
        (
            [
                "--forgejo-base-url",
                "https://forgejo.example.com",
                "--forgejo-repo",
                "acme/widgets",
                "--forgejo-label",
                "ready",
                "--forgejo-token-env",
                "ACME_FORGEJO_TOKEN",
            ],
            IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                forgejo=ForgejoIssueSourceConfig(
                    base_url="https://forgejo.example.com",
                    repo="acme/widgets",
                    eligibility_labels=("ready",),
                    token_env="ACME_FORGEJO_TOKEN",
                ),
            ),
        ),
        (
            [
                "--jira-base-url",
                "https://jira.example.com",
                "--jira-jql",
                "project = APP",
                "--jira-label",
                "ready",
                "--jira-bearer-token-env",
                "ACME_JIRA_BEARER",
            ],
            IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                jira=JiraIssueSourceConfig(
                    base_url="https://jira.example.com",
                    jql="project = APP",
                    eligibility_labels=("ready",),
                    bearer_token_env="ACME_JIRA_BEARER",
                ),
            ),
        ),
    ],
)
def test_parse_args_resume_supports_preconfig_remote_provider_flags(
    tmp_path: Path,
    command_line_inputs: list[str],
    expected_issue_source: IssueSourceConfig,
) -> None:
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=command_line_inputs,
        repository_root=tmp_path,
    )

    config = parse_args(["--resume", str(manifest.path)])

    assert config.issue_source == expected_issue_source


def test_validate_config_rejects_cost_budget_without_pricing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        budgets=BudgetConfig(max_run_cost=1.0),
    )

    monkeypatch.setattr(
        "jeeves_core.cli.main.in_git_repository", lambda cwd: cwd == Path.cwd()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert (
        "cost budgets require --token-price-per-million pricing"
        in capsys.readouterr().err
    )


def test_validate_config_accepts_github_provider_with_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setenv("GITHUB_TOKEN", "secret")

    validate_config(config)


@pytest.mark.parametrize(
    ("argv", "env_vars"),
    [
        (
            ["--config", "jeeves.json", "--provider", "forgejo-main"],
            {"FORGEJO_TOKEN": "secret"},
        ),
    ],
)
def test_main_dry_run_allows_forgejo_provider(
    argv: list[str],
    env_vars: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_provider_config(
        tmp_path,
        {
            "providers": {
                "forgejo-main": {
                    "kind": "forgejo",
                    "base_url": "https://forgejo.example.com",
                    "repo": "acme/widgets",
                }
            }
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr("jeeves_core.cli.main.print_dry_run_plan", lambda _config: None)
    for name, value in env_vars.items():
        monkeypatch.setenv(name, value)

    result = main([*argv, "--dry-run"])

    assert result == 0


@pytest.mark.parametrize(
    ("argv", "env_vars"),
    [
        (
            ["--config", "jeeves.json", "--provider", "forgejo-main"],
            {"FORGEJO_TOKEN": "secret"},
        ),
    ],
)
def test_main_allows_forgejo_provider(
    argv: list[str],
    env_vars: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_provider_config(
        tmp_path,
        {
            "providers": {
                "forgejo-main": {
                    "kind": "forgejo",
                    "base_url": "https://forgejo.example.com",
                    "repo": "acme/widgets",
                }
            }
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_plain_startup_recovery_if_needed",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        lambda *_args, **_kwargs: 0,
    )
    for name, value in env_vars.items():
        monkeypatch.setenv(name, value)

    result = main(argv)

    assert result == 0


def test_validate_config_rejects_missing_github_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert "GitHub token env is not set: GITHUB_TOKEN" in capsys.readouterr().err


def test_validate_config_rejects_missing_jira_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            jira=JiraIssueSourceConfig(
                base_url="https://jira.example.com",
                jql="project = APP",
            ),
        ),
        runtime=RuntimeConfig(),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.delenv("JIRA_EMAIL", raising=False)
    monkeypatch.delenv("JIRA_TOKEN", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert "JIRA username env is not set: JIRA_EMAIL" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--max-stage-cost", "nan"),
        ("--max-run-cost", "inf"),
        ("--token-price-per-million", "nan"),
    ],
)
def test_parse_args_rejects_non_finite_budget_floats(
    flag: str, value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args([flag, value, "docs/issues.md"])

    assert excinfo.value.code == 2
    assert "must be a positive number" in capsys.readouterr().err


def test_validate_config_rejects_non_finite_budget_floats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        budgets=BudgetConfig(token_price_per_million=float("nan")),
    )

    monkeypatch.setattr(
        "jeeves_core.cli.main.in_git_repository", lambda cwd: cwd == Path.cwd()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert (
        "token price per million must be a finite positive number"
        in capsys.readouterr().err
    )


def test_validate_config_rejects_invalid_redaction_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        redaction_patterns=("(",),
    )

    monkeypatch.setattr(
        "jeeves_core.cli.main.in_git_repository", lambda cwd: cwd == Path.cwd()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert "invalid redaction pattern:" in capsys.readouterr().err


def test_parse_args_rejects_both_issue_source_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(
            [
                "--issues-file",
                "docs/issues.md",
                "--issues-dir",
                "docs/issues",
            ]
        )

    assert excinfo.value.code == 2
    assert "configure exactly one issue source/provider" in capsys.readouterr().err


def test_parse_args_rejects_mixed_local_and_remote_provider_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(
            [
                "--issues-file",
                "docs/issues.md",
                "--config",
                "jeeves.json",
                "--provider",
                "github-main",
            ]
        )

    assert excinfo.value.code == 2
    assert "configure exactly one issue source/provider" in capsys.readouterr().err


def test_parse_args_rejects_multiple_remote_providers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(
            [
                "--config",
                "one.json",
                "--provider",
                "github-main",
                "--issues-dir",
                "docs/issues",
            ]
        )

    assert excinfo.value.code == 2
    assert "configure exactly one issue source/provider" in capsys.readouterr().err


def test_parse_args_rejects_missing_provider_pair(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--config", "jeeves.json"])

    assert excinfo.value.code == 2
    assert (
        "--config and --provider must be provided together" in capsys.readouterr().err
    )


def test_parse_args_rejects_unknown_provider_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "local-main": {
                    "kind": "local_file",
                    "issues_file": "docs/issues.md",
                }
            }
        },
    )

    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--config", str(config_path), "--provider", "missing"])

    assert excinfo.value.code == 2
    assert "unknown provider 'missing'" in capsys.readouterr().err


def test_parse_args_rejects_invalid_provider_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "jira-main": {"kind": "jira", "base_url": "https://jira.example.com"}
            }
        },
    )

    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--config", str(config_path), "--provider", "jira-main"])

    assert excinfo.value.code == 2
    assert "field 'jql' must be a non-empty string" in capsys.readouterr().err


def test_parse_args_rejects_invalid_json_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "jeeves.json"
    config_path.write_text("{not json}\n", encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--config", str(config_path), "--provider", "jira-main"])

    assert excinfo.value.code == 2
    assert "config file is not valid JSON" in capsys.readouterr().err


def test_parse_args_rejects_legacy_provider_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(["--github-repo", "acme/widgets"])

    assert excinfo.value.code == 2
    assert "unrecognized arguments: --github-repo" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["docs/issues.md", "1"],
        ["--issues-file", "docs/issues.md", "1"],
    ],
)
def test_parse_args_rejects_extra_new_run_iteration_arg(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        parse_args(argv)

    assert excinfo.value.code == 2
    assert "expected" in capsys.readouterr().err


def test_validate_config_accepts_git_repo_with_readable_issue_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    monkeypatch.setattr(
        "jeeves_core.cli.main.in_git_repository", lambda cwd: cwd == Path.cwd()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    validate_config(config)


def test_validate_config_rejects_non_git_workspace_before_opencode_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text("# Issue 1: Test\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: False)

    def fail_if_checked(_name: str) -> str:
        raise AssertionError("opencode availability checked before git preflight")

    monkeypatch.setattr("jeeves_core.cli.main.shutil.which", fail_if_checked)

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert (
        "jeeves: current working directory is not inside a git repository: ."
        in capsys.readouterr().err
    )


def test_validate_config_reports_absolute_paths_for_unreadable_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_issue_file = tmp_path / "missing-issues.md"
    config = make_config(
        issues_file=missing_issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert (
        f"jeeves: issues file is not readable: {missing_issue_file.resolve()}"
        in capsys.readouterr().err
    )


def test_validate_config_rejects_non_traversable_issues_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    original_access = os.access

    def fake_access(path: os.PathLike[str] | str, mode: int) -> bool:
        if Path(path) == issues_dir and mode == os.R_OK | os.X_OK:
            return True
        return original_access(path, mode)

    def fake_iterdir(self: Path):
        if self == issues_dir:
            raise PermissionError("permission denied")
        return original_iterdir(self)

    original_iterdir = Path.iterdir
    monkeypatch.setattr("jeeves_core.cli.main.os.access", fake_access)
    monkeypatch.setattr(Path, "iterdir", fake_iterdir)

    with pytest.raises(SystemExit) as excinfo:
        validate_config(config)

    assert excinfo.value.code == 1
    assert (
        f"jeeves: issues dir is not readable: {issues_dir.resolve()}"
        in capsys.readouterr().err
    )


def test_main_dry_run_prints_plan_without_backend_or_file_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "issues.md"
    preview_dir = tmp_path / "preview"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 31: Add dry-run planning mode",
                "",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [ ] CLI accepts `--dry-run`.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    before = {
        path.relative_to(tmp_path): path.read_text(encoding="utf-8")
        for path in tmp_path.rglob("*")
        if path.is_file()
    }

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    class FailingBackend:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("backend should not be created during dry run")

    def fail_make_temp_dir(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("temp dir should not be created during dry run")

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FailingBackend)
    monkeypatch.setattr("jeeves_core.cli.main.make_temp_dir", fail_make_temp_dir)

    result = main(
        [
            "--issues-file",
            str(issue_file),
            "--dry-run",
            "--dry-run-artifact-dir",
            str(preview_dir),
        ]
    )

    assert result == 0
    output = capsys.readouterr().out
    assert "Dry run: valid plan" in output
    assert f"Issue source: {issue_file}" in output
    assert f"Issue source ref: {issue_file}" in output
    assert "Issue title: Add dry-run planning mode" in output
    assert f"Workfile: {issue_file}" in output
    assert "Stages: implementation, quality_gates, review" in output
    assert "Iteration" not in output
    assert f"Artifact dir: {preview_dir}" in output
    assert "implementation prompt snapshot:" in output
    assert "iteration-001-implement.prompt.md" in output
    assert "review raw output:" in output
    assert "iteration-001-review.output" in output
    assert "Backend server command: opencode serve" in output
    assert "Backend implementation command: opencode run --attach" in output
    assert "<opencode-server-url>" in output
    assert not (tmp_path / "jeeves.log").exists()
    assert not (tmp_path / "run-manifest.json").exists()
    assert not preview_dir.exists()
    after = {
        path.relative_to(tmp_path): path.read_text(encoding="utf-8")
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_main_dry_run_returns_non_zero_when_normal_preflight_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_issue_file = tmp_path / "missing-issues.md"

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "--issues-file",
                str(missing_issue_file),
                "--dry-run",
            ]
        )

    assert excinfo.value.code == 1
    assert "jeeves: issues file is not readable:" in capsys.readouterr().err


def test_build_dry_run_plan_uses_issue_work_context_workfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_issue_file = tmp_path / "remote-source.md"
    workfile_path = tmp_path / "artifacts" / "issue-workfiles" / "issue-091.md"
    config = make_config(
        issues_file=source_issue_file,
        issues_dir=None,
        dry_run=True,
        dry_run_artifact_dir=tmp_path / "artifacts",
    )
    issue_text = "# Issue 91: Remote task\n- **Status**: Open\n"
    work_context = IssueWorkContext(
        workfile_path=workfile_path,
        provider_ref="github:octo/repo#91",
        source_display_label="GitHub octo/repo#91",
        selected_issue_text=(
            issue_text
            + "- **Acceptance criteria**:\n"
            + f"  - [ ] {SYNTHETIC_ACCEPTANCE_TEXT}\n"
        ),
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.find_next_issue_for_planning",
        lambda *_args, **_kwargs: IssueSelection(
            issue_file=source_issue_file,
            text=issue_text,
            work_context=work_context,
        ),
    )

    plan = cli_module.build_dry_run_plan(config)

    assert plan is not None
    assert plan.issue_file == workfile_path
    assert plan.issue_title == "Remote task"
    assert plan.issue_source_ref == "GitHub octo/repo#91"
    assert plan.workfile_path == workfile_path


@pytest.mark.parametrize(
    ("issue_source", "source_ref", "provider_description"),
    [
        (
            IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                github=GitHubIssueSourceConfig(repo="acme/widgets"),
            ),
            "acme/widgets#91",
            "GitHub repo acme/widgets",
        ),
        (
            IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                forgejo=ForgejoIssueSourceConfig(
                    base_url="https://forgejo.example.com",
                    repo="acme/widgets",
                ),
            ),
            "forgejo.example.com/acme/widgets#91",
            "Forgejo repo acme/widgets at https://forgejo.example.com",
        ),
        (
            IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                jira=JiraIssueSourceConfig(
                    base_url="https://jira.example.com",
                    jql="project = APP",
                ),
            ),
            "APP-91",
            "JIRA query at https://jira.example.com",
        ),
    ],
)
def test_build_dry_run_plan_for_remote_provider_surfaces_metadata_without_claiming(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issue_source: IssueSourceConfig,
    source_ref: str,
    provider_description: str,
) -> None:
    artifact_dir = tmp_path / "artifacts"
    workfile_path = artifact_dir / "issue-workfiles" / "remote-91.md"
    claim_calls = 0
    config = Config(
        issue_source=issue_source,
        runtime=RuntimeConfig(
            dry_run=True,
            dry_run_artifact_dir=artifact_dir,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    def forbidden_claim() -> IssueClaimResult:
        nonlocal claim_calls
        claim_calls += 1
        return IssueClaimResult(status="claimed")

    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.find_next_issue_for_planning",
        lambda *_args, **_kwargs: IssueSelection(
            issue_file=tmp_path / "remote-source.md",
            text="# Issue 91: Remote provider task\n- **Status**: Open\n",
            work_context=IssueWorkContext(
                source_display_ref=source_ref,
                editable_workfile=workfile_path,
                workfile_path=workfile_path,
                provider_ref="remote:91",
                source_display_label=f"Source {source_ref}",
                selected_issue_text=(
                    "# Issue 91: Remote provider task\n"
                    "- **Status**: Open\n"
                    "- **Acceptance criteria**:\n"
                    f"  - [ ] {SYNTHETIC_ACCEPTANCE_TEXT}\n"
                ),
            ),
            lifecycle=IssueLifecycle(claim=forbidden_claim),
        ),
    )

    plan = cli_module.build_dry_run_plan(config)

    assert plan is not None
    assert plan.issue_title == "Remote provider task"
    assert plan.issue_source_ref == source_ref
    assert plan.provider_description == provider_description
    assert plan.workfile_path == workfile_path
    assert claim_calls == 0


def test_main_dry_run_reports_no_actionable_issue_without_waiting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text(
        "# Issue 73: Waiting only\n"
        "- **Status**: Closed\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Nothing actionable\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    result = main(["--issues-file", str(issue_file), "--dry-run"])

    assert result == 0
    assert capsys.readouterr().out.strip() == (
        f"jeeves: no actionable issue currently available in {issue_file}"
    )


def test_main_dry_run_skips_locked_issue_like_live_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 30: Locked first",
                "",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [ ] First task",
                "",
                "# Issue 31: Available second",
                "",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [ ] Second task",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    manager.acquire(
        issue_file=issue_file,
        issue_title="Locked first",
        owner=IssueLockOwner.for_run(
            run_id="run-1",
            artifact_path=tmp_path / "run-1-manifest.json",
        ),
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    result = main(
        [
            "--issues-file",
            str(issue_file),
            "--dry-run",
        ]
    )

    assert result == 0
    captured = capsys.readouterr()
    output = captured.out
    assert f"Issue source: {issue_file}" in output
    assert f"Issue source ref: {issue_file}" in output
    assert "Issue title: Available second" in output
    assert f"Workfile: {issue_file}" in output
    assert captured.err == ""


def test_main_dry_run_reports_issue_locked_when_all_actionable_issues_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 30: Locked first",
                "",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [ ] First task",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    manager.acquire(
        issue_file=issue_file,
        issue_title="Locked first",
        owner=IssueLockOwner.for_run(
            run_id="run-1",
            artifact_path=tmp_path / "run-1-manifest.json",
        ),
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "--issues-file",
                str(issue_file),
                "--dry-run",
            ]
        )

    assert excinfo.value.code == 1
    assert "jeeves: issue_locked:" in capsys.readouterr().err


def test_main_dry_run_stale_lock_audit_fails_before_planning_or_runtime_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "issues.md"
    artifact_path = tmp_path / ".jeeves" / "runs" / "stale-run" / "run-manifest.json"
    issue_file.write_text(
        "# Issue 30: Audit stale locks\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    stale_lock = manager.lock_path_for_issue(issue_file, "Audit stale locks")
    stale_lock.parent.mkdir(parents=True, exist_ok=True)
    stale_lock.write_text(
        json.dumps(
            {
                "issue_id": issue_identity_key(issue_file, "Audit stale locks"),
                "issue_file": str(issue_file.resolve()),
                "issue_title": "Audit stale locks",
                "run_id": "run-stale",
                "process_id": 999999,
                "hostname": socket.gethostname(),
                "started_at": "2026-07-26T00:00:00+00:00",
                "artifact_path": str(artifact_path.resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def fail_print_dry_run_plan(_config: Config) -> None:
        raise AssertionError("dry-run planning should not start before startup audit")

    def fail_make_temp_dir(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("temp dir should not be created before startup audit")

    class FailingBackend:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("backend should not start before startup audit")

    observer = CollectingObserver()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.print_dry_run_plan", fail_print_dry_run_plan
    )
    monkeypatch.setattr("jeeves_core.cli.main.make_temp_dir", fail_make_temp_dir)
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FailingBackend)

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "--issues-file",
                str(issue_file),
                "--dry-run",
            ],
            observer=observer,
        )

    assert excinfo.value.code == 1
    output = capsys.readouterr().err
    assert (
        "jeeves: issue_locked: startup stale lock audit found actionable locks:"
        in output
    )
    assert ".jeeves-locks/" in output
    assert "run run-stale" in output
    assert 'issue "Audit stale locks"' in output
    assert "pid 999999" in output
    assert f"host {socket.gethostname()}" in output
    assert "started 2026-07-26T00:00:00+00:00" in output
    assert artifact_path.name in output
    assert "recorded artifact path is missing" in output
    assert observer.events and [event.event_type for event in observer.events] == [
        "failure",
        "session_finished",
    ]
    assert observer.events[0].failure_category == "issue_locked"
    assert not (tmp_path / "jeeves.log").exists()
    assert not (tmp_path / "run-manifest.json").exists()


def test_main_dry_run_invalid_lock_audit_reports_manual_action_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "issues.md"
    issue_file.write_text(
        "# Issue 30: Audit invalid locks\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    invalid_lock = tmp_path / ".jeeves-locks" / "invalid.lock.json"
    invalid_lock.parent.mkdir(parents=True, exist_ok=True)
    invalid_lock.write_text("{not-json}\n", encoding="utf-8")

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "--issues-file",
                str(issue_file),
                "--dry-run",
            ]
        )

    assert excinfo.value.code == 1
    output = capsys.readouterr().err
    assert str(invalid_lock.resolve()) in output
    assert "lock file is unreadable or invalid" in output
    assert "repair or remove it manually before retrying" in output


def test_main_resume_dry_run_skips_broad_startup_lock_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "# Issue 24: Resume past stale locks\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    invalid_lock = tmp_path / ".jeeves-locks" / "invalid.lock.json"
    invalid_lock.parent.mkdir(parents=True, exist_ok=True)
    invalid_lock.write_text("{not-json}\n", encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Resume past stale locks",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda _cwd=None: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda _cwd=None: "abc123"
    )

    result = main(["--resume", str(manifest.path), "--dry-run"])

    assert result == 0
    output = capsys.readouterr().out
    assert f"Issue source ref: {issue_file}" in output
    assert "Issue title: Resume past stale locks" in output


def test_main_resume_dry_run_plans_recorded_issue_and_resume_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "024-issue.md"
    issue_text = (
        "# Issue 24: Add resumable runs\n"
        "\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Resume the recorded issue\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: issue-24-resume",
                    "Changed files: def456",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
        canonical_commit="def456",
    )
    manifest.record_issue_state(issue_index, "implementation_done")

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda _cwd=None: "issue-24-resume",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda _cwd=None: "def456"
    )

    result = main(["--resume", str(manifest.path), "--dry-run"])

    assert result == 0
    output = capsys.readouterr().out
    assert f"Issue source ref: {issue_file}" in output
    assert "Issue title: Add resumable runs" in output
    assert "Resume iteration: 1" in output
    assert "Resume stage: quality_gates" in output
    assert "Stages: quality_gates, review" in output


def test_validate_resume_plan_restarts_implementation_after_quality_gate_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda _cwd=None: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda _cwd=None: "def456"
    )

    def fake_run_quality_gate(
        *,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        stdout_path.write_text("gate stdout\n", encoding="utf-8")
        stderr_path.write_text("gate stderr\n", encoding="utf-8")
        return 1, 0.1

    monkeypatch.setattr(
        quality_gates_module, "run_quality_gate_command", fake_run_quality_gate
    )
    issue_file = tmp_path / "027-issue.md"
    issue_text = "# Issue 27: Add harness-owned quality gates\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        max_issue_cycles=2,
        quality_gates=("poetry run pytest",),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    manifest.record_quality_gate_config(commands=config.runtime.quality_gates)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add harness-owned quality gates",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        max_issue_cycles=2,
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add harness-owned quality gates",
                    "Branch: issue-27-quality-gates",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
        canonical_commit="def456",
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    with LogWriter(tmp_path / "jeeves.log") as log:
        quality_gates_module.run_quality_gates(
            config=config,
            log=log,
            tmp_dir=tmp_path,
            iteration_number=1,
            issue_title="Add harness-owned quality gates",
            manifest=manifest,
            issue_index=issue_index,
        )
    manifest.record_issue_state(issue_index, "quality_gates_done")
    manifest.advance_issue_cycle(issue_index)

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "quality_gates_done"
    assert plan.start_stage_index == 0
    assert manifest.issue_current_cycle(issue_index) == 2


def test_main_plain_startup_auto_resumes_stale_lock_with_recorded_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "070-issue.md"
    issue_file.write_text(
        "# Issue 70: Recover stale lock\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees"
    manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / ".jeeves" / "runs" / "recovery-one",
        issue_file=issue_file,
        issue_title="Recover stale lock",
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--model",
            "openai/gpt-5.5",
            "--max-stage-tokens",
            "11",
            "--max-run-tokens",
            "22",
            "--quality-gate",
            "poetry run pytest",
            "--redaction-pattern",
            "secret.*",
            "--worktree-dir",
            str(worktree_dir),
            "--cleanup-worktree",
        ],
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(issue_file, "Recover stale lock"),
        issue_file=issue_file,
        issue_title="Recover stale lock",
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )
    calls: list[tuple[Config, list[str] | None]] = []

    def fake_run_configured_main(
        config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del observer, cancellation_handle
        calls.append((config, command_line_inputs))
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    result = main(["--issues-file", str(issue_file)])

    assert result == 0
    assert len(calls) == 2
    resumed_config, resumed_inputs = calls[0]
    assert resumed_inputs == ["--resume", str(manifest.path)]
    assert resumed_config.runtime.resume_manifest == manifest.path
    assert resumed_config.opencode.model == "openai/gpt-5.5"
    assert resumed_config.runtime.budgets.max_stage_tokens == 11
    assert resumed_config.runtime.budgets.max_run_tokens == 22
    assert resumed_config.runtime.quality_gates == ("poetry run pytest",)
    assert resumed_config.runtime.redaction_patterns == ("secret.*",)
    assert resumed_config.runtime.worktree.root_dir == worktree_dir
    assert resumed_config.runtime.worktree.cleanup is True
    plain_config, plain_inputs = calls[1]
    assert plain_inputs == [
        "--issues-file",
        str(issue_file),
    ]
    assert plain_config.runtime.resume_manifest is None


def test_main_plain_startup_missing_manifest_stale_lock_reports_cleanup_without_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "070-missing-manifest.md"
    missing_manifest = (
        tmp_path / ".jeeves" / "runs" / "missing-run" / "run-manifest.json"
    )
    issue_file.write_text(
        "# Issue 70: Missing manifest cleanup\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    lock_path = manager.lock_path_for_issue(issue_file, "Missing manifest cleanup")
    write_stale_lock(
        lock_path=lock_path,
        issue_file=issue_file,
        issue_title="Missing manifest cleanup",
        run_id="run-missing",
        artifact_path=missing_manifest,
    )
    load_calls: list[Path] = []

    def fake_load_resume_manifest(path: Path) -> RunManifest:
        load_calls.append(path)
        raise AssertionError(
            "missing-manifest startup lock must not call load_resume_manifest"
        )

    def fail_run_configured_main(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("backend should not start before missing-manifest audit")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.load_resume_manifest", fake_load_resume_manifest
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main", fail_run_configured_main
    )

    with pytest.raises(SystemExit) as excinfo:
        main(["--issues-file", str(issue_file)])

    assert excinfo.value.code == 1
    assert load_calls == []
    output = capsys.readouterr().err
    assert "jeeves: issue_locked:" in output
    assert ".jeeves-locks/" in output
    assert lock_path.name in output
    assert 'issue "Missing manifest cleanup"' in output
    assert "run run-missing" in output
    assert "pid 999999" in output
    assert f"host {socket.gethostname()}" in output
    assert "started 2026-07-26T00:00:00+00:00" in output
    assert missing_manifest.parent.name in output
    assert missing_manifest.name in output
    assert "recorded artifact path is missing" in output
    assert "resume_manifest_not_found" not in output


def test_provider_backed_startup_lock_audit_prints_provider_ref_and_workfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / ".jeeves" / "github-issues" / "acme" / "widgets" / "95.md"
    issue_file.parent.mkdir(parents=True, exist_ok=True)
    issue_file.write_text(
        "# Issue acme/widgets#95: Provider stale lock\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="95",
        display_ref="acme/widgets#95",
    )
    owner = IssueLockOwner.for_run(
        run_id="run-provider-stale",
        artifact_path=tmp_path / "missing-provider" / "run-manifest.json",
    )
    lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Provider stale lock",
        owner=owner,
        issue_ref=issue_ref,
    )
    payload = json.loads(lease.lock_path.read_text(encoding="utf-8"))
    payload["process_id"] = 999999
    lease.lock_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit):
        main(["--issues-file", str(issue_file)])

    output = capsys.readouterr().err
    assert 'issue "acme/widgets#95"' in output
    assert "workfile .jeeves/github-issues/acme/widgets/95.md" in output


def test_auto_resume_startup_runs_forgejo_provider_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue_file = tmp_path / "070-issue.md"
    issue_file.write_text(
        "# Issue 70: Recover remote stale lock\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "forgejo-main": {
                    "kind": "forgejo",
                    "base_url": "https://forgejo.example.com",
                    "repo": "acme/widgets",
                }
            }
        },
    )
    manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "recovery-remote",
        issue_file=issue_file,
        issue_title="Recover remote stale lock",
        command_line_inputs=[
            "--config",
            str(config_path),
            "--provider",
            "forgejo-main",
        ],
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(issue_file, "Recover remote stale lock"),
        issue_file=issue_file,
        issue_title="Recover remote stale lock",
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    runs: list[tuple[Config, list[str]]] = []

    def fake_run_configured_main(
        config: Config,
        *,
        observer: HarnessObserver,
        command_line_inputs: list[str],
        cancellation_handle: BackendCancellationHandle | None = None,
    ) -> int:
        del observer, cancellation_handle
        runs.append((config, command_line_inputs))
        return 0

    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    cli_module.auto_resume_startup_issue_locks(
        tmp_path,
        observer=CollectingObserver(),
    )

    assert len(runs) == 1
    resumed_config, resumed_inputs = runs[0]
    assert resumed_config.issue_source.forgejo == ForgejoIssueSourceConfig(
        base_url="https://forgejo.example.com",
        repo="acme/widgets",
    )
    assert resumed_inputs == ["--resume", str(manifest.path)]


def test_main_plain_startup_auto_resumes_multiple_stale_locks_in_lock_path_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alpha_issue = tmp_path / "070-alpha.md"
    beta_issue = tmp_path / "070-beta.md"
    alpha_issue.write_text(
        "# Issue 70: Alpha recover\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    beta_issue.write_text(
        "# Issue 70: Beta recover\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    alpha_manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "alpha-run",
        issue_file=alpha_issue,
        issue_title="Alpha recover",
    )
    beta_manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "beta-run",
        issue_file=beta_issue,
        issue_title="Beta recover",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    alpha_lock = manager.lock_path_for_issue(alpha_issue, "Alpha recover")
    beta_lock = manager.lock_path_for_issue(beta_issue, "Beta recover")
    write_stale_lock(
        lock_path=beta_lock,
        issue_file=beta_issue,
        issue_title="Beta recover",
        run_id=beta_manifest.run_id,
        artifact_path=beta_manifest.path,
    )
    write_stale_lock(
        lock_path=alpha_lock,
        issue_file=alpha_issue,
        issue_title="Alpha recover",
        run_id=alpha_manifest.run_id,
        artifact_path=alpha_manifest.path,
    )
    resumed_paths: list[Path] = []

    def fake_run_configured_main(
        config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del config, observer, cancellation_handle
        assert command_line_inputs is not None
        resumed_paths.append(Path(command_line_inputs[1]))
        return 0

    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    cli_module.auto_resume_startup_issue_locks(tmp_path, observer=CollectingObserver())

    expected = [alpha_manifest.path, beta_manifest.path]
    if str(beta_lock) < str(alpha_lock):
        expected = [beta_manifest.path, alpha_manifest.path]
    assert resumed_paths == expected


def test_main_plain_startup_mixed_queue_stops_before_any_resume_when_manifest_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    recoverable_issue = tmp_path / "070-recoverable.md"
    missing_issue = tmp_path / "070-missing.md"
    recoverable_issue.write_text(
        "# Issue 70: Recoverable stale lock\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    missing_issue.write_text(
        "# Issue 70: Missing stale lock\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    recoverable_manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "recoverable-run",
        issue_file=recoverable_issue,
        issue_title="Recoverable stale lock",
    )
    missing_manifest = tmp_path / "missing-run" / "run-manifest.json"
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(
            recoverable_issue, "Recoverable stale lock"
        ),
        issue_file=recoverable_issue,
        issue_title="Recoverable stale lock",
        run_id=recoverable_manifest.run_id,
        artifact_path=recoverable_manifest.path,
    )
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(missing_issue, "Missing stale lock"),
        issue_file=missing_issue,
        issue_title="Missing stale lock",
        run_id="run-missing",
        artifact_path=missing_manifest,
    )
    resumed_inputs: list[list[str]] = []

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del observer, cancellation_handle
        if command_line_inputs is not None:
            resumed_inputs.append(command_line_inputs)
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(SystemExit) as excinfo:
        main(["--issues-file", str(recoverable_issue)])

    assert excinfo.value.code == 1
    assert resumed_inputs == []
    output = capsys.readouterr().err
    assert "jeeves: issue_locked:" in output
    assert 'issue "Missing stale lock"' in output
    assert missing_manifest.parent.name in output
    assert missing_manifest.name in output


def test_main_plain_startup_skips_active_lock_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "070-issue.md"
    issue_file.write_text(
        "# Issue 70: Active lock no-op\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    owner = IssueLockOwner.for_run(
        run_id="run-active",
        artifact_path=tmp_path / "active-manifest.json",
    )
    manager.acquire(
        issue_file=issue_file,
        issue_title="Active lock no-op",
        owner=owner,
    )
    calls: list[Config] = []

    def fake_run_configured_main(
        config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        calls.append(config)
        return 0

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    result = main(["--issues-file", str(issue_file)])

    assert result == 0
    assert len(calls) == 1
    assert calls[0].runtime.resume_manifest is None


def test_main_plain_startup_refuses_completed_stale_manifest_before_backend_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first_issue = tmp_path / "070-completed.md"
    second_issue = tmp_path / "070-later.md"
    first_issue.write_text(
        "# Issue 70: Completed stale run\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    second_issue.write_text(
        "# Issue 70: Later stale run\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    first_manifest, first_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "completed-run",
        issue_file=first_issue,
        issue_title="Completed stale run",
    )
    first_manifest.record_issue_state(first_index, "review_done")
    second_manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "later-run",
        issue_file=second_issue,
        issue_title="Later stale run",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    first_lock = manager.lock_path_for_issue(first_issue, "Completed stale run")
    second_lock = manager.lock_path_for_issue(second_issue, "Later stale run")
    write_stale_lock(
        lock_path=first_lock,
        issue_file=first_issue,
        issue_title="Completed stale run",
        run_id=first_manifest.run_id,
        artifact_path=first_manifest.path,
    )
    write_stale_lock(
        lock_path=second_lock,
        issue_file=second_issue,
        issue_title="Later stale run",
        run_id=second_manifest.run_id,
        artifact_path=second_manifest.path,
    )

    class FailingBackend:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError(
                "backend should not start before unsafe recovery fails"
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FailingBackend)

    with pytest.raises(SystemExit) as excinfo:
        main(["--issues-file", str(first_issue)])

    assert excinfo.value.code == 1
    assert (
        "jeeves: resume_not_needed: manifest already reached completed review state"
        in capsys.readouterr().err
    )
    assert second_lock.exists()


def test_main_plain_startup_classifies_invalid_stored_resume_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "070-invalid-args.md"
    issue_file.write_text(
        "# Issue 70: Invalid stored args\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "invalid-args-run",
        issue_file=issue_file,
        issue_title="Invalid stored args",
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--max-stage-tokens",
            "nope",
        ],
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(issue_file, "Invalid stored args"),
        issue_file=issue_file,
        issue_title="Invalid stored args",
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )

    class FailingBackend:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError(
                "backend should not start when stored args are invalid"
            )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FailingBackend)

    with pytest.raises(SystemExit) as excinfo:
        main(["--issues-file", str(issue_file)])

    assert excinfo.value.code == 1
    error_output = capsys.readouterr().err
    assert "resume_manifest_invalid" in error_output
    assert "stored resume arguments are invalid" in error_output
    assert "argument --max-stage-tokens: must be a positive integer" in error_output
    assert "usage:" not in error_output


def test_startup_recovery_uses_serialized_issue_source_when_config_file_is_gone(
    tmp_path: Path,
) -> None:
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="99",
        display_ref="acme/widgets#99",
    )
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#99: Provider startup recovery",
            "",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Recover provider config from manifest payload",
            "",
        ]
    )
    manifest, _issue_index, workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "provider-startup-run",
        issue_ref=issue_ref,
        issue_text=issue_text,
    )
    manifest.record_issue_source_config(
        IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(
                repo="acme/widgets",
                eligibility_labels=("ready",),
            ),
        )
    )
    config_path = tmp_path / "jeeves.json"
    config_path.unlink()
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(workfile, "Provider startup recovery"),
        issue_file=workfile,
        issue_title="Provider startup recovery",
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )

    recovery_queue = cli_module._load_startup_recovery_queue(
        cli_module._stale_startup_issue_locks(tmp_path)
    )

    assert len(recovery_queue.recoveries) == 1
    assert recovery_queue.recoveries[0].config.issue_source == IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        github=GitHubIssueSourceConfig(
            repo="acme/widgets",
            eligibility_labels=("ready",),
        ),
    )


def test_validate_resume_plan_refuses_dirty_worktree(tmp_path: Path) -> None:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Jeeves Tests")
    git(tmp_path, "config", "user.email", "jeeves@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "README.md").write_text("# repo\n", encoding="utf-8")
    issue_file = tmp_path / "070-issue.md"
    issue_file.write_text(
        "# Issue 70: Resume clean tree\n- **Status**: Open\n",
        encoding="utf-8",
    )
    git(tmp_path, "add", "README.md", issue_file.name)
    git(tmp_path, "commit", "-m", "seed")
    head_commit = git(tmp_path, "rev-parse", "HEAD")

    artifact_dir = tmp_path / "resume-artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--resume", str(artifact_dir / "run-manifest.json")],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Resume clean tree",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=head_commit,
        base_branch="main",
        base_commit=head_commit,
    )
    (tmp_path / "README.md").write_text("# dirty\n", encoding="utf-8")
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(
            iterations=1,
            keep_temp=True,
            resume_manifest=manifest.path,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    with pytest.raises(JeevesExit) as excinfo:
        loop_module.validate_resume_plan(config, manifest)

    assert excinfo.value.details.classification == "dirty_worktree"
    assert " M README.md" in excinfo.value.details.message


def test_auto_resume_startup_refuses_dirty_worktree(tmp_path: Path) -> None:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Jeeves Tests")
    git(tmp_path, "config", "user.email", "jeeves@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "README.md").write_text("# repo\n", encoding="utf-8")
    issue_file = tmp_path / "071-issue.md"
    issue_file.write_text(
        "# Issue 71: Startup clean tree\n- **Status**: Open\n",
        encoding="utf-8",
    )
    git(tmp_path, "add", "README.md", issue_file.name)
    git(tmp_path, "commit", "-m", "seed")
    manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "startup-run",
        issue_file=issue_file,
        issue_title="Startup clean tree",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(issue_file, "Startup clean tree"),
        issue_file=issue_file,
        issue_title="Startup clean tree",
        run_id=manifest.run_id,
        artifact_path=manifest.path,
    )
    (tmp_path / "README.md").write_text("# dirty\n", encoding="utf-8")

    def fake_run_configured_main(config: Config, **kwargs: object) -> None:
        del kwargs
        resumed_manifest = cli_module.load_resume_manifest(manifest.path)
        loop_module.validate_resume_plan(config, resumed_manifest)

    original = cli_module._run_configured_main
    cli_module._run_configured_main = cast(Any, fake_run_configured_main)
    try:
        with pytest.raises(JeevesExit) as excinfo:
            cli_module.auto_resume_startup_issue_locks(
                tmp_path, observer=CollectingObserver()
            )
    finally:
        cli_module._run_configured_main = original

    assert excinfo.value.details.classification == "dirty_worktree"
    assert " M README.md" in excinfo.value.details.message


def test_validate_resume_plan_allows_owned_issue_file_dirty_for_review_follow_up(
    tmp_path: Path,
) -> None:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Jeeves Tests")
    git(tmp_path, "config", "user.email", "jeeves@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "README.md").write_text("# repo\n", encoding="utf-8")
    issue_file = tmp_path / "072-issue.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 72: Resume follow up cycle",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [x] Original task",
                "  - [ ] [Review note] Follow up in another cycle",
                "",
            ]
        ),
        encoding="utf-8",
    )
    git(tmp_path, "add", "README.md", issue_file.name)
    git(tmp_path, "commit", "-m", "seed")
    head_commit = git(tmp_path, "rev-parse", "HEAD")

    artifact_dir = tmp_path.parent / f"{tmp_path.name}-resume-follow-up-artifacts"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--resume", str(artifact_dir / "run-manifest.json")],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_file.read_text(encoding="utf-8"))
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Resume follow up cycle",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=head_commit,
        base_branch="main",
        base_commit=head_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
        max_issue_cycles=3,
    )
    prompt_path = artifact_dir / "iteration-001-implement.prompt.md"
    output_path = artifact_dir / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
                implementation_report_text(
                    "Resume follow up cycle",
                    branch="main",
                    changed_files=issue_file.name,
                )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
        canonical_commit=head_commit,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = artifact_dir / "iteration-001-review.prompt.md"
    review_output_path = artifact_dir / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume follow up cycle", base_commit=head_commit)
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.selected_issues[issue_index]["implementation_branch"] = "main"
    manifest.selected_issues[issue_index]["implementation_commit"] = head_commit
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )

    issue_file.write_text(
        issue_file.read_text(encoding="utf-8")
        + "- **Results**: Review queued follow-up cycle.\n",
        encoding="utf-8",
    )
    review_issue_snapshot = artifact_dir / "review-issue_workfile.md"
    review_issue_snapshot.write_text(
        issue_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    manifest.record_stage_artifact(
        issue_index,
        stage_name="review",
        artifact_name="issue_workfile",
        artifact_path=review_issue_snapshot,
    )
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(
            iterations=1,
            keep_temp=True,
            resume_manifest=manifest.path,
            max_issue_cycles=3,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert plan.post_review_action == "advance_cycle"
    assert plan.start_stage_index == loop_module.stage_index_by_name("implementation")


def test_validate_resume_plan_refuses_manual_issue_file_dirty_for_review_follow_up(
    tmp_path: Path,
) -> None:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Jeeves Tests")
    git(tmp_path, "config", "user.email", "jeeves@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "README.md").write_text("# repo\n", encoding="utf-8")
    issue_file = tmp_path / "073-issue.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 73: Resume follow up cycle manual edit",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [x] Original task",
                "  - [ ] [Review note] Follow up in another cycle",
                "",
            ]
        ),
        encoding="utf-8",
    )
    git(tmp_path, "add", "README.md", issue_file.name)
    git(tmp_path, "commit", "-m", "seed")
    head_commit = git(tmp_path, "rev-parse", "HEAD")

    artifact_dir = (
        tmp_path.parent / f"{tmp_path.name}-resume-follow-up-manual-artifacts"
    )
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--resume", str(artifact_dir / "run-manifest.json")],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_file.read_text(encoding="utf-8"))
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Resume follow up cycle manual edit",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit=head_commit,
        base_branch="main",
        base_commit=head_commit,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
        max_issue_cycles=3,
    )
    implementation_prompt_path = artifact_dir / "iteration-001-implement.prompt.md"
    implementation_output_path = artifact_dir / "iteration-001-implement.output"
    implementation_prompt_path.write_text("prompt", encoding="utf-8")
    implementation_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt_path,
        raw_output=implementation_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
                implementation_report_text(
                    "Resume follow up cycle manual edit",
                    branch="main",
                    changed_files=issue_file.name,
                )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    prompt_path = artifact_dir / "iteration-001-review.prompt.md"
    output_path = artifact_dir / "iteration-001-review.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text(
                "Resume follow up cycle manual edit",
                base_commit=head_commit,
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.selected_issues[issue_index]["implementation_branch"] = "main"
    manifest.selected_issues[issue_index]["implementation_commit"] = head_commit
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )

    issue_file.write_text(
        issue_file.read_text(encoding="utf-8")
        + "- **Results**: Review queued follow-up cycle.\n",
        encoding="utf-8",
    )
    review_issue_snapshot = artifact_dir / "review-issue_workfile.md"
    review_issue_snapshot.write_text(
        issue_file.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    manifest.record_stage_artifact(
        issue_index,
        stage_name="review",
        artifact_name="issue_workfile",
        artifact_path=review_issue_snapshot,
    )
    issue_file.write_text(
        issue_file.read_text(encoding="utf-8") + "Manual note outside harness.\n",
        encoding="utf-8",
    )
    config = Config(
        issue_source=IssueSourceConfig(issues_file=issue_file, issues_dir=None),
        runtime=RuntimeConfig(
            iterations=1,
            keep_temp=True,
            resume_manifest=manifest.path,
            max_issue_cycles=3,
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    with pytest.raises(JeevesExit) as excinfo:
        loop_module.validate_resume_plan(config, manifest)

    assert excinfo.value.details.classification == "unexpected_worktree_changes"
    assert issue_file.name in excinfo.value.details.message


def test_auto_resume_startup_releases_lock_after_completed_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda _cwd=None: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda _cwd=None: "abc123"
    )
    issue_file = tmp_path / "070-issue.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 70: Release recovery lock",
                "",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [ ] Complete resumed recovery",
                "",
            ]
        ),
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    placeholder_manifest_path = tmp_path / "release-run" / "run-manifest.json"
    placeholder_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    owner = IssueLockOwner.for_run(
        run_id="placeholder",
        artifact_path=placeholder_manifest_path,
    )
    lease = manager.acquire(
        issue_file=issue_file,
        issue_title="Release recovery lock",
        owner=owner,
    )
    manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "release-run",
        issue_file=issue_file,
        issue_title="Release recovery lock",
        issue_lock=lease,
    )
    stale_payload = json.loads(lease.lock_path.read_text(encoding="utf-8"))
    stale_payload["run_id"] = manifest.run_id
    stale_payload["process_id"] = 999999
    stale_payload["artifact_path"] = str(manifest.path)
    lease.lock_path.write_text(
        json.dumps(stale_payload, indent=2) + "\n",
        encoding="utf-8",
    )

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.observer = NO_OP_HARNESS_OBSERVER
            self._backend = FakeBackend(
                [],
                reports=[
                    "\n".join(
                        [
                            "Implemented issue: Release recovery lock",
                            "Branch: main",
                            "Changed files: abc123",
                            "Quality gates: none",
                            "Assumptions: none",
                            "Follow-up: none",
                        ]
                    ),
                    "\n".join(
                        [
                            "Reviewed issue: Release recovery lock",
                            "Base commit: abc123",
                            "Findings: none",
                            "Review notes: none",
                        ]
                    ),
                ],
                on_run=lambda: mark_first_acceptance_completed(issue_file),
            )

        def __enter__(self) -> FakeBackend:
            return self._backend

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_with_lock",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        lambda **_kwargs: (_ for _ in ()).throw(InterruptedRunError()),
    )

    with pytest.raises(InterruptedRunError):
        cli_module.auto_resume_startup_issue_locks(
            tmp_path, observer=CollectingObserver()
        )

    assert not lease.lock_path.exists()


def test_main_tui_startup_defers_stale_recovery_to_run_with_tui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "071-issue.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    called: list[str] = []

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.audit_startup_issue_locks",
        lambda *_args, **_kwargs: called.append("audit"),
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.auto_resume_startup_issue_locks",
        lambda *_args, **_kwargs: called.append("plain"),
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.run_with_tui",
        lambda *_args, **_kwargs: 0,
    )

    assert main(["ignored"]) == 0
    assert called == []


def test_run_with_tui_auto_recovers_startup_queue_and_prehydrates_first_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    alpha_issue = tmp_path / "071-alpha.md"
    beta_issue = tmp_path / "071-beta.md"
    alpha_issue.write_text(
        "# Issue 71: Alpha recover\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    beta_issue.write_text(
        "# Issue 71: Beta recover\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    alpha_manifest, alpha_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "alpha-run",
        issue_file=alpha_issue,
        issue_title="Alpha recover",
    )
    beta_manifest, beta_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "beta-run",
        issue_file=beta_issue,
        issue_title="Beta recover",
    )
    alpha_selected_issues = cast(
        list[dict[str, Any]], alpha_manifest.data["selected_issues"]
    )
    beta_selected_issues = cast(
        list[dict[str, Any]], beta_manifest.data["selected_issues"]
    )
    alpha_selected_issues[alpha_index]["issue_heading"] = "# Issue 71: Alpha recover"
    alpha_selected_issues[alpha_index]["acceptance_criteria_items"] = [
        {"text": "Recover alpha", "checked": False}
    ]
    beta_selected_issues[beta_index]["issue_heading"] = "# Issue 71: Beta recover"
    beta_selected_issues[beta_index]["acceptance_criteria_items"] = [
        {"text": "Recover beta", "checked": False}
    ]
    alpha_manifest.path.write_text(
        json.dumps(alpha_manifest.data, indent=2) + "\n",
        encoding="utf-8",
    )
    beta_manifest.path.write_text(
        json.dumps(beta_manifest.data, indent=2) + "\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(alpha_issue, "Alpha recover"),
        issue_file=alpha_issue,
        issue_title="Alpha recover",
        run_id=alpha_manifest.run_id,
        artifact_path=alpha_manifest.path,
    )
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(beta_issue, "Beta recover"),
        issue_file=beta_issue,
        issue_title="Beta recover",
        run_id=beta_manifest.run_id,
        artifact_path=beta_manifest.path,
    )
    config = make_config(
        issues_file=alpha_issue,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    observer = CollectingObserver()
    finished = threading.Event()
    captured_store: TuiSessionStateStore | None = None
    pre_mount_snapshot: dict[str, object] = {}
    resumed_paths: list[Path] = []

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        nonlocal captured_store
        assert state_store is not None
        captured_store = state_store
        pre_mount_snapshot["titles"] = [
            task.issue_title for task in state_store.state.tasks
        ]
        pre_mount_snapshot["heading"] = state_store.state.tasks[0].issue_heading
        pre_mount_snapshot["status"] = state_store.state.tasks[0].status

        def run_until_finished(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert finished.wait(timeout=5)
            app.request_quit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_until_finished,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del _config, cancellation_handle
        assert command_line_inputs is not None
        if command_line_inputs[:1] == ["--resume"]:
            manifest_path = Path(command_line_inputs[1])
            resumed_paths.append(manifest_path)
            manifest = (
                alpha_manifest
                if manifest_path == alpha_manifest.path
                else beta_manifest
            )
            issue_file = (
                alpha_issue if manifest_path == alpha_manifest.path else beta_issue
            )
            issue_title = (
                "Alpha recover"
                if manifest_path == alpha_manifest.path
                else "Beta recover"
            )
            issue_heading = (
                "# Issue 71: Alpha recover"
                if manifest_path == alpha_manifest.path
                else "# Issue 71: Beta recover"
            )
            cast(Any, observer).on_event(
                HarnessEvent(
                    event_type="issue_selected",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=1,
                    issue_file=issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    status="selected",
                    artifact_paths=(manifest.path,),
                )
            )
            cast(Any, observer).on_event(
                HarnessEvent(
                    event_type="backend_text",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    message=f"Recovering {issue_title}",
                )
            )
            cast(Any, observer).on_event(
                HarnessEvent(
                    event_type="issue_state_changed",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=1,
                    issue_file=issue_file,
                    issue_title=issue_title,
                    issue_heading=issue_heading,
                    status="review_done",
                )
            )
            cast(Any, observer).on_event(
                HarnessEvent(
                    event_type="session_finished",
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    status="completed",
                )
            )
            return 0
        finished.set()
        return 0

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    assert run_with_tui(config, observer=observer, command_line_inputs=["ignored"]) == 0
    assert pre_mount_snapshot == {
        "titles": ["Alpha recover"],
        "heading": "# Issue 71: Alpha recover",
        "status": "in_progress",
    }
    assert resumed_paths == [alpha_manifest.path, beta_manifest.path]
    assert captured_store is not None
    assert [task.issue_title for task in captured_store.state.tasks] == [
        "Alpha recover",
        "Beta recover",
    ]
    assert [task.status for task in captured_store.state.tasks] == [
        "completed",
        "completed",
    ]
    assert len(captured_store.state.tasks) == 2
    assert [event.event_type for event in observer.events].count("backend_text") == 2
    assert [event.event_type for event in observer.events].count(
        "session_finished"
    ) == 2


def test_run_with_tui_prehydrates_provider_backed_startup_recovery_from_workfile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="99",
        display_ref="acme/widgets#99",
    )
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#99: Provider startup recovery",
            "",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Hydrate provider-backed recovery",
            "",
        ]
    )
    manifest, issue_index, workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "provider-tui-run",
        issue_ref=issue_ref,
        issue_text=issue_text,
    )
    selected_issue = cast(list[dict[str, Any]], manifest.data["selected_issues"])[
        issue_index
    ]
    selected_issue["acceptance_criteria_items"] = [
        {"text": "Hydrate provider-backed recovery", "checked": False}
    ]
    manifest.path.write_text(
        json.dumps(manifest.data, indent=2) + "\n",
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    owner = IssueLockOwner.for_run(run_id=manifest.run_id, artifact_path=manifest.path)
    lease = manager.acquire(
        issue_file=workfile,
        issue_title="Provider startup recovery",
        owner=owner,
        issue_ref=issue_ref,
    )
    payload = json.loads(lease.lock_path.read_text(encoding="utf-8"))
    payload["process_id"] = 999999
    lease.lock_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    config = make_config(
        issues_file=workfile,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    finished = threading.Event()
    snapshot: dict[str, object] = {}

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        assert state_store is not None
        snapshot["issue_file"] = state_store.state.tasks[0].issue_file
        snapshot["provider_issue_ref"] = state_store.state.tasks[0].provider_issue_ref
        snapshot["workfile_path"] = state_store.state.tasks[0].workfile_path

        def run_until_finished(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert finished.wait(timeout=5)
            app.request_quit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_until_finished,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del _config, command_line_inputs, cancellation_handle
        cast(Any, observer).on_event(
            HarnessEvent(
                event_type="session_finished",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                status="completed",
            )
        )
        finished.set()
        return 0

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    assert (
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )
        == 0
    )
    assert snapshot["issue_file"] == workfile
    assert snapshot["provider_issue_ref"] == "acme/widgets#99"
    assert snapshot["workfile_path"] == workfile


def test_run_with_tui_prehydrates_startup_recovery_from_structured_acceptance_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="100",
        display_ref="acme/widgets#100",
    )
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#100: Structured startup recovery",
            "",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Workfile text should not win on recovery",
            "",
        ]
    )
    manifest, issue_index, workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "provider-structured-tui-run",
        issue_ref=issue_ref,
        issue_text=issue_text,
    )
    selected_issue = cast(list[dict[str, Any]], manifest.data["selected_issues"])[
        issue_index
    ]
    selected_issue["acceptance_criteria_items"] = []
    selected_issue["acceptance_state"] = [
        {
            "id": "ac-0001",
            "text": "Persisted recovery item",
            "checked": True,
            "kind": "implementation",
            "origin": "provider_materialized",
            "state": "active",
        },
        {
            "id": "ac-0002",
            "text": "Dropped recovery item",
            "checked": False,
            "kind": "review_note",
            "origin": "model_update",
            "state": "dropped",
        },
    ]
    manifest.path.write_text(
        json.dumps(manifest.data, indent=2) + "\n",
        encoding="utf-8",
    )
    workfile.write_text(
        issue_text.replace(
            "Workfile text should not win on recovery", "Changed local workfile text"
        ),
        encoding="utf-8",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    owner = IssueLockOwner.for_run(run_id=manifest.run_id, artifact_path=manifest.path)
    lease = manager.acquire(
        issue_file=workfile,
        issue_title="Structured startup recovery",
        owner=owner,
        issue_ref=issue_ref,
    )
    payload = json.loads(lease.lock_path.read_text(encoding="utf-8"))
    payload["process_id"] = 999999
    lease.lock_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    config = make_config(
        issues_file=workfile,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    finished = threading.Event()
    snapshot: dict[str, object] = {}

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        assert state_store is not None
        snapshot["acceptance"] = state_store.state.tasks[0].acceptance_criteria_items

        def run_until_finished(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert finished.wait(timeout=5)
            app.request_quit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_until_finished,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del _config, command_line_inputs, cancellation_handle
        cast(Any, observer).on_event(
            HarnessEvent(
                event_type="session_finished",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                status="completed",
            )
        )
        finished.set()
        return 0

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    assert (
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )
        == 0
    )
    assert snapshot["acceptance"] == (
        AcceptanceCriterionItem(text="Persisted recovery item", checked=True),
    )


def test_validate_runtime_issue_source_support_allows_forgejo_provider(
    tmp_path: Path,
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            forgejo=ForgejoIssueSourceConfig(
                base_url="https://forgejo.example.com",
                repo="acme/widgets",
            ),
        ),
        runtime=RuntimeConfig(display_mode="tui"),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )

    validate_runtime_issue_source_support(config)


def test_run_with_tui_missing_manifest_stale_lock_audits_before_backend_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_file = tmp_path / "071-missing-manifest.md"
    issue_file.write_text(
        "# Issue 71: TUI missing manifest cleanup\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    missing_manifest = tmp_path / "missing-tui-run" / "run-manifest.json"
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    write_stale_lock(
        lock_path=manager.lock_path_for_issue(
            issue_file, "TUI missing manifest cleanup"
        ),
        issue_file=issue_file,
        issue_title="TUI missing manifest cleanup",
        run_id="run-missing-tui",
        artifact_path=missing_manifest,
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    load_calls: list[Path] = []

    def fake_load_resume_manifest(path: Path) -> RunManifest:
        load_calls.append(path)
        raise AssertionError("TUI startup must not load a missing recovery manifest")

    def fail_build_harness_app(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("TUI app should not start before missing-manifest audit")

    monkeypatch.setattr(
        "jeeves_core.cli.main.load_resume_manifest", fake_load_resume_manifest
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fail_build_harness_app
    )

    with pytest.raises(SystemExit) as excinfo:
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )

    assert excinfo.value.code == 1
    assert load_calls == []
    output = capsys.readouterr().err
    assert "jeeves: issue_locked:" in output
    assert 'issue "TUI missing manifest cleanup"' in output
    assert missing_manifest.parent.name in output
    assert missing_manifest.name in output
    assert "resume_manifest_not_found" not in output


def test_run_with_tui_quit_cancels_only_active_startup_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    alpha_issue = tmp_path / "071-alpha.md"
    beta_issue = tmp_path / "071-beta.md"
    alpha_issue.write_text(
        "# Issue 71: Alpha recover\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    beta_issue.write_text(
        "# Issue 71: Beta recover\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    alpha_manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "alpha-run",
        issue_file=alpha_issue,
        issue_title="Alpha recover",
    )
    beta_manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "beta-run",
        issue_file=beta_issue,
        issue_title="Beta recover",
    )
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    first_lock = manager.lock_path_for_issue(alpha_issue, "Alpha recover")
    second_lock = manager.lock_path_for_issue(beta_issue, "Beta recover")
    write_stale_lock(
        lock_path=first_lock,
        issue_file=alpha_issue,
        issue_title="Alpha recover",
        run_id=alpha_manifest.run_id,
        artifact_path=alpha_manifest.path,
    )
    write_stale_lock(
        lock_path=second_lock,
        issue_file=beta_issue,
        issue_title="Beta recover",
        run_id=beta_manifest.run_id,
        artifact_path=beta_manifest.path,
    )
    config = make_config(
        issues_file=alpha_issue,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    recovery_started = threading.Event()
    resumed_paths: list[Path] = []

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_and_quit(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert recovery_started.wait(timeout=5)
            app.request_quit()
            assert app._exit_event.wait(timeout=5)

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_and_quit,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del _config, observer
        assert command_line_inputs is not None
        assert cancellation_handle is not None
        if command_line_inputs[:1] != ["--resume"]:
            raise AssertionError("normal run should not start after quit")
        resumed_paths.append(Path(command_line_inputs[1]))
        recovery_started.set()
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        raise InterruptedRunError(teardown_caused=True)

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(InterruptedRunError):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )

    assert resumed_paths == [alpha_manifest.path]
    assert first_lock.exists()
    assert second_lock.exists()


def test_main_resume_dry_run_keeps_selected_worktree_resume_side_effect_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_dir.mkdir(parents=True)
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )

    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda _cwd=None: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda _cwd=None: "abc123"
    )

    result = main(["--resume", str(manifest.path), "--dry-run"])

    assert result == 0
    output = capsys.readouterr().out
    assert f"Issue source ref: {issue_file}" in output
    assert f"Workfile: {worktree_issue_file}" in output
    assert "Resume stage: implementation" in output
    assert "Stages: implementation, quality_gates, review" in output
    assert not worktree_issue_file.exists()


class FakeBackend:
    def __init__(
        self,
        requests: list[AgentRequest],
        reports: list[str],
        on_run: Callable[[], None] | None = None,
    ) -> None:
        self._requests = requests
        self._reports = reports
        self._on_run = on_run

    def run(self, request: AgentRequest) -> AgentResult:
        self._requests.append(request)
        if self._on_run is not None:
            self._on_run()
        return AgentResult(
            returncode=0,
            report=self._reports.pop(0),
            usage=UsageTotals(total_tokens=3),
            elapsed_seconds=0.25,
        )


def implementation_report_text(
    title: str,
    *,
    branch: str = "issue-109-cycles",
    changed_files: str = "docs/issues/example.md",
) -> str:
    return "\n".join(
        [
            f"Implemented issue: {title}",
            f"Branch: {branch}",
            f"Changed files: {changed_files}",
            "Quality gates: none",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )


def review_report_text(title: str, *, base_commit: str = "abc123") -> str:
    return "\n".join(
        [
            f"Reviewed issue: {title}",
            f"Base commit: {base_commit}",
            "Findings: none",
            "Review notes: none",
        ]
    )


def mark_first_acceptance_completed(issue_file: Path) -> None:
    issue_text = issue_file.read_text(encoding="utf-8")
    if "- [ ]" in issue_text:
        updated_text = issue_text.replace("- [ ]", "- [x]", 1)
    elif "- [x]" in issue_text or "- [X]" in issue_text:
        updated_text = issue_text
    else:
        separator = "" if issue_text.endswith("\n\n") else "\n"
        if not issue_text.endswith("\n"):
            issue_text += "\n"
        updated_text = (
            issue_text
            + separator
            + "- **Acceptance criteria**:\n"
            + "  - [x] Synthetic completion for test\n"
        )
    issue_file.write_text(updated_text, encoding="utf-8")


def add_open_review_note(issue_file: Path, text: str) -> None:
    issue_text = issue_file.read_text(encoding="utf-8")
    if text in issue_text:
        return
    marker = "- **Acceptance criteria**:\n"
    if marker in issue_text:
        updated_text = issue_text.replace(
            marker,
            marker + f"  - [ ] [Review note] {text}\n",
            1,
        )
    else:
        if not issue_text.endswith("\n"):
            issue_text += "\n"
        updated_text = issue_text + marker + f"  - [ ] [Review note] {text}\n"
    issue_file.write_text(updated_text, encoding="utf-8")


def test_run_iteration_fails_acceptance_preflight_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "issue-153"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "153-issue.md"
    issue_text = (
        "# Issue 153: Acceptance preflight\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Reconcile harness acceptance state\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
    )
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Acceptance preflight",
                    "Branch: issue-153",
                    "Changed files: docs/issues/"
                    "153-add-acceptance-completion-preflight-before-review.md",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(JeevesExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.details.classification == (
        "acceptance_state_incomplete_before_review"
    )
    assert len(requests) == 1
    assert requests[0].output_file.name == "iteration-001-implement.output"
    assert "acceptance_list/acceptance_summary" in excinfo.value.details.message
    assert "review" not in [request.output_file.name for request in requests]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Acceptance preflight blocked review" in log_text
    assert "review_running" not in log_text


def test_run_iteration_stops_acceptance_mcp_runtime_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "issue-106"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "106-success.md"
    issue_file.write_text(
        "# Issue 106: Success path\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Keep runtime alive through review\n",
        encoding="utf-8",
    )
    backend = FakeBackend(
        [],
        [
            implementation_report_text("Success path", branch="issue-106"),
            review_report_text("Success path"),
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    runtime_events: list[tuple[str, int]] = []

    @contextmanager
    def fake_runtime(manifest: RunManifest, issue_index: int) -> Iterator[object]:
        assert manifest.issue_acceptance_records(issue_index)
        runtime_events.append(("start", issue_index))
        try:
            yield object()
        finally:
            runtime_events.append(("stop", issue_index))

    monkeypatch.setattr(loop_module, "start_acceptance_mcp_runtime", fake_runtime)
    artifact_dir = tmp_path / "artifacts-success"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )

    with LogWriter(tmp_path / "success.log") as log:
        assert run_iteration(
            make_config(issues_file=issue_file, issues_dir=None),
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_file.read_text(encoding="utf-8"),
            manifest=manifest,
        )

    assert runtime_events == [("start", 0), ("stop", 0)]


def test_run_iteration_stops_acceptance_mcp_runtime_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "issue-106"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "106-failure.md"
    issue_file.write_text(
        "# Issue 106: Failure path\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Stop runtime on backend failure\n",
        encoding="utf-8",
    )
    runtime_events: list[tuple[str, int]] = []

    class FailingBackend:
        def run(self, _request: AgentRequest) -> AgentResult:
            raise RuntimeError("boom")

    @contextmanager
    def fake_runtime(_manifest: RunManifest, issue_index: int) -> Iterator[object]:
        runtime_events.append(("start", issue_index))
        try:
            yield object()
        finally:
            runtime_events.append(("stop", issue_index))

    monkeypatch.setattr(loop_module, "start_acceptance_mcp_runtime", fake_runtime)
    artifact_dir = tmp_path / "artifacts-failure"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )

    with LogWriter(tmp_path / "failure.log") as log, pytest.raises(RuntimeError):
        run_iteration(
            make_config(issues_file=issue_file, issues_dir=None),
            log,
            tmp_path,
            FailingBackend(),
            1,
            issue_file,
            issue_file.read_text(encoding="utf-8"),
            manifest=manifest,
        )

    assert runtime_events == [("start", 0), ("stop", 0)]


def test_run_iteration_stops_acceptance_mcp_runtime_after_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "issue-106"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "106-cancel.md"
    issue_file.write_text(
        "# Issue 106: Cancel path\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Stop runtime on cancellation\n",
        encoding="utf-8",
    )
    runtime_events: list[tuple[str, int]] = []

    class InterruptingBackend:
        def run(self, _request: AgentRequest) -> AgentResult:
            raise KeyboardInterrupt

    @contextmanager
    def fake_runtime(_manifest: RunManifest, issue_index: int) -> Iterator[object]:
        runtime_events.append(("start", issue_index))
        try:
            yield object()
        finally:
            runtime_events.append(("stop", issue_index))

    monkeypatch.setattr(loop_module, "start_acceptance_mcp_runtime", fake_runtime)
    artifact_dir = tmp_path / "artifacts-cancel"
    artifact_dir.mkdir()
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )

    with LogWriter(tmp_path / "cancel.log") as log, pytest.raises(InterruptedRunError):
        run_iteration(
            make_config(issues_file=issue_file, issues_dir=None),
            log,
            tmp_path,
            InterruptingBackend(),
            1,
            issue_file,
            issue_file.read_text(encoding="utf-8"),
            manifest=manifest,
        )

    assert runtime_events == [("start", 0), ("stop", 0)]


class CollectingObserver:
    def __init__(self) -> None:
        self.events: list[HarnessEvent] = []

    def on_event(self, event: HarnessEvent) -> None:
        self.events.append(event)


class FakeTuiApp:
    def __init__(
        self,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
        run_callback: Callable[[FakeTuiApp], None] | None = None,
    ) -> None:
        self._on_mount_callback = on_mount_callback
        self._on_quit_requested = on_quit_requested
        self._run_callback = run_callback
        self._exit_event = threading.Event()

    def call_from_thread(self, callback: Callable[..., None], *args: object) -> None:
        callback(*args)

    def exit(self) -> None:
        self._exit_event.set()

    def request_quit(self) -> None:
        if self._on_quit_requested is not None:
            self._on_quit_requested()
        self.exit()

    def run(self) -> None:
        if self._run_callback is not None:
            self._run_callback(self)
            return
        if self._on_mount_callback is not None:
            self._on_mount_callback(self)
        assert self._exit_event.wait(timeout=5)


class BlockingCallFromThreadFakeTuiApp(FakeTuiApp):
    def __init__(
        self,
        *,
        on_mount_callback: (
            Callable[[BlockingCallFromThreadFakeTuiApp], None] | None
        ) = None,
        on_quit_requested: Callable[[], None] | None = None,
        run_callback: Callable[[BlockingCallFromThreadFakeTuiApp], None] | None = None,
    ) -> None:
        super().__init__(
            on_mount_callback=cast(Any, on_mount_callback),
            on_quit_requested=on_quit_requested,
            run_callback=cast(Any, run_callback),
        )
        self.callback_entered = threading.Event()
        self.callback_completed = threading.Event()

    def call_from_thread(self, callback: Callable[..., None], *args: object) -> None:
        self.callback_entered.set()
        assert self._exit_event.wait(timeout=5)
        callback(*args)
        self.callback_completed.set()


def test_tui_planned_task_refresher_updates_for_added_edited_and_removed_files(
    tmp_path: Path,
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    first_issue = issues_dir / "053-first.md"
    second_issue = issues_dir / "054-second.md"
    observer = CollectingObserver()
    state_store = TuiSessionStateStore()

    first_issue.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Problem**: Initial body\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=3,
        display_mode="tui",
    )
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=state_store,
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    second_issue.write_text(
        "# Issue 54: Second\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Second task\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is True
    assert [task.issue_title for task in observer.events[-1].planned_tasks] == [
        "First",
        "Second",
    ]

    second_issue.write_text(
        "# Issue 54: Second\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Second task\n"
        "  - [ ] Follow-up\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is True
    second_entry = observer.events[-1].planned_tasks[1]
    assert second_entry.acceptance_completed == 1
    assert second_entry.acceptance_total == 2

    second_issue.unlink()

    assert refresher.poll_once() is True
    assert [task.issue_title for task in observer.events[-1].planned_tasks] == ["First"]


def test_tui_planned_task_refresher_emits_all_actionable_tasks(
    tmp_path: Path,
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    observer = CollectingObserver()

    for number, title in (
        (53, "First"),
        (54, "Second"),
        (55, "Third"),
        (56, "Fourth"),
    ):
        (issues_dir / f"{number:03d}-{title.lower()}.md").write_text(
            f"# Issue {number}: {title}\n"
            "- **Status**: Open\n"
            "- **Acceptance criteria**:\n"
            f"  - [ ] {title} task\n",
            encoding="utf-8",
        )

    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=1,
        display_mode="tui",
    )
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    (issues_dir / "057-fifth.md").write_text(
        "# Issue 57: Fifth\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Fifth task\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is True
    assert [task.issue_title for task in observer.events[-1].planned_tasks] == [
        "First",
        "Second",
        "Third",
        "Fourth",
        "Fifth",
    ]


def test_tui_planned_task_refresher_skips_unchanged_snapshot_refreshes(
    tmp_path: Path,
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    issue_file = issues_dir / "053-first.md"
    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Problem**: Original text\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=2,
        display_mode="tui",
    )
    observer = CollectingObserver()
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Problem**: Changed body only\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is False
    assert observer.events == []


def test_tui_planned_task_refresher_keeps_full_preview_after_completed_tasks(
    tmp_path: Path,
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    first_issue = issues_dir / "053-first.md"
    second_issue = issues_dir / "054-second.md"
    third_issue = issues_dir / "055-third.md"
    observer = CollectingObserver()
    state_store = TuiSessionStateStore()

    for issue_file, title in (
        (first_issue, "First"),
        (second_issue, "Second"),
    ):
        issue_file.write_text(
            f"# Issue {issue_file.stem.split('-')[0]}: {title}\n"
            "- **Status**: Open\n"
            "- **Acceptance criteria**:\n"
            f"  - [ ] {title} task\n",
            encoding="utf-8",
        )

    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=2,
        display_mode="tui",
    )
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=state_store,
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    state_store.on_event(
        HarnessEvent(
            event_type="issue_state_changed",
            timestamp="2026-07-26T00:00:00Z",
            issue_file=tmp_path / "052-completed.md",
            issue_title="Completed",
            status="review_done",
        )
    )
    third_issue.write_text(
        "# Issue 55: Third\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Third task\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is True
    assert [task.issue_title for task in observer.events[-1].planned_tasks] == [
        "First",
        "Second",
        "Third",
    ]


def test_tui_planned_task_refresher_keeps_full_preview_with_in_progress_tasks(
    tmp_path: Path,
) -> None:
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    first_issue = issues_dir / "053-first.md"
    second_issue = issues_dir / "054-second.md"
    third_issue = issues_dir / "055-third.md"
    observer = CollectingObserver()
    state_store = TuiSessionStateStore()

    for issue_file, title in (
        (first_issue, "First"),
        (second_issue, "Second"),
    ):
        issue_file.write_text(
            f"# Issue {issue_file.stem.split('-')[0]}: {title}\n"
            "- **Status**: Open\n"
            "- **Acceptance criteria**:\n"
            f"  - [ ] {title} task\n",
            encoding="utf-8",
        )

    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=3,
        display_mode="tui",
    )
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=state_store,
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    state_store.on_event(
        HarnessEvent(
            event_type="issue_selected",
            timestamp="2026-07-26T00:00:00Z",
            issue_file=tmp_path / "052-active.md",
            issue_title="Active",
            status="selected",
        )
    )
    third_issue.write_text(
        "# Issue 55: Third\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Third task\n",
        encoding="utf-8",
    )

    state_store.state.tasks = []

    assert refresher.poll_once() is True
    assert [task.issue_title for task in observer.events[-1].planned_tasks] == [
        "First",
        "Second",
        "Third",
    ]


def test_tui_planned_task_refresher_reads_locks_from_repository_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    issues_dir = repo_root / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    execution_cwd = repo_root / "subdir"
    execution_cwd.mkdir()
    issue_file = issues_dir / "053-first.md"
    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
        iterations=1,
        display_mode="tui",
    )
    observer = CollectingObserver()
    lock_manager = IssueLockManager(repo_root / ".jeeves-locks")
    lock_manager.acquire(
        issue_file=issue_file,
        issue_title="First",
        owner=IssueLockOwner(
            run_id="other-run",
            process_id=123,
            hostname="test-host",
            started_at="2026-07-26T00:00:00Z",
            artifact_path=repo_root / "artifact.txt",
        ),
    )

    monkeypatch.chdir(execution_cwd)
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=repo_root,
        poll_seconds=0.01,
    )

    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Problem**: Changed body only\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is False
    assert observer.events == []


def test_tui_planned_task_refresher_updates_for_local_issue_file_changes(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "053-first.md"
    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    observer = CollectingObserver()
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] First task\n"
        "  - [ ] Follow-up\n",
        encoding="utf-8",
    )

    assert refresher.poll_once() is True
    assert observer.events[-1].planned_tasks[0].acceptance_completed == 1
    assert observer.events[-1].planned_tasks[0].acceptance_total == 2


def test_tui_refresher_uses_manifest_refresh_state_when_issue_file_unchanged(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "053-first.md"
    issue_file.write_text(
        "# Issue 53: First\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    observer = CollectingObserver()
    state_store = TuiSessionStateStore()
    artifact_dir = tmp_path / "artifacts"
    manifest, issue_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=artifact_dir,
        issue_file=issue_file,
        issue_title="First",
        max_issue_cycles=3,
    )
    state_store.state.manifest_path = manifest.path
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=state_store,
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    manifest.replace_issue_acceptance_records(
        issue_index,
        (
            AcceptanceCriterionRecord(
                id="ac-0001",
                text="Persisted implementation item",
                checked=True,
                kind="implementation",
                origin="model_update",
                state="active",
            ),
            AcceptanceCriterionRecord(
                id="ac-0002",
                text="Persisted review note",
                checked=False,
                kind="review_note",
                origin="model_update",
                state="active",
            ),
        ),
    )
    manifest.advance_issue_cycle(issue_index)
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )

    assert refresher.poll_once() is True
    refreshed_entry = observer.events[-1].planned_tasks[0]
    assert refreshed_entry.acceptance_records == (
        AcceptanceCriterionRecord(
            id="ac-0001",
            text="Persisted implementation item",
            checked=True,
            kind="implementation",
            origin="model_update",
            state="active",
        ),
        AcceptanceCriterionRecord(
            id="ac-0002",
            text="Persisted review note",
            checked=False,
            kind="review_note",
            origin="model_update",
            state="active",
        ),
    )
    assert refreshed_entry.has_persisted_acceptance_state is True
    assert refreshed_entry.acceptance_completed == 1
    assert refreshed_entry.acceptance_total == 2
    assert refreshed_entry.current_issue_cycle == 2
    assert refreshed_entry.max_issue_cycles == 3
    assert refreshed_entry.remaining_issue_cycles == 1
    assert refreshed_entry.post_review_action == "advance_cycle"
    assert refreshed_entry.post_review_target_cycle == 2

    assert refresher.poll_once() is False


def test_tui_planned_task_refresher_polls_remote_sources_and_emits_snapshot_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(
            iterations=1,
            display_mode="tui",
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    observer = CollectingObserver()
    section = parse_issue_text(
        "# Issue acme/widgets#91: Remote one\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] First remote task\n"
    )
    snapshots: list[tuple[object, ...]] = [
        (),
        (
            loop_module.PlannedIssueEntry(
                issue_file=(
                    tmp_path
                    / ".jeeves"
                    / "github-issues"
                    / "acme"
                    / "widgets"
                    / "91.md"
                ),
                heading=section.title,
                display_title=section.display_title,
                source_order=1,
                status=section.status,
                acceptance_criteria=section.acceptance_summary,
                provider_name="github",
                provider_issue_id="acme/widgets#91",
                provider_issue_ref="acme/widgets#91",
                source_label="GitHub acme/widgets#91",
                workfile_path=(
                    tmp_path
                    / ".jeeves"
                    / "github-issues"
                    / "acme"
                    / "widgets"
                    / "91.md"
                ),
            ),
        ),
    ]

    monkeypatch.setattr(
        "jeeves_core.cli.main.planned_issue_snapshot",
        lambda *_args, **_kwargs: cast(Any, snapshots.pop(0)),
    )
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    assert refresher.poll_once() is True
    assert observer.events[-1].event_type == "planned_task_snapshot_available"
    assert observer.events[-1].planned_tasks[0].provider_name == "github"
    assert observer.events[-1].planned_tasks[0].issue_title == "Remote one"


def test_tui_planned_task_refresher_emits_waiting_state_for_remote_poll_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(
            iterations=1,
            display_mode="tui",
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    observer = CollectingObserver()
    error = ProviderHttpError(
        classification="rate_limited",
        message="provider rate limit exceeded",
        method="GET",
        url="https://api.github.com/repos/acme/widgets/issues",
        status_code=429,
    )
    responses = [(), error, error]

    def fake_snapshot(*_args: object, **_kwargs: object) -> tuple[object, ...]:
        value = responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return cast(Any, value)

    monkeypatch.setattr("jeeves_core.cli.main.planned_issue_snapshot", fake_snapshot)
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    assert refresher.poll_once() is True
    assert refresher.poll_once() is False
    waiting_event = observer.events[-1]
    assert waiting_event.event_type == "session_waiting"
    assert waiting_event.failure_category == "rate_limited"
    assert waiting_event.message == (
        "jeeves: waiting for actionable issues in GitHub repo acme/widgets "
        "(GitHub provider request failed HTTP 429: provider rate limit exceeded)"
    )


def test_tui_planned_task_refresher_emits_recovery_snapshot_after_remote_poll_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(
            iterations=1,
            display_mode="tui",
        ),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    observer = CollectingObserver()
    error = ProviderHttpError(
        classification="rate_limited",
        message="provider rate limit exceeded",
        method="GET",
        url="https://api.github.com/repos/acme/widgets/issues",
        status_code=429,
    )
    responses = [(), error, ()]

    def fake_snapshot(*_args: object, **_kwargs: object) -> tuple[object, ...]:
        value = responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return cast(Any, value)

    monkeypatch.setattr("jeeves_core.cli.main.planned_issue_snapshot", fake_snapshot)
    refresher = TuiPlannedTaskRefresher(
        config=config,
        state_store=TuiSessionStateStore(),
        observer=observer,
        stop_event=threading.Event(),
        completed_iterations=0,
        repository_root=tmp_path,
        poll_seconds=0.01,
    )

    assert refresher.poll_once() is True
    assert observer.events[-1].event_type == "session_waiting"

    assert refresher.poll_once() is True
    recovery_event = observer.events[-1]
    assert recovery_event.event_type == "planned_task_snapshot_available"
    assert recovery_event.status == "available"
    assert recovery_event.planned_tasks == ()


def test_build_stage_artifact_path_uses_iteration_and_stage_specific_names(
    tmp_path: Path,
) -> None:
    assert build_stage_artifact_path(tmp_path, 1, "implement", "output") == (
        tmp_path / "iteration-001-implement.output"
    )
    assert build_stage_artifact_path(tmp_path, 12, "review", "prompt.md") == (
        tmp_path / "iteration-012-review.prompt.md"
    )
    assert build_stage_artifact_path(
        tmp_path, 12, "review", "output", attempt_number=2
    ) == (tmp_path / "iteration-012-review-attempt-02.output")


def test_run_iteration_uses_backend_interface_for_implementation_and_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-14-report-parsing",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "011-issue.md"
    issue_text = "# Issue 11: Isolate OpenCode backend\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[AgentRequest] = []
    reports = [
        "\n".join(
            [
                "Implemented issue: Isolate OpenCode backend",
                "Branch: issue-14-report-parsing",
                "Changed files: abc123",
                (
                    "Quality gates: poetry run pytest; poetry run ruff check .; "
                    "poetry run mypy"
                ),
                "Assumptions: none",
                "Follow-up: none",
            ]
        ),
        "\n".join(
            [
                "Reviewed issue: Isolate OpenCode backend",
                "Base commit: abc123",
                "Findings: none",
                "Review notes: none",
            ]
        ),
    ]
    expected_reports = list(reports)
    backend = FakeBackend(requests, reports)

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
        )

    assert [request.output_file.name for request in requests] == [
        "iteration-001-implement.output",
        "iteration-001-review.output",
    ]
    assert requests[0].report_prefixes == ("Implemented issue",)
    assert requests[1].report_prefixes == ("Reviewed issue",)
    assert requests[0].prompt.startswith("You are running one iteration")
    assert requests[1].prompt.startswith("/caveman-review")
    implementation_prompt = stage_attempt_artifact(
        tmp_path, 1, "implement", "iteration-001-implement.prompt.md"
    )
    review_prompt = stage_attempt_artifact(
        tmp_path, 1, "review", "iteration-001-review.prompt.md"
    )
    implementation_output = stage_attempt_artifact(
        tmp_path, 1, "implement", "iteration-001-implement.output"
    )
    review_output = stage_attempt_artifact(
        tmp_path, 1, "review", "iteration-001-review.output"
    )
    assert implementation_prompt.read_text(
        encoding="utf-8"
    ) == requests[0].prompt
    assert review_prompt.read_text(encoding="utf-8") == requests[1].prompt
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert f"Implementation prompt: {implementation_prompt}" in log_text
    assert f"Implementation output: {implementation_output}" in log_text
    assert f"Review prompt: {review_prompt}" in log_text
    assert f"Review output: {review_output}" in log_text
    assert "Implementation branch: issue-14-report-parsing" in log_text
    assert "Implementation changed files: abc123" in log_text
    assert "Review base commit: abc123" in log_text
    assert "Review findings: none" in log_text
    assert "from=<start> to=selected" in log_text
    assert "from=selected to=implementation_running" in log_text
    assert "from=implementation_running to=implementation_done" in log_text
    assert "from=implementation_done to=quality_gates_running" in log_text
    assert "from=quality_gates_done to=review_running" in log_text
    assert "from=review_running to=review_done" in log_text
    assert "issue_title='Isolate OpenCode backend'" in log_text
    assert f"issue_file={issue_file}" in log_text
    assert "stage=implementation" in log_text
    assert "stage=review" in log_text
    assert "timestamp=" in log_text

    output = capsys.readouterr().out
    assert "Implemented issue: Isolate OpenCode backend" in output
    assert "Reviewed issue: Isolate OpenCode backend" in output
    assert "You are running one iteration" not in output
    assert "/caveman-review" not in output

    manifest = read_manifest(tmp_path)
    assert isinstance(manifest["run_id"], str)
    assert manifest["status"] == "running"
    assert manifest["cwd"] == str(Path.cwd().resolve())
    assert manifest["artifact_dir"] == str(tmp_path.resolve())
    assert manifest["command_line_inputs"] == []
    assert manifest["completed_iterations"] == 0
    assert manifest["budget_config"] is None
    assert manifest["quality_gate_config"] == []
    assert manifest["failure_category"] is None
    assert manifest["failure_message"] is None
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["issue_id"] == issue_identity_key(
        issue_file, "Isolate OpenCode backend"
    )
    assert issue_entry["issue_file"] == "011-issue.md"
    assert issue_entry["issue_heading"] == "# Issue 11: Isolate OpenCode backend"
    assert issue_entry["issue_title"] == "Isolate OpenCode backend"
    assert issue_entry["issue_lock"] is None
    assert issue_entry["iteration_number"] == 1
    assert issue_entry["initial_state"] == "selected"
    assert issue_entry["selected_branch"] == "issue-14-report-parsing"
    assert issue_entry["selected_commit"] == "abc123"
    assert issue_entry["implementation_branch"] == "issue-14-report-parsing"
    assert issue_entry["final_state"] == "commit_done"
    assert [entry["machine_status"] for entry in issue_entry["status_history"]] == [
        "selected",
        "selected",
        "in_progress",
        "completed",
        "in_progress",
        "completed",
        "in_progress",
        "reviewed",
        "in_progress",
        "completed",
    ]
    assert issue_entry["implementation_commit"] is None
    assert issue_entry["review_commit"] == "abc123"
    assert issue_entry["failure_category"] is None
    assert issue_entry["failure_message"] is None
    assert issue_entry["budget_checks"] == []
    assert issue_entry["quality_gates"] == []
    assert issue_entry["postconditions"] == []
    (
        implementation_stage,
        quality_gates_stage,
        review_stage,
        commit_stage,
    ) = issue_entry["stages"]
    assert implementation_stage["stage_name"] == "implementation"
    assert implementation_stage["stage_kind"] == "model"
    assert implementation_stage["attempt_dir"] == "iteration-001-implement"
    assert implementation_stage["artifacts"] == {
        "input": relative_stage_attempt_artifact(1, "implement", "input.json"),
        "output": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.output"
        ),
        "prompt": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.prompt.md"
        ),
        "recovery": relative_stage_attempt_artifact(
            1, "implement", "recovery.md"
        ),
        "final_report": relative_stage_attempt_artifact(
            1, "implement", "final-report.txt"
        ),
        "parsed_report": relative_stage_attempt_artifact(
            1, "implement", "parsed-report.json"
        ),
        "issue_workfile": relative_stage_attempt_artifact(
            1, "implement", "issue_workfile.md"
        ),
        "result": relative_stage_attempt_artifact(1, "implement", "result.json"),
        "recovery_summary_json": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.json"
        ),
        "recovery_summary_md": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.md"
        ),
        "usage_summary_json": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.json"
        ),
        "usage_summary_md": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.md"
        ),
    }
    assert implementation_stage["selected_model"] == "openai/gpt-5.4"
    assert implementation_stage["final_report_text"] == expected_reports[0]
    assert implementation_stage["parsed_report"] == {
        "issue_title": "Isolate OpenCode backend",
        "branch": "issue-14-report-parsing",
        "changed_files": "abc123",
        "quality_gates": "poetry run pytest; poetry run ruff check .; poetry run mypy",
        "assumptions": "none",
        "follow_up": "none",
    }
    assert implementation_stage["status"] == "completed"
    assert implementation_stage["backend_return_code"] == 0
    assert implementation_stage["started_at"]
    assert implementation_stage["finished_at"]

    assert quality_gates_stage["stage_name"] == "quality_gates"
    assert quality_gates_stage["stage_kind"] == "procedural"
    assert quality_gates_stage["attempt_dir"] == "iteration-001-quality-gates"
    assert quality_gates_stage["selected_model"] is None
    assert quality_gates_stage["status"] == "completed"
    assert quality_gates_stage["backend_return_code"] == 0
    assert quality_gates_stage["started_at"]
    assert quality_gates_stage["finished_at"]

    assert review_stage["stage_name"] == "review"
    assert review_stage["stage_kind"] == "model"
    assert review_stage["attempt_dir"] == "iteration-001-review"
    assert review_stage["artifacts"] == {
        "input": relative_stage_attempt_artifact(1, "review", "input.json"),
        "output": relative_stage_attempt_artifact(
            1, "review", "iteration-001-review.output"
        ),
        "prompt": relative_stage_attempt_artifact(
            1, "review", "iteration-001-review.prompt.md"
        ),
        "recovery": relative_stage_attempt_artifact(1, "review", "recovery.md"),
        "final_report": relative_stage_attempt_artifact(
            1, "review", "final-report.txt"
        ),
        "parsed_report": relative_stage_attempt_artifact(
            1, "review", "parsed-report.json"
        ),
        "issue_workfile": relative_stage_attempt_artifact(
            1, "review", "issue_workfile.md"
        ),
        "result": relative_stage_attempt_artifact(1, "review", "result.json"),
        "recovery_summary_json": relative_stage_attempt_artifact(
            1, "review", "recovery-summary.json"
        ),
        "recovery_summary_md": relative_stage_attempt_artifact(
            1, "review", "recovery-summary.md"
        ),
        "usage_summary_json": relative_stage_attempt_artifact(
            1, "review", "usage-summary.json"
        ),
        "usage_summary_md": relative_stage_attempt_artifact(
            1, "review", "usage-summary.md"
        ),
    }
    assert review_stage["selected_model"] == "openai/gpt-5.4"
    assert review_stage["final_report_text"] == expected_reports[1]
    assert review_stage["parsed_report"] == {
        "issue_title": "Isolate OpenCode backend",
        "base_commit": "abc123",
        "findings": "none",
        "review_notes": "none",
    }
    assert review_stage["status"] == "completed"
    assert review_stage["backend_return_code"] == 0
    assert review_stage["started_at"]
    assert review_stage["finished_at"]
    assert commit_stage["stage_name"] == "commit"
    assert commit_stage["stage_kind"] == "procedural"
    assert commit_stage["status"] == "completed"


def test_record_issue_selection_stores_provider_identity_and_lock_metadata(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "085-issue.md"
    issue_file.write_text(
        "# Issue 85: Provider-backed issue\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="antki/jeeves",
        native_issue_id="85",
        display_ref="github:antki/jeeves#85",
    )
    lease = IssueLockManager(tmp_path / ".jeeves-locks").acquire(
        issue_file=issue_file,
        issue_title="Provider-backed issue",
        owner=IssueLockOwner.for_run(
            run_id=manifest.run_id,
            artifact_path=manifest.path,
        ),
        issue_ref=issue_ref,
        source_url="https://github.example/antki/jeeves/issues/85",
    )

    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Provider-backed issue",
        issue_ref=issue_ref,
        source_url="https://github.example/antki/jeeves/issues/85",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-85-provider-identity",
        selected_commit="abc123",
        issue_lock=lease,
    )

    issue_entry = read_manifest(tmp_path)["selected_issues"][issue_index]
    assert issue_entry["issue_file"] == "085-issue.md"
    assert issue_entry["issue_title"] == "Provider-backed issue"
    assert issue_entry["provider_ref"] == {
        "provider_name": "github",
        "provider_source": "antki/jeeves",
        "native_issue_id": "85",
        "stable_key": "antki/jeeves#85",
        "display_ref": "github:antki/jeeves#85",
    }
    assert issue_entry["display_ref"] == "github:antki/jeeves#85"
    assert issue_entry["source_url"] == "https://github.example/antki/jeeves/issues/85"
    assert issue_entry["issue_lock"] == {
        "path": ".jeeves-locks/" + lease.lock_path.name,
        "issue_id": issue_identity_key(
            issue_file,
            "Provider-backed issue",
            issue_ref=issue_ref,
        ),
        "provider_ref": issue_entry["provider_ref"],
        "display_ref": "github:antki/jeeves#85",
        "source_url": "https://github.example/antki/jeeves/issues/85",
        "run_id": manifest.run_id,
    }


def test_record_issue_selection_uses_provider_identity_for_duplicate_titles(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "085-issue.md"
    issue_file.write_text("# Issue 85: Duplicate title\n", encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )

    first_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Duplicate title",
        issue_ref=make_provider_ref(
            provider_name="github",
            provider_source="antki/jeeves",
            native_issue_id="85",
            display_ref="github:antki/jeeves#85",
        ),
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    second_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Duplicate title",
        issue_ref=make_provider_ref(
            provider_name="jira",
            provider_source="https://jira.example.test",
            native_issue_id="OPS-85",
            display_ref="jira:OPS-85",
        ),
        iteration_number=2,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )

    manifest_data = read_manifest(tmp_path)
    assert (
        manifest_data["selected_issues"][first_index]["issue_id"]
        != manifest_data["selected_issues"][second_index]["issue_id"]
    )


def test_tui_hydration_keeps_loading_legacy_manifest_issue_entries(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "# Issue 24: Legacy manifest\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Legacy manifest",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )

    store = TuiSessionStateStore()
    store.hydrate_from_manifest(
        manifest_data=read_manifest(tmp_path),
        artifact_dir=tmp_path,
    )

    assert len(store.state.tasks) == 1
    assert store.state.tasks[0].issue_title == "Legacy manifest"


def test_run_iteration_reloads_issue_section_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-18-stage-contracts",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "018-issue.md"
    issue_text = "\n".join(
        [
            "# Issue 18: Model stage contracts",
            "",
            "- **Status**: Open",
            "- **Results**:",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[AgentRequest] = []
    updated_issue_text = "\n".join(
        [
            "# Issue 18: Model stage contracts",
            "",
            "- **Status**: Open",
            "- **Results**: implementation updated issue file",
        ]
    )

    class ReloadingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            if request.report_prefixes == ("Implemented issue",):
                issue_file.write_text(updated_issue_text, encoding="utf-8")
                report = "\n".join(
                    [
                        "Implemented issue: Model stage contracts",
                        "Branch: issue-18-stage-contracts",
                        "Changed files: abc123",
                        "Quality gates: poetry run pytest",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
            else:
                report = "\n".join(
                    [
                        "Reviewed issue: Model stage contracts",
                        "Base commit: abc123",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            ReloadingBackend(),
            1,
            issue_file,
            issue_text,
        )

    assert issue_text in requests[0].prompt
    assert (
        "Use `acceptance_list` and `acceptance_summary`\n"
        "as authoritative checklist" in requests[0].prompt
    )
    assert (
        "creating new review follow-up criteria through `acceptance_add`"
        in requests[1].prompt
    )
    assert "- **Results**: implementation updated issue file" in requests[1].prompt
    assert "- **Results**: implementation updated issue file" not in requests[0].prompt


def test_run_iteration_refreshes_existing_provider_workfile_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / ".jeeves" / "github-issues" / "acme" / "widgets" / "401.md"
    issue_file.parent.mkdir(parents=True, exist_ok=True)
    issue_file.write_text(
        "# Issue acme/widgets#401: Old title\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#401: Fresh title",
            "",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Use latest remote body",
            "",
            "## Source issue body",
            "",
            "Fresh body text",
        ]
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
    )
    class Backend:
        def __init__(self) -> None:
            self.requests: list[AgentRequest] = []
            self._reports = [
                "\n".join(
                    [
                        "Implemented issue: Fresh title",
                        "Branch: main",
                        "Changed files: abc123",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                "\n".join(
                    [
                        "Reviewed issue: Fresh title",
                        "Base commit: abc123",
                        "Findings: none",
                        "Review notes: none",
                    ]
                ),
            ]

        def run(self, request: AgentRequest) -> AgentResult:
            self.requests.append(request)
            mark_first_acceptance_completed(issue_file)
            return AgentResult(
                returncode=0,
                report=self._reports.pop(0),
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.25,
            )

    backend = Backend()

    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="401",
        display_ref="acme/widgets#401",
    )
    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
            issue_ref=issue_ref,
            issue_work_context=IssueWorkContext(
                provider_type="github",
                source_display_ref="acme/widgets#401",
                editable_workfile=issue_file,
                source_issue_file=None,
                provider_ref=issue_ref.stable_key,
                source_display_label="GitHub acme/widgets#401",
                selected_issue_text=issue_text,
                mode="remote",
            ),
        )

    refreshed_text = issue_file.read_text(encoding="utf-8")
    assert refreshed_text.startswith("# Issue acme/widgets#401: Fresh title\n")
    assert "Fresh body text" in refreshed_text
    assert "Old title" not in refreshed_text


def test_run_iteration_without_budgets_keeps_budget_checks_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add token and cost budgets",
                    "Branch: issue-26-budgets",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add token and cost budgets",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(config, log, tmp_path, backend, 1, issue_file, issue_text)

    manifest = read_manifest(tmp_path)
    assert manifest["selected_issues"][0]["budget_checks"] == []
    assert manifest["selected_issues"][0]["quality_gates"] == []


def test_run_iteration_skips_review_without_quality_gate_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )

    def fail_if_gate_runs(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("quality gates should not run by default")

    monkeypatch.setattr("jeeves_core.execution.loop.subprocess.run", fail_if_gate_runs)
    issue_file = tmp_path / "027-issue.md"
    issue_text = "\n".join(
        [
            "# Issue 27: Add harness-owned quality gates",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Task complete",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        publish_result=True,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add harness-owned quality gates",
                    "Branch: issue-27-quality-gates",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add harness-owned quality gates",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(config, log, tmp_path, backend, 1, issue_file, issue_text)

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["quality_gates"] == []
    assert issue_entry["current_state"] == "commit_done"
    assert issue_entry["final_state"] == "commit_done"
    assert issue_entry["review_status"] == "completed"
    assert issue_entry["review_skip_reason"] is None
    assert [stage["stage_name"] for stage in issue_entry["stages"]] == [
        "implementation",
        "quality_gates",
        "review",
        "commit",
    ]
    issue_text_after = issue_file.read_text(encoding="utf-8")
    assert "Review findings: none" in issue_text_after
    assert "Review notes: none" in issue_text_after


def test_run_iteration_runs_multiple_quality_gates_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    gate_events: list[str] = []

    def fake_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        gate_events.append(f"gate:{command}")
        stdout_path.write_text(f"stdout for {command}\n", encoding="utf-8")
        stderr_path.write_text(f"stderr for {command}\n", encoding="utf-8")
        return 0, 0.1

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "027-issue.md"
    issue_text = "\n".join(
        [
            "# Issue 27: Add harness-owned quality gates",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] [Review note] Review must still run",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=2,
        quality_gates=("poetry run pytest", "poetry run mypy"),
    )
    events: list[str] = []

    class TrackingBackend:
        def __init__(self) -> None:
            self._reports = [
                "\n".join(
                    [
                        "Implemented issue: Add harness-owned quality gates",
                        "Branch: issue-27-quality-gates",
                        "Changed files: abc123",
                        "Quality gates: poetry run pytest",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                "\n".join(
                    [
                        "Reviewed issue: Add harness-owned quality gates",
                        "Base commit: abc123",
                        "Findings: none",
                        "Review notes: none",
                    ]
                ),
            ]

        def run(self, request: AgentRequest) -> AgentResult:
            mark_first_acceptance_completed(issue_file)
            events.append(
                "implementation"
                if request.report_prefixes == ("Implemented issue",)
                else "review"
            )
            return AgentResult(
                returncode=0,
                report=self._reports.pop(0),
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            TrackingBackend(),
            1,
            issue_file,
            issue_text,
        )

    assert events == ["implementation", "review"]
    assert gate_events == ["gate:poetry run pytest", "gate:poetry run mypy"]
    manifest = read_manifest(tmp_path)
    quality_gates = manifest["selected_issues"][0]["quality_gates"]
    assert [entry["command"] for entry in quality_gates] == [
        "poetry run pytest",
        "poetry run mypy",
    ]
    assert all(entry["status"] == "completed" for entry in quality_gates)
    assert (tmp_path / "iteration-001-quality-gate-01.stdout").read_text(
        encoding="utf-8"
    ) == "stdout for poetry run pytest\n"
    assert (tmp_path / "iteration-001-quality-gate-02.stderr").read_text(
        encoding="utf-8"
    ) == "stderr for poetry run mypy\n"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Quality gate 1/2: poetry run pytest" in log_text
    assert "Quality gate 2/2: poetry run mypy" in log_text
    assert "from=implementation_done to=quality_gates_running" in log_text
    assert "from=quality_gates_done to=review_running" in log_text
    assert manifest["selected_issues"][0]["review_status"] == "completed"


def test_run_iteration_stops_when_quality_gate_fails_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    gate_events: list[str] = []

    def fake_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        gate_events.append(command)
        stdout_path.write_text("gate stdout\n", encoding="utf-8")
        stderr_path.write_text("gate stderr\n", encoding="utf-8")
        return 1, 0.1

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "027-issue.md"
    issue_text = "# Issue 27: Add harness-owned quality gates\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        quality_gates=("poetry run pytest",),
    )
    events: list[str] = []

    class TrackingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            events.append(
                "implementation"
                if request.report_prefixes == ("Implemented issue",)
                else "review"
            )
            return AgentResult(
                returncode=0,
                report="\n".join(
                    [
                        "Implemented issue: Add harness-owned quality gates",
                        "Branch: issue-27-quality-gates",
                        "Changed files: abc123",
                        "Quality gates: poetry run pytest",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                TrackingBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert (
        "jeeves: validation_failed: quality gate failed: poetry run pytest "
        "(exit 1)" in capsys.readouterr().err
    )
    assert events == ["implementation"]
    assert gate_events == ["poetry run pytest"]
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "failed"
    assert issue_entry["failure_category"] == "validation_failed"
    assert issue_entry["review_status"] is None
    assert len(issue_entry["quality_gates"]) == 1
    quality_gate = issue_entry["quality_gates"][0]
    assert quality_gate["command"] == "poetry run pytest"
    assert quality_gate["stdout_path"] == "iteration-001-quality-gate-01.stdout"
    assert quality_gate["stderr_path"] == "iteration-001-quality-gate-01.stderr"
    assert quality_gate["exit_code"] == 1
    assert quality_gate["elapsed_time_seconds"] >= 0
    assert quality_gate["status"] == "failed"
    assert issue_entry["stages"][0]["status"] == "completed"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "category=validation_failed" in log_text
    assert "stage=quality_gates" in log_text
    assert "review_running" not in log_text


def test_run_iteration_returns_quality_gate_failure_to_implementation_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    gate_results = [1, 0]
    gate_events: list[str] = []

    def fake_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        gate_events.append(command)
        returncode = gate_results.pop(0)
        if returncode == 0:
            stdout_path.write_text("1 passed in 0.12s\n", encoding="utf-8")
            stderr_path.write_text("", encoding="utf-8")
        else:
            stdout_path.write_text(
                "E501 Line too long (91 > 88)\n"
                "   --> tests/test_prompts.py:252:89\n"
                "Found 1 error.\n",
                encoding="utf-8",
            )
            stderr_path.write_text("", encoding="utf-8")
        return returncode, 0.1

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "027-issue.md"
    issue_text = (
        "# Issue 27: Add harness-owned quality gates\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Gate must pass after feedback\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=2,
        quality_gates=("poetry run pytest",),
    )
    requests: list[AgentRequest] = []
    reports = [
        "\n".join(
            [
                "Implemented issue: Add harness-owned quality gates",
                "Branch: issue-27-quality-gates",
                "Changed files: abc123",
                "Quality gates: poetry run pytest",
                "Assumptions: none",
                "Follow-up: none",
            ]
        ),
        "\n".join(
            [
                "Implemented issue: Add harness-owned quality gates",
                "Branch: issue-27-quality-gates",
                "Changed files: abc123",
                "Quality gates: poetry run pytest",
                "Assumptions: fixed gate failure from feedback artifact",
                "Follow-up: none",
            ]
        ),
        "\n".join(
            [
                "Reviewed issue: Add harness-owned quality gates",
                "Base commit: abc123",
                "Findings: none",
                "Review notes: none",
            ]
        ),
    ]

    class TrackingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            mark_first_acceptance_completed(issue_file)
            return AgentResult(
                returncode=0,
                report=reports.pop(0),
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            TrackingBackend(),
            1,
            issue_file,
            issue_text,
        )

    assert gate_events == ["poetry run pytest", "poetry run pytest"]
    assert [request.report_prefixes for request in requests] == [
        ("Implemented issue",),
        ("Implemented issue",),
        ("Reviewed issue",),
    ]
    second_prompt = requests[1].prompt
    assert "Recovery context for rerun" in second_prompt
    assert "- Stage: quality_gates" in second_prompt
    assert "feedback.md" in second_prompt
    assert "failed_gate_summary_markdown" in second_prompt
    assert "failed_gate_stdout" in second_prompt
    assert "Failure diagnostics:" in second_prompt
    assert "Command: poetry run pytest" in second_prompt
    assert "Exit code: 1" in second_prompt
    assert "E501 Line too long (91 > 88)" in second_prompt
    assert "tests/test_prompts.py:252:89" in second_prompt
    assert "Read compact summaries first" in second_prompt
    assert (
        "Do not read raw `*.output` or large stdout/stderr wholesale"
        in second_prompt
    )

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "commit_done"
    assert issue_entry["current_issue_cycle"] == 2
    assert [entry["status"] for entry in issue_entry["quality_gates"]] == [
        "failed",
        "completed",
    ]
    quality_gate_stages = [
        stage
        for stage in issue_entry["stages"]
        if stage["stage_name"] == "quality_gates"
    ]
    assert [stage["cycle_number"] for stage in quality_gate_stages] == [1, 2]
    assert quality_gate_stages[0]["status"] == "completed"
    assert "feedback" in quality_gate_stages[0]["artifacts"]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "returning feedback to implementation cycle 2/2" in log_text


def test_quality_gates_create_fresh_stage_attempt_for_new_issue_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_events: list[str] = []

    def fake_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        gate_events.append(command)
        stdout_path.write_text(f"stdout for {command}\n", encoding="utf-8")
        stderr_path.write_text(f"stderr for {command}\n", encoding="utf-8")
        return 0, 0.1

    monkeypatch.setattr(
        quality_gates_module, "run_quality_gate_command", fake_run_quality_gate
    )
    issue_file = tmp_path / "124-issue.md"
    issue_file.write_text(
        "# Issue 124: Durable artifacts\n- **Status**: Open\n", encoding="utf-8"
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        quality_gates=("poetry run pytest",),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Durable artifacts",
        iteration_number=1,
        initial_state="selected",
        selected_branch="issue-124-durable-artifacts",
        selected_commit="abc123",
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        quality_gates_module.run_quality_gates(
            config=config,
            log=log,
            tmp_dir=tmp_path,
            iteration_number=1,
            issue_title="Durable artifacts",
            manifest=manifest,
            issue_index=issue_index,
        )
        manifest.advance_issue_cycle(issue_index)
        quality_gates_module.run_quality_gates(
            config=config,
            log=log,
            tmp_dir=tmp_path,
            iteration_number=1,
            issue_title="Durable artifacts",
            manifest=manifest,
            issue_index=issue_index,
        )

    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    quality_gate_results = issue_entry["quality_gates"]
    quality_gate_stages = [
        stage
        for stage in issue_entry["stages"]
        if stage["stage_name"] == "quality_gates"
    ]

    assert gate_events == ["poetry run pytest", "poetry run pytest"]
    assert len(quality_gate_stages) == 2
    assert [result["summary_markdown_path"] for result in quality_gate_results] == [
        relative_stage_attempt_artifact(1, "quality-gates", "gate-01-summary.md"),
        relative_stage_attempt_artifact(
            1, "quality-gates", "gate-01-summary.md", attempt_number=2
        ),
    ]
    assert [stage["cycle_number"] for stage in quality_gate_stages] == [1, 2]
    assert [stage["attempt_number"] for stage in quality_gate_stages] == [1, 2]
    assert quality_gate_stages[0]["attempt_dir"] == "iteration-001-quality-gates"
    assert (
        quality_gate_stages[1]["attempt_dir"]
        == "iteration-001-quality-gates-attempt-02"
    )
    assert (tmp_path / "iteration-001-quality-gate-01.stdout").read_text(
        encoding="utf-8"
    ) == "stdout for poetry run pytest\n"
    assert (
        tmp_path / "iteration-001-quality-gate-attempt-02-01.stdout"
    ).read_text(encoding="utf-8") == "stdout for poetry run pytest\n"
    assert quality_gate_stages[0]["artifacts"] == {
        "input": relative_stage_attempt_artifact(1, "quality-gates", "input.json"),
        "checkpoints": relative_stage_attempt_artifact(
            1, "quality-gates", "checkpoints.jsonl"
        ),
        "recovery": relative_stage_attempt_artifact(1, "quality-gates", "recovery.md"),
        "gate_01_stdout": "iteration-001-quality-gate-01.stdout",
        "gate_01_stderr": "iteration-001-quality-gate-01.stderr",
        "gate_01_summary_json": relative_stage_attempt_artifact(
            1, "quality-gates", "gate-01-summary.json"
        ),
        "gate_01_summary_md": relative_stage_attempt_artifact(
            1, "quality-gates", "gate-01-summary.md"
        ),
        "result": relative_stage_attempt_artifact(1, "quality-gates", "result.json"),
    }
    assert quality_gate_stages[1]["artifacts"] == {
        "input": relative_stage_attempt_artifact(
            1, "quality-gates", "input.json", attempt_number=2
        ),
        "checkpoints": relative_stage_attempt_artifact(
            1, "quality-gates", "checkpoints.jsonl", attempt_number=2
        ),
        "recovery": relative_stage_attempt_artifact(
            1, "quality-gates", "recovery.md", attempt_number=2
        ),
        "gate_02_stdout": "iteration-001-quality-gate-attempt-02-01.stdout",
        "gate_02_stderr": "iteration-001-quality-gate-attempt-02-01.stderr",
        "gate_02_summary_json": relative_stage_attempt_artifact(
            1, "quality-gates", "gate-01-summary.json", attempt_number=2
        ),
        "gate_02_summary_md": relative_stage_attempt_artifact(
            1, "quality-gates", "gate-01-summary.md", attempt_number=2
        ),
        "result": relative_stage_attempt_artifact(
            1, "quality-gates", "result.json", attempt_number=2
        ),
    }


def test_run_loop_resumes_pending_skipped_review_finalization_without_running_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-137-skip-review",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "137-skip-review-resume.md"
    issue_text = "\n".join(
        [
            "# Issue 137: Resume skipped-review finalization",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Task complete",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        resume_manifest=tmp_path / "run-manifest.json",
        keep_temp=True,
        publish_result=True,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--issues-file", str(issue_file), "--publish-result"],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume skipped-review finalization",
        issue_heading="# Issue 137: Resume skipped-review finalization",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=1,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume skipped-review finalization",
                branch="issue-137-skip-review",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    manifest.record_review_skipped(
        issue_index,
        reason=(
            "review skipped after implementation commit because quality gates passed "
            "and acceptance state is complete"
        ),
        implementation_commit="abc123",
    )
    manifest.record_issue_state(issue_index, "review_skipped")
    requests: list[AgentRequest] = []
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            FakeBackend(requests, reports=[]),
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    resumed_manifest = read_manifest(tmp_path)
    issue_entry = resumed_manifest["selected_issues"][0]
    assert requests == []
    assert issue_entry["current_state"] == "review_skipped"
    assert issue_entry["final_state"] == "review_skipped"
    assert issue_entry["post_review_action"] is None
    assert resumed_manifest["completed_iterations"] == 1
    issue_text_after = issue_file.read_text(encoding="utf-8")
    assert (
        "Review findings: not run (review skipped after implementation commit"
        in issue_text_after
    )


def test_run_iteration_interrupts_during_first_quality_gate_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-80-cancellable-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    gate_events: list[str] = []
    observer = CollectingObserver()

    def interrupting_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        gate_events.append(command)
        stdout_path.write_text("partial stdout\n", encoding="utf-8")
        stderr_path.write_text("partial stderr\n", encoding="utf-8")
        raise InterruptedRunError(stage="quality_gates", teardown_caused=True)

    monkeypatch.setattr(loop_module, "run_quality_gate_command", interrupting_gate)
    issue_file = tmp_path / "080-issue.md"
    issue_text = (
        "# Issue 80: Make quality gates cancellable during TUI quit\n"
        "- **Status**: Open\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        quality_gates=("poetry run pytest",),
    )
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Make quality gates cancellable during TUI quit",
                    "Branch: issue-80-cancellable-quality-gates",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
                observer=observer,
                interruption_is_teardown_caused=lambda: True,
            )

    assert excinfo.value.stage == "quality_gates"
    assert excinfo.value.teardown_caused is True
    assert gate_events == ["poetry run pytest"]
    assert [request.output_file.name for request in requests] == [
        "iteration-001-implement.output"
    ]
    assert (tmp_path / "iteration-001-quality-gate-01.stdout").read_text(
        encoding="utf-8"
    ) == "partial stdout\n"
    assert (tmp_path / "iteration-001-quality-gate-01.stderr").read_text(
        encoding="utf-8"
    ) == "partial stderr\n"
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "interrupted"
    assert issue_entry["current_state"] == "interrupted"
    assert issue_entry["failure_category"] == "interrupted"
    assert issue_entry["failure_message"] == "interrupted during quality_gates"
    assert issue_entry["quality_gates"] == []
    assert [event.event_type for event in observer.events][-2:] == [
        "issue_state_changed",
        "interruption",
    ]
    interruption_event = observer.events[-1]
    assert interruption_event.stage_name == "quality_gates"
    assert interruption_event.failure_category == "interrupted"
    assert interruption_event.failure_message == "interrupted during quality_gates"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "from=quality_gates_running to=interrupted" in log_text
    assert "review_running" not in log_text


def test_run_quality_gate_command_cancels_process_and_preserves_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process_events: list[str] = []

    class FakeProcess:
        def __init__(self) -> None:
            self.pid = 999999
            self.stdout = io.BytesIO(b"partial stdout\n")
            self.stderr = io.BytesIO(b"partial stderr\n")
            self._returncode: int | None = None

        def poll(self) -> int | None:
            return self._returncode

        def wait(self, timeout: float | None = None) -> int:
            if self._returncode is None:
                raise subprocess.TimeoutExpired(cmd="sleep 30", timeout=timeout or 0)
            return self._returncode

        def terminate(self) -> None:
            process_events.append("terminate")
            self._returncode = 130

        def kill(self) -> None:
            process_events.append("kill")
            self._returncode = -9

    monkeypatch.setattr(
        loop_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    stdout_path = tmp_path / "quality-gate.stdout"
    stderr_path = tmp_path / "quality-gate.stderr"

    with pytest.raises(InterruptedRunError) as excinfo:
        loop_module.run_quality_gate_command(
            command="sleep 30",
            cwd=tmp_path,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            interruption_is_teardown_caused=lambda: True,
            poll_interval_seconds=0.0,
            termination_timeout_seconds=0.0,
        )

    assert excinfo.value.stage == "quality_gates"
    assert excinfo.value.teardown_caused is True
    assert process_events == ["terminate"]
    assert stdout_path.read_text(encoding="utf-8") == "partial stdout\n"
    assert stderr_path.read_text(encoding="utf-8") == "partial stderr\n"


def test_run_quality_gate_command_records_completed_process_before_teardown_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process_events: list[str] = []

    class FakeProcess:
        def __init__(self) -> None:
            self.pid = 999999
            self.stdout = io.BytesIO(b"done stdout\n")
            self.stderr = io.BytesIO(b"")

        def poll(self) -> int | None:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

        def terminate(self) -> None:
            process_events.append("terminate")

        def kill(self) -> None:
            process_events.append("kill")

    monkeypatch.setattr(
        loop_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    stdout_path = tmp_path / "quality-gate.stdout"
    stderr_path = tmp_path / "quality-gate.stderr"

    returncode, elapsed_seconds = loop_module.run_quality_gate_command(
        command="true",
        cwd=tmp_path,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        interruption_is_teardown_caused=lambda: True,
        poll_interval_seconds=0.0,
        termination_timeout_seconds=0.0,
    )

    assert returncode == 0
    assert elapsed_seconds >= 0
    assert process_events == []
    assert stdout_path.read_text(encoding="utf-8") == "done stdout\n"
    assert stderr_path.read_text(encoding="utf-8") == ""


def test_run_quality_gate_command_records_process_exit_after_wait_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process_events: list[str] = []

    class FakeProcess:
        def __init__(self) -> None:
            self.pid = 999999
            self.stdout = io.BytesIO(b"late stdout\n")
            self.stderr = io.BytesIO(b"")
            self._poll_calls = 0

        def poll(self) -> int | None:
            self._poll_calls += 1
            if self._poll_calls == 1:
                return 0
            return 0

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd="true", timeout=timeout or 0)

        def terminate(self) -> None:
            process_events.append("terminate")

        def kill(self) -> None:
            process_events.append("kill")

    monkeypatch.setattr(
        loop_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: FakeProcess(),
    )
    stdout_path = tmp_path / "quality-gate.stdout"
    stderr_path = tmp_path / "quality-gate.stderr"

    returncode, elapsed_seconds = loop_module.run_quality_gate_command(
        command="true",
        cwd=tmp_path,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        interruption_is_teardown_caused=lambda: True,
        poll_interval_seconds=0.0,
        termination_timeout_seconds=0.0,
    )

    assert returncode == 0
    assert elapsed_seconds >= 0
    assert process_events == []
    assert stdout_path.read_text(encoding="utf-8") == "late stdout\n"
    assert stderr_path.read_text(encoding="utf-8") == ""


def test_run_iteration_stops_when_stage_token_budget_is_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        budgets=BudgetConfig(max_stage_tokens=2),
    )

    class StageBudgetBackend:
        def run(self, _request: AgentRequest) -> AgentResult:
            return AgentResult(
                returncode=0,
                report="\n".join(
                    [
                        "Implemented issue: Add token and cost budgets",
                        "Branch: issue-26-budgets",
                        "Changed files: abc123",
                        "Quality gates: poetry run pytest",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                StageBudgetBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert "jeeves: budget_exceeded:" in capsys.readouterr().err
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["failure_category"] == "budget_exceeded"
    assert issue_entry["final_state"] == "failed"
    assert issue_entry["stages"][0]["status"] == "completed"
    assert issue_entry["budget_checks"][-1]["scope"] == "stage"
    assert issue_entry["budget_checks"][-1]["status"] == "exceeded"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Budget check: timing=after_stage stage=implementation" in log_text
    assert "scope=stage metric=tokens status=exceeded observed=3 limit=2" in log_text


def test_run_iteration_stops_when_run_token_budget_is_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        budgets=BudgetConfig(max_run_tokens=2),
    )

    class RunBudgetBackend:
        def run(self, _request: AgentRequest) -> AgentResult:
            return AgentResult(
                returncode=0,
                report="\n".join(
                    [
                        "Implemented issue: Add token and cost budgets",
                        "Branch: issue-26-budgets",
                        "Changed files: abc123",
                        "Quality gates: poetry run pytest",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(
                config,
                log,
                tmp_path,
                RunBudgetBackend(),
                1,
                issue_file,
                issue_text,
            )

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["failure_category"] == "budget_exceeded"
    assert issue_entry["budget_checks"][-1]["scope"] == "run"
    assert issue_entry["budget_checks"][-1]["status"] == "exceeded"


def test_run_iteration_records_cost_budget_checks_when_pricing_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        budgets=BudgetConfig(max_run_cost=0.00002, token_price_per_million=2.0),
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add token and cost budgets",
                    "Branch: issue-26-budgets",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add token and cost budgets",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(config, log, tmp_path, backend, 1, issue_file, issue_text)

    manifest = read_manifest(tmp_path)
    run_cost_checks = [
        check
        for check in manifest["selected_issues"][0]["budget_checks"]
        if check["metric"] == "cost" and check["scope"] == "run"
    ]
    assert run_cost_checks
    assert run_cost_checks[-1]["status"] == "allowed"
    assert run_cost_checks[-1]["observed"] == pytest.approx(0.000012)


def test_run_iteration_repeats_same_issue_until_acceptance_state_is_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-109-cycles"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "109-issue.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Repeat until review notes are closed",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Finish the task",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=2,
    )
    requests: list[AgentRequest] = []
    run_count = 0

    def on_run() -> None:
        nonlocal run_count
        run_count += 1
        if run_count == 1:
            mark_first_acceptance_completed(issue_file)
            add_open_review_note(issue_file, "Address reviewer follow-up")
        elif run_count == 3:
            mark_first_acceptance_completed(issue_file)

    backend = FakeBackend(
        requests,
        reports=[
            implementation_report_text("Repeat until review notes are closed"),
            review_report_text("Repeat until review notes are closed"),
            implementation_report_text("Repeat until review notes are closed"),
            review_report_text("Repeat until review notes are closed"),
        ],
        on_run=on_run,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(config, log, tmp_path, backend, 1, issue_file, issue_text)

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert len(requests) == 4
    assert issue_entry["current_issue_cycle"] == 2
    assert issue_entry["max_issue_cycles"] == 2
    assert issue_entry["remaining_issue_cycles"] == 0
    assert issue_entry["current_state"] == "commit_done"
    assert [stage["cycle_number"] for stage in issue_entry["stages"]] == [
        1,
        1,
        1,
        2,
        2,
        2,
        2,
    ]


def test_run_iteration_fails_when_issue_cycle_cap_is_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-109-cap"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "109-cap.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Stop when cycle budget runs out",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Stay unresolved",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=1,
    )
    backend = FakeBackend(
        [],
        reports=[
            implementation_report_text(
                "Stop when cycle budget runs out",
                branch="issue-109-cap",
            ),
            review_report_text("Stop when cycle budget runs out"),
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(config, log, tmp_path, backend, 1, issue_file, issue_text)

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["failure_category"] == (
        "acceptance_state_incomplete_before_review"
    )
    assert issue_entry["current_state"] == "failed"
    assert issue_entry["current_issue_cycle"] == 1
    assert issue_entry["remaining_issue_cycles"] == 0
    assert "Jeeves completion report" not in issue_file.read_text(encoding="utf-8")


def test_validate_resume_plan_keeps_next_issue_cycle_after_review_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-resume",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume another cycle",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [ ] [Review note] Follow up in another cycle",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume another cycle",
        issue_heading="# Issue 109: Resume another cycle",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=3,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    prompt_path = tmp_path / "iteration-001-implement.prompt.md"
    output_path = tmp_path / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume another cycle",
                branch="issue-109-resume",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = tmp_path / "iteration-001-review.prompt.md"
    review_output_path = tmp_path / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume another cycle")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    manifest.advance_issue_cycle(issue_index)
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=3,
        resume_manifest=manifest.path,
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert plan.start_stage_index == loop_module.stage_index_by_name("implementation")
    assert manifest.issue_current_cycle(issue_index) == 2
    assert manifest.issue_remaining_cycles(issue_index) == 1


def test_validate_resume_plan_derives_pending_cycle_advance_after_review_done_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-resume",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-gap.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume cycle gap",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [ ] [Review note] Follow up in another cycle",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume cycle gap",
        issue_heading="# Issue 109: Resume cycle gap",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=3,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    prompt_path = tmp_path / "iteration-001-implement.prompt.md"
    output_path = tmp_path / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text("Resume cycle gap", branch="issue-109-resume")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = tmp_path / "iteration-001-review.prompt.md"
    review_output_path = tmp_path / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume cycle gap")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=3,
        resume_manifest=manifest.path,
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert plan.start_stage_index == loop_module.stage_index_by_name("implementation")
    assert plan.post_review_action == "advance_cycle"
    assert plan.post_review_target_cycle == 2
    assert manifest.issue_current_cycle(issue_index) == 1
    assert manifest.issue_post_review_action(issue_index) == "advance_cycle"
    assert manifest.issue_post_review_target_cycle(issue_index) == 2


def test_validate_resume_plan_fails_when_review_done_gap_hit_cycle_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-cap-gap",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-cap-gap.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume cycle cap gap",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] [Review note] Follow up still open",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume cycle cap gap",
        issue_heading="# Issue 109: Resume cycle cap gap",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=1,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    prompt_path = tmp_path / "iteration-001-implement.prompt.md"
    output_path = tmp_path / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume cycle cap gap",
                branch="issue-109-cap-gap",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = tmp_path / "iteration-001-review.prompt.md"
    review_output_path = tmp_path / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume cycle cap gap")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=1,
        resume_manifest=manifest.path,
    )

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "issue_cycle_limit_reached"
    assert manifest.issue_post_review_action(issue_index) is None
    assert manifest.issue_current_cycle(issue_index) == 1
    assert (
        manifest.selected_issues[0]["failure_category"] == "issue_cycle_limit_reached"
    )
    assert manifest.selected_issues[0]["current_state"] == "failed"


def test_validate_resume_plan_preserves_pending_post_review_cycle_advance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-resume",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-pending-cycle.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume pending cycle advance",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [ ] [Review note] Follow up in another cycle",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume pending cycle advance",
        issue_heading="# Issue 109: Resume pending cycle advance",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=3,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    prompt_path = tmp_path / "iteration-001-implement.prompt.md"
    output_path = tmp_path / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume pending cycle advance",
                branch="issue-109-resume",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = tmp_path / "iteration-001-review.prompt.md"
    review_output_path = tmp_path / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume pending cycle advance")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=3,
        resume_manifest=manifest.path,
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert plan.start_stage_index == loop_module.stage_index_by_name("implementation")
    assert plan.post_review_action == "advance_cycle"
    assert plan.post_review_target_cycle == 2
    assert manifest.issue_current_cycle(issue_index) == 1
    assert manifest.issue_remaining_cycles(issue_index) == 2


def test_run_loop_resumes_pending_post_review_cycle_advance_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-resume",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-cycle-run.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume cycle run",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [ ] [Review note] Follow up in another cycle",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=3,
        resume_manifest=tmp_path / "run-manifest.json",
        keep_temp=True,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--issues-file", str(issue_file)],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume cycle run",
        issue_heading="# Issue 109: Resume cycle run",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=3,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text("Resume cycle run", branch="issue-109-resume")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt = tmp_path / "iteration-001-review.prompt.md"
    review_output = tmp_path / "iteration-001-review.output"
    review_prompt.write_text("prompt", encoding="utf-8")
    review_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt,
        raw_output=review_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume cycle run")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_post_review_action(
        issue_index,
        action="advance_cycle",
        target_cycle=2,
    )
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            implementation_report_text("Resume cycle run", branch="issue-109-resume"),
            review_report_text("Resume cycle run"),
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    resumed_manifest = read_manifest(tmp_path)
    issue_entry = resumed_manifest["selected_issues"][0]
    assert [request.output_file.name for request in requests] == [
        "iteration-001-implement-attempt-02.output",
        "iteration-001-review-attempt-02.output",
    ]
    assert issue_entry["current_issue_cycle"] == 2
    assert issue_entry["remaining_issue_cycles"] == 1
    assert issue_entry["post_review_action"] is None
    assert issue_entry["final_state"] == "commit_done"


def test_validate_resume_plan_allows_pending_post_review_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-finalize",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-finalization.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume finalization",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [x] [Review note] Resolved follow up",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume finalization",
        issue_heading="# Issue 109: Resume finalization",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=2,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    prompt_path = tmp_path / "iteration-001-implement.prompt.md"
    output_path = tmp_path / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume finalization",
                branch="issue-109-finalize",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = tmp_path / "iteration-001-review.prompt.md"
    review_output_path = tmp_path / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume finalization")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_post_review_action(issue_index, action="publish_result")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=2,
        resume_manifest=manifest.path,
        publish_result=True,
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert plan.post_review_action == "publish_result"
    assert plan.post_review_target_cycle is None


def test_validate_resume_plan_derives_pending_finalization_after_review_done_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-finalize",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-finalization-gap.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume finalization gap",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [x] [Review note] Resolved follow up",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume finalization gap",
        issue_heading="# Issue 109: Resume finalization gap",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=2,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    prompt_path = tmp_path / "iteration-001-implement.prompt.md"
    output_path = tmp_path / "iteration-001-implement.output"
    prompt_path.write_text("prompt", encoding="utf-8")
    output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=prompt_path,
        raw_output=output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume finalization gap",
                branch="issue-109-finalize",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt_path = tmp_path / "iteration-001-review.prompt.md"
    review_output_path = tmp_path / "iteration-001-review.output"
    review_prompt_path.write_text("prompt", encoding="utf-8")
    review_output_path.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt_path,
        raw_output=review_output_path,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume finalization gap")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=2,
        resume_manifest=manifest.path,
        publish_result=True,
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert plan.post_review_action == "publish_result"
    assert plan.post_review_target_cycle is None
    assert manifest.issue_post_review_action(issue_index) == "publish_result"


def test_run_loop_retries_pending_post_review_finalization_without_rerunning_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-109-finalize",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "109-resume-finalization-run.md"
    issue_text = "\n".join(
        [
            "# Issue 109: Resume finalization run",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [x] Original task",
            "  - [x] [Review note] Resolved follow up",
            "",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        max_issue_cycles=2,
        resume_manifest=tmp_path / "run-manifest.json",
        keep_temp=True,
        publish_result=True,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=["--issues-file", str(issue_file), "--publish-result"],
        repository_root=tmp_path,
    )
    parsed_issue = parse_issue_text(issue_text)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_provider_type="local",
        issue_source_ref=str(issue_file),
        issue_title="Resume finalization run",
        issue_heading="# Issue 109: Resume finalization run",
        workfile_path=issue_file,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="seed123",
        max_issue_cycles=2,
        acceptance_criteria_items=parsed_issue.acceptance_criteria_items,
        acceptance_issue_status=parsed_issue.status,
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
                "Resume finalization run",
                branch="issue-109-finalize",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
        canonical_commit="abc123",
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    review_prompt = tmp_path / "iteration-001-review.prompt.md"
    review_output = tmp_path / "iteration-001-review.output"
    review_prompt.write_text("prompt", encoding="utf-8")
    review_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt,
        raw_output=review_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_review_report(
            review_report_text("Resume finalization run")
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_post_review_action(issue_index, action="publish_result")
    requests: list[AgentRequest] = []
    publications: list[str] = []
    completions: list[str] = []
    lifecycle = IssueLifecycle(
        publish_result=lambda publication: publications.append(publication.task_key),
        complete=lambda: completions.append("done"),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            FakeBackend(requests, reports=[]),
            manifest,
            loop_module.validate_resume_plan(config, manifest),
            issue_lifecycle=lifecycle,
        )

    resumed_manifest = read_manifest(tmp_path)
    issue_entry = resumed_manifest["selected_issues"][0]
    assert requests == []
    assert publications == ["abc123"]
    assert completions == ["done"]
    assert issue_entry["post_review_action"] is None
    assert issue_entry["final_state"] == "review_done"


def test_run_iteration_logs_interrupt_context_and_preserves_partial_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-16-graceful-interrupt-cleanup",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "016-issue.md"
    issue_text = "# Issue 16: Add graceful interrupt cleanup\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )

    class InterruptingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            request.output_file.write_text("partial output\n", encoding="utf-8")
            raise KeyboardInterrupt

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                InterruptingBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.stage == "implementation"
    assert excinfo.value.issue_heading == "# Issue 16: Add graceful interrupt cleanup"
    implementation_prompt = stage_attempt_artifact(
        tmp_path, 1, "implement", "iteration-001-implement.prompt.md"
    )
    implementation_output = stage_attempt_artifact(
        tmp_path, 1, "implement", "iteration-001-implement.output"
    )
    assert implementation_prompt.is_file()
    assert implementation_output.read_text(encoding="utf-8") == "partial output\n"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Interrupted: stage=implementation" in log_text
    assert "issue=# Issue 16: Add graceful interrupt cleanup" in log_text

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "interrupted"
    assert issue_entry["failure_category"] == "interrupted"
    assert issue_entry["failure_message"] == "interrupted during implementation"
    assert issue_entry["budget_checks"] == []
    assert issue_entry["quality_gates"] == []
    implementation_stage = issue_entry["stages"][0]
    assert implementation_stage["stage_name"] == "implementation"
    assert implementation_stage["stage_kind"] == "model"
    assert implementation_stage["attempt_dir"] == "iteration-001-implement"
    assert implementation_stage["artifacts"] == {
        "input": relative_stage_attempt_artifact(1, "implement", "input.json"),
        "output": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.output"
        ),
        "prompt": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.prompt.md"
        ),
        "recovery": relative_stage_attempt_artifact(
            1, "implement", "recovery.md"
        ),
        "recovery_summary_json": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.json"
        ),
        "recovery_summary_md": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.md"
        ),
        "result": relative_stage_attempt_artifact(1, "implement", "result.json"),
        "usage_summary_json": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.json"
        ),
        "usage_summary_md": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.md"
        ),
    }
    assert implementation_stage["selected_model"] == "openai/gpt-5.4"
    assert implementation_stage["final_report_text"] is None
    assert implementation_stage["parsed_report"] is None
    assert implementation_stage["token_usage"] is None
    assert implementation_stage["elapsed_time_seconds"] is None
    assert implementation_stage["postconditions"] == []
    assert implementation_stage["backend_return_code"] is None
    assert implementation_stage["failure_category"] == "interrupted"
    assert (
        implementation_stage["failure_message"]
        == "interrupted during implementation"
    )
    assert implementation_stage["status"] == "interrupted"


def test_run_iteration_keeps_implementation_interrupt_context_after_backend_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-16-graceful-interrupt-cleanup",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "016-issue.md"
    issue_text = "# Issue 16: Add graceful interrupt cleanup\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add graceful interrupt cleanup",
                    "Branch: issue-16-graceful-interrupt-cleanup",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.parse_implementation_report",
        lambda _report: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.stage == "implementation"
    assert excinfo.value.issue_heading == "# Issue 16: Add graceful interrupt cleanup"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Interrupted: stage=implementation" in log_text
    assert "issue=# Issue 16: Add graceful interrupt cleanup" in log_text

    manifest = read_manifest(tmp_path)
    stage_entry = manifest["selected_issues"][0]["stages"][0]
    assert stage_entry["status"] == "interrupted"
    assert stage_entry["token_usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 3,
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
    }
    assert stage_entry["backend_return_code"] == 0
    assert stage_entry["elapsed_time_seconds"] == 0.25
    assert stage_entry["final_report_text"] is not None


def test_run_loop_checks_resumed_budget_after_interrupt_preserved_backend_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        budgets=BudgetConfig(max_run_tokens=2),
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add token and cost budgets",
                    "Branch: issue-26-budgets",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.parse_implementation_report",
        lambda _report: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--max-run-tokens",
            "2",
        ],
        repository_root=tmp_path,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError):
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
                manifest,
            )

    resumed_manifest = RunManifest.load(tmp_path / "run-manifest.json")
    resumed_config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        budgets=BudgetConfig(max_run_tokens=2),
    )
    requests: list[AgentRequest] = []
    review_backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add token and cost budgets",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )

    with LogWriter(tmp_path / "resume.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_loop(
                resumed_config,
                log,
                tmp_path,
                review_backend,
                resumed_manifest,
                loop_module.validate_resume_plan(resumed_config, resumed_manifest),
            )

    assert excinfo.value.code == 1
    assert "jeeves: budget_exceeded:" in capsys.readouterr().err
    assert requests == []
    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    assert issue_entry["budget_checks"][-1]["timing"] == "before_stage"
    assert issue_entry["budget_checks"][-1]["stage_name"] == "implementation"


def test_run_loop_resumes_with_persisted_implementation_result_without_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        budgets=BudgetConfig(max_run_tokens=10),
    )
    original_parse_implementation_report = loop_module.parse_implementation_report
    initial_backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add token and cost budgets",
                    "Branch: issue-26-budgets",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.parse_implementation_report",
        lambda _report: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--max-run-tokens",
            "10",
        ],
        repository_root=tmp_path,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError):
            run_iteration(
                config,
                log,
                tmp_path,
                initial_backend,
                1,
                issue_file,
                issue_text,
                manifest,
            )

    resumed_manifest = RunManifest.load(tmp_path / "run-manifest.json")
    resumed_config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        budgets=BudgetConfig(max_run_tokens=10),
    )
    requests: list[AgentRequest] = []
    review_backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add token and cost budgets",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.parse_implementation_report",
        original_parse_implementation_report,
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "resume.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            resumed_config,
            log,
            tmp_path,
            review_backend,
            resumed_manifest,
            loop_module.validate_resume_plan(resumed_config, resumed_manifest),
        )

    assert resumed_manifest.completed_iterations == 1
    assert [request.output_file.name for request in requests] == [
        "iteration-001-review.output"
    ]
    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    assert [stage["stage_name"] for stage in issue_entry["stages"]] == [
        "implementation",
        "quality_gates",
        "review",
        "commit",
    ]
    assert issue_entry["stages"][0]["status"] == "completed"
    assert issue_entry["stages"][0]["attempt_number"] == 1
    assert issue_entry["final_state"] == "commit_done"


def test_run_loop_resume_reuses_provider_backed_lock_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / ".jeeves" / "github-issues" / "acme" / "widgets" / "401.md"
    issue_file.parent.mkdir(parents=True, exist_ok=True)
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#401: Refresh provider locks",
            "",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Reuse the provider lock on resume",
        ]
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="401",
        display_ref="acme/widgets#401",
    )
    lock_manager = loop_module.issue_lock_manager(tmp_path)
    owner = loop_module.issue_lock_owner(manifest)
    existing_lease = lock_manager.acquire(
        issue_file=issue_file,
        issue_title="Refresh provider locks",
        owner=owner,
        issue_ref=issue_ref,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Refresh provider locks",
        issue_ref=issue_ref,
        issue_heading="# Issue acme/widgets#401: Refresh provider locks",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        issue_lock=existing_lease,
    )

    def interrupting_run_selected_iteration(**_kwargs: object) -> None:
        raise InterruptedRunError(
            issue_heading="# Issue acme/widgets#401: Refresh provider locks"
        )

    monkeypatch.setattr(
        "jeeves_core.execution.loop.run_selected_iteration",
        interrupting_run_selected_iteration,
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            FakeBackend([], reports=[]),
            manifest,
            loop_module.ResumePlan(
                issue_index=0,
                iteration_number=1,
                issue_file=issue_file,
                issue_work_context=IssueWorkContext(editable_workfile=issue_file),
                issue_heading="# Issue acme/widgets#401: Refresh provider locks",
                issue_title="Refresh provider locks",
                issue_text=issue_text,
                issue_ref=issue_ref,
                source_url=None,
                start_stage_index=0,
                resume_state="selected",
                issue_lifecycle=IssueLifecycle(),
            ),
        )

    assert lock_manager.list_lock_paths() == (existing_lease.lock_path,)


def test_run_iteration_keeps_review_interrupt_context_after_backend_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-16-graceful-interrupt-cleanup",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "016-issue.md"
    issue_text = "# Issue 16: Add graceful interrupt cleanup\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add graceful interrupt cleanup",
                    "Branch: issue-16-graceful-interrupt-cleanup",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add graceful interrupt cleanup",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.parse_review_report",
        lambda _report: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.stage == "review"
    assert excinfo.value.issue_heading == "# Issue 16: Add graceful interrupt cleanup"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Interrupted: stage=review" in log_text
    assert "issue=# Issue 16: Add graceful interrupt cleanup" in log_text


def test_run_iteration_marks_interrupted_when_review_issue_reload_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-23-run-manifest-review-fix",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "023-issue.md"
    issue_text = "# Issue 23: Add run manifest\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add run manifest",
                    "Branch: issue-23-run-manifest-review-fix",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )
    monkeypatch.setattr(
        "jeeves_core.execution.iteration_support.load_stage_issue_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.stage == "review"
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["current_state"] == "interrupted"
    assert issue_entry["final_state"] == "interrupted"
    assert issue_entry["failure_category"] == "interrupted"
    assert issue_entry["failure_message"] == "interrupted during review"
    assert [stage["stage_name"] for stage in issue_entry["stages"]] == [
        "implementation",
        "quality_gates",
    ]
    assert issue_entry["stages"][0]["status"] == "completed"
    assert issue_entry["stages"][1]["status"] == "completed"


def test_run_iteration_records_selected_issue_failure_when_review_issue_reload_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-25-failure-classification",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "025-issue.md"
    issue_text = "# Issue 25: Add failure classification\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add failure classification",
                    "Branch: issue-25-failure-classification",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )
    monkeypatch.setattr(
        "jeeves_core.execution.iteration_support.load_stage_issue_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(RuntimeError, match="boom"):
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["current_state"] == "failed"
    assert issue_entry["final_state"] == "failed"
    assert issue_entry["failure_category"] == "internal_error"
    assert issue_entry["failure_message"] == (
        "internal harness error: RuntimeError: boom"
    )
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Internal exception traceback:" in log_text
    assert "RuntimeError: boom" in log_text
    assert [stage["stage_name"] for stage in issue_entry["stages"]] == [
        "implementation",
        "quality_gates",
    ]
    assert issue_entry["stages"][0]["status"] == "completed"


def test_run_iteration_marks_interrupted_when_pre_backend_stage_work_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-23-run-manifest-review-fix",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_context",
        lambda: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    issue_file = tmp_path / "023-issue.md"
    issue_text = "# Issue 23: Add run manifest\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                FakeBackend(requests=[], reports=[]),
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.stage == "implementation"
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["current_state"] == "interrupted"
    assert issue_entry["final_state"] == "interrupted"
    assert issue_entry["failure_category"] == "interrupted"
    assert issue_entry["failure_message"] == "interrupted during implementation"
    assert issue_entry["budget_checks"] == []
    implementation_stage = issue_entry["stages"][0]
    assert implementation_stage["stage_name"] == "implementation"
    assert implementation_stage["stage_kind"] == "model"
    assert implementation_stage["attempt_dir"] == "iteration-001-implement"
    assert implementation_stage["artifacts"] == {
        "input": relative_stage_attempt_artifact(1, "implement", "input.json"),
        "output": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.output"
        ),
        "prompt": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.prompt.md"
        ),
        "recovery": relative_stage_attempt_artifact(
            1, "implement", "recovery.md"
        ),
        "recovery_summary_json": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.json"
        ),
        "recovery_summary_md": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.md"
        ),
        "result": relative_stage_attempt_artifact(1, "implement", "result.json"),
        "usage_summary_json": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.json"
        ),
        "usage_summary_md": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.md"
        ),
    }
    assert implementation_stage["selected_model"] == "openai/gpt-5.4"
    assert implementation_stage["final_report_text"] is None
    assert implementation_stage["parsed_report"] is None
    assert implementation_stage["token_usage"] is None
    assert implementation_stage["elapsed_time_seconds"] is None
    assert implementation_stage["postconditions"] == []
    assert implementation_stage["backend_return_code"] is None
    assert implementation_stage["failure_category"] == "interrupted"
    assert (
        implementation_stage["failure_message"]
        == "interrupted during implementation"
    )
    assert implementation_stage["status"] == "interrupted"


def test_run_loop_keeps_implementation_before_review_for_each_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-12-loop-entrypoint",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    first_issue_file = tmp_path / "012-issue.md"
    first_issue_text = (
        "# Issue 12: Extract loop and CLI entrypoint\n- **Status**: Open\n"
    )
    first_issue_file.write_text(first_issue_text, encoding="utf-8")
    second_issue_file = tmp_path / "013-issue.md"
    second_issue_text = (
        "# Issue 13: Continue loop after first issue\n- **Status**: Open\n"
    )
    second_issue_file.write_text(second_issue_text, encoding="utf-8")
    config = make_config(
        issues_file=first_issue_file,
        issues_dir=None,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    selections = [
        IssueSelection(issue_file=first_issue_file, text=first_issue_text),
        IssueSelection(issue_file=second_issue_file, text=second_issue_text),
        None,
    ]
    calls: list[tuple[str, str]] = []

    class FakeLoopBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            stage = request.report_prefixes[0]
            calls.append((stage, request.output_file.name))
            issue_title = (
                "Continue loop after first issue"
                if request.output_file.name.startswith("iteration-002")
                else "Extract loop and CLI entrypoint"
            )
            if stage == "Implemented issue":
                mark_first_acceptance_completed(
                    second_issue_file
                    if request.output_file.name.startswith("iteration-002")
                    else first_issue_file
                )
            return AgentResult(
                returncode=0,
                report=(
                    "\n".join(
                        [
                            f"Implemented issue: {issue_title}",
                            "Branch: issue-12-loop-entrypoint",
                            "Changed files: abc123",
                            "Quality gates: pytest",
                            "Assumptions: none",
                            "Follow-up: none",
                        ]
                    )
                    if stage == "Implemented issue"
                    else "\n".join(
                        [
                            f"Reviewed issue: {issue_title}",
                            "Base commit: abc123",
                            "Findings: none",
                            "Review notes: none",
                        ]
                    )
                ),
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    def fake_find_next_issue_with_lock(
        *_args: object, **_kwargs: object
    ) -> object | None:
        return selections.pop(0)

    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_with_lock",
        fake_find_next_issue_with_lock,
    )
    interrupt_idle_wait(monkeypatch)
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, FakeLoopBackend(), manifest)

    assert manifest.completed_iterations == 2
    assert calls == [
        ("Implemented issue", "iteration-001-implement.output"),
        ("Reviewed issue", "iteration-001-review.output"),
        ("Implemented issue", "iteration-002-implement.output"),
        ("Reviewed issue", "iteration-002-review.output"),
    ]


def test_main_emits_observer_events_for_successful_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-38-observer-events",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "038-issue.md"
    issue_file.write_text(
        "# Issue 38: Add harness UI observer events\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Implementation logs reach observer clients\n"
        "  - [x] Review logs reach observer clients\n",
        encoding="utf-8",
    )
    observer = CollectingObserver()
    backend = FakeBackend([], reports=[])

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeBackend:
            return backend

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        _tmp_dir: Path,
        _backend: FakeBackend,
        manifest: RunManifest | None = None,
        resume_plan: object | None = None,
        observer: object | None = None,
        interruption_is_teardown_caused: object | None = None,
    ) -> int:
        del resume_plan, interruption_is_teardown_caused
        assert manifest is not None
        observer = cast(
            HarnessObserver, observer or getattr(_backend, "observer", None)
        )
        assert observer is not None
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="planned_task_snapshot_available",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                status="available",
                planned_tasks=(
                    loop_module.PlannedTaskObserverEntry(
                        issue_file=issue_file,
                        issue_title="Add harness UI observer events",
                        issue_heading="# Issue 38: Add harness UI observer events",
                        status="Open",
                        source_order=1,
                        acceptance_completed=1,
                        acceptance_total=2,
                        acceptance_criteria_items=(
                            AcceptanceCriterionItem(
                                text="Implementation logs reach observer clients",
                                checked=False,
                            ),
                            AcceptanceCriterionItem(
                                text="Review logs reach observer clients",
                                checked=True,
                            ),
                        ),
                    ),
                ),
            ),
        )
        for event_type, stage_name, status in (
            ("issue_selected", None, "selected"),
            ("issue_state_changed", "selection", "selected"),
            ("issue_state_changed", "implementation", "implementation_running"),
            ("stage_started", "implementation", "started"),
            ("stage_finished", "implementation", "completed"),
            ("issue_state_changed", "implementation", "implementation_done"),
            ("issue_state_changed", "quality_gates", "quality_gates_running"),
            ("stage_started", "quality_gates", "started"),
            ("stage_finished", "quality_gates", "completed"),
            ("issue_state_changed", "quality_gates", "quality_gates_done"),
            ("issue_state_changed", "review", "review_running"),
            ("stage_started", "review", "started"),
            ("stage_finished", "review", "completed"),
            ("issue_state_changed", "review", "review_done"),
        ):
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type=cast(Any, event_type),
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=1,
                    issue_file=issue_file,
                    issue_title="Add harness UI observer events",
                    issue_heading="# Issue 38: Add harness UI observer events",
                    stage_name=stage_name,
                    status=status,
                    artifact_paths=(manifest.path, manifest.timeline_path),
                ),
            )
        return 1

    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    result = main(
        ["--issues-file", str(issue_file)],
        observer=observer,
    )

    assert result == 0
    assert [event.event_type for event in observer.events] == [
        "session_started",
        "planned_task_snapshot_available",
        "issue_selected",
        "issue_state_changed",
        "issue_state_changed",
        "stage_started",
        "stage_finished",
        "issue_state_changed",
        "issue_state_changed",
        "stage_started",
        "stage_finished",
        "issue_state_changed",
        "issue_state_changed",
        "stage_started",
        "stage_finished",
        "issue_state_changed",
        "session_finished",
    ]
    assert (
        observer.events[1].planned_tasks[0].issue_title
        == "Add harness UI observer events"
    )
    assert observer.events[1].planned_tasks[0].acceptance_criteria_items == (
        AcceptanceCriterionItem(
            text="Implementation logs reach observer clients", checked=False
        ),
        AcceptanceCriterionItem(
            text="Review logs reach observer clients", checked=True
        ),
    )
    assert observer.events[5].stage_name == "implementation"
    assert observer.events[10].stage_name == "quality_gates"
    assert observer.events[14].status == "completed"


def test_run_loop_waits_for_issue_added_to_issues_file_and_resumes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "073-issue.md"
    issue_file.write_text(
        "# Issue 73: Wait for issue\n"
        "- **Status**: Closed\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Done\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend_runs = 0

    def mark_issue_done() -> None:
        nonlocal backend_runs
        backend_runs += 1
        if backend_runs == 1:
            mark_first_acceptance_completed(issue_file)
            return
        if backend_runs != 2:
            return
        issue_file.write_text(
            "# Issue 73: Wait for issue\n"
            "- **Status**: Closed\n"
            "- **Acceptance criteria**:\n"
            "  - [x] Start when work appears\n",
            encoding="utf-8",
        )

    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Wait for issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Wait for issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=mark_issue_done,
    )
    wait_calls = 0

    def fake_wait_for_issue_source_poll(**_kwargs: object) -> None:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            issue_file.write_text(
                "# Issue 73: Wait for issue\n"
                "- **Status**: Open\n"
                "- **Acceptance criteria**:\n"
                "  - [ ] Start when work appears\n",
                encoding="utf-8",
            )
            return
        raise InterruptedRunError()

    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        fake_wait_for_issue_source_poll,
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest, observer=observer)

    assert manifest.completed_iterations == 1
    waiting_events = [
        event for event in observer.events if event.event_type == "session_waiting"
    ]
    assert waiting_events
    assert waiting_events[0].status == "waiting"
    assert waiting_events[0].failure_category == "no_actionable_issue"
    assert any(event.event_type == "issue_selected" for event in observer.events)

    stderr = capsys.readouterr().err
    assert "jeeves: waiting for actionable issues in" in stderr
    assert "jeeves: resuming work on # Issue 73: Wait for issue" in stderr


def test_run_loop_waits_for_issue_added_to_issues_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    config = make_config(
        issues_file=None,
        issues_dir=issues_dir,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend_runs = 0

    def mark_issue_done() -> None:
        nonlocal backend_runs
        backend_runs += 1
        if backend_runs == 1:
            mark_first_acceptance_completed(issues_dir / "073-dir.md")
            return
        if backend_runs != 2:
            return
        (issues_dir / "073-dir.md").write_text(
            "# Issue 73: Directory issue\n"
            "- **Status**: Closed\n"
            "- **Acceptance criteria**:\n"
            "  - [x] Pick issue added while idle\n",
            encoding="utf-8",
        )

    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Directory issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Directory issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=mark_issue_done,
    )
    wait_calls = 0

    def fake_wait_for_issue_source_poll(**_kwargs: object) -> None:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            (issues_dir / "073-dir.md").write_text(
                "# Issue 73: Directory issue\n"
                "- **Status**: Open\n"
                "- **Acceptance criteria**:\n"
                "  - [ ] Pick issue added while idle\n",
                encoding="utf-8",
            )
            return
        raise InterruptedRunError()

    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        fake_wait_for_issue_source_poll,
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest, observer=observer)

    assert manifest.completed_iterations == 1
    assert any(
        event.event_type == "planned_task_snapshot_available" and event.planned_tasks
        for event in observer.events
    )
    assert any(event.event_type == "issue_selected" for event in observer.events)


def test_run_loop_waits_after_completing_current_issue_until_new_issue_appears(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "073-issue.md"
    issue_file.write_text(
        "# Issue 73: First issue\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Finish first issue\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend_runs = 0

    def update_issue_file() -> None:
        nonlocal backend_runs
        backend_runs += 1
        if backend_runs == 1:
            mark_first_acceptance_completed(issue_file)
            return
        if backend_runs == 2:
            issue_file.write_text(
                "# Issue 73: First issue\n"
                "- **Status**: Closed\n"
                "- **Acceptance criteria**:\n"
                "  - [x] Finish first issue\n",
                encoding="utf-8",
            )
            return
        if backend_runs == 3:
            mark_first_acceptance_completed(issue_file)
            return
        if backend_runs == 4:
            issue_file.write_text(
                "# Issue 73: First issue\n"
                "- **Status**: Closed\n"
                "- **Acceptance criteria**:\n"
                "  - [x] Finish first issue\n"
                "\n"
                "# Issue 74: Second issue\n"
                "- **Status**: Closed\n"
                "- **Acceptance criteria**:\n"
                "  - [x] Finish second issue\n",
                encoding="utf-8",
            )

    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: First issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: First issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
            "\n".join(
                [
                    "Implemented issue: Second issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Second issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=update_issue_file,
    )
    wait_calls = 0

    def fake_wait_for_issue_source_poll(**_kwargs: object) -> None:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            issue_file.write_text(
                "# Issue 73: First issue\n"
                "- **Status**: Closed\n"
                "- **Acceptance criteria**:\n"
                "  - [x] Finish first issue\n"
                "\n"
                "# Issue 74: Second issue\n"
                "- **Status**: Open\n"
                "- **Acceptance criteria**:\n"
                "  - [ ] Finish second issue\n",
                encoding="utf-8",
            )
            return
        raise InterruptedRunError()

    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        fake_wait_for_issue_source_poll,
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest, observer=observer)

    assert manifest.completed_iterations == 2
    waiting_events = [
        event for event in observer.events if event.event_type == "session_waiting"
    ]
    assert len(waiting_events) == 2
    assert all(event.status == "waiting" for event in waiting_events)

    stderr = capsys.readouterr().err
    assert "jeeves: waiting for actionable issues in" in stderr
    assert "jeeves: resuming work on # Issue 74: Second issue" in stderr


def test_run_loop_waits_while_all_actionable_issues_are_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "073-locked.md"
    issue_file.write_text(
        "# Issue 73: Locked issue\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Wait until lock clears\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend_runs = 0

    def mark_issue_done() -> None:
        nonlocal backend_runs
        backend_runs += 1
        if backend_runs == 1:
            mark_first_acceptance_completed(issue_file)
            return
        if backend_runs != 2:
            return
        issue_file.write_text(
            "# Issue 73: Locked issue\n"
            "- **Status**: Closed\n"
            "- **Acceptance criteria**:\n"
            "  - [x] Wait until lock clears\n",
            encoding="utf-8",
        )

    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Locked issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Locked issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=mark_issue_done,
    )
    external_lock = loop_module.issue_lock_manager(tmp_path).acquire(
        issue_file=issue_file,
        issue_title="Locked issue",
        owner=IssueLockOwner.for_run(
            run_id="other-run",
            artifact_path=tmp_path / "other-manifest.json",
        ),
    )
    wait_calls = 0

    def fake_wait_for_issue_source_poll(**_kwargs: object) -> None:
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            loop_module.issue_lock_manager(tmp_path).release(external_lock)
            return
        raise InterruptedRunError()

    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        fake_wait_for_issue_source_poll,
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest, observer=observer)

    waiting_events = [
        event for event in observer.events if event.event_type == "session_waiting"
    ]
    assert waiting_events
    assert waiting_events[0].failure_category == "issue_locked"
    assert manifest.completed_iterations == 1


def test_run_loop_waits_with_provider_description_for_remote_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend = FakeBackend([], reports=[])

    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_planned_snapshot",
        lambda **_kwargs: (),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_for_execution",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        lambda **_kwargs: (_ for _ in ()).throw(InterruptedRunError()),
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest, observer=observer)

    waiting_events = [
        event for event in observer.events if event.event_type == "session_waiting"
    ]
    assert waiting_events
    assert waiting_events[0].failure_category == "no_actionable_issue"
    assert waiting_events[0].message == (
        "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
    )
    assert (
        "jeeves: waiting for actionable issues in GitHub repo acme/widgets"
        in capsys.readouterr().err
    )


def test_run_loop_waits_after_remote_poll_error_without_leaking_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(repo="acme/widgets"),
        ),
        runtime=RuntimeConfig(),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend = FakeBackend([], reports=[])
    redacted_error = ProviderHttpError(
        classification="network_unavailable",
        message="provider network unavailable: [REDACTED]",
        method="GET",
        url="https://api.github.com/repos/acme/widgets/issues?token=[REDACTED]",
    )

    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_planned_snapshot",
        lambda **_kwargs: (_ for _ in ()).throw(redacted_error),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        lambda **_kwargs: (_ for _ in ()).throw(InterruptedRunError()),
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest, observer=observer)

    waiting_events = [
        event for event in observer.events if event.event_type == "session_waiting"
    ]
    assert waiting_events
    assert waiting_events[0].failure_category == "network_unavailable"
    assert "GitHub provider request failed" in cast(str, waiting_events[0].message)
    stderr = capsys.readouterr().err
    assert "GitHub repo acme/widgets" in stderr
    assert "GitHub provider request failed" in stderr
    assert "token=" not in stderr


def test_main_marks_idle_wait_interrupt_as_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "073-idle.md"
    issue_file.write_text(
        "# Issue 73: Idle only\n"
        "- **Status**: Closed\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Nothing actionable\n",
        encoding="utf-8",
    )
    observer = CollectingObserver()

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeBackend:
            return FakeBackend([], reports=[])

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        lambda **_kwargs: (_ for _ in ()).throw(InterruptedRunError()),
    )

    with pytest.raises(SystemExit) as excinfo:
        main(
            ["--issues-file", str(issue_file)],
            observer=observer,
        )

    assert excinfo.value.code == 1
    assert observer.events[-1].event_type == "session_finished"
    assert observer.events[-1].status == "interrupted"
    assert "jeeves: interrupted: interrupted" in capsys.readouterr().err


def test_tui_mode_runs_harness_in_background_and_updates_state_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-45-tui-runtime",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "045-issue.md"
    issue_file.write_text(
        "# Issue 45: Integrate TUI with harness runtime\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Integrate runtime\n",
        encoding="utf-8",
    )
    observer = CollectingObserver()
    backend = FakeBackend([], reports=[])
    captured_store: TuiSessionStateStore | None = None

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeBackend:
            return backend

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        nonlocal captured_store
        assert state_store is not None
        captured_store = state_store

        def run_until_completed(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            while state_store.state.status != "completed":
                threading.Event().wait(0.001)
            app.request_quit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_until_completed,
        )

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        _tmp_dir: Path,
        _backend: FakeBackend,
        manifest: RunManifest | None = None,
        resume_plan: object | None = None,
        observer: object | None = None,
        interruption_is_teardown_caused: object | None = None,
    ) -> int:
        del resume_plan, interruption_is_teardown_caused
        assert manifest is not None
        observer = cast(
            HarnessObserver, observer or getattr(_backend, "observer", None)
        )
        assert observer is not None
        emit_observer_event(
            observer,
            HarnessEvent(
                event_type="planned_task_snapshot_available",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                status="available",
                planned_tasks=(
                    loop_module.PlannedTaskObserverEntry(
                        issue_file=issue_file,
                        issue_title="Integrate TUI with harness runtime",
                        issue_heading="# Issue 45: Integrate TUI with harness runtime",
                        status="Open",
                        source_order=1,
                        acceptance_completed=0,
                        acceptance_total=1,
                        acceptance_criteria_items=(
                            AcceptanceCriterionItem(
                                text="Integrate runtime",
                                checked=False,
                            ),
                        ),
                    ),
                ),
            ),
        )
        for event_type, stage_name, status in (
            ("issue_selected", None, "selected"),
            ("issue_state_changed", "selection", "selected"),
            ("issue_state_changed", "implementation", "implementation_running"),
            ("stage_started", "implementation", "started"),
            ("stage_finished", "implementation", "completed"),
            ("issue_state_changed", "implementation", "implementation_done"),
            ("issue_state_changed", "quality_gates", "quality_gates_running"),
            ("stage_started", "quality_gates", "started"),
            ("stage_finished", "quality_gates", "completed"),
            ("issue_state_changed", "quality_gates", "quality_gates_done"),
            ("issue_state_changed", "review", "review_running"),
            ("stage_started", "review", "started"),
            ("stage_finished", "review", "completed"),
            ("issue_state_changed", "review", "review_done"),
        ):
            emit_observer_event(
                observer,
                HarnessEvent(
                    event_type=cast(Any, event_type),
                    timestamp=utc_timestamp(),
                    run_id=manifest.run_id,
                    iteration_number=1,
                    issue_file=issue_file,
                    issue_title="Integrate TUI with harness runtime",
                    issue_heading="# Issue 45: Integrate TUI with harness runtime",
                    stage_name=stage_name,
                    status=status,
                    artifact_paths=(manifest.path, manifest.timeline_path),
                ),
            )
        return 1

    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    result = main(
        ["--issues-file", str(issue_file), "--tui"],
        observer=observer,
    )

    assert result == 0
    assert captured_store is not None
    assert captured_store.state.status == "completed"
    assert len(captured_store.state.tasks) == 1
    task = captured_store.state.tasks[0]
    assert task.issue_title == "Integrate TUI with harness runtime"
    assert task.status == "completed"
    assert [stage.stage_name for stage in task.stages] == [
        "implementation",
        "quality_gates",
        "review",
    ]
    assert [event.event_type for event in observer.events[:3]] == [
        "session_started",
        "planned_task_snapshot_available",
        "issue_selected",
    ]
    output = capsys.readouterr()
    assert "Implemented issue: Integrate TUI with harness runtime" not in output.out


def test_tui_mode_prints_final_failure_after_app_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    worker_finished = threading.Event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_until_failed(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_finished.wait(timeout=5)
            app.exit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_until_failed,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        try:
            print("worker stdout should stay off the TUI screen")
            print("worker stderr should stay off the TUI screen", file=sys.stderr)
            die("quality gate failed", classification="validation_failed")
        finally:
            worker_finished.set()

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(SystemExit) as excinfo:
        main(["ignored"])

    output = capsys.readouterr()
    assert excinfo.value.code == 1
    assert "worker stdout should stay off the TUI screen" not in output.out
    assert "worker stderr should stay off the TUI screen" not in output.err
    assert "jeeves: validation_failed: quality gate failed" in output.err


def test_run_with_tui_cancels_and_waits_when_app_exits_without_quit_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    worker_released = threading.Event()
    cancellation_observed = threading.Event()
    result: dict[str, BaseException | int | None] = {"value": None}

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_without_quit_request(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            app.exit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_without_quit_request,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        worker_started.set()
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        cancellation_observed.set()
        assert worker_released.wait(timeout=5)
        raise InterruptedRunError()

    def run_target() -> None:
        try:
            result["value"] = run_with_tui(
                config,
                observer=CollectingObserver(),
                command_line_inputs=["ignored"],
            )
        except BaseException as error:
            result["value"] = error

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    runner = threading.Thread(target=run_target)
    runner.start()

    assert cancellation_observed.wait(timeout=5)
    assert runner.is_alive()

    worker_released.set()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert isinstance(result["value"], InterruptedRunError)


def test_tui_quit_requests_cancel_active_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        def run_and_quit(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            app.request_quit()
            assert app._exit_event.wait(timeout=5)

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_and_quit,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        raise InterruptedRunError()

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(SystemExit) as excinfo:
        main(["ignored"])

    assert excinfo.value.code == 1
    assert "jeeves: interrupted: interrupted" in capsys.readouterr().err


def test_run_with_tui_cleanup_after_quit_request_requests_cancel_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    cancel_calls = 0
    original_cancel = cli_module.BackendCancellationHandle.cancel

    def counting_cancel(self: Any) -> None:
        nonlocal cancel_calls
        cancel_calls += 1
        original_cancel(self)

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_and_quit(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            app.request_quit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_and_quit,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        raise InterruptedRunError()

    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        counting_cancel,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(InterruptedRunError):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )

    assert cancel_calls == 1


def test_backend_cancellation_handle_cancels_late_bound_backend_once() -> None:
    handle = BackendCancellationHandle()
    cancel_calls = 0

    class FakeBackend:
        def cancel(self) -> None:
            nonlocal cancel_calls
            cancel_calls += 1

    backend = FakeBackend()

    handle.request()
    handle.cancel()
    handle.bind(cast(Any, backend))
    handle.cancel()

    assert handle.requested is True
    assert cancel_calls == 1


def test_run_with_tui_quit_request_returns_before_backend_cancel_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    cancel_started = threading.Event()
    cancellation_observed = threading.Event()
    allow_cancel_return = threading.Event()
    quit_returned = threading.Event()
    app_exited = threading.Event()
    result: dict[str, BaseException | None] = {"error": None}
    original_cancel = cli_module.BackendCancellationHandle.cancel

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_and_quit(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            app.request_quit()
            quit_returned.set()
            assert app._exit_event.is_set()
            app_exited.set()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_and_quit,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        worker_started.set()
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        cancellation_observed.set()
        raise InterruptedRunError()

    def blocking_cancel(self: Any) -> None:
        cancel_started.set()
        assert allow_cancel_return.wait(timeout=5)
        original_cancel(self)

    def run_main() -> None:
        try:
            main(["ignored"])
        except BaseException as error:
            result["error"] = error

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main._stale_startup_issue_locks", lambda _root: ()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        blocking_cancel,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    runner = threading.Thread(target=run_main)
    runner.start()

    assert cancel_started.wait(timeout=5)
    assert cancellation_observed.wait(timeout=5)
    assert quit_returned.wait(timeout=5)
    assert app_exited.wait(timeout=5)
    assert runner.is_alive()

    allow_cancel_return.set()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert isinstance(result["error"], SystemExit)
    assert result["error"].code == 1
    assert "jeeves: interrupted: interrupted" in capsys.readouterr().err


def test_run_with_tui_waits_for_worker_completion_after_quit_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_released = threading.Event()
    quit_observed = threading.Event()
    app_exited = threading.Event()
    result: dict[str, BaseException | None] = {"error": None}

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        def run_and_quit(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            app.request_quit()
            assert app._exit_event.wait(timeout=5)
            app_exited.set()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_and_quit,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        quit_observed.set()
        assert worker_released.wait(timeout=5)
        raise InterruptedRunError()

    def run_main() -> None:
        try:
            main(["ignored"])
        except BaseException as error:
            result["error"] = error

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main._stale_startup_issue_locks", lambda _root: ()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    runner = threading.Thread(target=run_main)
    runner.start()

    assert quit_observed.wait(timeout=5)
    assert app_exited.wait(timeout=5)
    assert runner.is_alive()

    worker_released.set()
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert isinstance(result["error"], SystemExit)
    assert result["error"].code == 1
    assert "jeeves: interrupted: interrupted" in capsys.readouterr().err


def test_run_with_tui_ctrl_q_does_not_deadlock_when_worker_dispatch_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    quit_returned = threading.Event()
    app_instance: BlockingCallFromThreadFakeTuiApp | None = None
    result: dict[str, BaseException | int | None] = {"value": None}

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: (
            Callable[[BlockingCallFromThreadFakeTuiApp], None] | None
        ) = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> BlockingCallFromThreadFakeTuiApp:
        del state_store
        nonlocal app_instance

        def run_and_quit(app: BlockingCallFromThreadFakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            app.request_quit()
            quit_returned.set()

        app_instance = BlockingCallFromThreadFakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_and_quit,
        )
        return app_instance

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del command_line_inputs
        assert cancellation_handle is not None
        worker_started.set()
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        emit_observer_event(
            cast(HarnessObserver, observer),
            HarnessEvent(
                event_type="stage_finished",
                timestamp=utc_timestamp(),
                run_id="run-123",
                stage_name="implementation",
                status="completed",
            ),
        )
        raise InterruptedRunError()

    def run_target() -> None:
        try:
            result["value"] = run_with_tui(
                config,
                observer=CollectingObserver(),
                command_line_inputs=["ignored"],
            )
        except BaseException as error:
            result["value"] = error

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    runner = threading.Thread(target=run_target)
    runner.start()

    assert quit_returned.wait(timeout=5)
    assert app_instance is not None
    assert app_instance.callback_entered.wait(timeout=5)
    runner.join(timeout=5)

    assert not runner.is_alive()
    assert app_instance.callback_completed.is_set()
    assert isinstance(result["value"], InterruptedRunError)


def test_run_with_tui_returns_completed_worker_result_after_app_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_finished = threading.Event()
    cancel_calls = 0

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_after_completion(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_finished.wait(timeout=5)
            app.exit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_after_completion,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        worker_finished.set()
        return 0

    def counting_cancel(self: Any) -> None:
        nonlocal cancel_calls
        cancel_calls += 1

    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        counting_cancel,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    result = run_with_tui(
        config,
        observer=CollectingObserver(),
        command_line_inputs=["ignored"],
    )

    assert result == 0
    assert cancel_calls == 0


def test_run_with_tui_reraises_unexpected_worker_error_after_app_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    worker_released = threading.Event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_without_quit_request(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            app.exit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_without_quit_request,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        worker_started.set()
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        worker_released.set()
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(RuntimeError, match="boom"):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_run_with_tui_preserves_app_error_over_teardown_worker_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_and_fail(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_and_fail,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        worker_started.set()
        while not cancellation_handle.requested:
            threading.Event().wait(0.001)
        raise InterruptedRunError(teardown_caused=True)

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(RuntimeError, match="app boom"):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_run_with_tui_preserves_real_worker_error_over_app_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_failed = threading.Event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_after_worker_failure(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_failed.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_after_worker_failure,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        worker_failed.set()
        raise RuntimeError("worker boom")

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    with pytest.raises(RuntimeError, match="worker boom"):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_run_with_tui_preserves_real_worker_interrupt_over_app_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_unwinding = threading.Event()
    teardown_cancel_called = threading.Event()
    allow_worker_done_set = threading.Event()
    original_cancel = cli_module.BackendCancellationHandle.cancel
    real_event = threading.Event

    event_count = 0

    class BlockingWorkerDoneEvent(threading.Event):
        def set(self) -> None:
            assert allow_worker_done_set.wait(timeout=5)
            super().set()

    def event_factory() -> threading.Event:
        nonlocal event_count
        event_count += 1
        if event_count == 1:
            return BlockingWorkerDoneEvent()
        return real_event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_after_worker_interrupt_starts(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_unwinding.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_after_worker_interrupt_starts,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        worker_unwinding.set()
        assert not teardown_cancel_called.is_set()
        raise InterruptedRunError()

    def record_cancel(self: Any) -> None:
        teardown_cancel_called.set()
        original_cancel(self)
        allow_worker_done_set.set()

    monkeypatch.setattr("jeeves_core.cli.main.threading.Event", event_factory)
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        record_cancel,
    )

    with pytest.raises(InterruptedRunError):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )

    assert teardown_cancel_called.is_set()


def test_run_with_tui_preserves_worker_interrupt_during_inflight_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    cancel_started = threading.Event()
    worker_unwinding = threading.Event()
    original_cancel = cli_module.BackendCancellationHandle.cancel

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_and_fail(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_and_fail,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        worker_started.set()
        assert cancel_started.wait(timeout=5)
        worker_unwinding.set()
        raise InterruptedRunError()

    def block_cancel_until_worker_interrupts(self: Any) -> None:
        cancel_started.set()
        assert worker_unwinding.wait(timeout=5)
        original_cancel(self)

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        block_cancel_until_worker_interrupts,
    )

    with pytest.raises(InterruptedRunError):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_run_with_tui_preserves_app_error_when_worker_interrupts_after_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    cancel_requested = threading.Event()
    worker_interrupted = threading.Event()
    allow_cancel_return = threading.Event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_and_fail(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_and_fail,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs
        assert cancellation_handle is not None
        worker_started.set()
        assert cancel_requested.wait(timeout=5)
        worker_interrupted.set()
        raise InterruptedRunError(teardown_caused=True)

    def block_cancel_after_requested(self: Any) -> None:
        with self._lock:
            self._requested = True
            backend = self._backend
        del backend
        cancel_requested.set()
        assert worker_interrupted.wait(timeout=5)
        assert allow_cancel_return.wait(timeout=5)

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        block_cancel_after_requested,
    )

    allow_cancel_return.set()

    with pytest.raises(RuntimeError, match="app boom"):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_run_with_tui_preserves_real_worker_interrupt_if_catch_delayed_until_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    cancel_requested = threading.Event()
    original_cancel = cli_module.BackendCancellationHandle.cancel

    class BlockingWorkerResult:
        def __init__(self) -> None:
            self.exit_code: int | None = None
            self._error: BaseException | None = None
            self.teardown_interrupt_requested = False

        @property
        def error(self) -> BaseException | None:
            return self._error

        @error.setter
        def error(self, value: BaseException | None) -> None:
            if value is not None:
                assert cancel_requested.wait(timeout=5)
            self._error = value

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_and_fail(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_and_fail,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: Any = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        worker_started.set()
        raise InterruptedRunError()

    def record_cancel(self: Any) -> None:
        cancel_requested.set()
        original_cancel(self)

    monkeypatch.setattr("jeeves_core.cli.main.TuiWorkerResult", BlockingWorkerResult)
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.BackendCancellationHandle.cancel",
        record_cancel,
    )

    with pytest.raises(InterruptedRunError):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_run_with_tui_preserves_app_error_over_stage_interrupt_from_backend_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda _cwd=None: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda _cwd=None: "abc123"
    )
    issue_file = tmp_path / "062-issue.md"
    issue_text = "# Issue 62: Exit Jeeves loop when TUI exits\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    cancel_requested = threading.Event()
    selections = [IssueSelection(issue_file=issue_file, text=issue_text)]

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            self.observer = NO_OP_HARNESS_OBSERVER

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def run(self, _request: AgentRequest) -> AgentResult:
            worker_started.set()
            assert cancel_requested.wait(timeout=5)
            raise KeyboardInterrupt

        def cancel(self) -> None:
            cancel_requested.set()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store, on_quit_requested

        def run_and_fail(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            raise RuntimeError("app boom")

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            run_callback=run_and_fail,
        )

    def fake_find_next_issue_with_lock(
        *_args: object, **_kwargs: object
    ) -> object | None:
        if selections:
            return selections.pop(0)
        return None

    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_with_lock",
        fake_find_next_issue_with_lock,
    )

    with pytest.raises(RuntimeError, match="app boom"):
        run_with_tui(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["ignored"],
        )


def test_tui_worker_suppression_does_not_swallow_main_thread_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        display_mode="tui",
    )
    worker_started = threading.Event()
    release_worker = threading.Event()

    def fake_build_harness_app(
        state_store: TuiSessionStateStore | None = None,
        *,
        on_mount_callback: Callable[[FakeTuiApp], None] | None = None,
        on_quit_requested: Callable[[], None] | None = None,
    ) -> FakeTuiApp:
        del state_store

        def run_while_worker_active(app: FakeTuiApp) -> None:
            if app._on_mount_callback is not None:
                app._on_mount_callback(app)
            assert worker_started.wait(timeout=5)
            print("main thread output should remain visible")
            release_worker.set()
            app.request_quit()

        return FakeTuiApp(
            on_mount_callback=on_mount_callback,
            on_quit_requested=on_quit_requested,
            run_callback=run_while_worker_active,
        )

    def fake_run_configured_main(
        _config: Config,
        *,
        observer: object,
        command_line_inputs: list[str] | None = None,
        cancellation_handle: object = None,
    ) -> int:
        del observer, command_line_inputs, cancellation_handle
        print("worker stdout should stay off the TUI screen")
        print("worker stderr should stay off the TUI screen", file=sys.stderr)
        worker_started.set()
        assert release_worker.wait(timeout=5)
        return 0

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main._stale_startup_issue_locks", lambda _root: ()
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._load_startup_recovery_queue",
        lambda _locks: StartupRecoveryQueue(recoveries=(), actionable_locks=()),
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.build_harness_app", fake_build_harness_app
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main._run_configured_main",
        fake_run_configured_main,
    )

    main(["ignored"])

    output = capsys.readouterr()
    assert "main thread output should remain visible" in output.out
    assert "worker stdout should stay off the TUI screen" not in output.out
    assert "worker stderr should stay off the TUI screen" not in output.err


def test_main_explicit_resume_missing_manifest_still_reports_resume_manifest_not_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_manifest = tmp_path / "missing-explicit" / "run-manifest.json"

    with pytest.raises(SystemExit) as excinfo:
        main(["--resume", str(missing_manifest)])

    assert excinfo.value.code == 1
    output = capsys.readouterr().err
    assert "jeeves: resume_manifest_not_found:" in output
    assert str(missing_manifest) in output


def test_run_iteration_emits_failure_event_when_quality_gate_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-38-observer-events",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )

    def fake_run_quality_gate(
        *,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        stdout_path.write_text("gate stdout\n", encoding="utf-8")
        stderr_path.write_text("gate stderr\n", encoding="utf-8")
        return 1, 0.1

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "038-issue.md"
    issue_text = "# Issue 38: Add harness UI observer events\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        quality_gates=("poetry run pytest",),
    )
    observer = CollectingObserver()
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add harness UI observer events",
                    "Branch: issue-38-observer-events",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
                observer=observer,
            )

    assert [event.event_type for event in observer.events][-2:] == [
        "issue_state_changed",
        "failure",
    ]
    failure_event = observer.events[-1]
    assert failure_event.stage_name == "quality_gates"
    assert failure_event.failure_category == "validation_failed"
    assert "quality gate failed" in cast(str, failure_event.failure_message)


def test_main_emits_single_failure_event_for_loop_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_file = tmp_path / "038-issue.md"
    issue_file.write_text(
        "# Issue 38: Add harness UI observer events\n- **Status**: Open\n",
        encoding="utf-8",
    )
    observer = CollectingObserver()

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        _tmp_dir: Path,
        backend: object,
        manifest: RunManifest,
        _resume_plan: object = None,
        **_kwargs: object,
    ) -> int:
        emit_observer_event(
            cast(Any, backend).observer,
            HarnessEvent(
                event_type="failure",
                timestamp=utc_timestamp(),
                run_id=manifest.run_id,
                iteration_number=1,
                issue_file=issue_file,
                issue_title="Add harness UI observer events",
                stage_name="implementation",
                status="failed",
                failure_category="validation_failed",
                failure_message="quality gate failed: poetry run pytest (exit 1)",
                artifact_paths=(manifest.path, manifest.timeline_path),
            ),
        )
        die(
            "quality gate failed: poetry run pytest (exit 1)",
            classification="validation_failed",
            issue_title="Add harness UI observer events",
            stage="implementation",
        )

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.observer: object | None = None

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    with pytest.raises(SystemExit):
        main(
            ["--issues-file", str(issue_file)],
            observer=observer,
        )

    failure_events = [
        event.event_type for event in observer.events if event.event_type == "failure"
    ]
    assert failure_events == ["failure"]
    assert observer.events[-1].event_type == "session_finished"
    assert observer.events[-1].status == "failed"


def test_main_emits_top_level_failure_event_for_resume_validation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_file = tmp_path / "038-issue.md"
    issue_file.write_text(
        "# Issue 38: Add harness UI observer events\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()

    def fake_validate_resume_plan(_config: Config, _manifest: RunManifest) -> object:
        raise loop_module.ResumeValidationError(
            "resume_lock_conflict",
            "resume lock conflict",
        )

    monkeypatch.setattr(
        "jeeves_core.cli.main.validate_resume_plan", fake_validate_resume_plan
    )

    with pytest.raises(SystemExit):
        main(["--resume", str(manifest.path)], observer=observer)

    assert [event.event_type for event in observer.events] == [
        "failure",
        "session_finished",
    ]
    failure_event = observer.events[0]
    assert failure_event.stage_name is None
    assert failure_event.failure_category == "resume_lock_conflict"
    assert failure_event.failure_message == "resume lock conflict"
    assert observer.events[-1].status == "failed"


def test_main_emits_top_level_failure_event_for_backend_startup_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_file = tmp_path / "038-issue.md"
    issue_file.write_text(
        "# Issue 38: Add harness UI observer events\n- **Status**: Open\n",
        encoding="utf-8",
    )
    observer = CollectingObserver()

    class FailingBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            return None

        def __enter__(self) -> "FailingBackendContext":
            raise RuntimeError("backend startup failed")

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FailingBackendContext)

    with pytest.raises(SystemExit):
        main(
            ["--issues-file", str(issue_file)],
            observer=observer,
        )

    assert [event.event_type for event in observer.events] == [
        "session_started",
        "failure",
        "session_finished",
    ]
    failure_event = observer.events[1]
    assert failure_event.stage_name is None
    assert failure_event.failure_category == "internal_error"
    assert failure_event.failure_message == (
        "internal harness error: RuntimeError: backend startup failed"
    )
    assert observer.events[-1].status == "failed"


def test_run_iteration_emits_interruption_event_without_opencode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-38-observer-events",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "038-issue.md"
    issue_text = "# Issue 38: Add harness UI observer events\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
    )
    observer = CollectingObserver()

    class InterruptingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            request.output_file.write_text("partial output\n", encoding="utf-8")
            raise KeyboardInterrupt

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError):
            run_iteration(
                config,
                log,
                tmp_path,
                InterruptingBackend(),
                1,
                issue_file,
                issue_text,
                observer=observer,
            )

    assert [event.event_type for event in observer.events][-2:] == [
        "issue_state_changed",
        "interruption",
    ]
    interruption_event = observer.events[-1]
    assert interruption_event.stage_name == "implementation"
    assert interruption_event.status == "interrupted"
    assert interruption_event.failure_message == "interrupted during implementation"


def test_main_classifies_observer_callback_errors_as_internal_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    issue_file = tmp_path / "038-issue.md"
    issue_file.write_text(
        "# Issue 38: Add harness UI observer events\n- **Status**: Open\n",
        encoding="utf-8",
    )

    class ExplodingObserver:
        def on_event(self, _event: HarnessEvent) -> None:
            raise RuntimeError("boom")

    with pytest.raises(SystemExit) as excinfo:
        main(
            ["--issues-file", str(issue_file)],
            observer=ExplodingObserver(),
        )

    assert excinfo.value.code == 1
    assert (
        "jeeves: internal_error: internal harness error: ObserverDispatchError: "
        "observer callback failed "
        "for event session_started" in capsys.readouterr().err
    )


def test_main_classifies_startup_lock_audit_observer_callback_errors_as_internal_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "038-issue.md"
    issue_file.write_text(
        "# Issue 38: Add harness UI observer events\n- **Status**: Open\n",
        encoding="utf-8",
    )
    artifact_path = tmp_path / "artifacts" / "run-stale"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    manager = IssueLockManager(tmp_path / ".jeeves-locks")
    stale_lock = manager.lock_path_for_issue(issue_file, "Explode during stale audit")
    stale_lock.parent.mkdir(parents=True, exist_ok=True)
    stale_lock.write_text(
        json.dumps(
            {
                "issue_id": issue_identity_key(
                    issue_file,
                    "Explode during stale audit",
                ),
                "issue_file": str(issue_file.resolve()),
                "issue_title": "Explode during stale audit",
                "run_id": "run-stale",
                "process_id": 999999,
                "hostname": socket.gethostname(),
                "started_at": "2026-07-26T00:00:00+00:00",
                "artifact_path": str(artifact_path.resolve()),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class ExplodingObserver:
        def on_event(self, _event: HarnessEvent) -> None:
            raise RuntimeError("boom")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.in_git_repository", lambda _cwd: True)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.shutil.which", lambda _name: "/usr/bin/opencode"
    )

    with pytest.raises(SystemExit) as excinfo:
        main(
            [
                "--issues-file",
                str(issue_file),
                "--dry-run",
            ],
            observer=ExplodingObserver(),
        )

    assert excinfo.value.code == 1
    assert (
        "jeeves: internal_error: internal harness error: ObserverDispatchError: "
        "observer callback failed "
        "for event failure" in capsys.readouterr().err
    )


def test_run_loop_releases_issue_lock_after_completed_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "030-issue.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 30: Add issue locking",
                "",
                "- **Status**: Open",
                "- **Acceptance criteria**:",
                "  - [ ] Add locking",
                "",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add issue locking",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add issue locking",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    lock_manager = loop_module.issue_lock_manager(tmp_path)
    lock_owner = loop_module.issue_lock_owner(manifest)
    lease = lock_manager.acquire(
        issue_file=issue_file,
        issue_title="Add issue locking",
        owner=lock_owner,
    )
    selections = [
        IssueSelection(
            issue_file=issue_file,
            text=issue_file.read_text(encoding="utf-8"),
            lock=lease,
        ),
        None,
    ]
    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_with_lock",
        lambda *_args, **_kwargs: selections.pop(0),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest)

    assert manifest.completed_iterations == 1
    assert list((tmp_path / ".jeeves-locks").glob("*.lock.json")) == []
    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    assert issue_entry["issue_lock"] is not None
    assert issue_entry["issue_lock"]["issue_id"] == issue_entry["issue_id"]


def test_run_loop_records_provider_metadata_from_selected_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_file = tmp_path / "094-remote.md"
    issue_text = (
        "# Issue 94: Remote provider identity\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Keep provider metadata in live runs\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Remote provider identity",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Remote provider identity",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="94",
        display_ref="acme/widgets#94",
    )
    lock_manager = loop_module.issue_lock_manager(tmp_path)
    lock_owner = loop_module.issue_lock_owner(manifest)
    lease = lock_manager.acquire(
        issue_file=issue_file,
        issue_title="Remote provider identity",
        owner=lock_owner,
        issue_ref=issue_ref,
        source_url="https://github.example/acme/widgets/issues/94",
    )
    selections = [
        IssueSelection(
            issue_file=issue_file,
            text=issue_text,
            lock=lease,
            issue_ref=issue_ref,
            source_url="https://github.example/acme/widgets/issues/94",
            source_label="GitHub acme/widgets#94",
            workfile_path=issue_file,
        ),
        None,
    ]
    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_with_lock",
        lambda *_args, **_kwargs: selections.pop(0),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            observer=observer,
        )

    assert manifest.completed_iterations == 1
    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    assert issue_entry["provider_ref"] == {
        "provider_name": "github",
        "provider_source": "acme/widgets",
        "native_issue_id": "94",
        "stable_key": "acme/widgets#94",
        "display_ref": "acme/widgets#94",
    }
    assert issue_entry["provider_name"] == "github"
    assert issue_entry["provider_issue_id"] == "acme/widgets#94"
    assert issue_entry["provider_issue_ref"] == "acme/widgets#94"
    assert issue_entry["source_label"] == "GitHub acme/widgets#94"
    assert issue_entry["source_url"] == "https://github.example/acme/widgets/issues/94"
    assert issue_entry["workfile_path"] == "094-remote.md"
    issue_selected = next(
        event for event in observer.events if event.event_type == "issue_selected"
    )
    assert issue_selected.provider_name == "github"
    assert issue_selected.provider_issue_id == "acme/widgets#94"
    assert issue_selected.provider_issue_ref == "acme/widgets#94"
    assert issue_selected.source_label == "GitHub acme/widgets#94"
    assert issue_selected.workfile_path == issue_file


def test_run_loop_resumes_when_implementation_never_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_text = (
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Resume task\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add resumable runs",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert [request.output_file.name for request in requests] == [
        "iteration-001-implement.output",
        "iteration-001-review.output",
    ]


def test_run_loop_resumes_review_after_completed_implementation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-24-resume"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_text = (
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Resume task\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: issue-24-resume",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(issue_file)
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add resumable runs",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert [request.output_file.name for request in requests] == [
        "iteration-001-review.output"
    ]
    assert manifest.selected_issues[0]["pipeline_cursor"] == {
        "issue_id": issue_identity_key(issue_file, "Add resumable runs"),
        "group_id": issue_identity_key(issue_file, "Add resumable runs"),
        "atomic_task_id": issue_identity_key(issue_file, "Add resumable runs"),
        "issue_file": "024-issue.md",
        "cycle_number": 1,
        "stage_name": "commit",
        "status": "completed",
        "attempt_number": 1,
    }


def test_run_loop_resumed_review_preserves_provider_completion_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-89-resume"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "089-issue.md"
    issue_text = "# Issue 89: Add remote label claim lifecycle\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add remote label claim lifecycle",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add remote label claim lifecycle",
                    "Branch: issue-89-resume",
                    "Changed files: def456",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(issue_file)
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add remote label claim lifecycle",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    complete_calls = 0

    def complete() -> None:
        nonlocal complete_calls
        complete_calls += 1

    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
            issue_lifecycle=IssueLifecycle(complete=complete),
        )

    assert manifest.completed_iterations == 1
    assert complete_calls == 1
    assert [request.output_file.name for request in requests] == [
        "iteration-001-review.output"
    ]


def test_main_resume_rehydrates_issue_lifecycle_for_run_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "089-issue.md"
    issue_file.write_text(
        "# Issue 89: Add remote label claim lifecycle\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    completion_marker = tmp_path / "completion-marker.txt"
    manifest.record_issue_source_config(
        ResumableIssueSourceConfig(
            issues_file=issue_file,
            issues_dir=None,
            completion_marker=completion_marker,
            expected_manifest_path=manifest.path,
        )
    )

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.observer: object | None = None

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        _tmp_dir: Path,
        _backend: object,
        _manifest: RunManifest,
        _resume_plan: object = None,
        **kwargs: object,
    ) -> int:
        assert isinstance(_config.issue_source, ResumableIssueSourceConfig)
        lifecycle = cast(IssueLifecycle | None, kwargs.get("issue_lifecycle"))
        assert lifecycle is not None
        lifecycle.complete()
        return 1

    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.validate_resume_plan", lambda *_args: object()
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    assert main(["--resume", str(manifest.path)]) == 0
    assert completion_marker.read_text(encoding="utf-8") == "complete\n"


def test_resume_manifest_keeps_issue_source_auth_unredacted_for_resume(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "089-issue.md"
    issue_file.write_text(
        "# Issue 89: Add remote label claim lifecycle\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
        redactor=cli_module.build_redactor((r"TOPSECRET-\d+",)),
    )
    manifest.record_issue_source_config(
        ResumableIssueSourceConfig(
            issues_file=issue_file,
            issues_dir=None,
            provider_token="TOPSECRET-42",
        )
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add remote label claim lifecycle",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    manifest.record_issue_failure(
        issue_index,
        failure_category="note",
        failure_message="custom marker TOPSECRET-42",
    )

    stored_data = json.loads(manifest.path.read_text(encoding="utf-8"))
    assert stored_data["selected_issues"][0]["failure_message"] == (
        "custom marker [REDACTED]"
    )
    assert stored_data["issue_source"]["fields"]["provider_token"] == "TOPSECRET-42"

    restored_config = cli_module._config_from_resume_manifest(
        RunManifest.load(manifest.path),
        resume_manifest=manifest.path,
        dry_run=False,
        dry_run_artifact_dir=None,
        on_error=lambda message: pytest.fail(message),
    )

    assert isinstance(restored_config.issue_source, ResumableIssueSourceConfig)
    assert restored_config.issue_source.provider_token == "TOPSECRET-42"


def test_resume_manifest_restores_stored_pull_request_provider_before_reparsing_config(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "089-issue.md"
    issue_file.write_text(
        "# Issue 89: Add remote label claim lifecycle\n- **Status**: Open\n",
        encoding="utf-8",
    )
    config_path = write_provider_config(
        tmp_path,
        {
            "providers": {
                "jira-source": {
                    "kind": "jira",
                    "base_url": "https://jira.example.com",
                    "jql": "project = JEEVES",
                }
            },
            "pull_request_providers": {
                "github-pr": {
                    "kind": "github",
                    "repo": "acme/widgets",
                    "base_branch": "main",
                    "token_env": "GITHUB_TOKEN",
                }
            },
            "opencode": {"model": "openai/gpt-5.4"},
        },
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--config",
            str(config_path),
            "--provider",
            "jira-source",
            "--pr-provider",
            "github-pr",
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_source_config(
        ResumableIssueSourceConfig(
            issues_file=issue_file,
            issues_dir=None,
            provider_token="TOPSECRET-42",
        )
    )
    manifest.record_pull_request_provider_config(
        PullRequestProviderConfig(
            kind="github",
            repo="acme/widgets",
            base_branch="main",
            token_env="GITHUB_TOKEN",
        )
    )
    write_provider_config(
        tmp_path,
        {
            "providers": {
                "jira-source": {
                    "kind": "jira",
                    "base_url": "https://jira.example.com",
                    "jql": "project = JEEVES",
                }
            },
            "pull_request_providers": {},
            "opencode": {"model": "openai/gpt-5.4"},
        },
    )

    restored_config = cli_module._config_from_resume_manifest(
        RunManifest.load(manifest.path),
        resume_manifest=manifest.path,
        dry_run=False,
        dry_run_artifact_dir=None,
        on_error=lambda message: pytest.fail(message),
    )

    assert isinstance(restored_config.issue_source, ResumableIssueSourceConfig)
    assert restored_config.issue_source.provider_token == "TOPSECRET-42"
    assert restored_config.pull_request_provider == PullRequestProviderConfig(
        kind="github",
        repo="acme/widgets",
        base_branch="main",
        token_env="GITHUB_TOKEN",
    )


def test_main_resume_keeps_issue_source_auth_when_rehydrating_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "089-issue.md"
    issue_file.write_text(
        "# Issue 89: Add remote label claim lifecycle\n- **Status**: Open\n",
        encoding="utf-8",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
        redactor=cli_module.build_redactor((r"TOPSECRET-\d+",)),
    )
    completion_marker = tmp_path / "completion-marker.txt"
    manifest.record_issue_source_config(
        ResumableIssueSourceConfig(
            issues_file=issue_file,
            issues_dir=None,
            completion_marker=completion_marker,
            expected_manifest_path=manifest.path,
            provider_token="TOPSECRET-42",
        )
    )

    class FakeBackendContext:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.observer: object | None = None

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        _tmp_dir: Path,
        _backend: object,
        _manifest: RunManifest,
        _resume_plan: object = None,
        **kwargs: object,
    ) -> int:
        assert isinstance(_config.issue_source, ResumableIssueSourceConfig)
        assert _config.issue_source.provider_token == "TOPSECRET-42"
        lifecycle = cast(IssueLifecycle | None, kwargs.get("issue_lifecycle"))
        assert lifecycle is not None
        lifecycle.complete()
        return 1

    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root", lambda _cwd: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.validate_resume_plan", lambda *_args: object()
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    assert main(["--resume", str(manifest.path)]) == 0
    assert completion_marker.read_text(encoding="utf-8") == "complete\nTOPSECRET-42\n"


def test_validate_resume_plan_allows_issue_body_edits_when_identity_still_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_git_runtime(
        monkeypatch, repository_root=tmp_path, branch="main", commit="abc123"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: draft note",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )

    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Action plan**: changed body only",
                "- **Results**: changed body only",
            ]
        ),
        encoding="utf-8",
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.issue_title == "Add resumable runs"
    assert plan.issue_text.startswith("# Issue 24: Add resumable runs\n")


def test_validate_resume_plan_refuses_when_issue_identity_no_longer_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_git_runtime(
        monkeypatch, repository_root=tmp_path, branch="main", commit="abc123"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Resume task\n",
        encoding="utf-8",
    )
    moved_issue_file = tmp_path / "024-renamed.md"
    moved_issue_file.write_text(
        "# Issue 24: Add resumable runs\n- **Status**: Open\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=moved_issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    issue_entry = manifest.selected_issues[0]
    issue_entry["issue_file"] = "024-renamed.md"
    issue_entry["execution_issue_file"] = "024-renamed.md"
    issue_entry["original_issue_file"] = None
    manifest._write()

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "resume_issue_identity_mismatch"


def test_validate_resume_plan_allows_worktree_execution_path_when_original_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n- **Status**: Open\n",
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        issue_file.read_text(encoding="utf-8"), encoding="utf-8"
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.issue_title == "Add resumable runs"
    assert plan.issue_file == worktree_issue_file.resolve()


def test_validate_resume_plan_rejects_worktree_resume_when_original_title_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n- **Status**: Open\n",
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        issue_file.read_text(encoding="utf-8"), encoding="utf-8"
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    issue_file.write_text(
        "# Issue 24: Add renamed resumable runs\n- **Status**: Open\n",
        encoding="utf-8",
    )

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "resume_issue_title_mismatch"


def test_validate_resume_plan_allows_provider_backed_issue_when_title_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Resume task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="antki/jeeves",
        native_issue_id="24",
        display_ref="github:antki/jeeves#24",
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        issue_ref=issue_ref,
        source_url="https://github.example/antki/jeeves/issues/24",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    issue_file.write_text(
        "# Issue 24: Add renamed resumable runs\n- **Status**: Open\n",
        encoding="utf-8",
    )

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.issue_heading == "# Issue 24: Add renamed resumable runs"
    assert plan.issue_title == "Add renamed resumable runs"
    assert plan.issue_ref == issue_ref
    assert plan.source_url == "https://github.example/antki/jeeves/issues/24"


def test_run_loop_resumes_remote_selected_state_when_claim_label_is_still_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="95",
        display_ref="acme/widgets#95",
    )
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#95: Resume remote issue",
            "",
            "- **Status**: Open",
            "- **Acceptance criteria**:",
            "  - [ ] Resume selected remote issue",
            "",
        ]
    )
    manifest, _issue_index, workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "remote-selected-run",
        issue_ref=issue_ref,
        issue_text=issue_text,
    )
    config = make_github_resume_config(
        resume_manifest=manifest.path,
    )
    claim_calls: list[IssueProviderRef] = []
    requests: list[AgentRequest] = []

    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.get_issue",
        lambda _self, _issue_ref: cast(
            Any,
            type("RemoteIssue", (), {"labels": ("ready", "jeeves/in-progress")})(),
        ),
    )
    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.claim",
        lambda _self, claim_issue_ref: claim_calls.append(claim_issue_ref),
    )
    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.complete",
        lambda _self, _issue_ref: None,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_planned_snapshot",
        lambda **_kwargs: (),
    )
    interrupt_idle_wait(monkeypatch)
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Resume remote issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Resume remote issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=lambda: mark_first_acceptance_completed(workfile),
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert claim_calls == []
    assert manifest.completed_iterations == 1
    assert "Resume remote issue" in requests[0].prompt


def test_validate_resume_plan_refuses_remote_selected_resume_when_claim_label_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="95",
        display_ref="acme/widgets#95",
    )
    manifest, _issue_index, _workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "remote-selected-unclaimed-run",
        issue_ref=issue_ref,
        issue_text=(
            "# Issue acme/widgets#95: Resume remote issue\n\n- **Status**: Open\n"
        ),
    )
    config = make_github_resume_config(
        resume_manifest=manifest.path,
    )
    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.get_issue",
        lambda _self, _issue_ref: cast(
            Any,
            type("RemoteIssue", (), {"labels": ("ready",)})(),
        ),
    )

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "resume_issue_unclaimed"
    assert issue_ref.display_ref in error.value.detail


def test_run_loop_resumes_remote_review_pending_from_materialized_workfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda *_args: "issue-95-remote-review",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "def456"
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="96",
        display_ref="acme/widgets#96",
    )
    issue_text = "\n".join(
        [
            "# Issue acme/widgets#96: Review remote issue",
            "",
            "- **Status**: Open",
            "- **Results**: materialized remote workfile",
            "- **Acceptance criteria**:",
            "  - [ ] Review resumed remote issue",
            "",
        ]
    )
    manifest, issue_index, workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "remote-review-run",
        issue_ref=issue_ref,
        issue_text=issue_text,
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Review remote issue",
                    "Branch: issue-95-remote-review",
                    "Changed files: def456",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(workfile)
    config = make_github_resume_config(
        resume_manifest=manifest.path,
    )
    requests: list[AgentRequest] = []
    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.get_issue",
        lambda _self, _issue_ref: cast(
            Any,
            type("RemoteIssue", (), {"labels": ("ready", "jeeves/in-progress")})(),
        ),
    )
    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.complete",
        lambda _self, _issue_ref: None,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_planned_snapshot",
        lambda **_kwargs: (),
    )
    interrupt_idle_wait(monkeypatch)
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Review remote issue",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(workfile),
    )

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert requests[0].output_file.name == "iteration-001-review.output"
    assert "materialized remote workfile" in requests[0].prompt


def test_validate_resume_plan_refuses_remote_resume_without_provider_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="97",
        display_ref="acme/widgets#97",
    )
    manifest, _issue_index, _workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "remote-missing-creds-run",
        issue_ref=issue_ref,
        issue_text="# Issue acme/widgets#97: Missing creds\n\n- **Status**: Open\n",
    )
    config = make_github_resume_config(
        resume_manifest=manifest.path,
        token_env="JEEVES_TEST_GITHUB_TOKEN_MISSING",
    )
    monkeypatch.delenv("JEEVES_TEST_GITHUB_TOKEN_MISSING", raising=False)

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "missing_credentials"
    assert "provider credentials are missing" in error.value.detail


def test_validate_resume_plan_refuses_remote_resume_when_issue_is_already_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="acme/widgets",
        native_issue_id="98",
        display_ref="acme/widgets#98",
    )
    manifest, _issue_index, _workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "remote-done-run",
        issue_ref=issue_ref,
        issue_text="# Issue acme/widgets#98: Done remotely\n\n- **Status**: Open\n",
    )
    config = make_github_resume_config(
        resume_manifest=manifest.path,
    )
    monkeypatch.setattr(
        "jeeves_core.providers.github.GitHubIssueProvider.get_issue",
        lambda _self, _issue_ref: cast(
            Any,
            type("RemoteIssue", (), {"labels": ("ready", "jeeves/done")})(),
        ),
    )

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "resume_issue_done"
    assert issue_ref.display_ref in error.value.detail


def test_validate_resume_plan_refuses_cursor_that_skips_missing_earlier_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_git_runtime(
        monkeypatch, repository_root=tmp_path, branch="main", commit="abc123"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Resume task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest, issue_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "resume-run",
        issue_file=issue_file,
        issue_title="Add resumable runs",
    )
    attempt_dir = tmp_path / "resume-run" / "iteration-001-review-attempt-1"
    attempt_dir.mkdir(parents=True)
    prompt_snapshot = attempt_dir / "iteration-001-review.prompt.md"
    raw_output = attempt_dir / "iteration-001-review.output"
    prompt_snapshot.write_text("prompt", encoding="utf-8")
    raw_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=prompt_snapshot,
        raw_output=raw_output,
    )
    manifest.record_issue_state(issue_index, "review_running")

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "resume_manifest_invalid"
    assert error.value.detail == (
        "manifest pipeline cursor skips earlier stage records in same cycle"
    )


def test_validate_resume_plan_restarts_commit_after_completed_commit_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_git_runtime(
        monkeypatch, repository_root=tmp_path, branch="main", commit="abc123"
    )
    issue_file = tmp_path / "130-commit-resume.md"
    issue_file.write_text(
        "# Issue 130: Commit resume\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Commit finished\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest, issue_index = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "resume-run",
        issue_file=issue_file,
        issue_title="Commit resume",
    )

    def record_completed_stage(
        stage_name: str,
        *,
        stage_kind: str,
        parsed_report: object,
    ) -> None:
        attempt_dir = tmp_path / "resume-run" / f"iteration-001-{stage_name}"
        attempt_dir.mkdir(parents=True)
        prompt_snapshot = attempt_dir / "prompt.md"
        raw_output = attempt_dir / "output"
        prompt_snapshot.write_text("prompt", encoding="utf-8")
        raw_output.write_text("output", encoding="utf-8")
        manifest.record_stage_start(
            issue_index,
            stage_name=stage_name,
            stage_kind=stage_kind,
            prompt_snapshot=prompt_snapshot,
            raw_output=raw_output,
        )
        manifest.record_stage_finish(
            issue_index,
            stage_name=stage_name,
            status="completed",
            returncode=0,
            final_report_text="completed",
            parsed_report=parsed_report,
            usage=UsageTotals(total_tokens=1),
            elapsed_seconds=0.1,
        )

    record_completed_stage(
        "implementation",
        stage_kind="model",
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text("Commit resume", branch="main")
        ),
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    record_completed_stage("quality_gates", stage_kind="procedural", parsed_report={})
    manifest.record_issue_state(issue_index, "quality_gates_done")
    record_completed_stage(
        "review",
        stage_kind="model",
        parsed_report=loop_module.parse_review_report(
            review_report_text("Commit resume")
        ),
    )
    manifest.record_issue_state(issue_index, "review_done")
    manifest.record_issue_state(issue_index, "commit_running")
    record_completed_stage("commit", stage_kind="procedural", parsed_report={})

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "review_done"
    assert loop_module.pipeline_stages()[plan.start_stage_index].name == "commit"


def test_validate_resume_plan_wraps_jira_provider_http_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda *_args: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    issue_ref = make_provider_ref(
        provider_name="jira",
        provider_source="https://jira.example.com",
        native_issue_id="APP-98",
        display_ref="APP-98",
    )
    manifest, _issue_index, _workfile = create_remote_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=tmp_path / "remote-jira-http-error-run",
        issue_ref=issue_ref,
        issue_text="# Issue APP-98: Jira resume issue\n\n- **Status**: Open\n",
    )
    issue_entry = manifest.selected_issues[0]
    issue_entry["issue_provider_type"] = "jira"
    issue_entry["provider_name"] = "jira"
    issue_entry["provider_issue_id"] = issue_ref.stable_key
    issue_entry["provider_issue_ref"] = issue_ref.display_ref
    issue_entry["source_label"] = f"JIRA {issue_ref.display_ref}"
    issue_entry["source_url"] = "https://jira.example.com/browse/APP-98"
    manifest._write()
    config = make_jira_resume_config(
        resume_manifest=manifest.path,
    )
    monkeypatch.setenv("JIRA_EMAIL", "jira@example.com")
    monkeypatch.setenv("JEEVES_TEST_JIRA_TOKEN", "test-token")

    def raise_provider_http_error(_self: Any, _issue_ref: Any) -> Any:
        raise ProviderHttpError(
            classification="request_failed",
            message="JIRA request failed with HTTP 503",
            method="GET",
            url="https://jira.example.com/rest/api/2/issue/APP-98",
            status_code=503,
        )

    monkeypatch.setattr(
        "jeeves_core.providers.jira.JiraIssueProvider.fetch_issue",
        raise_provider_http_error,
    )

    with pytest.raises(loop_module.ResumeValidationError) as error:
        loop_module.validate_resume_plan(config, manifest)

    assert error.value.classification == "request_failed"
    assert error.value.detail == (
        "JIRA provider request failed HTTP 503: JIRA request failed with HTTP 503"
    )


def test_run_loop_resumes_worktree_implementation_with_execution_issue_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: original source snapshot",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: worktree execution copy",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source body changed after interruption",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    requests: list[AgentRequest] = []
    class Backend:
        def __init__(self) -> None:
            self._reports = [
                "\n".join(
                    [
                        "Implemented issue: Add resumable runs",
                        "Branch: main",
                        "Changed files: abc123",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                "\n".join(
                    [
                        "Reviewed issue: Add resumable runs",
                        "Base commit: abc123",
                        "Findings: none",
                        "Review notes: none",
                    ]
                ),
            ]

        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            mark_first_acceptance_completed(worktree_issue_file)
            return AgentResult(
                returncode=0,
                report=self._reports.pop(0),
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.25,
            )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            Backend(),
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert "- **Results**: worktree execution copy" in requests[0].prompt
    assert "source body changed after interruption" not in requests[0].prompt


def test_run_loop_resumes_selected_worktree_with_updated_source_issue_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: original source snapshot",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: worktree execution copy",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source body changed before implementation",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    requests: list[AgentRequest] = []
    class Backend:
        def __init__(self) -> None:
            self._reports = [
                "\n".join(
                    [
                        "Implemented issue: Add resumable runs",
                        "Branch: main",
                        "Changed files: abc123",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                "\n".join(
                    [
                        "Reviewed issue: Add resumable runs",
                        "Base commit: abc123",
                        "Findings: none",
                        "Review notes: none",
                    ]
                ),
            ]

        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            mark_first_acceptance_completed(worktree_issue_file)
            return AgentResult(
                returncode=0,
                report=self._reports.pop(0),
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.25,
            )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            Backend(),
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert "source body changed before implementation" in requests[0].prompt
    assert "worktree execution copy" not in requests[0].prompt


def test_run_loop_resumes_selected_worktree_with_synced_review_issue_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: original source snapshot",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: stale worktree execution copy",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source body changed before implementation",
                "- **Acceptance criteria**:",
                "  - [ ] Resume task",
            ]
        ),
        encoding="utf-8",
    )
    requests: list[AgentRequest] = []

    class Backend:
        def __init__(self) -> None:
            self._reports = [
                "\n".join(
                    [
                        "Implemented issue: Add resumable runs",
                        "Branch: main",
                        "Changed files: abc123",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                ),
                "\n".join(
                    [
                        "Reviewed issue: Add resumable runs",
                        "Base commit: abc123",
                        "Findings: none",
                        "Review notes: none",
                    ]
                ),
            ]

        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            mark_first_acceptance_completed(worktree_issue_file)
            return AgentResult(
                returncode=0,
                report=self._reports.pop(0),
                usage=UsageTotals(total_tokens=3),
                elapsed_seconds=0.25,
            )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            Backend(),
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert "source body changed before implementation" in requests[1].prompt
    assert "stale worktree execution copy" not in requests[1].prompt
    assert "source body changed before implementation" in worktree_issue_file.read_text(
        encoding="utf-8"
    )


def test_run_loop_resumes_provider_backed_review_after_source_title_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-24-resume"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source issue snapshot",
            ]
        ),
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: worktree execution copy",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="antki/jeeves",
        native_issue_id="24",
        display_ref="github:antki/jeeves#24",
    )
    issue_index = manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        issue_ref=issue_ref,
        source_url="https://github.example/antki/jeeves/issues/24",
        issue_heading="# Issue 24: Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: issue-24-resume",
                    "Changed files: def456",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(worktree_issue_file)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add renamed resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source issue renamed after implementation",
            ]
        ),
        encoding="utf-8",
    )
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add renamed resumable runs",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert requests[0].output_file.name == "iteration-001-review.output"
    assert "# Issue 24: Add renamed resumable runs" in requests[0].prompt
    assert "worktree execution copy" in requests[0].prompt
    assert (
        worktree_issue_file.read_text(encoding="utf-8").splitlines()[0]
        == "# Issue 24: Add renamed resumable runs"
    )


def test_validate_resume_plan_allows_provider_backed_dry_run_review_after_title_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-24-resume"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "docs" / "issues" / "024-issue.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source issue snapshot",
            ]
        ),
        encoding="utf-8",
    )
    worktree_dir = tmp_path / "worktrees" / "issue-24"
    worktree_issue_file = worktree_dir / "docs" / "issues" / issue_file.name
    worktree_issue_file.parent.mkdir(parents=True)
    worktree_issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: stale worktree review copy",
            ]
        ),
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=worktree_dir,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_ref = make_provider_ref(
        provider_name="github",
        provider_source="antki/jeeves",
        native_issue_id="24",
        display_ref="github:antki/jeeves#24",
    )
    issue_index = manifest.record_issue_selection(
        issue_file=worktree_issue_file,
        original_issue_file=issue_file,
        issue_title="Add resumable runs",
        issue_ref=issue_ref,
        source_url="https://github.example/antki/jeeves/issues/24",
        issue_heading="# Issue 24: Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: issue-24-resume",
                    "Changed files: def456",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(worktree_issue_file)
    issue_file.write_text(
        "\n".join(
            [
                "# Issue 24: Add renamed resumable runs",
                "",
                "- **Status**: Open",
                "- **Results**: source issue renamed after implementation",
            ]
        ),
        encoding="utf-8",
    )

    plan = loop_module.validate_resume_plan(
        config,
        manifest,
        sync_issue_file=False,
    )

    assert plan.resume_state == "implementation_done"
    assert plan.issue_heading == "# Issue 24: Add renamed resumable runs"
    assert plan.issue_title == "Add renamed resumable runs"
    assert "stale worktree review copy" in plan.issue_text
    assert (
        worktree_issue_file.read_text(encoding="utf-8").splitlines()[0]
        == "# Issue 24: Add resumable runs"
    )


def test_run_loop_resumes_remaining_quality_gates_before_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_git_runtime(
        monkeypatch,
        repository_root=tmp_path,
        branch="issue-27-quality-gates",
        commit="def456",
    )
    gate_events: list[str] = []

    def fake_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        gate_events.append(command)
        stdout_path.write_text(f"stdout for {command}\n", encoding="utf-8")
        stderr_path.write_text(f"stderr for {command}\n", encoding="utf-8")
        return 0, 0.1

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "027-issue.md"
    issue_text = (
        "# Issue 27: Add harness-owned quality gates\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Run quality gates\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        quality_gates=("poetry run pytest", "poetry run mypy"),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--quality-gate",
            "poetry run pytest",
            "--quality-gate",
            "poetry run mypy",
        ],
        repository_root=tmp_path,
    )
    manifest.record_quality_gate_config(commands=config.runtime.quality_gates)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add harness-owned quality gates",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    manifest.record_issue_acceptance_criteria(
        issue_index,
        acceptance_criteria_items=parse_issue_text(issue_text).acceptance_criteria_items,
        acceptance_issue_status="Open",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add harness-owned quality gates",
                    "Branch: issue-27-quality-gates",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest; poetry run mypy",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_quality_gate_result(
        issue_index,
        command="poetry run pytest",
        stdout_path=tmp_path / "iteration-001-quality-gate-01.stdout",
        stderr_path=tmp_path / "iteration-001-quality-gate-01.stderr",
        exit_code=0,
        elapsed_seconds=0.1,
        status="completed",
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(issue_file)
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add harness-owned quality gates",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert gate_events == ["poetry run mypy"]
    assert [request.output_file.name for request in requests] == [
        "iteration-001-review.output"
    ]
    resumed_manifest = read_manifest(tmp_path)
    quality_gates = resumed_manifest["selected_issues"][0]["quality_gates"]
    assert [entry["command"] for entry in quality_gates] == [
        "poetry run pytest",
        "poetry run mypy",
    ]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "Quality gates already completed: 1/2" in log_text
    assert "Quality gate 2/2: poetry run mypy" in log_text
    assert "from=quality_gates_done to=review_running" in log_text


def test_run_loop_records_failure_when_resumed_quality_gate_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )

    def fake_run_quality_gate(
        *,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        stdout_path.write_text("gate stdout\n", encoding="utf-8")
        stderr_path.write_text("gate stderr\n", encoding="utf-8")
        return 1, 0.1

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "027-issue.md"
    issue_text = (
        "# Issue 27: Add harness-owned quality gates\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Run quality gates\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        quality_gates=("poetry run pytest",),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--quality-gate",
            "poetry run pytest",
        ],
        repository_root=tmp_path,
    )
    manifest.record_quality_gate_config(commands=config.runtime.quality_gates)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add harness-owned quality gates",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add harness-owned quality gates",
                    "Branch: issue-27-quality-gates",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(issue_file)
    requests: list[AgentRequest] = []
    observer = CollectingObserver()
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add harness-owned quality gates",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_loop(
                config,
                log,
                tmp_path,
                backend,
                manifest,
                loop_module.validate_resume_plan(config, manifest),
                observer=observer,
            )

    assert excinfo.value.code == 1
    assert (
        "jeeves: validation_failed: quality gate failed: poetry run pytest "
        "(exit 1)" in capsys.readouterr().err
    )
    assert requests == []
    resumed_manifest = read_manifest(tmp_path)
    issue_entry = resumed_manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "failed"
    assert issue_entry["failure_category"] == "validation_failed"
    assert issue_entry["failure_message"] == (
        "quality gate failed: poetry run pytest (exit 1)"
    )
    assert issue_entry["stages"][0]["status"] == "completed"
    assert [event.event_type for event in observer.events][-2:] == [
        "issue_state_changed",
        "failure",
    ]
    failure_event = observer.events[-1]
    assert failure_event.stage_name == "quality_gates"
    assert failure_event.failure_category == "validation_failed"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "from=quality_gates_done to=failed" in log_text
    assert "review_running" not in log_text


def test_run_loop_records_interrupt_when_resumed_quality_gate_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )

    def fake_run_quality_gate(
        **_kwargs: object,
    ) -> tuple[int, float]:
        raise KeyboardInterrupt

    monkeypatch.setattr(loop_module, "run_quality_gate_command", fake_run_quality_gate)
    issue_file = tmp_path / "027-issue.md"
    issue_text = (
        "# Issue 27: Add harness-owned quality gates\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Run quality gates\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        quality_gates=("poetry run pytest",),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--quality-gate",
            "poetry run pytest",
        ],
        repository_root=tmp_path,
    )
    manifest.record_quality_gate_config(commands=config.runtime.quality_gates)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add harness-owned quality gates",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add harness-owned quality gates",
                    "Branch: issue-27-quality-gates",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    mark_first_acceptance_completed(issue_file)
    requests: list[AgentRequest] = []
    observer = CollectingObserver()
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add harness-owned quality gates",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError) as excinfo:
            run_loop(
                config,
                log,
                tmp_path,
                backend,
                manifest,
                loop_module.validate_resume_plan(config, manifest),
                observer=observer,
            )

    assert excinfo.value.stage == "quality_gates"
    assert requests == []
    resumed_manifest = read_manifest(tmp_path)
    issue_entry = resumed_manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "interrupted"
    assert issue_entry["failure_category"] == "interrupted"
    assert issue_entry["failure_message"] == "interrupted during quality_gates"
    assert issue_entry["stages"][0]["status"] == "completed"
    assert [event.event_type for event in observer.events][-2:] == [
        "issue_state_changed",
        "interruption",
    ]
    interruption_event = observer.events[-1]
    assert interruption_event.stage_name == "quality_gates"
    assert interruption_event.failure_message == "interrupted during quality_gates"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "from=quality_gates_running to=interrupted" in log_text
    assert "review_running" not in log_text


def test_run_loop_resumes_remaining_quality_gates_after_resumed_gate_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-27-quality-gates",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    gate_events: list[str] = []
    interrupt_sent = False

    def interrupting_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        nonlocal interrupt_sent
        gate_events.append(command)
        if command == "poetry run mypy" and not interrupt_sent:
            interrupt_sent = True
            stdout_path.write_text("partial resumed stdout\n", encoding="utf-8")
            stderr_path.write_text("partial resumed stderr\n", encoding="utf-8")
            raise KeyboardInterrupt
        stdout_path.write_text(f"stdout for {command}\n", encoding="utf-8")
        stderr_path.write_text(f"stderr for {command}\n", encoding="utf-8")
        return 0, 0.1

    monkeypatch.setattr(
        loop_module,
        "run_quality_gate_command",
        interrupting_run_quality_gate,
    )
    issue_file = tmp_path / "027-issue.md"
    issue_text = (
        "# Issue 27: Add harness-owned quality gates\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Resume remaining quality gates\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        quality_gates=("poetry run pytest", "poetry run mypy"),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--quality-gate",
            "poetry run pytest",
            "--quality-gate",
            "poetry run mypy",
        ],
        repository_root=tmp_path,
    )
    manifest.record_quality_gate_config(commands=config.runtime.quality_gates)
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add harness-owned quality gates",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add harness-owned quality gates",
                    "Branch: issue-27-quality-gates",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest; poetry run mypy",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add harness-owned quality gates",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(InterruptedRunError):
            run_loop(
                config,
                log,
                tmp_path,
                backend,
                manifest,
                loop_module.validate_resume_plan(config, manifest),
            )

    interrupted_manifest = RunManifest.load(tmp_path / "run-manifest.json")
    interrupted_issue = interrupted_manifest.selected_issues[0]
    interrupted_stages = cast(list[dict[str, object]], interrupted_issue["stages"])
    interrupted_quality_gates = cast(
        list[dict[str, object]], interrupted_issue["quality_gates"]
    )
    assert interrupted_issue["current_state"] == "interrupted"
    assert interrupted_stages[0]["status"] == "completed"
    assert [entry["command"] for entry in interrupted_quality_gates] == [
        "poetry run pytest"
    ]

    resumed_gate_events: list[str] = []

    def resumed_run_quality_gate(
        *,
        command: str,
        stdout_path: Path,
        stderr_path: Path,
        **_kwargs: object,
    ) -> tuple[int, float]:
        resumed_gate_events.append(command)
        stdout_path.write_text(f"stdout for {command}\n", encoding="utf-8")
        stderr_path.write_text(f"stderr for {command}\n", encoding="utf-8")
        return 0, 0.1

    monkeypatch.setattr(
        loop_module,
        "run_quality_gate_command",
        resumed_run_quality_gate,
    )
    resumed_backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add harness-owned quality gates",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
    )
    interrupt_idle_wait(monkeypatch)

    with (
        LogWriter(tmp_path / "jeeves-resume.log") as log,
        pytest.raises(InterruptedRunError),
    ):
        run_loop(
            config,
            log,
            tmp_path,
            resumed_backend,
            interrupted_manifest,
            loop_module.validate_resume_plan(config, interrupted_manifest),
        )

    assert interrupted_manifest.completed_iterations == 1
    assert gate_events == ["poetry run pytest", "poetry run mypy"]
    assert resumed_gate_events == ["poetry run mypy"]
    assert [request.output_file.name for request in requests] == [
        "iteration-001-review.output"
    ]
    final_manifest = read_manifest(tmp_path)
    final_issue = final_manifest["selected_issues"][0]
    final_quality_gates = cast(list[dict[str, object]], final_issue["quality_gates"])
    assert final_issue["final_state"] == "commit_done"
    assert [entry["command"] for entry in final_quality_gates] == [
        "poetry run pytest",
        "poetry run mypy",
    ]


def test_run_loop_checks_run_budget_before_starting_resumed_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-26-budgets"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "026-issue.md"
    issue_text = "# Issue 26: Add token and cost budgets\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
        budgets=BudgetConfig(max_run_tokens=2),
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
            "--max-run-tokens",
            "2",
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add token and cost budgets",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add token and cost budgets",
                    "Branch: issue-26-budgets",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=3),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add token and cost budgets",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_loop(
                config,
                log,
                tmp_path,
                backend,
                manifest,
                loop_module.validate_resume_plan(config, manifest),
            )

    assert excinfo.value.code == 1
    assert "jeeves: budget_exceeded:" in capsys.readouterr().err
    assert requests == []
    resumed_manifest = read_manifest(tmp_path)
    issue_entry = resumed_manifest["selected_issues"][0]
    assert issue_entry["failure_category"] == "budget_exceeded"
    assert issue_entry["budget_checks"][-1]["timing"] == "before_stage"
    assert issue_entry["budget_checks"][-1]["stage_name"] == "quality_gates"


def test_run_loop_resumes_interrupted_review_with_versioned_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: "issue-24-resume"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_text = (
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Resume task\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: issue-24-resume",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    review_prompt = tmp_path / "iteration-001-review.prompt.md"
    review_output = tmp_path / "iteration-001-review.output"
    review_prompt.write_text("prompt", encoding="utf-8")
    review_output.write_text("partial", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt,
        raw_output=review_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="interrupted",
        returncode=None,
        final_report_text=None,
        parsed_report=None,
        usage=None,
        elapsed_seconds=None,
    )
    manifest.record_issue_state(issue_index, "interrupted")
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Reviewed issue: Add resumable runs",
                    "Base commit: def456",
                    "Findings: none",
                    "Review notes: none",
                ]
            )
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            backend,
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert manifest.completed_iterations == 1
    assert [request.output_file.name for request in requests] == [
        "iteration-001-review-attempt-02.output"
    ]
    assert "Recovery context for rerun:" in requests[0].prompt
    assert "Previous status: interrupted" in requests[0].prompt
    assert "Prior artifacts:" in requests[0].prompt
    assert "recovery_summary_md" in requests[0].prompt
    assert "review.output" in requests[0].prompt
    resumed_manifest = read_manifest(tmp_path)
    assert resumed_manifest["selected_issues"][0]["stages"][1]["artifacts"][
        "output"
    ] == "iteration-001-review.output"
    latest_review = [
        stage
        for stage in resumed_manifest["selected_issues"][0]["stages"]
        if stage["stage_name"] == "review"
    ][-1]
    assert latest_review["attempt_number"] == 2
    assert latest_review["artifacts"]["output"] == relative_stage_attempt_artifact(
        1, "review", "iteration-001-review-attempt-02.output", attempt_number=2
    )
    assert resumed_manifest["selected_issues"][0]["pipeline_cursor"] == {
        "issue_id": issue_identity_key(issue_file, "Add resumable runs"),
        "group_id": issue_identity_key(issue_file, "Add resumable runs"),
        "atomic_task_id": issue_identity_key(issue_file, "Add resumable runs"),
        "issue_file": "024-issue.md",
        "cycle_number": 1,
        "stage_name": "commit",
        "status": "completed",
        "attempt_number": 1,
    }


def test_run_loop_completes_interrupted_review_from_persisted_final_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_git_runtime(
        monkeypatch, repository_root=tmp_path, branch="issue-24-resume", commit="def456"
    )
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text(
        "# Issue 24: Add resumable runs\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        "  - [x] Resume task\n",
        encoding="utf-8",
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=["--issues-file", str(issue_file)],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            implementation_report_text(
        "Add resumable runs",
        branch="issue-24-resume",
        changed_files="docs/issues/example.md",
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    review_prompt = tmp_path / "iteration-001-review.prompt.md"
    review_output = tmp_path / "iteration-001-review.output"
    review_prompt.write_text("prompt", encoding="utf-8")
    review_output.write_text("partial", encoding="utf-8")
    review_report = review_report_text("Add resumable runs", base_commit="def456")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt,
        raw_output=review_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="interrupted",
        returncode=0,
        final_report_text=review_report,
        parsed_report=None,
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "interrupted")
    requests: list[AgentRequest] = []
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(
            config,
            log,
            tmp_path,
            FakeBackend(requests, reports=[]),
            manifest,
            loop_module.validate_resume_plan(config, manifest),
        )

    assert requests == []
    resumed_manifest = read_manifest(tmp_path)
    assert resumed_manifest["selected_issues"][0]["final_state"] == "commit_done"
    assert resumed_manifest["selected_issues"][0]["stages"][1]["status"] == "completed"


def test_validate_resume_plan_allows_detached_head_review_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "def456"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.git_branch_exists",
        lambda repository_root, branch: (
            repository_root == tmp_path and branch == "issue-24-resume"
        ),
    )
    issue_file = tmp_path / "024-issue.md"
    issue_text = "# Issue 24: Add resumable runs\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=True,
        resume_manifest=tmp_path / "run-manifest.json",
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="completed",
        returncode=0,
        final_report_text=None,
        parsed_report=loop_module.parse_implementation_report(
            "\n".join(
                [
                    "Implemented issue: Add resumable runs",
                    "Branch: issue-24-resume",
                    "Changed files: def456",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    review_prompt = tmp_path / "iteration-001-review.prompt.md"
    review_output = tmp_path / "iteration-001-review.output"
    review_prompt.write_text("prompt", encoding="utf-8")
    review_output.write_text("partial", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="review",
        prompt_snapshot=review_prompt,
        raw_output=review_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="review",
        status="interrupted",
        returncode=None,
        final_report_text=None,
        parsed_report=None,
        usage=None,
        elapsed_seconds=None,
    )
    manifest.record_issue_state(issue_index, "interrupted")

    plan = loop_module.validate_resume_plan(config, manifest)

    assert plan.resume_state == "quality_gates_done"
    assert plan.start_stage_index == 2


def test_main_refuses_unsafe_resume_without_starting_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "024-issue.md"
    issue_text = "# Issue 24: Add resumable runs\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    backend_events: list[str] = []

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            backend_events.append("enter")
            return self

        def __exit__(self, *_args: object) -> None:
            backend_events.append("exit")

    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "zzz999"
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)

    with pytest.raises(SystemExit) as excinfo:
        jeeves.main(["--resume", str(manifest.path)])

    assert excinfo.value.code == 1
    assert backend_events == []
    assert "resume_git_state_mismatch" in capsys.readouterr().err


def test_main_refuses_resume_from_failed_stage_without_starting_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "024-issue.md"
    issue_text = "# Issue 24: Add resumable runs\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        command_line_inputs=[
            "--issues-file",
            str(issue_file),
        ],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=issue_file,
        issue_title="Add resumable runs",
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
    )
    implementation_prompt = tmp_path / "iteration-001-implement.prompt.md"
    implementation_output = tmp_path / "iteration-001-implement.output"
    implementation_prompt.write_text("prompt", encoding="utf-8")
    implementation_output.write_text("output", encoding="utf-8")
    manifest.record_stage_start(
        issue_index,
        stage_name="implementation",
        prompt_snapshot=implementation_prompt,
        raw_output=implementation_output,
    )
    manifest.record_stage_finish(
        issue_index,
        stage_name="implementation",
        status="failed",
        returncode=1,
        final_report_text=None,
        parsed_report=None,
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "failed")
    backend_events: list[str] = []

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            backend_events.append("enter")
            return self

        def __exit__(self, *_args: object) -> None:
            backend_events.append("exit")

    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root", lambda: tmp_path
    )
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)

    with pytest.raises(SystemExit) as excinfo:
        jeeves.main(["--resume", str(manifest.path)])

    assert excinfo.value.code == 1
    assert backend_events == []
    assert "resume_failed_stage" in capsys.readouterr().err


def test_run_iteration_marks_failed_when_implementation_stage_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-22-stage-state-machine",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "022-issue.md"
    issue_text = "# Issue 22: Add stage state machine\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[AgentRequest] = []

    class FailingImplementationBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            return AgentResult(
                returncode=1,
                report=None,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(
                config,
                log,
                tmp_path,
                FailingImplementationBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert [request.report_prefixes for request in requests] == [("Implemented issue",)]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "from=selected to=implementation_running" in log_text
    assert "from=implementation_running to=failed" in log_text
    assert "review_running" not in log_text

    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["final_state"] == "failed"
    assert issue_entry["failure_category"] == "backend_run_failed"
    assert (
        issue_entry["failure_message"]
        == "opencode implementation failed while handling: "
        "# Issue 22: Add stage state machine"
    )
    assert issue_entry["budget_checks"] == []
    implementation_stage = issue_entry["stages"][0]
    assert implementation_stage["stage_name"] == "implementation"
    assert implementation_stage["stage_kind"] == "model"
    assert implementation_stage["attempt_dir"] == "iteration-001-implement"
    assert implementation_stage["artifacts"] == {
        "input": relative_stage_attempt_artifact(1, "implement", "input.json"),
        "output": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.output"
        ),
        "prompt": relative_stage_attempt_artifact(
            1, "implement", "iteration-001-implement.prompt.md"
        ),
        "recovery": relative_stage_attempt_artifact(
            1, "implement", "recovery.md"
        ),
        "recovery_summary_json": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.json"
        ),
        "recovery_summary_md": relative_stage_attempt_artifact(
            1, "implement", "recovery-summary.md"
        ),
        "result": relative_stage_attempt_artifact(1, "implement", "result.json"),
        "usage_summary_json": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.json"
        ),
        "usage_summary_md": relative_stage_attempt_artifact(
            1, "implement", "usage-summary.md"
        ),
    }
    assert implementation_stage["selected_model"] == "openai/gpt-5.4"
    assert implementation_stage["final_report_text"] is None
    assert implementation_stage["parsed_report"] is None
    assert implementation_stage["token_usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 1,
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
    }
    assert implementation_stage["elapsed_time_seconds"] == 0.1
    assert implementation_stage["postconditions"] == []
    assert implementation_stage["backend_return_code"] == 1
    assert implementation_stage["failure_category"] == "backend_run_failed"
    assert implementation_stage["failure_message"] == (
        "opencode implementation failed while handling: "
        "# Issue 22: Add stage state machine"
    )
    assert implementation_stage["status"] == "failed"


def test_run_iteration_classifies_missing_report_separately_from_backend_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-25-failure-classification",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "025-issue.md"
    issue_text = "# Issue 25: Add failure classification\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    class MissingReportBackend:
        def run(self, _request: AgentRequest) -> AgentResult:
            return AgentResult(
                returncode=0,
                report=None,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                MissingReportBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert "jeeves: missing_report:" in capsys.readouterr().err
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["failure_category"] == "missing_report"
    assert issue_entry["stages"][0]["failure_category"] == "missing_report"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "category=missing_report" in log_text
    assert "issue_title='Add failure classification'" in log_text
    assert "stage=implementation" in log_text
    assert "iteration-001-implement/iteration-001-implement.output" in log_text


def test_run_iteration_classifies_backend_start_failure_separately_from_run_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-25-failure-classification",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "025-issue.md"
    issue_text = "# Issue 25: Add failure classification\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    class BackendStartFailingBackend:
        def run(self, _request: AgentRequest) -> AgentResult:
            die(
                "opencode serve did not report a server URL; see server.output",
                classification="backend_start_failed",
                artifact_paths=(tmp_path / "server.output",),
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                BackendStartFailingBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert "jeeves: backend_start_failed:" in capsys.readouterr().err
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    assert issue_entry["failure_category"] == "backend_start_failed"
    assert issue_entry["stages"][0]["failure_category"] == "backend_start_failed"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "category=backend_start_failed" in log_text
    assert "server.output" in log_text


def test_main_creates_run_manifest_with_command_line_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "023-issue.md"
    issue_file.write_text("# Issue 23: Add run manifest\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=2,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    preserved_tmp = tmp_path / "preserved-temp"

    @contextmanager
    def fake_make_temp_dir(
        repository_root: Path, _keep_temp: bool
    ) -> Iterator[Path]:
        assert repository_root == tmp_path
        preserved_tmp.mkdir()
        yield preserved_tmp

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr("jeeves_core.cli.main.make_temp_dir", fake_make_temp_dir)
    monkeypatch.setattr(
        "jeeves_core.cli.main.LogWriter",
        lambda _path, redactor=None: LogWriter(
            tmp_path / "jeeves.log", redactor=redactor
        ),
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)

    def fake_completed_run_loop(
        _config: Config,
        _log: LogWriter,
        _tmp_dir: Path,
        _backend: object,
        manifest: RunManifest,
        _resume_plan: object = None,
        **_kwargs: object,
    ) -> int:
        manifest.record_completed_iterations(2)
        return 2

    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_completed_run_loop)

    assert (
        jeeves.main(
            [
                "--issues-file",
                "docs/issues/023-add-run-manifest.md",
                "2",
            ]
        )
        == 0
    )

    manifest = json.loads(
        (preserved_tmp / "run-manifest.json").read_text(encoding="utf-8")
    )
    assert isinstance(manifest["run_id"], str)
    assert manifest["started_at"]
    assert manifest["finished_at"]
    assert manifest["status"] == "completed"
    assert manifest["cwd"] == str(Path.cwd().resolve())
    assert manifest["artifact_dir"] == str(preserved_tmp.resolve())
    assert manifest["command_line_inputs"] == [
        "--issues-file",
        "docs/issues/023-add-run-manifest.md",
        "2",
    ]
    assert manifest["completed_iterations"] == 2
    assert manifest["budget_config"] == {
        "max_stage_tokens": None,
        "max_run_tokens": None,
        "max_stage_cost": None,
        "max_run_cost": None,
        "token_price_per_million": None,
    }
    assert manifest["quality_gate_config"] == []
    assert manifest["failure_category"] is None
    assert manifest["failure_message"] is None
    assert manifest["selected_issues"] == []


def test_run_configured_main_removes_successful_fresh_artifacts_without_keep_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "023-issue.md"
    issue_file.write_text("# Issue 23: Clean successful artifacts\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=False,
    )
    seen_tmp_dir: Path | None = None
    observer = CollectingObserver()

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        tmp_dir: Path,
        _backend: object,
        manifest: RunManifest,
        _resume_plan: object = None,
        **_kwargs: object,
    ) -> int:
        nonlocal seen_tmp_dir
        seen_tmp_dir = tmp_dir
        (tmp_dir / "iteration-001-implement.output").write_text(
            "artifact\n", encoding="utf-8"
        )
        manifest.record_completed_iterations(1)
        return 1

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    assert (
        cli_module._run_configured_main(
            config,
            observer=observer,
            command_line_inputs=["--issues-file", str(issue_file)],
        )
        == 0
    )

    assert seen_tmp_dir is not None
    assert seen_tmp_dir.parent == tmp_path / ".jeeves" / "runs"
    assert not seen_tmp_dir.exists()
    assert observer.events[-1].event_type == "session_finished"
    assert observer.events[-1].status == "completed"


def test_run_configured_main_preserves_failed_fresh_artifacts_without_keep_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "140-issue.md"
    issue_file.write_text("# Issue 140: Preserve failures\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        keep_temp=False,
    )
    seen_tmp_dir: Path | None = None
    observer = CollectingObserver()

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        tmp_dir: Path,
        _backend: object,
        _manifest: RunManifest,
        _resume_plan: object = None,
        **_kwargs: object,
    ) -> int:
        nonlocal seen_tmp_dir
        seen_tmp_dir = tmp_dir
        artifact_path = tmp_dir / "iteration-001-implement.output"
        artifact_path.write_text("partial output\n", encoding="utf-8")
        raise JeevesExit(
            FailureDetails(
                classification="validation_failed",
                message="quality gate failed",
                artifact_paths=(artifact_path,),
            )
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    with pytest.raises(JeevesExit):
        cli_module._run_configured_main(
            config,
            observer=observer,
            command_line_inputs=["--issues-file", str(issue_file)],
        )

    assert seen_tmp_dir is not None
    assert seen_tmp_dir.parent == tmp_path / ".jeeves" / "runs"
    assert seen_tmp_dir.exists()
    assert (seen_tmp_dir / "run-manifest.json").exists()
    assert (seen_tmp_dir / "event-timeline.jsonl").exists()
    assert (seen_tmp_dir / "iteration-001-implement.output").exists()
    assert (tmp_path / "jeeves.log").exists()
    assert observer.events[-1].event_type == "session_finished"
    assert observer.events[-1].status == "failed"
    assert set(observer.events[-1].artifact_paths) == {
        seen_tmp_dir / "run-manifest.json",
        seen_tmp_dir / "event-timeline.jsonl",
        tmp_path / "jeeves.log",
        seen_tmp_dir / "iteration-001-implement.output",
    }


def test_run_configured_main_resume_reuses_existing_artifact_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue_file = tmp_path / "024-issue.md"
    issue_file.write_text("# Issue 24: Resume existing artifacts\n", encoding="utf-8")
    artifact_dir = tmp_path / "existing-run"
    manifest, _ = create_resume_manifest(
        tmp_path=tmp_path,
        artifact_dir=artifact_dir,
        issue_file=issue_file,
        issue_title="Resume existing artifacts",
    )
    config = make_config(
        issues_file=None,
        issues_dir=None,
        iterations=1,
        keep_temp=False,
        resume_manifest=manifest.path,
    )

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fail_make_temp_dir(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("resume should not allocate a fresh artifact directory")

    monkeypatch.chdir(tmp_path)
    patch_git_runtime(
        monkeypatch,
        repository_root=tmp_path,
        branch="main",
        commit="abc123",
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr(
        "jeeves_core.cli.main.make_temp_dir",
        fail_make_temp_dir,
    )
    monkeypatch.setattr(
        "jeeves_core.cli.main.run_loop",
        lambda *_args, **_kwargs: 0,
    )

    assert (
        cli_module._run_configured_main(
            config,
            observer=CollectingObserver(),
            command_line_inputs=["--resume", str(manifest.path)],
        )
        == 0
    )
    assert artifact_dir.exists()
    assert manifest.path.exists()
    assert not any((tmp_path / ".jeeves" / "runs").glob("*"))


def test_run_iteration_marks_failed_when_review_stage_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-22-stage-state-machine",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "022-issue.md"
    issue_text = "# Issue 22: Add stage state machine\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[AgentRequest] = []
    implementation_report = "\n".join(
        [
            "Implemented issue: Add stage state machine",
            "Branch: issue-22-stage-state-machine",
            "Changed files: abc123",
            "Quality gates: poetry run pytest",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )

    class FailingReviewBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            if request.report_prefixes == ("Implemented issue",):
                return AgentResult(
                    returncode=0,
                    report=implementation_report,
                    usage=UsageTotals(total_tokens=1),
                    elapsed_seconds=0.1,
                )
            return AgentResult(
                returncode=1,
                report=None,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(
                config,
                log,
                tmp_path,
                FailingReviewBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert [request.report_prefixes for request in requests] == [
        ("Implemented issue",),
        ("Reviewed issue",),
    ]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "from=quality_gates_done to=review_running" in log_text
    assert "from=review_running to=failed" in log_text


def test_run_iteration_records_compact_recovery_summary_for_forbidden_impl_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-22-stage-state-machine",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "022-issue.md"
    issue_text = "# Issue 22: Add stage state machine\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[AgentRequest] = []

    class ForbiddenImplementationBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            if request.report_prefixes == ("Implemented issue",):
                request.output_file.write_text(
                    json.dumps(
                        {
                            "type": "tool_use",
                            "part": {
                                "type": "tool_use",
                                "tool": "bash",
                                "state": {
                                    "status": "failed",
                                    "input": {"command": "poetry run pytest"},
                                },
                            },
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                raise JeevesExit(
                    FailureDetails(
                        classification="validation_failed",
                        message=(
                            "implementation invoked forbidden configured quality-gate "
                            "command: poetry run pytest. Use targeted checks only "
                            "while diagnosing this failure."
                        ),
                        issue_title="Add stage state machine",
                        stage="implementation",
                        artifact_paths=(request.output_file,),
                    )
                )
            raise AssertionError("unexpected stage request")

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(
                config,
                log,
                tmp_path,
                ForbiddenImplementationBackend(),
                1,
                issue_file,
                issue_text,
            )

    assert [request.report_prefixes for request in requests] == [
        ("Implemented issue",)
    ]
    manifest = read_manifest(tmp_path)
    issue_entry = manifest["selected_issues"][0]
    implementation_stage = issue_entry["stages"][0]
    assert implementation_stage["status"] == "failed"
    assert implementation_stage["failure_category"] == "validation_failed"
    assert implementation_stage["failure_message"] == (
        "implementation invoked forbidden configured quality-gate command: "
        "poetry run pytest. Use targeted checks only while diagnosing this "
        "failure."
    )
    artifacts = implementation_stage["artifacts"]
    assert artifacts["recovery_summary_md"] == relative_stage_attempt_artifact(
        1, "implement", "recovery-summary.md"
    )
    assert artifacts["recovery_summary_json"] == relative_stage_attempt_artifact(
        1, "implement", "recovery-summary.json"
    )
    recovery_summary = json.loads(
        (tmp_path / artifacts["recovery_summary_json"]).read_text(encoding="utf-8")
    )
    assert recovery_summary["failure_message"] == (
        implementation_stage["failure_message"]
    )
    assert recovery_summary["notable_failures"][0] == {
        "kind": "stage_failure",
        "failure_category": "validation_failed",
        "message": implementation_stage["failure_message"],
    }
    assert recovery_summary["notable_failures"][1] == {
        "status": "failed",
        "tool": "bash",
        "title": "poetry run pytest",
    }


def test_run_iteration_marks_failed_when_review_issue_reload_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-22-stage-state-machine",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "022-issue.md"
    issue_text = "# Issue 22: Add stage state machine\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add stage state machine",
                    "Branch: issue-22-stage-state-machine",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )
    monkeypatch.setattr(
        "jeeves_core.execution.iteration_support.load_stage_issue_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(SystemExit()),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit):
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert [request.report_prefixes for request in requests] == [("Implemented issue",)]
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "from=quality_gates_done to=review_running" in log_text
    assert "from=review_running to=failed" in log_text


def test_run_iteration_raises_clear_error_on_invalid_stage_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-22-stage-state-machine",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "022-issue.md"
    issue_text = "# Issue 22: Add stage state machine\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add stage state machine",
                    "Branch: issue-22-stage-state-machine",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )
    original_pipeline_stages = loop_module.pipeline_stages
    monkeypatch.setattr(
        loop_module,
        "pipeline_stages",
        lambda: (original_pipeline_stages()[0], original_pipeline_stages()[0]),
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(RuntimeError) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert len(requests) == 1
    assert str(excinfo.value) == (
        "internal harness error: invalid stage transition from "
        "implementation_done to implementation_running"
    )


def test_opencode_backend_owns_server_lifecycle_and_status_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started: list[Path] = []
    stopped: list[str] = []
    runner_calls: list[tuple[Path, str, str, str | None]] = []
    observer = CollectingObserver()

    class FakeServer:
        def __init__(self, tmp_dir: Path, _server_context: str) -> None:
            started.append(tmp_dir)

        def start(self, *, env: dict[str, str] | None = None) -> str:
            del env
            return "http://127.0.0.1:4321"

        def stop(self) -> None:
            stopped.append("stopped")

    class FakeRunner:
        def __init__(
            self,
            runtime_config: RuntimeConfig,
            opencode_config: OpenCodeConfig,
            log: LogWriter,
            output_file: Path,
            server_url: str,
            acceptance_mcp_url: str | None = None,
        ) -> None:
            del runtime_config, log
            runner_calls.append(
                (output_file, server_url, opencode_config.model, acceptance_mcp_url)
            )

        def run(self, request: AgentRequest) -> AgentResult:
            assert request.observer is observer
            return AgentResult(
                returncode=0,
                report=request.report_prefixes[0],
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    monkeypatch.setattr(opencode_module, "OpenCodeServer", FakeServer)
    monkeypatch.setattr(opencode_module, "OpenCodeRunner", FakeRunner)

    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with opencode_module.OpenCodeBackend(
            config.runtime, config.opencode, log, tmp_path, observer=observer
        ) as backend:
            backend.set_acceptance_mcp_url("http://127.0.0.1:8765/mcp")
            backend.run(
                AgentRequest(
                    prompt="first",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "one.output",
                )
            )
            backend.run(
                AgentRequest(
                    prompt="second",
                    report_prefixes=("Reviewed issue",),
                    output_file=tmp_path / "two.output",
                )
            )

    assert started == [tmp_path]
    assert stopped == ["stopped"]
    assert runner_calls == [
        (
            tmp_path / "one.output",
            "http://127.0.0.1:4321",
            "openai/gpt-5.4",
            "http://127.0.0.1:8765/mcp",
        ),
        (
            tmp_path / "two.output",
            "http://127.0.0.1:4321",
            "openai/gpt-5.4",
            "http://127.0.0.1:8765/mcp",
        ),
    ]
    output = capsys.readouterr().out
    assert output.count("OpenCode server: http://127.0.0.1:4321") == 1
    backend_started = [
        event for event in observer.events if event.event_type == "backend_started"
    ]
    assert len(backend_started) == 2
    assert [event.backend_url for event in backend_started] == [
        "http://127.0.0.1:4321",
        "http://127.0.0.1:4321",
    ]
    assert [event.output_path for event in backend_started] == [
        tmp_path / "one.output",
        tmp_path / "two.output",
    ]


def test_opencode_backend_suppresses_direct_web_url_output_while_tui_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    observer = CollectingObserver()

    class FakeServer:
        def __init__(self, _tmp_dir: Path, _server_context: str) -> None:
            pass

        def start(self, *, env: dict[str, str] | None = None) -> str:
            del env
            return "http://127.0.0.1:4321"

        def stop(self) -> None:
            return None

    class FakeRunner:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def run(self, request: AgentRequest) -> AgentResult:
            assert request.observer is observer
            return AgentResult(
                returncode=0,
                report=request.report_prefixes[0],
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    monkeypatch.setattr(opencode_module, "OpenCodeServer", FakeServer)
    monkeypatch.setattr(opencode_module, "OpenCodeRunner", FakeRunner)

    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with opencode_module.OpenCodeBackend(
            config.runtime, config.opencode, log, tmp_path, observer=observer
        ) as backend:
            with suppress_terminal_output():
                backend.run(
                    AgentRequest(
                        prompt="first",
                        report_prefixes=("Implemented issue",),
                        output_file=tmp_path / "one.output",
                    )
                )

    output = capsys.readouterr()
    assert "OpenCode server: http://127.0.0.1:4321" not in output.out
    backend_started = [
        event for event in observer.events if event.event_type == "backend_started"
    ]
    assert len(backend_started) == 1
    assert backend_started[0].backend_url == "http://127.0.0.1:4321"


def test_opencode_runner_terminates_active_process_on_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_fd, write_fd = os.pipe()
    process_events: list[str] = []

    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = None
            self._returncode: int | None = None

        def poll(self) -> int | None:
            return self._returncode

        def wait(self, timeout: float | None = None) -> int:
            if self._returncode is None:
                self._returncode = 130
            return self._returncode

        def terminate(self) -> None:
            process_events.append("terminate")
            self._returncode = 130

        def kill(self) -> None:
            process_events.append("kill")
            self._returncode = -9

    fake_process = FakeProcess()

    monkeypatch.setattr(opencode_module.pty, "openpty", lambda: (read_fd, write_fd))
    monkeypatch.setattr(
        opencode_module.subprocess,
        "Popen",
        lambda *args, **kwargs: fake_process,
    )
    monkeypatch.setattr(
        opencode_module,
        "stream_process_output",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
    )

    config = make_config(
        issues_file=tmp_path / "issues.md",
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        runner = opencode_module.OpenCodeRunner(
            config.runtime,
            config.opencode,
            log,
            tmp_path / "output.log",
            "http://127.0.0.1:4321",
        )
        with pytest.raises(KeyboardInterrupt):
            runner.run(
                AgentRequest(
                    prompt="prompt",
                    report_prefixes=("Implemented issue",),
                    output_file=tmp_path / "output.log",
                )
            )

    assert process_events == ["terminate"]


def test_main_exits_nonzero_on_interrupt_after_stopping_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_file = tmp_path / "016-issue.md"
    issue_file.write_text(
        "# Issue 16: Add graceful interrupt cleanup\n", encoding="utf-8"
    )
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    preserved_tmp = tmp_path / "preserved-temp"
    backend_events: list[str] = []
    seen_tmp_dir: Path | None = None
    interrupted_message = (
        "interrupted during implementation while handling "
        "# Issue 16: Add graceful interrupt cleanup"
    )

    @contextmanager
    def fake_make_temp_dir(
        repository_root: Path, _keep_temp: bool
    ) -> Iterator[Path]:
        assert repository_root == tmp_path
        preserved_tmp.mkdir()
        yield preserved_tmp

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            backend_events.append("enter")
            return self

        def __exit__(self, *_args: object) -> None:
            backend_events.append("exit")

    def fake_run_loop(
        _config: Config,
        _log: LogWriter,
        tmp_dir: Path,
        _backend: object,
        _manifest: object,
        _resume_plan: object = None,
        **_kwargs: object,
    ) -> int:
        nonlocal seen_tmp_dir
        seen_tmp_dir = tmp_dir
        (tmp_dir / "iteration-001-implement.output").write_text(
            "partial output\n", encoding="utf-8"
        )
        raise InterruptedRunError(
            issue_heading="# Issue 16: Add graceful interrupt cleanup",
            stage="implementation",
        )

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr("jeeves_core.cli.main.make_temp_dir", fake_make_temp_dir)
    monkeypatch.setattr(
        "jeeves_core.cli.main.LogWriter",
        lambda _path, redactor=None: LogWriter(
            tmp_path / "jeeves.log", redactor=redactor
        ),
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)
    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    with pytest.raises(SystemExit) as excinfo:
        jeeves.main([])

    assert excinfo.value.code == 1
    assert backend_events == ["enter", "exit"]
    assert seen_tmp_dir is not None
    assert (
        seen_tmp_dir.joinpath("iteration-001-implement.output").read_text(
            encoding="utf-8"
        )
        == "partial output\n"
    )
    assert f"jeeves: interrupted: {interrupted_message}" in capsys.readouterr().err
    manifest = read_manifest(seen_tmp_dir)
    assert manifest["failure_category"] == "interrupted"
    assert manifest["failure_message"] == interrupted_message
    assert interrupted_message in (tmp_path / "jeeves.log").read_text(encoding="utf-8")


def test_main_classifies_unhandled_harness_exception_as_internal_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issue_file = tmp_path / "025-issue.md"
    issue_file.write_text("# Issue 25: Add failure classification\n", encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=True,
    )
    preserved_tmp = tmp_path / "preserved-temp"
    seen_tmp_dir: Path | None = None

    @contextmanager
    def fake_make_temp_dir(
        repository_root: Path, _keep_temp: bool
    ) -> Iterator[Path]:
        assert repository_root == tmp_path
        preserved_tmp.mkdir()
        yield preserved_tmp

    class FakeBackendContext:
        def __init__(self, *_args: object) -> None:
            pass

        def __enter__(self) -> "FakeBackendContext":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr("jeeves_core.cli.main.parse_args", lambda _argv=None: config)
    monkeypatch.setattr("jeeves_core.cli.main.validate_config", lambda _config: None)
    monkeypatch.setattr("jeeves_core.cli.main.make_temp_dir", fake_make_temp_dir)
    monkeypatch.setattr(
        "jeeves_core.cli.main.LogWriter",
        lambda _path, redactor=None: LogWriter(
            tmp_path / "jeeves.log", redactor=redactor
        ),
    )
    monkeypatch.setattr("jeeves_core.cli.main.OpenCodeBackend", FakeBackendContext)

    def fake_run_loop(*_args: object, **_kwargs: object) -> int:
        nonlocal seen_tmp_dir
        seen_tmp_dir = cast(Path, _args[2])
        raise RuntimeError("boom")

    monkeypatch.setattr("jeeves_core.cli.main.run_loop", fake_run_loop)

    with pytest.raises(SystemExit) as excinfo:
        jeeves.main([])

    assert excinfo.value.code == 1
    assert (
        "jeeves: internal_error: internal harness error: RuntimeError: boom"
        in capsys.readouterr().err
    )
    assert seen_tmp_dir is not None
    manifest = read_manifest(seen_tmp_dir)
    assert manifest["failure_category"] == "internal_error"
    assert manifest["failure_message"] == "internal harness error: RuntimeError: boom"
    log_text = (tmp_path / "jeeves.log").read_text(encoding="utf-8")
    assert "category=internal_error" in log_text
    assert "Internal exception traceback:" in log_text
    assert "RuntimeError: boom" in log_text


def test_run_iteration_fails_with_missing_required_report_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-14-report-parsing",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "014-issue.md"
    issue_text = "# Issue 14: Add structured final report parsing\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add structured final report parsing",
                    "Branch: issue-14-report-parsing",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert (
        "jeeves: invalid_report: implementation final report missing required "
        "field: Changed files" in capsys.readouterr().err
    )


@pytest.mark.parametrize(
    ("report", "expected_error"),
    [
        (
            "\n".join(
                [
                    "Implemented issue: Wrong title",
                    "Branch: issue-14-report-parsing",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            (
                "jeeves: validation_failed: implementation final report "
                "Implemented issue "
                "mismatch: expected 'Add structured final report parsing', "
                "got 'Wrong title'"
            ),
        ),
    ],
)
def test_run_iteration_fails_when_implementation_report_mismatches_loop_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    report: str,
    expected_error: str,
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-14-report-parsing",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "014-issue.md"
    issue_text = "# Issue 14: Add structured final report parsing\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    backend = FakeBackend(requests=[], reports=[report])

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert expected_error in capsys.readouterr().err


def test_run_iteration_accepts_backtick_wrapped_implementation_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-14-report-parsing",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "014-issue.md"
    issue_text = "# Issue 14: Add structured final report parsing\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add structured final report parsing",
                    "Branch: `issue-14-report-parsing`",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Add structured final report parsing",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
        )

    stderr = capsys.readouterr().err
    assert "validation_failed" not in stderr
    assert "invalid_report" not in stderr


def test_run_iteration_uses_work_context_workfile_and_selected_issue_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda _cwd=None: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit",
        lambda _cwd=None: "abc123abc123abc123abc123abc123abc123abcd",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.resolve_repository_commit",
        lambda _root, commit: commit,
    )
    source_issue_file = tmp_path / "091-source.md"
    source_issue_text = "# Issue 91: Remote task\n- **Status**: Open\n"
    source_issue_file.write_text(source_issue_text, encoding="utf-8")
    workfile_path = tmp_path / "issue-workfiles" / "issue-091.md"
    materialized_issue_text = (
        "# Issue 91: Remote task\n"
        "- **Status**: Open\n"
        "- **Acceptance criteria**:\n"
        f"  - [ ] {SYNTHETIC_ACCEPTANCE_TEXT}\n"
    )
    workfile_path.parent.mkdir(parents=True)
    workfile_path.write_text(materialized_issue_text, encoding="utf-8")
    config = make_config(
        issues_file=source_issue_file,
        issues_dir=None,
        iterations=1,
    )
    requests: list[AgentRequest] = []

    class Backend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            mark_first_acceptance_completed(workfile_path)
            report = (
                "\n".join(
                    [
                        "Implemented issue: Remote task",
                        "Branch: main",
                        "Changed files: abc123abc123abc123abc123abc123abc123abcd",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
                if request.report_prefixes == ("Implemented issue",)
                else "\n".join(
                    [
                        "Reviewed issue: Remote task",
                        "Base commit: abc123abc123abc123abc123abc123abc123abcd",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            Backend(),
            1,
            source_issue_file,
            source_issue_text,
            work_context=IssueWorkContext(
                workfile_path=workfile_path,
                provider_ref="github:octo/repo#91",
                source_display_label="GitHub octo/repo#91",
                selected_issue_text=materialized_issue_text,
            ),
        )

    assert len(requests) == 2
    assert str(workfile_path) in requests[0].prompt
    assert str(source_issue_file) not in requests[0].prompt
    assert SYNTHETIC_ACCEPTANCE_TEXT in requests[0].prompt
    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    assert issue_entry["issue_file"] == "issue-workfiles/issue-091.md"
    assert issue_entry["original_issue_file"] is None
    assert issue_entry["execution_issue_file"] == "issue-workfiles/issue-091.md"


def test_run_iteration_passes_stage_model_override_to_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda _cwd=None: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit",
        lambda _cwd=None: "abc123abc123abc123abc123abc123abc123abcd",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.resolve_repository_commit",
        lambda _root, commit: commit,
    )
    issue_file = tmp_path / "122-issue.md"
    issue_text = "# Issue 122: Model overrides\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.5",
        model_overrides=OpenCodeModelOverrides(implementation="openai/o3"),
    )
    requests: list[AgentRequest] = []

    class Backend:
        def run(self, request: AgentRequest) -> AgentResult:
            requests.append(request)
            report = (
                "\n".join(
                    [
                        "Implemented issue: Model overrides",
                        "Branch: main",
                        "Changed files: abc123abc123abc123abc123abc123abc123abcd",
                        "Quality gates: none",
                        "Assumptions: none",
                        "Follow-up: none",
                    ]
                )
                if request.report_prefixes == ("Implemented issue",)
                else "\n".join(
                    [
                        "Reviewed issue: Model overrides",
                        "Base commit: abc123abc123abc123abc123abc123abc123abcd",
                        "Findings: none",
                        "Review notes: none",
                    ]
                )
            )
            return AgentResult(
                returncode=0,
                report=report,
                usage=UsageTotals(total_tokens=1),
                elapsed_seconds=0.1,
            )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(config, log, tmp_path, Backend(), 1, issue_file, issue_text)

    assert [request.model for request in requests] == ["openai/o3", "openai/gpt-5.5"]
    stage_entries = read_manifest(tmp_path)["selected_issues"][0]["stages"]
    assert [entry["selected_model"] for entry in stage_entries] == [
        "openai/o3",
        None,
        "openai/gpt-5.5",
        "openai/gpt-5.5",
    ]


def test_run_iteration_allows_detached_head_implementation_branch_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    implementation_commit = "def456def456def456def456def456def456def4"
    state = {
        "branch": "issue-46-commit-validation",
        "commit": "abc123abc123abc123abc123abc123abc123abcd",
    }
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: state["branch"]
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: state["commit"]
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.resolve_repository_commit",
        lambda _root, commit: {
            state["commit"]: state["commit"],
            implementation_commit: implementation_commit,
        }.get(commit),
    )
    issue_file = tmp_path / "046-issue.md"
    issue_text = (
        "# Issue 46: Fix implementation commit report validation\n- **Status**: Open\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    def update_state() -> None:
        if state["commit"] == "abc123abc123abc123abc123abc123abc123abcd":
            state["commit"] = implementation_commit
            state["branch"] = ""

    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Fix implementation commit report validation",
                    "Branch: issue-46-commit-validation",
                    "Changed files: docs/issues/example.md",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Fix implementation commit report validation",
        "Base commit: abc123abc123abc123abc123abc123abc123abcd",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=update_state,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
        )

    issue_entry = read_manifest(tmp_path)["selected_issues"][0]
    assert issue_entry["implementation_commit"] is None


def test_run_iteration_fails_when_review_report_uses_wrong_base_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_commit = "abc123abc123abc123abc123abc123abc123abcd"
    implementation_commit = "def456def456def456def456def456def456def4"
    review_commit = "fedcba9876543210fedcba9876543210fedcba98"
    state = {
        "branch": "issue-46-commit-validation",
        "commit": base_commit,
    }
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda: state["branch"]
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: state["commit"]
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.resolve_repository_commit",
        lambda _root, commit: {
            implementation_commit: implementation_commit,
            review_commit: review_commit,
            state["commit"]: state["commit"],
        }.get(commit),
    )
    issue_file = tmp_path / "046-issue.md"
    issue_text = (
        "# Issue 46: Fix implementation commit report validation\n- **Status**: Open\n"
    )
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )

    def update_commit() -> None:
        if state["commit"] == base_commit:
            state["commit"] = implementation_commit
            return
        state["commit"] = review_commit

    requests: list[AgentRequest] = []
    backend = FakeBackend(
        requests=requests,
        reports=[
            "\n".join(
                [
                    "Implemented issue: Fix implementation commit report validation",
                    "Branch: issue-46-commit-validation",
                    "Changed files: docs/issues/example.md",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Fix implementation commit report validation",
                    f"Base commit: {review_commit}",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
        on_run=update_commit,
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert (
        "jeeves: validation_failed: review final report Commit mismatch: "
        f"expected '{base_commit}', "
        f"got '{review_commit}'"
        in capsys.readouterr().err
    )
    assert requests[1].prompt.count(base_commit) >= 2
    assert f"Recorded task base commit: {base_commit}" in requests[1].prompt
    assert f"Review exactly `git diff {base_commit} --`." in requests[1].prompt
    assert f"Base commit: {base_commit}" in requests[1].prompt


@pytest.mark.parametrize(
    ("report", "expected_error"),
    [
        (
            "\n".join(
                [
                    "Reviewed issue: Wrong title",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
            (
                "jeeves: validation_failed: review final report Reviewed issue "
                "mismatch: "
                "expected 'Add structured final report parsing', got "
                "'Wrong title'"
            ),
        ),
    ],
)
def test_run_iteration_fails_when_review_report_mismatches_loop_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    report: str,
    expected_error: str,
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda: "issue-14-report-parsing",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "014-issue.md"
    issue_text = "# Issue 14: Add structured final report parsing\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
        iterations=1,
        model="openai/gpt-5.4",
        debug=False,
        keep_temp=False,
    )
    backend = FakeBackend(
        requests=[],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Add structured final report parsing",
                    "Branch: issue-14-report-parsing",
                    "Changed files: abc123",
                    "Quality gates: poetry run pytest",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            report,
        ],
    )

    with LogWriter(tmp_path / "jeeves.log") as log:
        with pytest.raises(SystemExit) as excinfo:
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
            )

    assert excinfo.value.code == 1
    assert expected_error in capsys.readouterr().err


def test_run_loop_skips_issue_when_provider_claim_turns_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch", lambda *_args: "main"
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda *_args: "abc123"
    )
    first_issue_file = tmp_path / "089-first.md"
    first_issue_text = "# Issue 89: Claimed elsewhere\n- **Status**: Open\n"
    first_issue_file.write_text(first_issue_text, encoding="utf-8")
    second_issue_file = tmp_path / "090-second.md"
    second_issue_text = "# Issue 90: Available issue\n- **Status**: Open\n"
    second_issue_file.write_text(second_issue_text, encoding="utf-8")
    config = make_config(
        issues_file=first_issue_file,
        issues_dir=None,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    selections = [
        IssueSelection(
            issue_file=first_issue_file,
            text=first_issue_text,
            lifecycle=IssueLifecycle(
                claim=lambda: IssueClaimResult(
                    status="unavailable", reason="claim label already added"
                )
            ),
        ),
        IssueSelection(issue_file=second_issue_file, text=second_issue_text),
        None,
    ]
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Available issue",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Available issue",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    monkeypatch.setattr(
        "jeeves_core.execution.loop.find_next_issue_with_lock",
        lambda *_args, **_kwargs: selections.pop(0),
    )
    interrupt_idle_wait(monkeypatch)

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_loop(config, log, tmp_path, backend, manifest)

    assert manifest.completed_iterations == 1
    assert [request.report_prefixes[0] for request in backend._requests] == [
        "Implemented issue",
        "Reviewed issue",
    ]


def test_run_iteration_fails_when_provider_claim_errors_before_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "089-issue.md"
    issue_text = "# Issue 89: Claim failure\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    backend = FakeBackend([], reports=[])

    with (
        LogWriter(tmp_path / "jeeves.log") as log,
        pytest.raises(SystemExit) as excinfo,
    ):
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
            issue_lifecycle=IssueLifecycle(
                claim=lambda: (_ for _ in ()).throw(
                    IssueLifecycleError(
                        "github_claim_failed", "GitHub label update failed"
                    )
                )
            ),
        )

    assert excinfo.value.code == 1
    assert backend._requests == []
    assert "github_claim_failed: GitHub label update failed" in capsys.readouterr().err


def test_run_iteration_calls_provider_completion_after_successful_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "089-issue.md"
    issue_text = "# Issue 89: Completion success\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    complete_calls = 0
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Completion success",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Completion success",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    def complete() -> None:
        nonlocal complete_calls
        complete_calls += 1

    with LogWriter(tmp_path / "jeeves.log") as log:
        assert (
            run_iteration(
                config,
                log,
                tmp_path,
                backend,
                1,
                issue_file,
                issue_text,
                issue_lifecycle=IssueLifecycle(complete=complete),
            )
            is True
        )

    assert complete_calls == 1


def test_run_iteration_leaves_claim_in_place_when_stage_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "089-issue.md"
    issue_text = "# Issue 89: Failed implementation\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    complete_calls = 0
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Wrong title",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            )
        ],
    )

    def complete() -> None:
        nonlocal complete_calls
        complete_calls += 1

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(SystemExit):
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
            issue_lifecycle=IssueLifecycle(complete=complete),
        )

    assert complete_calls == 0


def test_run_iteration_leaves_claim_in_place_when_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "089-issue.md"
    issue_text = "# Issue 89: Interrupted implementation\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    complete_calls = 0

    def complete() -> None:
        nonlocal complete_calls
        complete_calls += 1

    class InterruptingBackend:
        def run(self, request: AgentRequest) -> AgentResult:
            del request
            raise KeyboardInterrupt

    with LogWriter(tmp_path / "jeeves.log") as log, pytest.raises(InterruptedRunError):
        run_iteration(
            config,
            log,
            tmp_path,
            InterruptingBackend(),
            1,
            issue_file,
            issue_text,
            issue_lifecycle=IssueLifecycle(complete=complete),
        )

    assert complete_calls == 0


def test_run_iteration_surfaces_provider_completion_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jeeves_core.execution.loop.current_git_branch", lambda: "main")
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit", lambda: "abc123"
    )
    issue_file = tmp_path / "089-issue.md"
    issue_text = "# Issue 89: Completion failure\n- **Status**: Open\n"
    issue_file.write_text(issue_text, encoding="utf-8")
    config = make_config(
        issues_file=issue_file,
        issues_dir=None,
    )
    manifest = RunManifest(
        tmp_path,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    observer = CollectingObserver()
    backend = FakeBackend(
        [],
        reports=[
            "\n".join(
                [
                    "Implemented issue: Completion failure",
                    "Branch: main",
                    "Changed files: abc123",
                    "Quality gates: none",
                    "Assumptions: none",
                    "Follow-up: none",
                ]
            ),
            "\n".join(
                [
                    "Reviewed issue: Completion failure",
                    "Base commit: abc123",
                    "Findings: none",
                    "Review notes: none",
                ]
            ),
        ],
    )

    with (
        LogWriter(tmp_path / "jeeves.log") as log,
        pytest.raises(SystemExit) as excinfo,
    ):
        run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            issue_file,
            issue_text,
            manifest,
            observer=observer,
            issue_lifecycle=IssueLifecycle(
                complete=lambda: (_ for _ in ()).throw(
                    IssueLifecycleError(
                        "github_completion_failed", "GitHub done label update failed"
                    )
                )
            ),
        )

    assert excinfo.value.code == 1
    assert manifest.selected_issues[0]["failure_category"] == "github_completion_failed"
    assert any(
        event.event_type == "failure"
        and event.failure_category == "github_completion_failed"
        for event in observer.events
    )
