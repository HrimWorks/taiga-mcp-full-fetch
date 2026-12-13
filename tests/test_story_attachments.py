import asyncio
import base64
from contextlib import asynccontextmanager

import httpx
import pytest

import app
from taiga_client import TaigaAPIError, TaigaClient


@pytest.fixture
def attachment_server(monkeypatch, request):
    attachment = {
        "id": 7, "name": "skill.md", "size": None, "object_id": 42, "project": 3,
        "url": "/media/file?token=private#refresh",
    }
    state = {"pages": [[attachment]], "data": b"# Jira", "status": 200}
    requests = []

    base_url = getattr(request, "param", "https://taiga.test/api/v1")

    def handle(request):
        requests.append(request)
        path = request.url.path
        if path == "/api/v1/userstories/42":
            return httpx.Response(200, json={"project": 3})
        if path == "/api/v1/userstories/attachments":
            assert request.url.params["project"] == "3"
            assert request.url.params["object_id"] == "42"
            page = int(request.url.params["page"])
            headers = {"x-pagination-next": str(page + 1)} if page < len(state["pages"]) else {}
            return httpx.Response(200, headers=headers, json=state["pages"][page - 1])
        if path == "/api/v1/userstories/attachments/7":
            return httpx.Response(200, json=attachment)
        assert path == "/media/file"
        assert request.url.fragment == ""
        if isinstance(state["data"], Exception):
            raise state["data"]
        return httpx.Response(state["status"], content=state["data"])

    @asynccontextmanager
    async def client_for_test():
        client = TaigaClient.__new__(TaigaClient)
        async with httpx.AsyncClient(
            base_url=base_url,
            transport=httpx.MockTransport(handle),
            headers={"Authorization": "Bearer api-secret", "Cookie": "session=private"},
        ) as client._client:
            yield client

    monkeypatch.setattr(app, "get_taiga_client", client_for_test)
    return attachment, state, requests


def test_list_empty_and_paginated(attachment_server):
    attachment, state, _ = attachment_server
    state["pages"] = [[]]
    assert asyncio.run(app.taiga_story_attachments_list(42)) == {"attachments": []}
    state["pages"] = [[attachment], [dict(attachment, id=8)]]
    result = asyncio.run(app.taiga_story_attachments_list(42))
    assert [item["id"] for item in result["attachments"]] == [7, 8]
    assert "url" not in result["attachments"][0]


def test_mcp_text_image_and_file(attachment_server):
    attachment, state, _ = attachment_server

    async def read(**kwargs):
        return await app.mcp.call_tool(
            "taiga_story_attachment_get", {"user_story_id": 42, "attachment_id": 7, **kwargs}
        )

    assert asyncio.run(read())[1].text == "# Jira"
    attachment["name"] = "example.png"
    state["data"] = b"\x89PNG\r\n\x1a\n"
    assert asyncio.run(read())[1].mimeType == "image/png"
    state["data"] = b"\xff\xd8\xff\xe0"
    assert asyncio.run(read())[1].mimeType == "image/jpeg"
    resource = asyncio.run(read(as_file=True))[1].resource
    assert resource.mimeType == "image/jpeg"
    assert base64.b64decode(resource.blob) == state["data"]


def test_rejects_other_story_and_off_origin_link(attachment_server):
    attachment, _, requests = attachment_server
    attachment["object_id"] = 43
    with pytest.raises(TaigaAPIError, match="not found"):
        asyncio.run(app.taiga_story_attachment_get(42, 7))
    attachment.update(object_id=42, url="https://elsewhere.test/file")
    with pytest.raises(TaigaAPIError, match="outside"):
        asyncio.run(app.taiga_story_attachment_get(42, 7))
    assert len(requests) == 4


@pytest.mark.parametrize("attachment_server", ["https://api.taiga.io/api/v1"], indirect=True)
def test_taiga_cloud_download_uses_signed_url_without_api_credentials(attachment_server, caplog):
    attachment, state, requests = attachment_server
    attachment["url"] = "https://media-protected.taiga.io/media/file?token=file-secret#refresh"
    caplog.set_level("INFO", logger="httpx")
    assert asyncio.run(app.taiga_story_attachment_get(42, 7))[1].text == "# Jira"
    assert requests[1].headers["Authorization"] == "Bearer api-secret"
    assert "Authorization" not in requests[2].headers
    assert "Cookie" not in requests[2].headers
    assert requests[2].url.params["token"] == "file-secret"
    assert "file-secret" not in caplog.text
    state["status"] = 302
    with pytest.raises(TaigaAPIError, match="302"):
        asyncio.run(app.taiga_story_attachment_get(42, 7))
    assert len(requests) == 6


@pytest.mark.parametrize("status, message", [(403, "Access denied"), (404, "not found")])
def test_download_http_errors(attachment_server, status, message):
    _, state, _ = attachment_server
    state["status"] = status
    with pytest.raises(TaigaAPIError, match=message):
        asyncio.run(app.taiga_story_attachment_get(42, 7))


def test_download_size_and_network_errors(attachment_server, monkeypatch):
    attachment, state, requests = attachment_server
    monkeypatch.setattr("taiga_client.ATTACHMENT_MAX_BYTES", 4)
    attachment["size"] = 6
    with pytest.raises(TaigaAPIError, match="exceeds"):
        asyncio.run(app.taiga_story_attachment_get(42, 7))
    assert len(requests) == 2
    attachment["size"] = None
    with pytest.raises(TaigaAPIError, match="exceeds"):
        asyncio.run(app.taiga_story_attachment_get(42, 7))
    state["data"] = httpx.ReadTimeout("private")
    with pytest.raises(TaigaAPIError, match="Network error") as error:
        asyncio.run(app.taiga_story_attachment_get(42, 7))
    assert "private" not in str(error.value)
