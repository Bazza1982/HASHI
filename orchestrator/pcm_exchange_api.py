"""Backend routes for the PCM Exchange v1.0 contract used by Workbench and Hub v2.

The routes reuse the existing authenticated owner edge and the canonical
``agent.md`` store; nothing here introduces a second memory, a new database, or
a separate permission system.
"""
from __future__ import annotations

import base64
import binascii
import json

from aiohttp import web

from orchestrator import pcm_exchange as exchange

_HEADERS = {"Cache-Control": "no-store"}
_EXPORT_PATH = "/api/agents/{agent}/pcm/exchange/export"
_PREVIEW_PATH = "/api/agents/{agent}/pcm/exchange/preview"
_IMPORT_PATH = "/api/agents/{agent}/pcm/exchange/import"


def _error(exc: exchange.PcmExchangeError) -> web.Response:
    return web.json_response(
        {"ok": False, "error_code": exc.code, "error": exc.message}, status=exc.status, headers=_HEADERS
    )


class PcmExchangeApi:
    def __init__(self, api) -> None:
        self.api = api

    # ------------------------------------------------------------------ access

    def _owner(self, request):
        checker = getattr(self.api, "_strict_authenticated_owner", None)
        if callable(checker):
            return checker(request)
        return None

    def _workspace(self, agent: str) -> tuple[dict, str]:
        rows = self.api._load_agent_rows()
        row = next((item for item in rows if str(item.get("name") or "") == agent), None)
        if row is None:
            raise exchange._fail("agent_not_found", "agent not found", status=404)
        runtime = None
        runtimes = getattr(self.api, "_runtime_map", None)
        if callable(runtimes):
            try:
                runtime = runtimes().get(agent)
            except Exception:  # pragma: no cover - runtime map is optional here
                runtime = None
        metadata = self.api._metadata_for_agent(row, runtime)
        workspace = str(metadata.get("workspace_dir") or "").strip()
        if not workspace:
            raise exchange._fail("agent_workspace_missing", "agent has no workspace", status=409)
        return row, workspace

    def _instance(self, request, body: dict | None = None) -> str:
        value = ""
        if body is not None:
            value = str(body.get("instance_id") or "")
        value = value or str(request.query.get("instance_id") or "")
        return value or str(getattr(self.api, "instance_id", "") or "")

    async def _body(self, request) -> dict:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise exchange._fail("exchange_request_invalid", "request body must be JSON")
        if not isinstance(body, dict):
            raise exchange._fail("exchange_request_invalid", "request body must be an object")
        return body

    @staticmethod
    def _upload_bytes(body: dict) -> tuple[bytes, str]:
        filename = str(body.get("filename") or "")
        encoded = body.get("data_base64") or body.get("content_base64")
        if isinstance(encoded, str) and encoded.strip():
            try:
                return base64.b64decode(encoded, validate=True), filename
            except (binascii.Error, ValueError):
                raise exchange._fail("exchange_request_invalid", "data_base64 is not valid base64")
        content = body.get("content")
        if isinstance(content, str):
            return content.encode("utf-8"), filename
        raise exchange._fail("exchange_request_invalid", "content or data_base64 is required")

    # ---------------------------------------------------------------- handlers

    async def export(self, request):
        try:
            if self._owner(request) is None:
                return web.json_response({"ok": False, "error": "not authenticated"}, status=401, headers=_HEADERS)
            agent = str(request.match_info.get("agent") or "")
            _, workspace = self._workspace(agent)
            document = exchange.export_agent(workspace, agent=agent, instance=self._instance(request))
            text = exchange.render_export(document)
            if str(request.query.get("download") or "") in {"1", "true"}:
                return web.Response(
                    text=text,
                    content_type="application/json",
                    charset="utf-8",
                    headers={**_HEADERS, "Content-Disposition": 'attachment; filename="hashi-pcm-export.json"'},
                )
            return web.json_response(document, headers=_HEADERS)
        except exchange.PcmExchangeError as exc:
            return _error(exc)

    async def preview(self, request):
        try:
            if self._owner(request) is None:
                return web.json_response({"ok": False, "error": "not authenticated"}, status=401, headers=_HEADERS)
            agent = str(request.match_info.get("agent") or "")
            body = await self._body(request)
            _, workspace = self._workspace(agent)
            payload, filename = self._upload_bytes(body)
            data, name = exchange.read_upload(payload, filename)
            parsed = exchange.parse_import(data, filename=name)
            current = self._current_memory(workspace)
            plan = exchange.build_plan(
                parsed.document,
                existing_memory=current,
                accept_instructions=bool(body.get("accept_instructions")),
                origin=parsed.origin,
            )
            plan["origin_notes"] = list(parsed.notes)
            plan["filename"] = name
            return web.json_response(plan, headers=_HEADERS)
        except exchange.PcmExchangeError as exc:
            return _error(exc)

    async def import_(self, request):
        try:
            if self._owner(request) is None:
                return web.json_response({"ok": False, "error": "not authenticated"}, status=401, headers=_HEADERS)
            agent = str(request.match_info.get("agent") or "")
            body = await self._body(request)
            _, workspace = self._workspace(agent)
            payload, filename = self._upload_bytes(body)
            data, name = exchange.read_upload(payload, filename)
            parsed = exchange.parse_import(data, filename=name)
            current = self._current_memory(workspace)
            plan = exchange.build_plan(
                parsed.document,
                existing_memory=current,
                accept_instructions=bool(body.get("accept_instructions")),
                origin=parsed.origin,
            )
            result = exchange.apply_plan(
                plan,
                workspace_dir=workspace,
                expected_revision=str(body.get("expected_revision") or ""),
                origin=parsed.origin,
                plan_token=body.get("plan_token"),
            )
            result["origin"] = parsed.origin
            return web.json_response(result, headers=_HEADERS)
        except exchange.PcmExchangeError as exc:
            return _error(exc)

    @staticmethod
    def _current_memory(workspace: str) -> str:
        from orchestrator.pcm import canonical_agent_md, load_pcm_document

        try:
            document = load_pcm_document(canonical_agent_md(workspace), workspace_dir=workspace)
        except Exception:
            return ""
        return document.memory


def register_pcm_exchange(api) -> None:
    """Mount the three exchange routes on the existing aiohttp application."""
    service = PcmExchangeApi(api)
    api.app.router.add_get(_EXPORT_PATH, service.export)
    api.app.router.add_post(_PREVIEW_PATH, service.preview)
    api.app.router.add_post(_IMPORT_PATH, service.import_)
