"""HERV3 Provider configuration from the terminal.

``/config her`` is handled locally instead of being typed into the agent chat:
the API key is collected in a masked field, the chat window only ever shows a
redacted summary, and every read or write goes through the administrator
authorized HTTP API -- the same validation and the same ``secrets.json``
boundary Workbench uses.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

# ``api_key=sk-...`` and friends must never reach the chat history.
_SECRET_PAIR = re.compile(
    r"(?i)\b(api[_-]?key|apikey|token|secret|password|passphrase|key)\s*=\s*(\S+)"
)
_HER_SCOPES = frozenset({"her", "herv3", "her-v3", "herv2"})


def redact_secrets(text: str) -> str:
    """Mask every ``key=value`` secret pair in one line of user text."""

    return _SECRET_PAIR.sub(lambda match: f"{match.group(1)}=***", str(text or ""))


def parse_tokens(args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Split ``key=value`` options from positional words."""

    positional: list[str] = []
    options: dict[str, str] = {}
    for raw in args:
        text = str(raw or "").strip()
        if not text:
            continue
        if "=" in text:
            key, value = text.split("=", 1)
            options[key.strip().casefold()] = value.strip()
        else:
            positional.append(text)
    return positional, options


def truthy(value: str | None) -> bool:
    return str(value or "").strip().casefold() in {"yes", "y", "true", "1", "on"}


def provider_payload(options: dict[str, str]) -> dict[str, Any]:
    """Translate command options into the admin API payload."""

    payload: dict[str, Any] = {}
    for key in (
        "name",
        "engine",
        "base_url",
        "api_key",
        "default_model",
        "fast_model",
        "pro_model",
        "default_reasoning",
        "default_effort",
        "reasoning_style",
        "status",
    ):
        if key in options:
            payload[key] = options[key]
    for key in ("models", "efforts"):
        if key in options:
            payload[key] = [
                part for part in options[key].replace(",", " ").split() if part
            ]
    if "model_efforts" in options:
        mapping: dict[str, list[str]] = {}
        for entry in options["model_efforts"].split(";"):
            if not entry.strip():
                continue
            model, _, values = entry.partition(":")
            mapping[model.strip()] = [
                part
                for part in values.replace(",", " ").replace("|", " ").split()
                if part
            ]
        payload["model_efforts"] = mapping
    return payload


def is_her_scope(parts: list[str]) -> bool:
    return len(parts) > 1 and parts[1].casefold() in _HER_SCOPES


def admin_token_for(bridge_home: Any) -> str:
    """Read the local administrator token the same way Workbench does."""

    try:
        path = Path(bridge_home) / "secrets.json"
    except TypeError:
        return ""
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("workbench_admin_token") or "").strip()


