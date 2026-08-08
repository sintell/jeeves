from __future__ import annotations

import asyncio
import socket
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Protocol

import uvicorn
from mcp.server.mcpserver import MCPServer

from jeeves_core.issues.acceptance import (
    AcceptanceCriterionRecord,
    AcceptanceCriterionState,
    add_acceptance_criterion_record,
    update_acceptance_criterion_record,
)
from jeeves_core.persistence.run_manifest import RunManifest


def _record_payload(record: AcceptanceCriterionRecord) -> dict[str, object]:
    return {
        "id": record.id,
        "text": record.text,
        "checked": record.checked,
        "kind": record.kind,
        "state": record.state,
    }


class ManifestAcceptanceStateService:
    def __init__(self, manifest: RunManifest, issue_index: int) -> None:
        self._manifest = manifest
        self._issue_index = issue_index

    def list(self) -> dict[str, object]:
        records = self._records()
        return {"items": [_record_payload(record) for record in records]}

    def add(self, *, text: str) -> dict[str, object]:
        records = add_acceptance_criterion_record(
            self._records(),
            text=text,
            issue_status=self._issue_status(),
        )
        self._write(records)
        return _record_payload(records[-1])

    def complete(self, *, criterion_id: str) -> dict[str, object]:
        return self._update(criterion_id=criterion_id, checked=True, state="active")

    def reopen(self, *, criterion_id: str) -> dict[str, object]:
        return self._update(criterion_id=criterion_id, checked=False, state="active")

    def drop(self, *, criterion_id: str) -> dict[str, object]:
        return self._update(criterion_id=criterion_id, state="dropped")

    def summary(self) -> dict[str, int]:
        total = 0
        completed = 0
        open_count = 0
        dropped = 0
        review_notes = 0
        for record in self._records():
            if record.state == "dropped":
                dropped += 1
                continue
            total += 1
            if record.kind == "review_note":
                review_notes += 1
            if record.checked:
                completed += 1
            else:
                open_count += 1
        return {
            "total": total,
            "completed": completed,
            "open": open_count,
            "dropped": dropped,
            "review_notes": review_notes,
        }

    def _records(self) -> tuple[AcceptanceCriterionRecord, ...]:
        return self._manifest.issue_acceptance_records(self._issue_index)

    def _issue_status(self) -> str | None:
        issue_entry = self._manifest.selected_issues[self._issue_index]
        status = issue_entry.get("acceptance_issue_status")
        return status if isinstance(status, str) else None

    def _write(self, records: tuple[AcceptanceCriterionRecord, ...]) -> None:
        self._manifest.replace_issue_acceptance_records(self._issue_index, records)

    def _update(
        self,
        *,
        criterion_id: str,
        checked: bool | None = None,
        state: AcceptanceCriterionState | None = None,
    ) -> dict[str, object]:
        records = update_acceptance_criterion_record(
            self._records(),
            criterion_id,
            checked=checked,
            state=state,
        )
        self._write(records)
        for record in records:
            if record.id == criterion_id:
                return _record_payload(record)
        raise ValueError(f"acceptance criterion not found: {criterion_id}")


class AcceptanceStateService(Protocol):
    def list(self) -> dict[str, object]: ...

    def add(self, *, text: str) -> dict[str, object]: ...

    def complete(self, *, criterion_id: str) -> dict[str, object]: ...

    def reopen(self, *, criterion_id: str) -> dict[str, object]: ...

    def drop(self, *, criterion_id: str) -> dict[str, object]: ...

    def summary(self) -> dict[str, int]: ...


