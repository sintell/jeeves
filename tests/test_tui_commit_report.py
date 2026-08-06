from __future__ import annotations

import json
import subprocess
from pathlib import Path

from jeeves_core.ui.commit_report import (
    format_commit_report,
    load_commit_report_for_task,
)


def _git(repository_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        check=True,
        cwd=repository_root,
        text=True,
    )
    return result.stdout.strip()


def _write_commit(repository_root: Path, name: str, content: str, message: str) -> str:
    (repository_root / name).write_text(content, encoding="utf-8")
    _git(repository_root, "add", name)
    _git(repository_root, "commit", "-m", message)
    return _git(repository_root, "rev-parse", "HEAD")


def _build_manifest(
    manifest_path: Path,
    *,
    execution_cwd: Path,
    issue_file: Path,
    selected_commit: str,
    provider_issue_id: str | None = None,
    implementation_commit: str | None = None,
    review_commit: str | None = None,
) -> None:
    manifest_path.write_text(
        json.dumps(
            {
                "execution_cwd": str(execution_cwd),
                "selected_issues": [
                    {
                        "execution_issue_file": str(issue_file),
                        "issue_file": str(issue_file),
                        "issue_title": "Issue 51",
                        "provider_issue_id": provider_issue_id,
                        "iteration_number": 1,
                        "selected_commit": selected_commit,
                        "implementation_commit": implementation_commit,
                        "review_commit": review_commit,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )


def test_load_commit_report_scopes_to_task_commits_newest_first(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    base_commit = _write_commit(repo, "README.md", "base\n", "chore: base")
    implementation_commit = _write_commit(
        repo,
        "feature.txt",
        "one\n",
        "feat: add report view\n\nImplement report body",
    )
    review_commit = _write_commit(
        repo,
        "feature.txt",
        "one\ntwo\n",
        "fix: tighten report scope\n\nReview body",
    )
    issue_file = repo / "docs/issues/051.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text("# Issue 51\n", encoding="utf-8")
    manifest_path = tmp_path / "run-manifest.json"
    _build_manifest(
        manifest_path,
        execution_cwd=repo,
        issue_file=issue_file,
        selected_commit=base_commit,
        implementation_commit=implementation_commit,
        review_commit=review_commit,
    )

    report = load_commit_report_for_task(
        manifest_path,
        issue_file=issue_file,
        iteration_number=1,
    )

    assert report.used_fallback is False
    assert [entry.subject for entry in report.entries] == [
        "fix: tighten report scope",
        "feat: add report view",
    ]
    assert report.entries[0].body == "Review body"
    assert report.entries[1].body == "Implement report body"
    rendered = format_commit_report(report)
    assert "Scope: task commit history" in rendered


def test_load_commit_report_falls_back_to_recent_commits_when_task_metadata_missing(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    _write_commit(repo, "README.md", "base\n", "chore: base")
    _write_commit(repo, "feature.txt", "one\n", "feat: first fallback")
    _write_commit(repo, "feature.txt", "two\n", "fix: second fallback\n\nBody text")
    issue_file = repo / "docs/issues/051.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text("# Issue 51\n", encoding="utf-8")
    manifest_path = tmp_path / "run-manifest.json"
    _build_manifest(
        manifest_path,
        execution_cwd=repo,
        issue_file=issue_file,
        selected_commit=_git(repo, "rev-parse", "HEAD~2"),
    )

    report = load_commit_report_for_task(
        manifest_path,
        issue_file=issue_file,
        iteration_number=1,
        fallback_limit=2,
    )

    assert report.used_fallback is True
    assert [entry.subject for entry in report.entries] == [
        "fix: second fallback",
        "feat: first fallback",
    ]
    assert report.entries[0].body == "Body text"


def test_load_commit_report_matches_provider_issue_id_before_path(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

    base_commit = _write_commit(repo, "README.md", "base\n", "chore: base")
    _write_commit(repo, "feature-a.txt", "one\n", "feat: wrong task")
    implementation_commit = _write_commit(
        repo,
        "feature-b.txt",
        "one\n",
        "feat: provider task\n\nProvider body",
    )
    issue_file = repo / "docs/issues/051.md"
    issue_file.parent.mkdir(parents=True)
    issue_file.write_text("# Issue 51\n", encoding="utf-8")
    manifest_path = tmp_path / "run-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "execution_cwd": str(repo),
                "selected_issues": [
                    {
                        "execution_issue_file": str(issue_file),
                        "issue_file": str(issue_file),
                        "issue_title": "Issue 51 A",
                        "provider_issue_id": "github:acme/widgets#50",
                        "iteration_number": 1,
                        "selected_commit": base_commit,
                        "implementation_commit": _git(repo, "rev-parse", "HEAD~1"),
                    },
                    {
                        "execution_issue_file": str(issue_file),
                        "issue_file": str(issue_file),
                        "issue_title": "Issue 51 B",
                        "provider_issue_id": "github:acme/widgets#51",
                        "iteration_number": 1,
                        "selected_commit": _git(repo, "rev-parse", "HEAD~1"),
                        "implementation_commit": implementation_commit,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    report = load_commit_report_for_task(
        manifest_path,
        issue_file=issue_file,
        provider_issue_id="github:acme/widgets#51",
        iteration_number=1,
    )

    assert report.used_fallback is False
    assert [entry.subject for entry in report.entries] == ["feat: provider task"]
    assert report.entries[0].body == "Provider body"
