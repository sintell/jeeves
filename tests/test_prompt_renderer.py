from __future__ import annotations

from dataclasses import dataclass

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

    assert rendered == "## Implementation\n\nIssue: Prompt split"


def test_render_prompt_template_raises_on_missing_template_variable() -> None:
    with pytest.raises(UndefinedError, match="issue_title"):
        render_prompt_template(
            "example-stage.md.j2",
            MissingVariableContext(stage_name="Implementation"),
        )
