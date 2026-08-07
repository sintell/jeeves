from __future__ import annotations

from dataclasses import asdict, is_dataclass
from importlib.resources import as_file, files
from typing import Mapping, Protocol, runtime_checkable

from jinja2 import Environment, FileSystemLoader, StrictUndefined

TEMPLATE_PACKAGE = "jeeves_core.execution.prompt_templates"


@runtime_checkable
class PromptTemplateContext(Protocol):
    def to_template_context(self) -> Mapping[str, object]: ...


def _template_context_values(
    context: PromptTemplateContext | object,
) -> Mapping[str, object]:
    if isinstance(context, Mapping):
        return context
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
    with as_file(files(TEMPLATE_PACKAGE)) as template_root:
        environment = Environment(
            loader=FileSystemLoader(str(template_root)),
            undefined=StrictUndefined,
            keep_trailing_newline=True,
        )
        template = environment.get_template(template_name)
        return template.render(**_template_context_values(context))
