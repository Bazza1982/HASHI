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

    def _guard(self, request, agent: str):
        """Reuse the Backend API gate the PCM document routes already apply."""
        checker = getattr(self.api, "_guard_agent_management_access", None)
        if not callable(checker):
            return None
        return checker(request, agent)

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
            denied = self._guard(request, agent)
            if denied is not None:
                return denied
            _, workspace = self._workspace(agent)
            include = self._query_list(request, "include")
            document = exchange.export_agent(
                workspace, agent=agent, instance=self._instance(request), include=include
            )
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
            denied = self._guard(request, agent)
            if denied is not None:
                return denied
            body = await self._body(request)
            _, workspace = self._workspace(agent)
            payload, filename = self._upload_bytes(body)
            parsed = exchange.parse_upload(payload, filename)
            current, revision = self._snapshot(workspace)
            plan = exchange.build_plan(
                parsed.document,
                existing_memory=self._memory_from_snapshot(current),
                accept_instructions=bool(body.get("accept_instructions")),
                origin=parsed.origin,
                target=agent,
                revision=revision,
            )
            plan["origin_notes"] = list(parsed.notes)
            plan["filename"] = parsed.origin
            # The preview names the revision it was computed against, so the
            # confirmation cannot land on a different document.
            plan["revision"] = revision
            return web.json_response(plan, headers=_HEADERS)
        except exchange.PcmExchangeError as exc:
            return _error(exc)

    async def import_(self, request):
        try:
            if self._owner(request) is None:
                return web.json_response({"ok": False, "error": "not authenticated"}, status=401, headers=_HEADERS)
            agent = str(request.match_info.get("agent") or "")
            denied = self._guard(request, agent)
            if denied is not None:
                return denied
            body = await self._body(request)
            _, workspace = self._workspace(agent)
            payload, filename = self._upload_bytes(body)
            parsed = exchange.parse_upload(payload, filename)
            current, revision = self._snapshot(workspace)
            plan = exchange.build_plan(
                parsed.document,
                existing_memory=self._memory_from_snapshot(current),
                accept_instructions=bool(body.get("accept_instructions")),
                origin=parsed.origin,
                target=agent,
                revision=revision,
            )
            expected = str(body.get("expected_revision") or "").strip()
            plan_token = str(body.get("plan_token") or "").strip()
            if not expected or not plan_token:
                raise exchange._fail(
                    "exchange_confirmation_required",
                    "expected_revision and plan_token are required; preview the import first",
                )
            result = exchange.apply_plan(
                plan,
                workspace_dir=workspace,
                expected_revision=expected,
                origin=parsed.origin,
                plan_token=plan_token,
            )
            result["origin"] = parsed.origin
            return web.json_response(result, headers=_HEADERS)
        except exchange.PcmExchangeError as exc:
            return _error(exc)

    @staticmethod
    def _query_list(request, name: str) -> list[str] | None:
        """Read a repeatable query parameter from an aiohttp or plain mapping."""
        query = getattr(request, "query", None)
        if query is None:
            return None
        getter = getattr(query, "getall", None)
        if callable(getter):
            try:
                values = getter(name, None)
            except TypeError:
                values = getter(name) if name in query else None
            return list(values) if values else None
        raw = query.get(name) if hasattr(query, "get") else None
        if isinstance(raw, str):
            return [raw] if raw.strip() else None
        if isinstance(raw, (list, tuple)) and raw:
            return [str(item) for item in raw]
        return None

    @staticmethod
    def _current_revision(workspace: str) -> str:
        from orchestrator.agent_pcm_edit import read_agent_pcm

        try:
            return str(read_agent_pcm(workspace).get("revision") or "")
        except Exception:
            return ""

    @staticmethod
    def _snapshot(workspace: str) -> tuple[str, str]:
        """Memory and revision from one read, so a preview cannot mix two.

        Reading twice let an ordinary edit land between the memory and the
        revision, and the preview then described a document that no longer
        existed.
        """
        from orchestrator.agent_pcm_edit import read_agent_pcm

        try:
            current = read_agent_pcm(workspace)
        except Exception:
            return "", ""
        return str(current.get("content") or ""), str(current.get("revision") or "")

    @staticmethod
    def _current_memory(workspace: str) -> str:
        from orchestrator.pcm import canonical_agent_md, load_pcm_document

        try:
            document = load_pcm_document(canonical_agent_md(workspace), workspace_dir=workspace)
        except Exception:
            return ""
        return document.memory


    @staticmethod
    def _memory_from_snapshot(content: str) -> str:
        """Scope deduplication to the memory block of the reviewed snapshot.

        Reading agent.md again would describe a document that may have moved
        on between the preview and the import; the text handed in here is the
        snapshot already paired with its revision.
        """
        from orchestrator.pcm import parse_pcm_text

        try:
            return parse_pcm_text(content).memory
        except Exception:
            return ""


def register_pcm_exchange(api) -> None:
    """Mount the three exchange routes on the existing aiohttp application."""
    service = PcmExchangeApi(api)
    api.app.router.add_get(_EXPORT_PATH, service.export)
    api.app.router.add_post(_PREVIEW_PATH, service.preview)
    api.app.router.add_post(_IMPORT_PATH, service.import_)
