"""Utility helpers for interacting with the Taiga REST API."""

from __future__ import annotations

import logging
import os
import re
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from mimetypes import guess_type
from typing import Any, AsyncIterator, Mapping, Sequence

import httpx
from httpx import Response
from httpx._types import QueryParamTypes


ATTACHMENT_MAX_BYTES = 5 * 1024 * 1024
STORY_ATTACHMENTS_PATH = "/userstories/attachments"
_downloading_attachment: ContextVar[bool] = ContextVar("downloading_attachment", default=False)
# Signed media URLs contain access tokens. Suppress HTTPX request logs only
# while downloading one, including when several tools are running concurrently.
logging.getLogger("httpx").addFilter(lambda record: not _downloading_attachment.get())


def _attachment_metadata(attachment: Mapping[str, Any]) -> dict[str, Any]:
    name = attachment.get("name") or f"attachment-{attachment['id']}"
    return {
        "id": attachment["id"],
        "name": name,
        "size": attachment.get("size"),
        "mime_type": guess_type(name)[0],
    }


def _safe_json(response: Response) -> Any | None:
    try:
        return response.json()
    except ValueError:  # pragma: no cover - defensive fallback
        text = response.text
        return text if text else None


def _extract_pagination(headers: Mapping[str, str]) -> dict[str, Any]:
    mapping = {
        # Taiga's current pagination headers.
        "x-pagination-current": "page",
        "x-paginated-by": "page_size",
        "x-pagination-count": "total",
        "x-pagination-next": "next",
        "x-pagination-prev": "previous",
        # Older deployments used these names. Keep accepting them so that the
        # client remains compatible with self-hosted Taiga installations.
        "x-pagination-page": "page",
        "x-pagination-page-size": "page_size",
        "x-pagination-total": "total",
        "x-pagination-pages": "total_pages",
    }
    pagination: dict[str, Any] = {}
    for header_name, field in mapping.items():
        value = headers.get(header_name)
        if value is None:
            continue
        if field in {"next", "previous"} and value.strip().lower() in {"", "none", "null"}:
            pagination[field] = None
            continue
        try:
            pagination[field] = int(value)
        except ValueError:  # pragma: no cover - leave raw value for diagnostics
            pagination[field] = value
    return pagination

__all__ = [
    "TaigaAPIError",
    "get_taiga_client",
]


