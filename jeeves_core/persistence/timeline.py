from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jeeves_core.core.redaction import Redactor, build_redactor


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TimelineWriter:
    def __init__(self, path: Path, *, redactor: Redactor | None = None) -> None:
        self.path = path
        self._redactor = redactor or build_redactor()
        self.path.touch(exist_ok=True)

    def set_redactor(self, redactor: Redactor) -> None:
        self._redactor = redactor

    def write_event(
        self,
        *,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        iteration_number: int | None = None,
        issue_title: str | None = None,
        stage_name: str | None = None,
    ) -> None:
        event = {
            "timestamp": _utc_now(),
            "run_id": run_id,
            "iteration_number": iteration_number,
            "issue_title": issue_title,
            "stage_name": stage_name,
            "event_type": event_type,
            "payload": payload,
        }
        line = json.dumps(self._redactor.redact_object(event))
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(f"{line}\n")
