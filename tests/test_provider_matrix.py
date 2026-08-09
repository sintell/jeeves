from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

import jeeves_core.cli.main as cli_module
import jeeves_core.execution.loop as loop_module
from jeeves_core.core.config import (
    Config,
    ForgejoIssueSourceConfig,
    GitHubIssueSourceConfig,
    IssueSourceConfig,
    JiraIssueSourceConfig,
    OpenCodeConfig,
    RuntimeConfig,
)
from jeeves_core.core.reports import UsageTotals
from jeeves_core.execution.agent.types import AgentRequest, AgentResult
from jeeves_core.execution.loop import InterruptedRunError, run_iteration, run_loop
from jeeves_core.issues.tracker import (
    SYNTHETIC_ACCEPTANCE_TEXT,
    completion_publication_marker,
    parse_issue_text,
)
from jeeves_core.persistence.run_manifest import RunManifest
from jeeves_core.persistence.runlog import LogWriter
from jeeves_core.providers.forgejo import forgejo_provider_error_message
from jeeves_core.providers.github import github_provider_error_message
from jeeves_core.providers.http import JsonResponse, ProviderHttpError
from jeeves_core.providers.jira import jira_provider_error_message
from jeeves_core.providers.selection import find_next_issue, planned_issue_snapshot


@pytest.fixture(autouse=True)
def bypass_postconditions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(
        loop_module,
        "validate_stage_postconditions",
        lambda **_kwargs: [],
    )
    yield


@pytest.fixture(autouse=True)
def isolate_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "jeeves_core.cli.main.git_repository_root",
        lambda _cwd: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_repository_root",
        lambda _cwd=None: tmp_path,
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_branch",
        lambda _cwd=None: "main",
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_git_commit",
        lambda _cwd=None: "abc123",
    )
    yield tmp_path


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


def mark_first_acceptance_completed(issue_file: Path) -> None:
    issue_text = issue_file.read_text(encoding="utf-8")
    issue_file.write_text(issue_text.replace("- [ ]", "- [x]", 1), encoding="utf-8")


def add_open_review_note(issue_file: Path, text: str) -> None:
    issue_text = issue_file.read_text(encoding="utf-8")
    if text in issue_text:
        return
    issue_file.write_text(
        issue_text.replace(
            "- **Acceptance criteria**:\n",
            "- **Acceptance criteria**:\n" + f"  - [ ] [Review note] {text}\n",
            1,
        ),
        encoding="utf-8",
    )


def interrupt_idle_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "jeeves_core.execution.loop.wait_for_issue_source_poll",
        lambda **_kwargs: (_ for _ in ()).throw(InterruptedRunError()),
    )


def implementation_report(title: str, *, wrong_title: bool = False) -> str:
    return "\n".join(
        [
            f"Implemented issue: {'Wrong title' if wrong_title else title}",
            "Branch: main",
            "Changed files: docs/issues/example.md",
            "Quality gates: none",
            "Assumptions: none",
            "Follow-up: none",
        ]
    )


def review_report(title: str) -> str:
    return "\n".join(
        [
            f"Reviewed issue: {title}",
            "Base commit: abc123",
            "Findings: none",
            "Review notes: none",
        ]
    )


NO_COMMIT_PUBLICATION_KEY = "abc123:docs/issues/example.md"


@dataclass
class ProviderCase:
    name: str
    config: Config
    selection: Any
    transport: Any