class TaigaAPIError(RuntimeError):
    """Raised when the Taiga API responds with an error."""

    def __init__(self, message: str, *, status_code: int | None = None, payload: Any | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise TaigaAPIError(f"Environment variable {name} must be configured")
    return value


class TaigaClient:
    """Thin async wrapper around Taiga's REST API."""

    def __init__(self) -> None:
        base_url = _require_env("TAIGA_BASE_URL")
        base_url = self._normalize_base_url(base_url)

        self._username = _require_env("TAIGA_USERNAME")
        self._password = _require_env("TAIGA_PASSWORD")

        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=30.0,
            headers={"Accept": "application/json"},
        )
        self._auth_token: str | None = None
        self._user_id: int | None = None

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        """Normalize TAIGA_BASE_URL.

        Operators commonly set TAIGA_BASE_URL as either:
        - https://taiga.example.com            (site root)
        - https://taiga.example.com/api/v1    (API root)

        This client expects an API root; if it's missing, append /api/v1.
        """

        cleaned = base_url.strip().rstrip("/")
        # If /api/vN is already present, keep it.
        if re.search(r"/api/v\d+$", cleaned, flags=re.IGNORECASE):
            return cleaned
        # If URL already contains /api/vN somewhere (e.g. with query), don't try to outsmart it.
        if re.search(r"/api/v\d+", cleaned, flags=re.IGNORECASE):
            return cleaned
        return cleaned + "/api/v1"

    async def close(self) -> None:
        await self._client.aclose()

    async def authenticate(self) -> None:
        if self._auth_token:
            return
        payload = {
            "type": "normal",
            "username": self._username,
            "password": self._password,
        }
        response = await self._client.post("/auth", json=payload)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:  # pragma: no cover - error details for humans
            detail = exc.response.text
            raise TaigaAPIError(
                f"Taiga authentication failed with status {exc.response.status_code}: {detail}",
                status_code=exc.response.status_code,
                payload=_safe_json(exc.response),
            ) from exc

        try:
            data = response.json()
            token = data["auth_token"]
        except (ValueError, KeyError) as exc:  # pragma: no cover - error details for humans
            raise TaigaAPIError("Taiga authentication response did not contain auth_token") from exc

        self._auth_token = token
        self._client.headers["Authorization"] = f"Bearer {token}"
        user_id = data.get("id") if isinstance(data, dict) else None
        if user_id is not None:
            try:
                self._user_id = int(user_id)
            except (TypeError, ValueError):  # pragma: no cover - defensive default
                self._user_id = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: QueryParamTypes | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> Any:
        response = await self._request_response(method, path, params=params, json=json)
        if response.content:
            return response.json()
        return None

    async def _request_response(
        self,
        method: str,
        path: str,
        *,
        params: QueryParamTypes | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> Response:
        path = path.lstrip("/")
        response = await self._client.request(method, path, params=params, json=json)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:  # pragma: no cover - error details for humans
            detail = exc.response.text
            raise TaigaAPIError(
                f"Taiga API request failed with status {exc.response.status_code}: {detail}",
                status_code=exc.response.status_code,
                payload=_safe_json(exc.response),
            ) from exc
        return response

    async def _get_all_pages(
        self,
        path: str,
        *,
        params: QueryParamTypes | None = None,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        """Return every page from a Taiga list endpoint.

        Taiga returns 404 for a page beyond the final page. Therefore the
        loop deliberately follows ``x-pagination-next`` instead of guessing
        from the number of records in a response.
        """

        page = 1
        all_items: list[dict[str, Any]] = []
        base_params = (
            [(key, value) for key, value in httpx.QueryParams(params).multi_items() if key not in {"page", "page_size"}]
            if params
            else []
        )

        while True:
            response = await self._request_response(
                "GET",
                path,
                params=[*base_params, ("page", page), ("page_size", page_size)],
            )
            data = response.json() if response.content else []
            if not isinstance(data, list):
                raise TaigaAPIError(f"Taiga API returned a non-list response for {path}")
            all_items.extend(data)

            next_page = _extract_pagination(response.headers).get("next")
            if next_page is None:
                return all_items
            if not isinstance(next_page, int) or next_page <= page:
                raise TaigaAPIError(f"Taiga API returned invalid pagination metadata for {path}")
            page = next_page

    async def list_projects(
        self,
        *,
        params: QueryParamTypes | None = None,
    ) -> list[dict[str, Any]]:
        return await self._get_all_pages("/projects", params=params)

    async def get_current_user_id(self) -> int:
        if self._user_id is not None:
            return self._user_id

        data = await self._request("GET", "/users/me")
        if not isinstance(data, dict):
            raise TaigaAPIError("Taiga API did not return user details")
        try:
            user_id = int(data["id"])
        except (KeyError, TypeError, ValueError) as exc:  # pragma: no cover - defensive default
            raise TaigaAPIError("Taiga API did not provide the authenticated user id") from exc

        self._user_id = user_id
        return user_id

    async def get_project(self, project_id: int) -> dict[str, Any]:
        data = await self._request("GET", f"/projects/{project_id}")
        return dict(data)

    async def get_project_by_slug(self, slug: str) -> dict[str, Any]:
        params = {"slug": slug}
        data = await self._request("GET", "/projects/by_slug", params=params)
        return dict(data)

    async def list_epics(self, project_id: int) -> list[dict[str, Any]]:
        params = {"project": project_id}
        return await self._get_all_pages("/epics", params=params)

    async def list_user_stories(
        self,
        project_id: int,
        *,
        epic: int | None = None,
        q: str | None = None,
        tags: Sequence[str] | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        params: list[tuple[str, Any]] = [("project", project_id)]
        if epic is not None:
            params.append(("epic", epic))
        if q:
            params.append(("q", q))
        if tags:
            for tag in tags:
                params.append(("tags", tag))
        if page is not None:
            params.append(("page", page))
        if page_size is not None:
            params.append(("page_size", page_size))

        if page is None:
            return await self._get_all_pages("/userstories", params=params, page_size=page_size or 100)
        data = await self._request("GET", "/userstories", params=params)
        return list(data)

    async def list_user_story_statuses(self, project_id: int) -> list[dict[str, Any]]:
        params = {"project": project_id}
        return await self._get_all_pages("/userstory-statuses", params=params)

    async def list_task_statuses(self, project_id: int) -> list[dict[str, Any]]:
        params = {"project": project_id}
        return await self._get_all_pages("/task-statuses", params=params)

    async def list_roles(self, project_id: int) -> list[dict[str, Any]]:
        """Return the estimation roles configured for a project."""
        return await self._get_all_pages("/roles", params={"project": project_id})

    async def list_points(self, project_id: int) -> list[dict[str, Any]]:
        """Return the estimation point values configured for a project."""
        return await self._get_all_pages("/points", params={"project": project_id})

    async def create_user_story(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/userstories", json=payload)
        return dict(data)

    async def get_user_story(self, story_id: int) -> dict[str, Any]:
        data = await self._request("GET", f"/userstories/{story_id}")
        return dict(data)

    async def list_story_attachments(self, story_id: int) -> list[dict[str, Any]]:
        story = await self.get_user_story(story_id)
        project_id = story["project"]
        attachments = await self._get_all_pages(
            STORY_ATTACHMENTS_PATH, params={"object_id": story_id, "project": project_id}
        )
        return [
            _attachment_metadata(item)
            for item in attachments
            if item.get("object_id") == story_id and item.get("project") == project_id
        ]

    async def download_story_attachment(
        self, story_id: int, attachment_id: int
    ) -> tuple[dict[str, Any], bytes]:
        story = await self.get_user_story(story_id)
        attachment = await self._request("GET", f"{STORY_ATTACHMENTS_PATH}/{attachment_id}")
        if attachment.get("object_id") != story_id or attachment.get("project") != story["project"]:
            raise TaigaAPIError("Attachment does not belong to this user story", status_code=404)
        metadata = _attachment_metadata(attachment)
        size = metadata["size"]
        limit_message = f"Attachment exceeds the {ATTACHMENT_MAX_BYTES}-byte limit"
        if isinstance(size, int) and size > ATTACHMENT_MAX_BYTES:
            raise TaigaAPIError(limit_message, status_code=413)

        base = self._client.base_url
        link = attachment.get("url")
        if not isinstance(link, str) or not link:
            raise TaigaAPIError("Taiga did not provide an attachment download link")
        try:
            url = base.join(link).copy_with(fragment=None)
        except httpx.InvalidURL:
            raise TaigaAPIError("Taiga returned an invalid attachment download link") from None
        same_origin = (url.scheme, url.host, url.port) == (base.scheme, base.host, base.port)
        # Taiga Cloud serves signed attachments on a separate first-party origin.
        cloud_media = (
            (base.scheme, base.host, base.port) == ("https", "api.taiga.io", None)
            and (url.scheme, url.host, url.port) == ("https", "media-protected.taiga.io", None)
        )
        if url.userinfo or not (same_origin or cloud_media):
            raise TaigaAPIError("Attachment download link is outside the configured Taiga origin")

        request = self._client.build_request("GET", url, headers={"Accept-Encoding": "identity"})
        if not same_origin:
            request.headers.pop("Authorization", None)
            request.headers.pop("Cookie", None)
        log_scope = _downloading_attachment.set(True)
        try:
            response = await self._client.send(request, auth=None, stream=True, follow_redirects=False)
            async with aclosing(response):
                if response.status_code != 200:
                    raise TaigaAPIError(
                        f"Taiga attachment download returned HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > ATTACHMENT_MAX_BYTES:
                        raise TaigaAPIError(limit_message, status_code=413)
                    data.extend(chunk)
        except httpx.RequestError:
            raise TaigaAPIError("Network error while downloading attachment") from None
        finally:
            _downloading_attachment.reset(log_scope)
        if isinstance(size, int) and len(data) != size:
            raise TaigaAPIError("Downloaded attachment size differs from Taiga metadata")
        return metadata, bytes(data)

    async def update_user_story(self, story_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("PATCH", f"/userstories/{story_id}", json=payload)
        return dict(data)

    async def delete_user_story(self, story_id: int) -> None:
        await self._request("DELETE", f"/userstories/{story_id}")

    async def link_epic_user_story(self, epic_id: int, user_story_id: int) -> dict[str, Any] | None:
        payload = {
            "epic": epic_id,
            "user_story": user_story_id,
        }
        data = await self._request(
            "POST",
            f"/epics/{epic_id}/related_userstories",
            json=payload,
        )
        return dict(data) if data else None

    async def create_epic(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/epics", json=payload)
        return dict(data)

    async def get_epic(self, epic_id: int) -> dict[str, Any]:
        data = await self._request("GET", f"/epics/{epic_id}")
        return dict(data)

    async def update_epic(self, epic_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("PATCH", f"/epics/{epic_id}", json=payload)
        return dict(data)

    async def delete_epic(self, epic_id: int) -> None:
        await self._request("DELETE", f"/epics/{epic_id}")

    async def create_task(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/tasks", json=payload)
        return dict(data)

    async def get_task(self, task_id: int) -> dict[str, Any]:
        data = await self._request("GET", f"/tasks/{task_id}")
        return dict(data)

    async def update_task(self, task_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("PATCH", f"/tasks/{task_id}", json=payload)
        return dict(data)

    async def delete_task(self, task_id: int) -> None:
        await self._request("DELETE", f"/tasks/{task_id}")

    async def list_tasks(
        self,
        *,
        project_id: int | None = None,
        user_story_id: int | None = None,
        assigned_to: int | None = None,
        search: str | None = None,
        status: int | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        params: list[tuple[str, Any]] = []
        if project_id is not None:
            params.append(("project", project_id))
        if user_story_id is not None:
            params.append(("user_story", user_story_id))
        if assigned_to is not None:
            params.append(("assigned_to", assigned_to))
        if search:
            params.append(("q", search))
        if status is not None:
            params.append(("status", status))
        if page is not None:
            params.append(("page", page))
        if page_size is not None:
            params.append(("page_size", page_size))

        response = await self._request_response("GET", "/tasks", params=params or None)

        pagination = _extract_pagination(response.headers)
        data = response.json() if response.content else []
        return list(data), pagination

    async def create_issue(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("POST", "/issues", json=payload)
        return dict(data)

    async def get_issue(self, issue_id: int) -> dict[str, Any]:
        data = await self._request("GET", f"/issues/{issue_id}")
        return dict(data)

    async def update_issue(self, issue_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = await self._request("PATCH", f"/issues/{issue_id}", json=payload)
        return dict(data)

    async def delete_issue(self, issue_id: int) -> None:
        await self._request("DELETE", f"/issues/{issue_id}")

    async def list_users(
        self,
        *,
        search: str | None = None,
        project_id: int | None = None,
    ) -> list[dict[str, Any]]:
        params: list[tuple[str, Any]] = []
        if search:
            params.append(("search", search))
        if project_id is not None:
            params.append(("project", project_id))

        return await self._get_all_pages("/users", params=params or None)

    async def list_project_users(self, project_id: int) -> list[dict[str, Any]]:
        return await self._get_all_pages(f"/projects/{project_id}/users")

    async def list_milestones(self, project_id: int) -> list[dict[str, Any]]:
        params = {"project": project_id}
        return await self._get_all_pages("/milestones", params=params)


@asynccontextmanager
async def get_taiga_client() -> AsyncIterator[TaigaClient]:
    client = TaigaClient()
    try:
        await client.authenticate()
        yield client
    finally:
        await client.close()
