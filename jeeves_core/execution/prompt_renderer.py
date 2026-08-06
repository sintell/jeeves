from __future__ import annotations

from dataclasses import asdict, is_dataclass
from importlib.resources import files
from typing import Mapping, Protocol, runtime_checkable

from jinja2 import Environment, StrictUndefined

TEMPLATE_PACKAGE = "jeeves_core.execution.prompt_templates"


@runtime_checkable
class PromptTemplateContext(Protocol):
    def to_template_context(self) -> Mapping[str, object]: ...


def _template_context_values(
    context: PromptTemplateContext | object,
) -> Mapping[str, object]:
    if isinstance(context, PromptTemplateContext):
        return context.to_template_context()
    if is_dataclass(context) and not isinstance(context, type):
        values = asdict(context)
        return values if isinstance(values, dict) else {}
    raise TypeError(
        "prompt template context must be dataclass instance or define "
        "to_template_context()"
    )


def render_prompt_template(
    template_name: str,
    context: PromptTemplateContext | object,
) -> str:
    template_source = files(TEMPLATE_PACKAGE).joinpath(template_name).read_text(
        encoding="utf-8"
    )
    environment = Environment(undefined=StrictUndefined)
    template = environment.from_string(template_source)
    return template.render(**_template_context_values(context))