class RoutedAcceptanceStateService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._service: ManifestAcceptanceStateService | None = None

    def set_context(self, manifest: RunManifest, issue_index: int) -> None:
        with self._lock:
            self._service = ManifestAcceptanceStateService(manifest, issue_index)

    def list(self) -> dict[str, object]:
        with self._lock:
            return self._active().list()

    def add(self, *, text: str) -> dict[str, object]:
        with self._lock:
            return self._active().add(text=text)

    def complete(self, *, criterion_id: str) -> dict[str, object]:
        with self._lock:
            return self._active().complete(criterion_id=criterion_id)

    def reopen(self, *, criterion_id: str) -> dict[str, object]:
        with self._lock:
            return self._active().reopen(criterion_id=criterion_id)

    def drop(self, *, criterion_id: str) -> dict[str, object]:
        with self._lock:
            return self._active().drop(criterion_id=criterion_id)

    def summary(self) -> dict[str, int]:
        with self._lock:
            return self._active().summary()

    def _active(self) -> ManifestAcceptanceStateService:
        if self._service is None:
            raise RuntimeError("acceptance MCP context is not active")
        return self._service


def build_acceptance_mcp_server(
    service: AcceptanceStateService,
) -> MCPServer[Any]:
    server: MCPServer[Any] = MCPServer(
        name="acceptance",
        title="Jeeves acceptance state",
        instructions=(
            "Compact acceptance-state tools backed by persisted harness records."
        ),
    )

    @server.tool(
        name="list",
        description="List persisted acceptance records.",
    )
    def list_records() -> dict[str, object]:
        return service.list()

    @server.tool(name="add", description="Add persisted acceptance record.")
    def add_record(text: str) -> dict[str, object]:
        return service.add(text=text)

    @server.tool(
        name="complete",
        description="Mark persisted acceptance record complete.",
    )
    def complete_record(criterion_id: str) -> dict[str, object]:
        return service.complete(criterion_id=criterion_id)

    @server.tool(
        name="reopen",
        description="Reopen persisted acceptance record.",
    )
    def reopen_record(criterion_id: str) -> dict[str, object]:
        return service.reopen(criterion_id=criterion_id)

    @server.tool(
        name="drop",
        description="Drop persisted acceptance record.",
    )
    def drop_record(criterion_id: str) -> dict[str, object]:
        return service.drop(criterion_id=criterion_id)

    @server.tool(
        name="summary",
        description="Summarize persisted acceptance records.",
    )
    def summarize_records() -> dict[str, int]:
        return service.summary()

    return server


class LocalHttpMcpRuntime:
    def __init__(
        self,
        server: MCPServer[Any],
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        path: str = "/mcp",
    ) -> None:
        self.host = host
        self.path = path
        self.port = port
        self.url: str | None = None
        self._mcp_server = server
        self._uvicorn_server: uvicorn.Server | None = None
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._thread_error: BaseException | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.listen(2048)
        sock.setblocking(False)
        self.port = int(sock.getsockname()[1])
        self.url = f"http://{self.host}:{self.port}{self.path}"
        app = self._mcp_server.streamable_http_app(
            streamable_http_path=self.path,
            host=self.host,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=self.host,
                port=self.port,
                log_level="warning",
                access_log=False,
            )
        )
        self._uvicorn_server = server
        self._socket = sock

        def serve() -> None:
            try:
                asyncio.run(server.serve(sockets=[sock]))
            except BaseException as error:
                self._thread_error = error

        self._thread = threading.Thread(target=serve, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not server.started:
            if self._thread_error is not None:
                self.stop()
                raise RuntimeError(
                    "failed to start localhost MCP server"
                ) from self._thread_error
            if time.monotonic() >= deadline:
                self.stop()
                raise TimeoutError("timed out starting localhost MCP server")
            time.sleep(0.01)

    def stop(self) -> None:
        server = self._uvicorn_server
        thread = self._thread
        sock = self._socket
        self._uvicorn_server = None
        self._thread = None
        self._socket = None
        self.url = None
        if server is not None:
            server.should_exit = True
        if thread is not None:
            thread.join(timeout=5.0)
        if sock is not None:
            sock.close()


@contextmanager
def start_acceptance_mcp_runtime(
    manifest: RunManifest,
    issue_index: int,
) -> Iterator[LocalHttpMcpRuntime]:
    runtime = LocalHttpMcpRuntime(
        build_acceptance_mcp_server(
            ManifestAcceptanceStateService(manifest, issue_index)
        )
    )
    runtime.start()
    try:
        yield runtime
    finally:
        runtime.stop()
