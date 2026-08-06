from __future__ import annotations

import socket
from dataclasses import dataclass
from email.message import Message
from urllib import error, request

import pytest

from jeeves_core.providers.http import (
    ProviderHttpClient,
    ProviderHttpError,
    build_provider_url,
    redact_url,
)


@dataclass
class FakeResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str

    def read(self) -> bytes:
        return self.body

    def geturl(self) -> str:
        return self.url


class FakeTransport:
    def __init__(self, response: FakeResponse | BaseException) -> None:
        self.response = response
        self.requests: list[request.Request] = []
        self.timeouts: list[float] = []

    def open(self, http_request: request.Request, timeout: float) -> FakeResponse:
        self.requests.append(http_request)
        self.timeouts.append(timeout)
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def make_http_error(
    url: str,
    status: int,
    body: bytes = b'{"message":"failure"}',
) -> error.HTTPError:
    headers = Message()
    headers["Content-Type"] = "application/json"
    return error.HTTPError(
        url=url,
        code=status,
        msg="boom",
        hdrs=headers,
        fp=None,
    )


def test_provider_http_get_json_supports_fake_transport_and_special_url_segments() -> (
    None
):
    transport = FakeTransport(
        FakeResponse(
            status=200,
            headers={
                "Content-Type": "application/json",
                "Link": '<https://api.example.test/items?page=2>; rel="next"',
            },
            body=b'{"ok": true}',
            url="https://api.example.test/root/repos/owner/project/labels/bug%2Fneeds%20triage?per_page=100",
        )
    )
    client = ProviderHttpClient(
        base_url="https://api.example.test/root/",
        timeout_seconds=2.5,
        transport=transport,
        default_headers={"X-Test": "yes"},
    )

    response = client.get_json(
        "repos",
        "owner/project",
        "labels",
        "bug/needs triage",
        query={"per_page": 100},
        bearer_token="secret-token",
        require_auth=True,
    )

    assert response.data == {"ok": True}
    assert client.next_page_url(response) == "https://api.example.test/items?page=2"
    assert transport.timeouts == [2.5]
    assert transport.requests[0].full_url == (
        "https://api.example.test/root/repos/owner%2Fproject/labels/bug%2Fneeds%20triage?per_page=100"
    )
    assert transport.requests[0].get_method() == "GET"
    assert transport.requests[0].headers["Accept"] == "application/json"
    assert transport.requests[0].headers["Authorization"] == "Bearer secret-token"
    assert transport.requests[0].headers["X-test"] == "yes"


def test_provider_http_normalizes_lowercase_response_headers() -> None:
    transport = FakeTransport(
        FakeResponse(
            status=200,
            headers={
                "content-type": "application/json",
                "link": '<https://api.example.test/items?page=2>; rel="next"',
            },
            body=b'{"ok": true}',
            url="https://api.example.test/items?page=1",
        )
    )
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    response = client.get_json("items", query={"page": 1})

    assert response.data == {"ok": True}
    assert response.headers["content-type"] == "application/json"
    assert response.headers["link"] == (
        '<https://api.example.test/items?page=2>; rel="next"'
    )
    assert client.next_page_url(response) == "https://api.example.test/items?page=2"


def test_provider_http_post_json_sends_json_body() -> None:
    transport = FakeTransport(
        FakeResponse(
            status=201,
            headers={"Content-Type": "application/json"},
            body=b'{"created": true}',
            url="https://api.example.test/items",
        )
    )
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    response = client.post_json("items", body={"name": "value"})

    assert response.data == {"created": True}
    assert transport.requests[0].data == b'{"name": "value"}'
    assert transport.requests[0].headers["Content-type"] == "application/json"


def test_provider_http_requires_credentials_when_requested() -> None:
    client = ProviderHttpClient(base_url="https://api.example.test")

    with pytest.raises(ProviderHttpError) as exc_info:
        client.get_json("issues", require_auth=True)

    assert exc_info.value.classification == "missing_credentials"


@pytest.mark.parametrize(
    ("status_code", "classification"),
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (404, "not_found"),
        (429, "rate_limited"),
    ],
)
def test_provider_http_normalizes_common_http_errors(
    status_code: int, classification: str
) -> None:
    url = "https://api.example.test/issues/1"
    transport = FakeTransport(make_http_error(url, status_code))
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    with pytest.raises(ProviderHttpError) as exc_info:
        client.get_json("issues", "1")

    assert exc_info.value.classification == classification
    assert exc_info.value.status_code == status_code


def test_provider_http_rejects_non_json_success_response() -> None:
    transport = FakeTransport(
        FakeResponse(
            status=200,
            headers={"Content-Type": "text/html"},
            body=b"<html>bad</html>",
            url="https://api.example.test/issues/1",
        )
    )
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    with pytest.raises(ProviderHttpError) as exc_info:
        client.get_json("issues", "1")

    assert exc_info.value.classification == "invalid_response"
    assert exc_info.value.response_text == "<html>bad</html>"


def test_provider_http_rejects_invalid_json() -> None:
    transport = FakeTransport(
        FakeResponse(
            status=200,
            headers={"Content-Type": "application/json"},
            body=b"not json",
            url="https://api.example.test/issues/1",
        )
    )
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    with pytest.raises(ProviderHttpError) as exc_info:
        client.get_json("issues", "1")

    assert exc_info.value.classification == "invalid_response"


@pytest.mark.parametrize(
    "raised_error",
    [
        error.URLError("offline"),
        socket.timeout("timed out"),
        TimeoutError("timed out"),
        OSError("network down"),
    ],
)
def test_provider_http_normalizes_network_errors(raised_error: BaseException) -> None:
    transport = FakeTransport(raised_error)
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    with pytest.raises(ProviderHttpError) as exc_info:
        client.get_json("issues", "1")

    assert exc_info.value.classification == "network_unavailable"


def test_provider_http_redacts_tokens_from_error_details() -> None:
    transport = FakeTransport(
        FakeResponse(
            status=200,
            headers={"Content-Type": "text/plain"},
            body=b"Authorization: Bearer topsecret",
            url=(
                "https://api.example.test/issues/1?access_token=topsecret"
                "&label=bug%2Fneeds%20triage"
            ),
        )
    )
    client = ProviderHttpClient(
        base_url="https://api.example.test",
        transport=transport,
    )

    with pytest.raises(ProviderHttpError) as exc_info:
        client.get_json("issues", "1", query={"access_token": "topsecret"})

    assert exc_info.value.url.endswith("access_token=%5BREDACTED%5D")
    assert exc_info.value.response_text == "Authorization: Bearer [REDACTED]"


def test_build_provider_url_and_redact_url_handle_special_characters() -> None:
    url = build_provider_url(
        "https://api.example.test/base/",
        "repos",
        "org/name",
        "labels",
        "bug/needs triage",
        query={"page": 2, "labels": ["one/two", "three four"]},
    )

    assert url == (
        "https://api.example.test/base/repos/org%2Fname/labels/bug%2Fneeds%20triage"
        "?page=2&labels=one%2Ftwo&labels=three+four"
    )
    assert redact_url(url + "&api_key=secret").endswith("api_key=%5BREDACTED%5D")
