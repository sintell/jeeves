from __future__ import annotations

import json
from dataclasses import dataclass
from urllib import error, parse, request


@dataclass(frozen=True)
class TransportError(Exception):
    classification: str
    message: str
    status_code: int | None = None

    def __str__(self) -> str:
        return self.message


class HttpTransport:
    def __init__(
        self,
        *,
        base_url: str,
        token: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout_seconds = timeout_seconds

    def request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: object | None = None,
    ) -> object:
        url = self._build_url(path, query=query)
        data: bytes | None = None
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "jeeves",
        }
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=self._timeout_seconds) as response:
                body = response.read().decode("utf-8")
        except error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise TransportError(
                classification="issue_transport_error",
                message=self._http_error_message(url, exc.code, body),
                status_code=exc.code,
            ) from exc
        except error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            raise TransportError(
                classification="issue_transport_error",
                message=f"request to {url} failed: {reason}",
            ) from exc
        if not body:
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise TransportError(
                classification="issue_transport_error",
                message=f"request to {url} returned invalid JSON",
            ) from exc

    def _build_url(self, path: str, *, query: dict[str, str] | None) -> str:
        normalized_path = path if path.startswith("/") else f"/{path}"
        url = f"{self._base_url}{normalized_path}"
        if not query:
            return url
        return f"{url}?{parse.urlencode(query)}"

    def _http_error_message(self, url: str, status_code: int, body: str) -> str:
        body_message = ""
        if body:
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                body_message = payload["message"]
        if body_message:
            return f"request to {url} failed with HTTP {status_code}: {body_message}"
        return f"request to {url} failed with HTTP {status_code}"
