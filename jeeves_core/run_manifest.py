from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from pathlib import Path

from jeeves_core.reports import ImplementationReport, ReviewReport, UsageTotals


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunManifest:
    def __init__(
        self,
        artifact_dir: Path,
        *,
        cwd: Path,
        command_line_inputs: list[str],
    ) -> None:
        self._artifact_dir = artifact_dir.resolve()
        self.path = artifact_dir / "run-manifest.json"
        self._data: dict[str, object] = {
            "run_id": uuid.uuid4().hex,
            "started_at": _utc_now(),
            "finished_at": None,
            "status": "running",
            "cwd": str(cwd.resolve()),
            "command_line_inputs": command_line_inputs,
            "artifact_dir": str(self._artifact_dir),
            "completed_iterations": 0,
            "selected_issues": [],
        }
        self._write()

    def _write(self) -> None:
        tmp_path = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps(self._data, indent=2) + "\n"
        try:
            with tmp_path.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            tmp_path.replace(self.path)
            self._fsync_parent_directory()
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _fsync_parent_directory(self) -> None:
        directory_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _relative_path(self, path: Path) -> str:
        resolved = path.resolve()
        try:
            return str(resolved.relative_to(self._artifact_dir))
        except ValueError:
            return str(resolved)

    def _issues(self) -> list[dict[str, object]]:
        return self._data["selected_issues"]  # type: ignore[return-value]

    def _issue_entry(self, issue_index: int) -> dict[str, object]:
        return self._issues()[issue_index]

    def _stage_entries(self, issue_index: int) -> list[dict[str, object]]:
        return self._issue_entry(issue_index)["stages"]  # type: ignore[return-value]

    def _stage_entry(self, issue_index: int, stage_name: str) -> dict[str, object]:
        for stage_entry in self._stage_entries(issue_index):
            if stage_entry["stage_name"] == stage_name:
                return stage_entry
        raise KeyError(stage_name)

    def record_issue_selection(
        self,
        *,
        issue_file: Path,
        issue_title: str,
        iteration_number: int,
        initial_state: str,
    ) -> int:
        issues = self._issues()
        issues.append(
            {
                "issue_file": self._relative_path(issue_file),
                "issue_title": issue_title,
                "iteration_number": iteration_number,
                "initial_state": initial_state,
                "current_state": initial_state,
                "final_state": None,
                "implementation_commit": None,
                "review_commit": None,
                "stages": [],
            }
        )
        self._write()
        return len(issues) - 1

    def record_issue_state(self, issue_index: int, state: str) -> None:
        issue_entry = self._issue_entry(issue_index)
        issue_entry["current_state"] = state
        if state in {"review_done", "failed", "interrupted"}:
            issue_entry["final_state"] = state
        self._write()

    def record_stage_start(
        self,
        issue_index: int,
        *,
        stage_name: str,
        prompt_snapshot: Path,
        raw_output: Path,
    ) -> None:
        self._stage_entries(issue_index).append(
            {
                "stage_name": stage_name,
                "prompt_snapshot_path": self._relative_path(prompt_snapshot),
                "raw_output_path": self._relative_path(raw_output),
                "final_report_text": None,
                "parsed_report": None,
                "token_usage": None,
                "elapsed_time_seconds": None,
                "backend_return_code": None,
                "status": "running",
            }
        )
        self._write()

    def record_stage_finish(
        self,
        issue_index: int,
        *,
        stage_name: str,
        status: str,
        returncode: int | None,
        final_report_text: str | None,
        parsed_report: object | None,
        usage: UsageTotals | None,
        elapsed_seconds: float | None,
    ) -> None:
        stage_entry = self._stage_entry(issue_index, stage_name)
        stage_entry["status"] = status
        stage_entry["backend_return_code"] = returncode
        stage_entry["final_report_text"] = final_report_text
        stage_entry["parsed_report"] = self._serialize_parsed_report(parsed_report)
        stage_entry["token_usage"] = None if usage is None else asdict(usage)
        stage_entry["elapsed_time_seconds"] = elapsed_seconds

        issue_entry = self._issue_entry(issue_index)
        if isinstance(parsed_report, ImplementationReport):
            issue_entry["implementation_commit"] = parsed_report.commit
        elif isinstance(parsed_report, ReviewReport):
            issue_entry["review_commit"] = parsed_report.reviewed_commit

        self._write()

    def record_completed_iterations(self, completed: int) -> None:
        self._data["completed_iterations"] = completed
        self._write()

    def mark_finished(self, *, status: str, completed_iterations: int) -> None:
        self._data["status"] = status
        self._data["completed_iterations"] = completed_iterations
        self._data["finished_at"] = _utc_now()
        self._write()

    def _serialize_parsed_report(self, parsed_report: object | None) -> object | None:
        if parsed_report is None:
            return None
        if is_dataclass(parsed_report):
            return asdict(parsed_report)  # type: ignore[arg-type]
        return str(parsed_report)