class GitHubMatrixTransport:
    def __init__(self) -> None:
        self.issue_number = 101
        self.title = "Shared remote lifecycle"
        self.body = ""
        self.url = f"https://github.com/acme/widgets/issues/{self.issue_number}"
        self.labels = {"ready", "ops"}
        self.claim_label = "claimed"
        self.done_label = "done"
        self.mutations: list[str] = []
        self.comments: list[str] = []
        self.fail_comment_post = False

    def _issue_payload(self) -> dict[str, object]:
        return {
            "number": self.issue_number,
            "title": self.title,
            "html_url": self.url,
            "state": "open",
            "body": self.body,
            "labels": [{"name": label} for label in sorted(self.labels)],
        }

    def get_json(
        self,
        *path_segments: str,
        query: dict[str, object] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        if path_segments == ("repos", "acme/widgets", "issues"):
            assert query == {
                "state": "open",
                "per_page": 100,
                "page": 1,
                "labels": "ready,ops",
            }
            return JsonResponse(200, self.url, {}, [self._issue_payload()])
        if path_segments == ("repos", "acme/widgets", "issues", "101", "comments"):
            assert query in ({"per_page": 100, "page": 1}, None)
            return JsonResponse(
                200,
                self.url,
                {},
                [{"body": body} for body in self.comments],
            )
        assert path_segments == ("repos", "acme/widgets", "issues", "101")
        return JsonResponse(200, self.url, {}, self._issue_payload())

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        assert body is not None
        if path_segments == ("repos", "acme/widgets", "issues", "101", "comments"):
            if self.fail_comment_post:
                raise ProviderHttpError(
                    classification="request_failed",
                    message="GitHub request failed with HTTP 500",
                    method="POST",
                    url=f"{self.url}/comments",
                    status_code=500,
                )
            self.comments.append(cast(str, cast(dict[str, object], body)["body"]))
            return JsonResponse(200, self.url, {}, {"ok": True})
        labels = cast(list[str], cast(dict[str, object], body)["labels"])
        assert path_segments == ("repos", "acme/widgets", "issues", "101", "labels")
        for label in labels:
            self.labels.add(label)
            self.mutations.append(f"add:{label}")
        return JsonResponse(200, self.url, {}, {"ok": True})

    def delete_json(
        self,
        *path_segments: str,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        label = path_segments[-1]
        self.labels.discard(label)
        self.mutations.append(f"remove:{label}")
        return JsonResponse(200, self.url, {}, None)


class ForgejoMatrixTransport:
    def __init__(self) -> None:
        self.issue_number = 101
        self.title = "Shared remote lifecycle"
        self.body = ""
        self.url = (
            f"https://forgejo.example.com/acme/widgets/issues/{self.issue_number}"
        )
        self.labels = {"ready", "ops"}
        self.label_ids = {"ready": 1, "ops": 2, "claimed": 7, "done": 9}
        self.mutations: list[str] = []
        self.comments: list[str] = []
        self.fail_comment_post = False

    def _issue_payload(self) -> dict[str, object]:
        return {
            "number": self.issue_number,
            "index": self.issue_number,
            "title": self.title,
            "html_url": self.url,
            "state": "open",
            "body": self.body,
            "labels": [
                {"id": self.label_ids[label], "name": label}
                for label in sorted(self.labels)
            ],
        }

    def get_json(
        self,
        *path_segments: str,
        query: dict[str, object] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        if path_segments == ("repos", "acme", "widgets", "issues"):
            assert query == {
                "state": "open",
                "limit": 100,
                "page": 1,
                "labels": "ready,ops",
                "type": "issues",
            }
            return JsonResponse(200, self.url, {}, [self._issue_payload()])
        if path_segments == ("repos", "acme", "widgets", "labels"):
            return JsonResponse(
                200,
                self.url,
                {},
                [
                    {"id": label_id, "name": label}
                    for label, label_id in self.label_ids.items()
                ],
            )
        if path_segments == ("repos", "acme", "widgets", "issues", "101", "comments"):
            return JsonResponse(
                200,
                self.url,
                {},
                [{"body": body} for body in self.comments],
            )
        assert path_segments == ("repos", "acme", "widgets", "issues", "101")
        return JsonResponse(200, self.url, {}, self._issue_payload())

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        if path_segments == ("repos", "acme", "widgets", "issues", "101", "comments"):
            if self.fail_comment_post:
                raise ProviderHttpError(
                    classification="request_failed",
                    message="Forgejo request failed with HTTP 500",
                    method="POST",
                    url=f"{self.url}/comments",
                    status_code=500,
                )
            self.comments.append(cast(str, cast(dict[str, object], body)["body"]))
            return JsonResponse(200, self.url, {}, {"ok": True})
        assert path_segments == ("repos", "acme", "widgets", "issues", "101", "labels")
        label_ids = cast(list[int], cast(dict[str, object], body)["labels"])
        for label, label_id in self.label_ids.items():
            if label_id in label_ids:
                self.labels.add(label)
                self.mutations.append(f"add:{label}")
        return JsonResponse(200, self.url, {}, {"ok": True})

    def delete_json(
        self,
        *path_segments: str,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del bearer_token, require_auth
        label_id = int(path_segments[-1])
        for label, known_id in self.label_ids.items():
            if known_id == label_id:
                self.labels.discard(label)
                self.mutations.append(f"remove:{label}")
                break
        return JsonResponse(200, self.url, {}, None)


class JiraMatrixTransport:
    def __init__(self) -> None:
        self.key = "APP-101"
        self.title = "Shared remote lifecycle"
        self.labels = {"ready", "ops"}
        self.mutations: list[str] = []
        self.comments: list[str] = []
        self.fail_comment_post = False

    def _issue_payload(self) -> dict[str, object]:
        return {
            "key": self.key,
            "fields": {
                "summary": self.title,
                "description": None,
                "status": {"name": "To Do"},
                "priority": {"name": "High"},
                "labels": sorted(self.labels),
            },
        }

    def get_json(
        self,
        *path_segments: str,
        query: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del headers, bearer_token, require_auth
        if path_segments == ("rest", "api", "3", "search"):
            assert query == {
                "jql": "project = APP",
                "startAt": 0,
                "maxResults": 50,
                "fields": "summary,description,status,priority,labels",
            }
            return JsonResponse(
                200,
                "https://jira.example.com/rest/api/3/search",
                {},
                {
                    "startAt": 0,
                    "maxResults": 50,
                    "total": 1,
                    "issues": [self._issue_payload()],
                },
            )
        if path_segments == ("rest", "api", "2", "issue", self.key, "comment"):
            assert query == {"startAt": 0, "maxResults": 50}
            return JsonResponse(
                200,
                f"https://jira.example.com/rest/api/2/issue/{self.key}/comment",
                {},
                {
                    "startAt": 0,
                    "maxResults": 50,
                    "total": len(self.comments),
                    "comments": [{"body": body} for body in self.comments],
                },
            )
        assert path_segments == ("rest", "api", "2", "issue", self.key)
        return JsonResponse(
            200,
            f"https://jira.example.com/rest/api/2/issue/{self.key}",
            {},
            self._issue_payload(),
        )

    def put_json(
        self,
        *path_segments: str,
        body: object | None = None,
        query: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del query, headers, bearer_token, require_auth
        assert path_segments == ("rest", "api", "2", "issue", self.key)
        update = cast(dict[str, object], cast(dict[str, object], body)["update"])
        operations = cast(list[dict[str, str]], update["labels"])
        for operation in operations:
            if "add" in operation:
                label = operation["add"]
                self.labels.add(label)
                self.mutations.append(f"add:{label}")
            if "remove" in operation:
                label = operation["remove"]
                self.labels.discard(label)
                self.mutations.append(f"remove:{label}")
        return JsonResponse(
            200,
            f"https://jira.example.com/rest/api/2/issue/{self.key}",
            {},
            {},
        )

    def post_json(
        self,
        *path_segments: str,
        body: object | None = None,
        query: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        del query, headers, bearer_token, require_auth
        assert path_segments == ("rest", "api", "2", "issue", self.key, "comment")
        if self.fail_comment_post:
            raise ProviderHttpError(
                classification="request_failed",
                message="JIRA request failed with HTTP 500",
                method="POST",
                url=f"https://jira.example.com/rest/api/2/issue/{self.key}/comment",
                status_code=500,
            )
        self.comments.append(cast(str, cast(dict[str, object], body)["body"]))
        return JsonResponse(
            200,
            f"https://jira.example.com/rest/api/2/issue/{self.key}/comment",
            {},
            {},
        )


def build_provider_case(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dry_run: bool = False,
    resume_manifest: Path | None = None,
    publish_result: bool = False,
    max_issue_cycles: int = 1,
) -> ProviderCase:
    transport: Any
    if provider_name == "github":
        transport = GitHubMatrixTransport()
        monkeypatch.setenv("JEEVES_TEST_GITHUB_TOKEN", "token")
        monkeypatch.setattr(
            "jeeves_core.providers.github.ProviderHttpClient",
            lambda **_kwargs: transport,
        )
        config = Config(
            issue_source=IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                github=GitHubIssueSourceConfig(
                    repo="acme/widgets",
                    eligibility_labels=("ready", "ops"),
                    claim_label="claimed",
                    done_label="done",
                    publish_result=publish_result,
                    token_env="JEEVES_TEST_GITHUB_TOKEN",
                ),
            ),
            runtime=RuntimeConfig(
                iterations=1,
                max_issue_cycles=max_issue_cycles,
                keep_temp=True,
                dry_run=dry_run,
                resume_manifest=resume_manifest,
            ),
            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        )
    elif provider_name == "forgejo":
        transport = ForgejoMatrixTransport()
        monkeypatch.setenv("JEEVES_TEST_FORGEJO_TOKEN", "token")
        monkeypatch.setattr(
            "jeeves_core.providers.forgejo.ProviderHttpClient",
            lambda **_kwargs: transport,
        )
        config = Config(
            issue_source=IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                forgejo=ForgejoIssueSourceConfig(
                    base_url="https://forgejo.example.com",
                    repo="acme/widgets",
                    eligibility_labels=("ready", "ops"),
                    claim_label="claimed",
                    done_label="done",
                    publish_result=publish_result,
                    token_env="JEEVES_TEST_FORGEJO_TOKEN",
                ),
            ),
            runtime=RuntimeConfig(
                iterations=1,
                max_issue_cycles=max_issue_cycles,
                keep_temp=True,
                dry_run=dry_run,
                resume_manifest=resume_manifest,
            ),
            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        )
    else:
        transport = JiraMatrixTransport()
        monkeypatch.setenv("JEEVES_TEST_JIRA_BEARER", "token")
        monkeypatch.setattr(
            "jeeves_core.providers.jira.ProviderHttpClient", lambda **_kwargs: transport
        )
        config = Config(
            issue_source=IssueSourceConfig(
                issues_file=None,
                issues_dir=None,
                jira=JiraIssueSourceConfig(
                    base_url="https://jira.example.com",
                    jql="project = APP",
                    eligibility_labels=("ready", "ops"),
                    claim_label="claimed",
                    done_label="done",
                    publish_result=publish_result,
                    bearer_token_env="JEEVES_TEST_JIRA_BEARER",
                ),
            ),
            runtime=RuntimeConfig(
                iterations=1,
                max_issue_cycles=max_issue_cycles,
                keep_temp=True,
                dry_run=dry_run,
                resume_manifest=resume_manifest,
            ),
            opencode=OpenCodeConfig(model="openai/gpt-5.4"),
        )
    selection = find_next_issue(config.issue_source)
    assert selection is not None
    return ProviderCase(provider_name, config, selection, transport)


def create_remote_resume_manifest(
    tmp_path: Path, case: ProviderCase
) -> tuple[RunManifest, int, Path]:
    artifact_dir = tmp_path / f"{case.name}-resume"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    workfile = artifact_dir / "materialized-issue.md"
    workfile.write_text(case.selection.text, encoding="utf-8")
    manifest = RunManifest(
        artifact_dir,
        cwd=tmp_path,
        execution_cwd=tmp_path,
        command_line_inputs=[],
        repository_root=tmp_path,
    )
    issue_index = manifest.record_issue_selection(
        issue_file=workfile,
        issue_provider_type=cast(str, case.selection.work_context.provider_type),
        issue_source_ref=cast(str, case.selection.work_context.source_display_ref),
        issue_title=cast(str, case.selection.task.title),
        issue_ref=case.selection.issue_ref,
        source_url=case.selection.source_url,
        issue_heading=cast(str, case.selection.task.heading),
        provider_name=case.selection.provider_name,
        provider_issue_id=case.selection.provider_issue_id,
        provider_issue_ref=case.selection.provider_issue_ref,
        source_label=case.selection.source_label,
        workfile_path=workfile,
        iteration_number=1,
        initial_state="selected",
        selected_branch="main",
        selected_commit="abc123",
        acceptance_criteria_items=parse_issue_text(
            case.selection.text
        ).acceptance_criteria_items,
    )
    return manifest, issue_index, workfile


def record_completed_implementation_stage(
    manifest: RunManifest, issue_index: int, title: str, tmp_path: Path
) -> None:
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
            implementation_report(title)
        ),
        usage=UsageTotals(total_tokens=1),
        elapsed_seconds=0.1,
    )
    manifest.record_issue_state(issue_index, "implementation_done")


def test_local_provider_matrix_covers_file_dir_and_synthesized_acceptance(
    tmp_path: Path,
) -> None:
    issues_file = tmp_path / "issues.md"
    issues_file.write_text(
        "# Issue 1: File task\n\n- **Status**: Open\n",
        encoding="utf-8",
    )
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    dir_issue = issues_dir / "001-dir.md"
    dir_issue.write_text(
        "# Issue 1: Directory task\n\n- **Status**: Open\n",
        encoding="utf-8",
    )

    file_selection = find_next_issue(IssueSourceConfig(issues_file, None))
    dir_selection = find_next_issue(IssueSourceConfig(None, issues_dir))
    dir_planned = planned_issue_snapshot(IssueSourceConfig(None, issues_dir), limit=1)

    assert file_selection is not None
    assert dir_selection is not None
    assert SYNTHETIC_ACCEPTANCE_TEXT in file_selection.text
    assert SYNTHETIC_ACCEPTANCE_TEXT in dir_selection.text
    assert file_selection.work_context is not None
    assert dir_selection.work_context is not None
    assert file_selection.work_context.workfile_path == issues_file
    assert dir_selection.work_context.workfile_path == dir_issue
    assert dir_planned[0].issue_file == dir_issue
    assert dir_planned[0].acceptance_criteria.items[0].text == SYNTHETIC_ACCEPTANCE_TEXT


def test_local_provider_matrix_publishes_results_block_when_enabled(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issue.md"
    issue_file.write_text(
        "# Issue 1: Local publish\n\n"
        "- **Status**: Open\n"
        "- **Results**: Human note.\n"
        "- **Acceptance criteria**:\n"
        "  - [ ] Publish summary\n",
        encoding="utf-8",
    )
    config = Config(
        issue_source=IssueSourceConfig(
            issues_file=issue_file,
            issues_dir=None,
            publish_result=True,
        ),
        runtime=RuntimeConfig(iterations=1, keep_temp=True),
        opencode=OpenCodeConfig(model="openai/gpt-5.4"),
    )
    selection = find_next_issue(config.issue_source)
    assert selection is not None
    assert selection.task is not None
    backend = FakeBackend(
        [],
        reports=[
            implementation_report(selection.task.title),
            review_report(selection.task.title),
        ],
        on_run=lambda: mark_first_acceptance_completed(issue_file),
    )

    with LogWriter(tmp_path / "local-publish.log") as log:
        assert run_iteration(
            config,
            log,
            tmp_path,
            backend,
            1,
            selection.issue_file,
            selection.text,
            issue_work_context=selection.work_context,
            issue_lifecycle=selection.lifecycle,
        )

    updated = issue_file.read_text(encoding="utf-8")
    assert "Human note." in updated
    assert "Implementation commit: not recorded before commit stage" in updated
    assert updated.count("<!-- jeeves:completion-report:start -->") == 1


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_success_path_claims_before_backend_and_completes(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(provider_name, tmp_path, monkeypatch)
    requests: list[AgentRequest] = []

    def on_run() -> None:
        assert case.transport.mutations == ["add:claimed"]
        assert "claimed" in case.transport.labels
        mark_first_acceptance_completed(
            cast(Path, case.selection.work_context.workfile_path)
        )

    backend = FakeBackend(
        requests,
        reports=[
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
        ],
        on_run=on_run,
    )

    with LogWriter(tmp_path / f"{provider_name}.log") as log:
        assert run_iteration(
            case.config,
            log,
            tmp_path,
            backend,
            1,
            case.selection.issue_file,
            case.selection.text,
            issue_ref=case.selection.issue_ref,
            source_url=case.selection.source_url,
            provider_name=case.selection.provider_name,
            provider_issue_id=case.selection.provider_issue_id,
            provider_issue_ref=case.selection.provider_issue_ref,
            source_label=case.selection.source_label,
            workfile_path=case.selection.workfile_path,
            issue_work_context=case.selection.work_context,
            issue_lifecycle=case.selection.lifecycle,
        )

    assert parse_issue_text(case.selection.text).acceptance_criteria_items
    if provider_name == "jira":
        assert case.transport.mutations == ["add:claimed", "remove:claimed", "add:done"]
    else:
        assert case.transport.mutations == ["add:claimed", "add:done", "remove:claimed"]
    assert case.transport.comments == []
    assert "done" in case.transport.labels
    assert "claimed" not in case.transport.labels
    assert len(requests) == 2


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_publishes_one_completion_comment_when_enabled(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(
        provider_name,
        tmp_path,
        monkeypatch,
        publish_result=True,
    )
    backend = FakeBackend(
        [],
        reports=[
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
        ],
        on_run=lambda: mark_first_acceptance_completed(
            cast(Path, case.selection.work_context.workfile_path)
        ),
    )

    with LogWriter(tmp_path / f"publish-{provider_name}.log") as log:
        assert run_iteration(
            case.config,
            log,
            tmp_path,
            backend,
            1,
            case.selection.issue_file,
            case.selection.text,
            issue_ref=case.selection.issue_ref,
            source_url=case.selection.source_url,
            provider_name=case.selection.provider_name,
            provider_issue_id=case.selection.provider_issue_id,
            provider_issue_ref=case.selection.provider_issue_ref,
            source_label=case.selection.source_label,
            workfile_path=case.selection.workfile_path,
            issue_work_context=case.selection.work_context,
            issue_lifecycle=case.selection.lifecycle,
    )

    assert len(case.transport.comments) == 1
    assert (
        completion_publication_marker(NO_COMMIT_PUBLICATION_KEY)
        in case.transport.comments[0]
    )
    assert (
        "Implementation commit: not recorded before commit stage"
        in case.transport.comments[0]
    )
    assert "Quality gates: none" in case.transport.comments[0]
    assert "Review findings: none" in case.transport.comments[0]


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_skips_duplicate_completion_comment(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(
        provider_name,
        tmp_path,
        monkeypatch,
        publish_result=True,
    )
    case.transport.comments.append(completion_publication_marker(NO_COMMIT_PUBLICATION_KEY))
    backend = FakeBackend(
        [],
        reports=[
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
        ],
        on_run=lambda: mark_first_acceptance_completed(
            cast(Path, case.selection.work_context.workfile_path)
        ),
    )

    with LogWriter(tmp_path / f"publish-skip-{provider_name}.log") as log:
        assert run_iteration(
            case.config,
            log,
            tmp_path,
            backend,
            1,
            case.selection.issue_file,
            case.selection.text,
            issue_ref=case.selection.issue_ref,
            source_url=case.selection.source_url,
            provider_name=case.selection.provider_name,
            provider_issue_id=case.selection.provider_issue_id,
            provider_issue_ref=case.selection.provider_issue_ref,
            source_label=case.selection.source_label,
            workfile_path=case.selection.workfile_path,
            issue_work_context=case.selection.work_context,
            issue_lifecycle=case.selection.lifecycle,
        )

    assert case.transport.comments == [
        completion_publication_marker(NO_COMMIT_PUBLICATION_KEY)
    ]


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_repeats_issue_cycles_until_review_notes_close(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(
        provider_name,
        tmp_path,
        monkeypatch,
        publish_result=True,
        max_issue_cycles=2,
    )
    workfile = cast(Path, case.selection.work_context.workfile_path)
    run_count = 0
    requests: list[AgentRequest] = []

    def on_run() -> None:
        nonlocal run_count
        run_count += 1
        if run_count == 1:
            mark_first_acceptance_completed(workfile)
            add_open_review_note(workfile, "Handle follow-up review work")
        elif run_count == 3:
            mark_first_acceptance_completed(workfile)

    backend = FakeBackend(
        requests,
        reports=[
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
        ],
        on_run=on_run,
    )

    with LogWriter(tmp_path / f"cycles-{provider_name}.log") as log:
        assert run_iteration(
            case.config,
            log,
            tmp_path,
            backend,
            1,
            case.selection.issue_file,
            case.selection.text,
            issue_ref=case.selection.issue_ref,
            source_url=case.selection.source_url,
            provider_name=case.selection.provider_name,
            provider_issue_id=case.selection.provider_issue_id,
            provider_issue_ref=case.selection.provider_issue_ref,
            source_label=case.selection.source_label,
            workfile_path=case.selection.workfile_path,
            issue_work_context=case.selection.work_context,
            issue_lifecycle=case.selection.lifecycle,
        )

    assert len(requests) == 4
    assert len(case.transport.comments) == 1
    if provider_name == "jira":
        assert case.transport.mutations == ["add:claimed", "remove:claimed", "add:done"]
    else:
        assert case.transport.mutations == ["add:claimed", "add:done", "remove:claimed"]


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_cycle_cap_failure_keeps_claim_and_skips_done_label(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(
        provider_name,
        tmp_path,
        monkeypatch,
        publish_result=True,
        max_issue_cycles=1,
    )
    backend = FakeBackend(
        [],
        reports=[
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
        ],
    )

    with pytest.raises(SystemExit):
        with LogWriter(tmp_path / f"cycle-cap-{provider_name}.log") as log:
            run_iteration(
                case.config,
                log,
                tmp_path,
                backend,
                1,
                case.selection.issue_file,
                case.selection.text,
                issue_ref=case.selection.issue_ref,
                source_url=case.selection.source_url,
                provider_name=case.selection.provider_name,
                provider_issue_id=case.selection.provider_issue_id,
                provider_issue_ref=case.selection.provider_issue_ref,
                source_label=case.selection.source_label,
                workfile_path=case.selection.workfile_path,
                issue_work_context=case.selection.work_context,
                issue_lifecycle=case.selection.lifecycle,
            )

    assert case.transport.mutations == ["add:claimed"]
    assert case.transport.comments == []
    assert "claimed" in case.transport.labels
    assert "done" not in case.transport.labels


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_publish_failure_blocks_done_label(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(
        provider_name,
        tmp_path,
        monkeypatch,
        publish_result=True,
    )
    case.transport.fail_comment_post = True
    backend = FakeBackend(
        [],
        reports=[
            implementation_report(case.selection.task.title),
            review_report(case.selection.task.title),
        ],
        on_run=lambda: mark_first_acceptance_completed(
            cast(Path, case.selection.work_context.workfile_path)
        ),
    )

    with pytest.raises(SystemExit):
        with LogWriter(tmp_path / f"publish-fail-{provider_name}.log") as log:
            run_iteration(
                case.config,
                log,
                tmp_path,
                backend,
                1,
                case.selection.issue_file,
                case.selection.text,
                issue_ref=case.selection.issue_ref,
                source_url=case.selection.source_url,
                provider_name=case.selection.provider_name,
                provider_issue_id=case.selection.provider_issue_id,
                provider_issue_ref=case.selection.provider_issue_ref,
                source_label=case.selection.source_label,
                workfile_path=case.selection.workfile_path,
                issue_work_context=case.selection.work_context,
                issue_lifecycle=case.selection.lifecycle,
            )

    assert case.transport.mutations == ["add:claimed"]
    assert case.transport.comments == []
    assert "claimed" in case.transport.labels
    assert "done" not in case.transport.labels


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
@pytest.mark.parametrize("failure_mode", ["failed", "interrupted"])
def test_remote_provider_matrix_failed_runs_leave_claim_label_in_place(
    provider_name: str,
    failure_mode: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(provider_name, tmp_path, monkeypatch)
    if failure_mode == "failed":
        backend: Any = FakeBackend(
            [],
            reports=[
                implementation_report(case.selection.task.title, wrong_title=True)
            ],
        )
        expected: type[BaseException] = SystemExit
    else:

        class InterruptingBackend:
            def run(self, request: AgentRequest) -> AgentResult:
                del request
                raise KeyboardInterrupt

        backend = InterruptingBackend()
        expected = InterruptedRunError

    with pytest.raises(expected):
        with LogWriter(tmp_path / f"{provider_name}-{failure_mode}.log") as log:
            run_iteration(
                case.config,
                log,
                tmp_path,
                backend,
                1,
                case.selection.issue_file,
                case.selection.text,
                issue_ref=case.selection.issue_ref,
                source_url=case.selection.source_url,
                provider_name=case.selection.provider_name,
                provider_issue_id=case.selection.provider_issue_id,
                provider_issue_ref=case.selection.provider_issue_ref,
                source_label=case.selection.source_label,
                workfile_path=case.selection.workfile_path,
                issue_work_context=case.selection.work_context,
                issue_lifecycle=case.selection.lifecycle,
            )

    assert case.transport.mutations == ["add:claimed"]
    assert "claimed" in case.transport.labels
    assert "done" not in case.transport.labels


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
def test_remote_provider_matrix_dry_run_avoids_label_mutations(
    provider_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(provider_name, tmp_path, monkeypatch, dry_run=True)

    plan = cli_module.build_dry_run_plan(case.config)

    assert plan is not None
    assert plan.issue_title == case.selection.task.title
    assert plan.issue_source_ref == case.selection.work_context.source_display_ref
    assert case.transport.mutations == []
    assert "claimed" not in case.transport.labels
    assert "done" not in case.transport.labels


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
@pytest.mark.parametrize("blocked_label", ["claimed", "done"])
def test_remote_provider_matrix_excludes_already_claimed_or_completed_issues(
    provider_name: str,
    blocked_label: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = build_provider_case(provider_name, tmp_path, monkeypatch)

    case.transport.labels.add(blocked_label)
    selection = find_next_issue(case.config.issue_source)

    assert selection is None


@pytest.mark.parametrize("provider_name", ["github", "forgejo", "jira"])
@pytest.mark.parametrize("resume_state", ["selected", "implementation_done"])
def test_remote_provider_matrix_resume_states(
    provider_name: str,
    resume_state: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial_case = build_provider_case(provider_name, tmp_path, monkeypatch)
    manifest, issue_index, workfile = create_remote_resume_manifest(
        tmp_path, initial_case
    )
    initial_case.transport.labels.add("claimed")
    if resume_state == "implementation_done":
        record_completed_implementation_stage(
            manifest,
            issue_index,
            initial_case.selection.task.title,
            tmp_path,
        )
        mark_first_acceptance_completed(workfile)

    resumed_case = build_provider_case(
        provider_name,
        tmp_path,
        monkeypatch,
        resume_manifest=manifest.path,
    )
    resumed_case.transport.labels.add("claimed")
    requests: list[AgentRequest] = []
    reports = [review_report(initial_case.selection.task.title)]
    if resume_state == "selected":
        reports.insert(0, implementation_report(initial_case.selection.task.title))
    backend = FakeBackend(
        requests,
        reports=reports,
        on_run=lambda: mark_first_acceptance_completed(workfile),
    )
    monkeypatch.setattr(
        "jeeves_core.execution.loop.current_planned_snapshot", lambda **_kwargs: ()
    )
    interrupt_idle_wait(monkeypatch)

    with pytest.raises(InterruptedRunError):
        with LogWriter(tmp_path / f"resume-{provider_name}.log") as log:
            run_loop(
                resumed_case.config,
                log,
                tmp_path,
                backend,
                manifest,
                loop_module.validate_resume_plan(resumed_case.config, manifest),
            )

    assert manifest.completed_iterations == 1
    if resume_state == "selected":
        assert "add:claimed" not in resumed_case.transport.mutations
        assert "done" in resumed_case.transport.labels
        assert "claimed" not in resumed_case.transport.labels
        assert len(requests) == 2
    else:
        assert "add:claimed" not in resumed_case.transport.mutations
        if provider_name == "jira":
            assert resumed_case.transport.mutations == ["remove:claimed", "add:done"]
        else:
            assert resumed_case.transport.mutations == ["add:done", "remove:claimed"]
        assert "done" in resumed_case.transport.labels
        assert "claimed" not in resumed_case.transport.labels
        assert len(requests) == 1
        assert requests[0].output_file.name == "iteration-001-review.output"


def test_remote_provider_matrix_error_messages_stay_classified_and_redacted() -> None:
    error = ProviderHttpError(
        classification="forbidden",
        message="provider denied secret [REDACTED]",
        method="GET",
        url="https://example.test/items?token=[REDACTED]",
        status_code=403,
        response_text="Authorization: Bearer [REDACTED]",
    )

    assert github_provider_error_message(error) == (
        "GitHub provider request failed HTTP 403: provider denied secret [REDACTED]"
    )
    assert forgejo_provider_error_message(error) == (
        "Forgejo provider request failed HTTP 403: provider denied secret [REDACTED]"
    )
    assert jira_provider_error_message(error) == (
        "JIRA provider request failed HTTP 403: provider denied secret [REDACTED]"
    )
