from __future__ import annotations

import json
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib import error, parse, request

from jeeves_core.redaction import Redactor, build_redactor

DEFAULT_TIMEOUT_SECONDS = 10.0
_JSON_CONTENT_TYPES = ("application/json", "+json")


class HttpResponse(Protocol):
    status: int
    headers: Any

    def read(self) -> bytes: ...

    def geturl(self) -> str: ...


class HttpTransport(Protocol):
    def open(self, request: request.Request, timeout: float) -> HttpResponse: ...


class UrllibTransport:
    def __init__(self) -> None:
        self._opener = request.build_opener()

    def open(self, http_request: request.Request, timeout: float) -> HttpResponse:
        return self._opener.open(http_request, timeout=timeout)


@dataclass(frozen=True)
class ProviderHttpError(Exception):
    classification: str
    message: str
    method: str
    url: str
    status_code: int | None = None
    response_text: str | None = None

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message)


@dataclass(frozen=True)
class JsonResponse:
    status_code: int
    url: str
    headers: Mapping[str, str]
    data: Any | None


@dataclass(frozen=True)
class ProviderHttpClient:
    base_url: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    transport: HttpTransport = field(default_factory=UrllibTransport)
    redactor: Redactor = field(default_factory=build_redactor)
    default_headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not isinstance(self.default_headers, Mapping):
            object.__setattr__(self, "default_headers", dict(self.default_headers))

    def get_json(
        self,
        *path_segments: str,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        return self.request_json(
            "GET",
            *path_segments,
            query=query,
            headers=headers,
            bearer_token=bearer_token,
            require_auth=require_auth,
        )

    def post_json(
        self,
        *path_segments: str,
        body: Any | None = None,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        return self.request_json(
            "POST",
            *path_segments,
            query=query,
            body=body,
            headers=headers,
            bearer_token=bearer_token,
            require_auth=require_auth,
        )

    def put_json(
        self,
        *path_segments: str,
        body: Any | None = None,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        return self.request_json(
            "PUT",
            *path_segments,
            query=query,
            body=body,
            headers=headers,
            bearer_token=bearer_token,
            require_auth=require_auth,
        )

    def delete_json(
        self,
        *path_segments: str,
        query: Mapping[str, object] | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        return self.request_json(
            "DELETE",
            *path_segments,
            query=query,
            headers=headers,
            bearer_token=bearer_token,
            require_auth=require_auth,
        )

    def request_json(
        self,
        method: str,
        *path_segments: str,
        query: Mapping[str, object] | None = None,
        body: Any | None = None,
        headers: Mapping[str, str] | None = None,
        bearer_token: str | None = None,
        require_auth: bool = False,
    ) -> JsonResponse:
        if require_auth and not bearer_token:
            raise self._error(
                classification="missing_credentials",
                method=method,
                url=build_provider_url(self.base_url, *path_segments, query=query),
                message="provider credentials are missing",
            )

        url = build_provider_url(self.base_url, *path_segments, query=query)
        request_headers = self._build_headers(
            headers=headers,
            bearer_token=bearer_token,
            has_json_body=body is not None,
        )
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
        http_request = request.Request(
            url,
            data=payload,
            headers=dict(request_headers),
            method=method.upper(),
        )
        try:
            response = self.transport.open(http_request, timeout=self.timeout_seconds)
        except error.HTTPError as http_error:
            raise self._http_error(method, url, http_error) from http_error
        except (error.URLError, TimeoutError, socket.timeout, OSError) as network_error:
            raise self._network_error(method, url, network_error) from network_error

        return self._parse_json_response(method, url, response)

    def next_page_url(self, response: JsonResponse) -> str | None:
        link_header = response.headers.get("Link") or response.headers.get("link")
        if not link_header:
            return None
        for item in link_header.split(","):
            parts = [part.strip() for part in item.split(";")]
            if len(parts) < 2 or 'rel="next"' not in parts[1:]:
                continue
            target = parts[0]
            if target.startswith("<") and target.endswith(">"):
                return target[1:-1]
        return None

    def _build_headers(
        self,
        *,
        headers: Mapping[str, str] | None,
        bearer_token: str | None,
        has_json_body: bool,
    ) -> dict[str, str]:
        request_headers = {"Accept": "application/json", **dict(self.default_headers)}
        if headers:
            request_headers.update(headers)
        if bearer_token:
            request_headers["Authorization"] = f"Bearer {bearer_token}"
        if has_json_body:
            request_headers.setdefault("Content-Type", "application/json")
        return request_headers

    def _parse_json_response(
        self,
        method: str,
        url: str,
        response: HttpResponse,
    ) -> JsonResponse:
        body = response.read()
        response_url = response.geturl()
        headers = _normalize_headers(response.headers)
        if not body:
            return JsonResponse(
                status_code=response.status,
                url=self.redactor.redact(response_url),
                headers=headers,
                data=None,
            )

        content_type = headers.get("Content-Type", "")
        if not _is_json_content_type(content_type):
            raise self._error(
                classification="invalid_response",
                method=method,
                url=url,
                status_code=response.status,
                response_text=_decode_body(body),
                message=(
                    "provider returned non-JSON response"
                    " (status "
                    f"{response.status}, content-type {content_type or 'missing'})"
                ),
            )

        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as decode_error:
            raise self._error(
                classification="invalid_response",
                method=method,
                url=url,
                status_code=response.status,
                response_text=_decode_body(body),
                message="provider returned invalid JSON response",
            ) from decode_error
        return JsonResponse(
            status_code=response.status,
            url=self.redactor.redact(response_url),
            headers=headers,
            data=data,
        )

    def _http_error(
        self,
        method: str,
        url: str,
        http_error: error.HTTPError,
    ) -> ProviderHttpError:
        body = http_error.read()
        status_code = int(http_error.code)
        message = {
            401: "provider request unauthorized",
            403: "provider request forbidden",
            404: "provider resource not found",
            429: "provider rate limit exceeded",
        }.get(status_code, f"provider request failed with HTTP {status_code}")
        classification = {
            401: "unauthorized",
            403: "forbidden",
            404: "not_found",
            429: "rate_limited",
        }.get(status_code, "request_failed")
        return self._error(
            classification=classification,
            method=method,
            url=url,
            status_code=status_code,
            response_text=_decode_body(body),
            message=message,
        )

    def _network_error(
        self,
        method: str,
        url: str,
        network_error: BaseException,
    ) -> ProviderHttpError:
        detail = str(getattr(network_error, "reason", network_error))
        if not detail:
            detail = network_error.__class__.__name__
        return self._error(
            classification="network_unavailable",
            method=method,
            url=url,
            message=f"provider network unavailable: {detail}",
        )

    def _error(
        self,
        *,
        classification: str,
        method: str,
        url: str,
        message: str,
        status_code: int | None = None,
        response_text: str | None = None,
    ) -> ProviderHttpError:
        return ProviderHttpError(
            classification=classification,
            message=self.redactor.redact(message),
            method=method.upper(),
            url=redact_url(url, redactor=self.redactor),
            status_code=status_code,
            response_text=None
            if response_text is None
            else self.redactor.redact(response_text),
        )


def build_provider_url(
    base_url: str,
    *path_segments: str,
    query: Mapping[str, object] | None = None,
) -> str:
    parsed = parse.urlsplit(base_url)
    base_segments = [segment for segment in parsed.path.split("/") if segment]
    encoded_segments = [parse.quote(str(segment), safe="") for segment in path_segments]
    if base_segments or encoded_segments:
        path = "/" + "/".join([*base_segments, *encoded_segments])
    else:
        path = "/"
    query_string = parse.urlencode(_query_items(query), doseq=True)
    return parse.urlunsplit((parsed.scheme, parsed.netloc, path, query_string, ""))


def redact_url(url: str, *, redactor: Redactor | None = None) -> str:
    parsed = parse.urlsplit(url)
    query = parse.parse_qsl(parsed.query, keep_blank_values=True)
    redactor = redactor or build_redactor()
    redacted_query: list[tuple[str, str]] = []
    for key, value in query:
        if _looks_sensitive_name(key):
            redacted_query.append((key, "[REDACTED]"))
            continue
        redacted_query.append((key, redactor.redact(value)))
    return parse.urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            parse.urlencode(redacted_query, doseq=True),
            parsed.fragment,
        )
    )


def _normalize_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items()}


def _is_json_content_type(content_type: str) -> bool:
    lowered = content_type.lower()
    return any(marker in lowered for marker in _JSON_CONTENT_TYPES)


def _decode_body(body: bytes) -> str:
    return body.decode("utf-8", errors="replace")


def _query_items(query: Mapping[str, object] | None) -> list[tuple[str, str]]:
    if query is None:
        return []
    items: list[tuple[str, str]] = []
    for key, value in query.items():
        if value is None:
            continue
        if isinstance(value, Sequence) and not isinstance(
            value, (str, bytes, bytearray)
        ):
            items.extend((key, str(item)) for item in value)
            continue
        items.append((key, str(value)))
    return items


def _looks_sensitive_name(name: str) -> bool:
    normalized = name.strip().lower().replace("-", "_")
    return any(
        marker in normalized
        for marker in (
            "token",
            "secret",
            "password",
            "passwd",
            "pwd",
            "authorization",
            "api_key",
            "apikey",
            "access_key",
            "client_key",
        )
    )
