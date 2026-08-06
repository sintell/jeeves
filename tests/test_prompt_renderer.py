from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from jinja2 import UndefinedError

from jeeves_core.execution.prompt_renderer import render_prompt_template


@dataclass(frozen=True)
class ExamplePromptContext:
    stage_name: str
    issue_title: str


@dataclass(frozen=True)
class MissingVariableContext:
    stage_name: str


def test_render_prompt_template_renders_package_resource_template() -> None:
    rendered = render_prompt_template(
        "example-stage.md.j2",
        ExamplePromptContext(stage_name="Implementation", issue_title="Prompt split"),
    )

    assert rendered == "## Implementation\n\nIssue: Prompt split\n"


def test_render_prompt_template_raises_on_missing_template_variable() -> None:
    with pytest.raises(UndefinedError, match="issue_title"):
        render_prompt_template(
            "example-stage.md.j2",
            MissingVariableContext(stage_name="Implementation"),
        )


@dataclass(frozen=True)
class IncludedTemplateContext:
    update_instruction: str
    issue_work_context_lines: tuple[str, ...]
    remote_provider_rules: tuple[str, ...]
    instructions_text: str
    issue_text: str


def test_render_prompt_template_supports_stage_templates_with_includes(
    tmp_path: Path,
) -> None:
    issue_file = tmp_path / "issues.md"

    rendered = render_prompt_template(
        "implementation.md.j2",
        IncludedTemplateContext(
            update_instruction="Update Results.",
            issue_work_context_lines=(
                f"Issue file path: {issue_file}",
                f"Issue source ref: {issue_file}",
                "Issue provider type: local",
                f"Editable workfile path: {issue_file.resolve()}",
            ),
            remote_provider_rules=(),
            instructions_text="/caveman\nLine one",
            issue_text="# Issue 1: Template prompt",
        ),
    )

    assert (
        "Task-handling instructions:\n\n/caveman\nLine one"
        "\n\nIssue section to handle:"
    ) in rendered
    assert f"Issue file path: {issue_file}" in rendered
