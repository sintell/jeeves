from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Callable, NoReturn

from jeeves_core.core.config import (
    BudgetConfig,
    Config,
    ForgejoIssueSourceConfig,
    GitHubIssueSourceConfig,
    IssueSourceConfig,
    JeevesConfigError,
    JiraIssueSourceConfig,
    OpenCodeConfig,
    PullRequestProviderConfig,
    RuntimeConfig,
    WorktreeConfig,
    load_issue_source_from_json_config,
    load_opencode_from_json_config,
    load_pull_request_provider_from_json_config,
)
from jeeves_core.core.errors import die
from jeeves_core.persistence.manifest_codec import (
    deserialize_issue_source_config,
    deserialize_opencode_config,
    deserialize_pull_request_provider_config,
)
from jeeves_core.persistence.run_manifest import RunManifest


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive integer") from error

    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a positive number") from error

    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return parsed


def format_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return str(resolved.relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(resolved)


def validate_budget_float(name: str, value: float | None) -> None:
    if value is None:
        return
    if not math.isfinite(value) or value <= 0:
        die(
            f"{name} must be a finite positive number",
            classification="invalid_config",
        )


def _resolve_path_arg(value: str, *, base_dir: Path | None) -> Path:
    path = Path(value)
    if path.is_absolute() or base_dir is None:
        return path
    return (base_dir / path).resolve()


class _StoredResumeArgumentParser(argparse.ArgumentParser):
    def __init__(self, *, on_error: Callable[[str], Any] | None = None) -> None:
        super().__init__(add_help=False)
        self._on_error = on_error

    def error(self, message: str) -> NoReturn:
        if self._on_error is None:
            super().error(message)
        self._on_error(f"stored resume arguments are invalid: {message}")
        raise AssertionError("unreachable")


def _stored_resume_parser(
    *, on_error: Callable[[str], Any] | None = None
) -> argparse.ArgumentParser:
    parser = _StoredResumeArgumentParser(on_error=on_error)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--issues-file", type=Path)
    parser.add_argument("--issues-dir", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--provider")
    parser.add_argument("--pr-provider")
    parser.add_argument("--github-repo")
    parser.add_argument("--github-label", action="append", default=[])
    parser.add_argument("--github-claim-label")
    parser.add_argument("--github-done-label")
    parser.add_argument("--github-token-env")
    parser.add_argument("--github-api-base-url")
    parser.add_argument("--forgejo-base-url")
    parser.add_argument("--forgejo-repo")
    parser.add_argument("--forgejo-label", action="append", default=[])
    parser.add_argument("--forgejo-claim-label")
    parser.add_argument("--forgejo-done-label")
    parser.add_argument("--forgejo-token-env")
    parser.add_argument("--jira-base-url")
    parser.add_argument("--jira-jql")
    parser.add_argument("--jira-label", action="append", default=[])
    parser.add_argument("--jira-claim-label")
    parser.add_argument("--jira-done-label")
    parser.add_argument("--jira-bearer-token-env")
    parser.add_argument("--jira-username-env")
    parser.add_argument("--jira-token-env")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help=(
            "preserve fresh run artifacts after successful runs too; failed and "
            "interrupted runs already stay under .jeeves/runs by default"
        ),
    )
    display_mode_group = parser.add_mutually_exclusive_group()
    display_mode_group.add_argument(
        "--tui",
        action="store_const",
        dest="display_mode",
        const="tui",
    )
    display_mode_group.add_argument(
        "--no-tui",
        action="store_const",
        dest="display_mode",
        const="plain",
    )
    parser.set_defaults(display_mode="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--dry-run-artifact-dir", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--max-stage-tokens", type=positive_int)
    parser.add_argument("--max-run-tokens", type=positive_int)
    parser.add_argument("--max-stage-cost", type=positive_float)
    parser.add_argument("--max-run-cost", type=positive_float)
    parser.add_argument("--token-price-per-million", type=positive_float)
    parser.add_argument("--max-issue-cycles", type=positive_int, default=1)
    parser.add_argument("--no-planning", action="store_true")
    parser.add_argument("--allow-large-no-planning", action="store_true")
    parser.add_argument("--quality-gate", action="append", default=[])
    parser.add_argument("--quality-gates-file", type=Path)
    parser.add_argument("--redaction-pattern", action="append", default=[])
    parser.add_argument("--resume", type=Path)
    parser.add_argument("--worktree-dir", type=Path)
    parser.add_argument("--cleanup-worktree", action="store_true")
    return parser


_UNSET = object()


def _legacy_issue_source_from_stored_args(
    args: argparse.Namespace,
) -> IssueSourceConfig | None:
    configured_sources: list[str] = []
    if args.github_repo is not None:
        configured_sources.append("github")
    if args.forgejo_base_url is not None or args.forgejo_repo is not None:
        configured_sources.append("forgejo")
    if args.jira_base_url is not None or args.jira_jql is not None:
        configured_sources.append("jira")

    if not configured_sources:
        return None
    if len(configured_sources) > 1:
        raise argparse.ArgumentError(
            None,
            "configure exactly one issue source/provider; got "
            + ", ".join(configured_sources),
        )
    if args.paths:
        raise argparse.ArgumentError(None, "expected no positional arguments")

    if args.github_repo is not None:
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            github=GitHubIssueSourceConfig(
                repo=args.github_repo,
                eligibility_labels=tuple(args.github_label),
                claim_label=args.github_claim_label or "jeeves/in-progress",
                done_label=args.github_done_label or "jeeves/done",
                token_env=args.github_token_env or "GITHUB_TOKEN",
                api_base_url=args.github_api_base_url or "https://api.github.com",
            ),
        )

    if configured_sources[0] == "forgejo":
        if args.forgejo_base_url is None or args.forgejo_repo is None:
            raise argparse.ArgumentError(
                None,
                "stored Forgejo resume arguments require both "
                "--forgejo-base-url and --forgejo-repo",
            )
        return IssueSourceConfig(
            issues_file=None,
            issues_dir=None,
            forgejo=ForgejoIssueSourceConfig(
                base_url=args.forgejo_base_url,
                repo=args.forgejo_repo,
                eligibility_labels=tuple(args.forgejo_label),
                claim_label=args.forgejo_claim_label or "jeeves/in-progress",
                done_label=args.forgejo_done_label or "jeeves/done",
                token_env=args.forgejo_token_env or "FORGEJO_TOKEN",
            ),
        )

    if args.jira_base_url is None or args.jira_jql is None:
        raise argparse.ArgumentError(
            None,
            "stored JIRA resume arguments require both --jira-base-url and --jira-jql",
        )
    return IssueSourceConfig(
        issues_file=None,
        issues_dir=None,
        jira=JiraIssueSourceConfig(
            base_url=args.jira_base_url,
            jql=args.jira_jql,
            eligibility_labels=tuple(args.jira_label),
            claim_label=args.jira_claim_label or "jeeves-in-progress",
            done_label=args.jira_done_label or "jeeves-done",
            bearer_token_env=args.jira_bearer_token_env or "JIRA_BEARER_TOKEN",
            username_env=args.jira_username_env or "JIRA_EMAIL",
            token_env=args.jira_token_env or "JIRA_TOKEN",
        ),
    )


def _build_issue_source_config(
    args: argparse.Namespace,
    *,
    base_dir: Path | None,
) -> IssueSourceConfig:
    issues_file = args.issues_file
    issues_dir = args.issues_dir
    config_path = args.config

    if issues_file is not None and base_dir is not None:
        issues_file = _resolve_path_arg(str(issues_file), base_dir=base_dir)
    if issues_dir is not None and base_dir is not None:
        issues_dir = _resolve_path_arg(str(issues_dir), base_dir=base_dir)
    if config_path is not None and base_dir is not None:
        config_path = _resolve_path_arg(str(config_path), base_dir=base_dir)

    configured_sources: list[str] = []
    if issues_file is not None:
        configured_sources.append("--issues-file")
    if issues_dir is not None:
        configured_sources.append("--issues-dir")
    if config_path is not None or args.provider is not None:
        configured_sources.append("--config/--provider")
    if len(configured_sources) > 1:
        raise argparse.ArgumentError(
            None,
            "configure exactly one issue source/provider; got "
            + ", ".join(configured_sources),
        )

    path_args = list(args.paths)
    if issues_file is not None and issues_dir is not None:
        raise argparse.ArgumentError(
            None,
            (
                "configure exactly one issue source/provider; got "
                "--issues-file, --issues-dir"
            ),
        )
    if issues_file is not None or issues_dir is not None:
        if path_args:
            raise argparse.ArgumentError(None, "expected no positional arguments")
        return IssueSourceConfig(issues_file=issues_file, issues_dir=issues_dir)

    if config_path is not None or args.provider is not None:
        if config_path is None or args.provider is None:
            raise argparse.ArgumentError(
                None,
                "--config and --provider must be provided together",
            )
        if path_args:
            raise argparse.ArgumentError(None, "expected no positional arguments")
        try:
            return load_issue_source_from_json_config(config_path, args.provider)
        except JeevesConfigError as error:
            raise argparse.ArgumentError(None, str(error)) from error

    if len(path_args) == 1:
        return IssueSourceConfig(
            issues_file=_resolve_path_arg(path_args[0], base_dir=base_dir),
            issues_dir=None,
        )
    raise argparse.ArgumentError(None, "expected ISSUES_FILE")


def _build_pull_request_provider_config(
    args: argparse.Namespace,
    *,
    base_dir: Path | None,
) -> PullRequestProviderConfig | None:
    pr_provider_name = getattr(args, "pr_provider", None)
    if pr_provider_name is None:
        return None
    config_path = args.config
    if config_path is None:
        raise argparse.ArgumentError(None, "--pr-provider requires --config")
    if base_dir is not None:
        config_path = _resolve_path_arg(str(config_path), base_dir=base_dir)
    try:
        return load_pull_request_provider_from_json_config(
            config_path,
            pr_provider_name,
        )
    except JeevesConfigError as error:
        raise argparse.ArgumentError(None, str(error)) from error


def load_quality_gate_commands(path: Path) -> tuple[str, ...]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise argparse.ArgumentError(
            None,
            f"cannot read quality gates file {format_path(path)} "
            f"({error.strerror or error})",
        ) from error

    return tuple(
        line.strip()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    )


def _issue_source_from_stored_resume_args(
    args: argparse.Namespace,
    *,
    base_dir: Path | None,
) -> IssueSourceConfig:
    legacy_issue_source = _legacy_issue_source_from_stored_args(args)
    if legacy_issue_source is not None:
        return legacy_issue_source
    return _build_issue_source_config(args, base_dir=base_dir)


def _runtime_and_opencode_from_args(
    args: argparse.Namespace,
    *,
    base_dir: Path | None = None,
    dry_run: bool | None = None,
    dry_run_artifact_dir: Path | None | object = _UNSET,
    resume_manifest: Path | None | object = _UNSET,
    stored_opencode: OpenCodeConfig | None = None,
) -> tuple[RuntimeConfig, OpenCodeConfig]:
    config_path = args.config
    if config_path is not None and base_dir is not None:
        config_path = _resolve_path_arg(str(config_path), base_dir=base_dir)
    config_opencode = stored_opencode or OpenCodeConfig()
    if (
        stored_opencode is None
        and config_path is not None
        and args.provider is not None
    ):
        try:
            config_opencode = load_opencode_from_json_config(config_path)
        except JeevesConfigError as error:
            if resume_manifest is not _UNSET and "config file not found" in str(error):
                config_opencode = OpenCodeConfig()
            else:
                raise argparse.ArgumentError(None, str(error)) from error
    quality_gates_file = args.quality_gates_file
    if quality_gates_file is not None and base_dir is not None:
        quality_gates_file = _resolve_path_arg(
            str(quality_gates_file), base_dir=base_dir
        )
    quality_gates = list(args.quality_gate or [])
    if quality_gates_file is not None:
        quality_gates.extend(load_quality_gate_commands(quality_gates_file))
    worktree_dir = args.worktree_dir
    if worktree_dir is not None and base_dir is not None:
        worktree_dir = _resolve_path_arg(str(worktree_dir), base_dir=base_dir)
    resolved_dry_run_artifact_dir = args.dry_run_artifact_dir
    if dry_run_artifact_dir is not _UNSET:
        resolved_dry_run_artifact_dir = dry_run_artifact_dir
    if resolved_dry_run_artifact_dir is not None and base_dir is not None:
        resolved_dry_run_artifact_dir = _resolve_path_arg(
            str(resolved_dry_run_artifact_dir),
            base_dir=base_dir,
        )
    resolved_resume_manifest = args.resume
    if resume_manifest is not _UNSET:
        resolved_resume_manifest = resume_manifest

    return (
        RuntimeConfig(
            max_issue_cycles=getattr(args, "max_issue_cycles", 1),
            planning_enabled=not getattr(args, "no_planning", False),
            allow_large_no_planning=getattr(
                args, "allow_large_no_planning", False
            ),
            debug=args.debug,
            keep_temp=args.keep_temp,
            display_mode=args.display_mode,
            dry_run=args.dry_run if dry_run is None else dry_run,
            dry_run_artifact_dir=resolved_dry_run_artifact_dir,
            resume_manifest=resolved_resume_manifest,
            budgets=BudgetConfig(
                max_stage_tokens=args.max_stage_tokens,
                max_run_tokens=args.max_run_tokens,
                max_stage_cost=args.max_stage_cost,
                max_run_cost=args.max_run_cost,
                token_price_per_million=args.token_price_per_million,
            ),
            quality_gates=tuple(quality_gates),
            redaction_patterns=tuple(args.redaction_pattern or []),
            worktree=WorktreeConfig(
                root_dir=worktree_dir,
                cleanup=args.cleanup_worktree,
            ),
        ),
        OpenCodeConfig(
            model=args.model or config_opencode.model,
            model_overrides=config_opencode.model_overrides,
        ),
    )


def _parse_config_args(
    args: argparse.Namespace,
    *,
    base_dir: Path | None = None,
) -> Config:
    issue_source = _build_issue_source_config(args, base_dir=base_dir)
    pull_request_provider = _build_pull_request_provider_config(
        args,
        base_dir=base_dir,
    )
    runtime, opencode = _runtime_and_opencode_from_args(args, base_dir=base_dir)
    return Config(
        issue_source=issue_source,
        runtime=runtime,
        opencode=opencode,
        pull_request_provider=pull_request_provider,
    )


def load_resume_manifest(path: Path) -> RunManifest:
    try:
        manifest = RunManifest.load(path)
    except FileNotFoundError:
        die(
            f"manifest not found: {format_path(path)}",
            classification="resume_manifest_not_found",
        )
    except json.JSONDecodeError as error:
        die(
            f"manifest is not valid JSON: {format_path(path)} ({error.msg})",
            classification="resume_manifest_invalid",
        )
    except OSError as error:
        die(
            f"cannot read manifest {format_path(path)} ({error.strerror or error})",
            classification="resume_manifest_unreadable",
        )
    return manifest


def config_from_resume_manifest(
    manifest: RunManifest,
    *,
    resume_manifest: Path,
    dry_run: bool,
    dry_run_artifact_dir: Path | None,
    on_error: Callable[[str], Any],
) -> Config:
    resume_args = _stored_resume_parser(on_error=on_error).parse_args(
        manifest.command_line_inputs
    )
    if resume_args.resume is not None:
        on_error("stored resume command cannot include --resume")
    if manifest.issue_source_payload is not None:
        try:
            issue_source = deserialize_issue_source_config(
                manifest.issue_source_payload
            )
        except (AttributeError, ImportError, TypeError, ValueError) as error:
            on_error(f"stored issue source cannot be restored: {error}")
            raise AssertionError("unreachable") from error
    else:
        try:
            issue_source = _issue_source_from_stored_resume_args(
                resume_args,
                base_dir=manifest.cwd,
            )
        except argparse.ArgumentError as error:
            on_error(str(error))
            raise AssertionError("unreachable") from error
    stored_opencode: OpenCodeConfig | None = None
    if manifest.opencode_payload is not None:
        try:
            stored_opencode = deserialize_opencode_config(manifest.opencode_payload)
        except (AttributeError, ImportError, TypeError, ValueError) as error:
            on_error(f"stored OpenCode config cannot be restored: {error}")
            raise AssertionError("unreachable") from error
    try:
        runtime, opencode = _runtime_and_opencode_from_args(
            resume_args,
            base_dir=manifest.cwd,
            dry_run=dry_run,
            dry_run_artifact_dir=dry_run_artifact_dir,
            resume_manifest=resume_manifest,
            stored_opencode=stored_opencode,
        )
    except argparse.ArgumentError as error:
        on_error(str(error))
        raise AssertionError("unreachable") from error
    pull_request_provider: PullRequestProviderConfig | None = None
    if manifest.pull_request_provider_payload is not None:
        try:
            pull_request_provider = deserialize_pull_request_provider_config(
                manifest.pull_request_provider_payload
            )
        except (AttributeError, ImportError, TypeError, ValueError) as error:
            on_error(f"stored pull request provider cannot be restored: {error}")
            raise AssertionError("unreachable") from error
    elif getattr(resume_args, "pr_provider", None) is not None:
        try:
            pull_request_provider = _build_pull_request_provider_config(
                resume_args,
                base_dir=manifest.cwd,
            )
        except argparse.ArgumentError as error:
            on_error(str(error))
            raise AssertionError("unreachable") from error
    return Config(
        issue_source=issue_source,
        runtime=runtime,
        opencode=opencode,
        pull_request_provider=pull_request_provider,
    )


def parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        usage=(
            "%(prog)s [--issues-file ISSUES_FILE] [--issues-dir ISSUES_DIR] "
            "\n"
            "       %(prog)s --config JEEVES_JSON --provider NAME "
            "[--pr-provider NAME]\n"
            "       %(prog)s ISSUES_FILE\n"
            "       %(prog)s --resume MANIFEST_PATH"
        ),
        description=(
            "Run opencode against incomplete issues from local Markdown files or "
            "providers declared in JSON config. Provider configuration only "
            "selects issues and labels; it does not imply editing remote issue "
            "bodies."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="positional arguments; see usage forms above",
    )
    parser.add_argument("--issues-file", type=Path, help="read issues from one file")
    parser.add_argument(
        "--issues-dir",
        type=Path,
        help="read issues from files in a directory",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="read named provider definitions from JSON config file",
    )
    parser.add_argument("--provider", help="provider name from JSON config file")
    parser.add_argument(
        "--pr-provider",
        help="pull request provider name from JSON config file",
    )
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help=(
            "preserve fresh run artifacts after successful runs too; failed and "
            "interrupted runs already stay under .jeeves/runs by default"
        ),
    )
    display_mode_group = parser.add_mutually_exclusive_group()
    display_mode_group.add_argument(
        "--tui",
        action="store_const",
        dest="display_mode",
        const="tui",
        help="force interactive Textual display mode",
    )
    display_mode_group.add_argument(
        "--no-tui",
        action="store_const",
        dest="display_mode",
        const="plain",
        help="force plain terminal output",
    )
    parser.set_defaults(display_mode="auto")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--dry-run-artifact-dir",
        type=Path,
        help="print planned artifact destinations under PATH without creating files",
    )
    parser.add_argument("--model")
    parser.add_argument("--max-stage-tokens", type=positive_int)
    parser.add_argument("--max-run-tokens", type=positive_int)
    parser.add_argument("--max-stage-cost", type=positive_float)
    parser.add_argument("--max-run-cost", type=positive_float)
    parser.add_argument("--token-price-per-million", type=positive_float)
    parser.add_argument(
        "--max-issue-cycles",
        type=positive_int,
        default=1,
        help=(
            "maximum implementation/review cycles allowed for one selected issue; "
            "the first pass counts as cycle 1"
        ),
    )
    parser.add_argument(
        "--no-planning",
        action="store_true",
        help="skip the planning stage and run implementation directly",
    )
    parser.add_argument(
        "--allow-large-no-planning",
        action="store_true",
        help=(
            "allow risky large --no-planning runs instead of refusing them at startup"
        ),
    )
    parser.add_argument(
        "--quality-gate",
        action="append",
        default=[],
        help="shell command to run after implementation and before review; repeatable",
    )
    parser.add_argument(
        "--quality-gates-file",
        type=Path,
        help="read one quality gate command per non-empty line",
    )
    parser.add_argument(
        "--redaction-pattern",
        action="append",
        default=[],
        help=(
            "extra regex pattern to redact in normalized logs and manifests; repeatable"
        ),
    )
    parser.add_argument(
        "--resume",
        type=Path,
        help="resume an interrupted run manifest",
    )
    parser.add_argument(
        "--worktree-dir",
        type=Path,
        help="create or reuse deterministic per-issue git worktrees under PATH",
    )
    parser.add_argument(
        "--cleanup-worktree",
        action="store_true",
        help="remove clean isolated worktree after successful issue run",
    )
    args = parser.parse_args(argv)

    if args.resume is not None:
        if (
            args.issues_file is not None
            or args.issues_dir is not None
            or args.config is not None
            or args.provider is not None
            or args.pr_provider is not None
            or args.paths
        ):
            parser.error(
                "--resume cannot be combined with issue source or other "
                "positional arguments"
            )
        manifest = load_resume_manifest(args.resume)
        return config_from_resume_manifest(
            manifest,
            resume_manifest=args.resume,
            dry_run=args.dry_run,
            dry_run_artifact_dir=args.dry_run_artifact_dir,
            on_error=parser.error,
        )

    try:
        return _parse_config_args(args)
    except argparse.ArgumentError as error:
        parser.error(str(error))

    raise AssertionError("unreachable")