class HerProviderScreen(ModalScreen[dict | None]):
    """Add or edit one HERV3 Provider without exposing the credential."""

    DEFAULT_CSS = '''
    HerProviderScreen { align: center middle; background: $background 85%; }
    #her-provider-form { width: 84; max-width: 96%; height: auto; max-height: 95%; padding: 1 2; background: $surface; border: solid $primary; }
    #her-provider-form Input, #her-provider-form Select { margin-bottom: 1; }
    #her-provider-buttons { height: auto; }
    #her-provider-buttons Button { margin-right: 1; }
    .her-provider-title { text-style: bold; margin-bottom: 1; }
    '''

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(
        self,
        client: Any,
        *,
        language: str = "en",
        provider: dict[str, Any] | None = None,
    ):
        super().__init__()
        self.client = client
        self.language = language
        self.provider = dict(provider or {})
        self.editing = bool(self.provider)
        self.engines: list[str] = []
        self.reasoning_styles: list[str] = []
        self.reasoning_levels: list[str] = ["low", "medium", "high"]
        self.busy = False

    def t(self, en: str, zh: str) -> str:
        return zh if self.language == "zh" else en

    def compose(self) -> ComposeResult:
        provider = self.provider
        with VerticalScroll(id="her-provider-form"):
            yield Static(
                self.t("Edit HERV3 Provider", "编辑 HERV3 服务商")
                if self.editing
                else self.t("Add HERV3 Provider", "新增 HERV3 服务商"),
                classes="her-provider-title",
            )
            name_field = Input(
                placeholder=self.t("Provider name (a-z0-9._-)", "服务商名称"),
                id="her-name",
                value=str(provider.get("name") or ""),
            )
            name_field.disabled = self.editing
            yield name_field
            yield Select([], prompt=self.t("Engine", "协议引擎"), id="her-engine")
            yield Input(
                placeholder=self.t("Base URL or host:port", "Base URL 或 host:port"),
                id="her-base-url",
                value=str(provider.get("base_url") or ""),
            )
            yield Input(
                password=True,
                placeholder=self.t(
                    "API key (hidden; never shown in chat)",
                    "API 密钥（隐藏输入，不进聊天；留空保留原密钥）",
                ),
                id="her-api-key",
            )
            yield Input(
                placeholder=self.t("Models (comma separated)", "模型（逗号分隔）"),
                id="her-models",
                value=", ".join(provider.get("models") or []),
            )
            yield Input(
                placeholder=self.t("Default model", "默认模型"),
                id="her-default-model",
                value=str(provider.get("default_model") or ""),
            )
            yield Select([], prompt=self.t("Reasoning default", "Reasoning 默认档"), id="her-reasoning")
            yield Static("", id="her-provider-result")
            with Horizontal(id="her-provider-buttons"):
                yield Button(self.t("Test", "测试"), id="her-test")
                yield Button(
                    self.t("Save", "保存") if self.editing else self.t("Test & save", "测试并保存"),
                    id="her-save",
                    variant="primary",
                )
                yield Button(self.t("Save unverified", "不测试直接保存"), id="her-save-unverified")
                yield Button(self.t("Cancel", "取消"), id="her-cancel")

    def on_mount(self) -> None:
        self.load_catalog()
        reasoning = str(self.provider.get("default_reasoning") or "")
        select = self.query_one("#her-reasoning", Select)
        select.set_options(
            [("", ""), *[(level, level) for level in self.reasoning_levels]]
        )
        if reasoning in self.reasoning_levels:
            select.value = reasoning
        else:
            select.value = ""

    @work(exclusive=True)
    async def load_catalog(self) -> None:
        listing = await self.client.her_providers()
        if not listing.get("ok"):
            self.set_result(self.error_line(listing))
            return
        self.engines = [str(engine) for engine in listing.get("engines") or []]
        self.reasoning_styles = [str(style) for style in listing.get("reasoning_styles") or []]
        current = str(self.provider.get("engine") or "")
        options = [(engine, engine) for engine in self.engines]
        select = self.query_one("#her-engine", Select)
        select.set_options(options)
        if current in self.engines:
            select.value = current
        elif len(self.engines) == 1:
            select.value = self.engines[0]

    def set_result(self, text: str) -> None:
        self.query_one("#her-provider-result", Static).update(redact_secrets(text))

    def error_line(self, payload: dict[str, Any]) -> str:
        code = str(payload.get("error_code") or payload.get("code") or "failed")
        detail = str(payload.get("error") or payload.get("message") or "").strip()
        return f"{code}: {detail}" if detail else code

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if self.busy:
            return
        if event.button.id == "her-cancel":
            self.action_cancel()
        elif event.button.id == "her-test":
            self.probe()
        elif event.button.id == "her-save":
            self.submit(verify=not self.editing)
        elif event.button.id == "her-save-unverified":
            self.submit(verify=False)

    def action_cancel(self) -> None:
        self.query_one("#her-api-key", Input).value = ""
        self.dismiss(None)

    def collected_payload(self) -> dict[str, Any]:
        engine = self.query_one("#her-engine", Select).value
        reasoning = self.query_one("#her-reasoning", Select).value
        models = [
            part
            for part in self.query_one("#her-models", Input)
            .value.replace(",", " ")
            .split()
            if part
        ]
        payload: dict[str, Any] = {
            "name": self.query_one("#her-name", Input).value.strip(),
            "engine": engine if isinstance(engine, str) else "",
            "base_url": self.query_one("#her-base-url", Input).value.strip(),
        }
        key = self.query_one("#her-api-key", Input).value
        if key:
            payload["api_key"] = key
        if models:
            payload["models"] = models
        default_model = self.query_one("#her-default-model", Input).value.strip()
        if default_model:
            payload["default_model"] = default_model
        if isinstance(reasoning, str) and reasoning:
            payload["default_reasoning"] = reasoning
        return payload

    def apply_discovered(self, models: list[str]) -> None:
        """Put discovered models into the form for the operator to confirm.

        Nothing is written here: the Save button submits whatever the form
        currently holds, so the choice stays visible and editable.
        """

        if not models:
            return
        field = self.query_one("#her-models", Input)
        if not field.value.strip():
            field.value = ", ".join(models)
        default = self.query_one("#her-default-model", Input)
        if not default.value.strip():
            default.value = models[0]

    def credential_note(self, probe: dict[str, Any]) -> str:
        if probe.get("credential_source") != "address_changed":
            return ""
        return self.t(
            "\nThe saved key belongs to the previous address and was not sent "
            "here; enter the new key or probe without one.",
            "\n保存的密钥属于原地址，没有发往新地址；请填写新密钥，或不带密钥探测。",
        )

    def report_probe(self, probe: dict[str, Any]) -> None:
        note = self.credential_note(probe)
        if probe.get("ok"):
            models = probe.get("models") or []
            self.apply_discovered(models)
            listing = ", ".join(models[:12]) if models else self.t(
                "no model list", "未返回模型列表"
            )
            self.set_result(
                self.t(
                    f"Verified: reachable in {probe.get('latency_ms')} ms. {listing}",
                    f"验证通过：{probe.get('latency_ms')} ms 可达。{listing}",
                )
                + note
            )
            return
        state = (
            self.t("reachable but unverified", "可达但未验证")
            if probe.get("reachable")
            else self.t("unreachable", "不可达")
        )
        self.set_result(f"{state} — {self.error_line(probe)}{note}")

    @work(exclusive=True)
    async def probe(self) -> None:
        self.busy = True
        self.set_result(self.t("Testing…", "正在测试…"))
        try:
            payload = self.collected_payload()
            probe = await self.client.her_provider_test(payload)
            self.report_probe(probe)
        finally:
            self.busy = False

    @work(exclusive=True)
    async def submit(self, verify: bool = True) -> None:
        self.busy = True
        self.set_result(self.t("Saving…", "正在保存…"))
        key_field = self.query_one("#her-api-key", Input)
        try:
            payload = self.collected_payload()
            if verify:
                probe = await self.client.her_provider_test(payload)
                if not probe.get("ok"):
                    self.report_probe(probe)
                    return
                discovered = probe.get("models") or []
                if discovered and not payload.get("models"):
                    # Discovery only fills the form: writing the first model
                    # straight to disk would save a choice nobody confirmed.
                    self.apply_discovered(discovered)
                    self.set_result(
                        self.t(
                            f"Verified. Discovered {len(discovered)} model(s); "
                            "review them in the form, then press Save to submit "
                            "this selection.",
                            f"验证通过，发现 {len(discovered)} 个模型；"
                            "请在表单中确认或修改，再按「保存」提交当前选择。",
                        )
                        + self.credential_note(probe)
                    )
                    return
                if discovered and not payload.get("default_model"):
                    self.apply_discovered(discovered)
            if self.editing:
                result = await self.client.her_provider_update(payload["name"], payload)
            else:
                result = await self.client.her_provider_create(payload)
            if not result.get("ok"):
                self.set_result(self.error_line(result))
                return
            key_field.value = ""
            self.dismiss(
                {
                    "ok": True,
                    "created": not self.editing,
                    "verified": bool(verify),
                    "provider": result.get("provider") or payload,
                }
            )
        finally:
            self.busy = False
            # The key is cleared on save and on cancel, not on every attempt:
            # discovery stops for confirmation and the operator must not have
            # to retype the credential to press Save again.
# HASHI-Fingerprint: hfp_43f49b9ed5be478cabe53dad190e6cd3
