"""Round-2 review of PR #396: one endpoint rule, per-endpoint ladders.

The reviewer's two P1s:

* ``runtime_effort_options`` keyed recorded ladders by ``(engine, model)`` only,
  so a later probe of the same model on another endpoint overwrote the ladder
  the first endpoint reported;
* the vision lookup (``multimodal_contract``) resolved the caller's endpoint
  from ``base_url`` and kept ``scheme://host:port``, while the adapter that
  writes records resolved it from ``hli_url``/``chat_completions_url`` and kept
  the chat-completions path. Records and lookups therefore named the same
  endpoint differently, and two proxies on one host collapsed together.
"""

from __future__ import annotations

import asyncio
import logging
import unittest
from collections.abc import Mapping
from types import SimpleNamespace

from adapters.hli_api import HASHI_MODEL_CAPACITY_PROFILES, HLIAdapter
from orchestrator import multimodal_contract, runtime_effort_options
from orchestrator.endpoint_identity import endpoint_scope
from orchestrator.multimodal_contract import resolve_input_capability
from orchestrator.runtime_effort_options import (
    get_available_efforts,
    record_discovered_model_efforts,
)

MODEL = "qwen4-35b-a3b-ud-q6-k-xl"
PROXY_A = "https://gw.local/hashi-a/v1"
PROXY_B = "https://gw.local/hashi-b/v1"


def compute_row(*, image=None, efforts=None):
    row = {
        "id": MODEL,
        "service_id": "hli",
        "available": True,
        "capabilities": ["completion"],
        "context": {"served_context_tokens": 65536, "requested_context_tokens": 32768},
    }
    if image is not None:
        row["modalities"] = {"input": {"text": "supported", "image": image}}
        row["capabilities"] = ["completion", "vision"]
    if efforts is not None:
        row["reasoning_efforts"] = efforts
    return row


class _Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status
        self.status_code = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def json(self, content_type=None):
        return self.payload


class _Client:
    def __init__(self, row):
        self.row = row

    async def get(self, _url, **_kwargs):
        return _Response({"model": self.row})


class SharedEndpointScopeTest(unittest.TestCase):
    def tearDown(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES.clear()
        HASHI_MODEL_CAPACITY_PROFILES.clear()

    # -- helpers ---------------------------------------------------------

    def _adapter(self, endpoint: str, row) -> HLIAdapter:
        adapter = object.__new__(HLIAdapter)
        adapter._endpoint = endpoint
        adapter.client = _Client(row)
        adapter.logger = logging.getLogger("test-hli-endpoint-identity")
        adapter._hli_capacity_probes = {}
        adapter.config = SimpleNamespace(model=MODEL, extra={})
        asyncio.run(adapter._observe_model_context())
        return adapter

    @staticmethod
    def _row(endpoint: str, efforts=None, *, engine: str = "hli-api") -> Mapping:
        return {"engine": engine, "hli_url": endpoint, "model_efforts": {}}

    # -- P1: ladders belong to the endpoint that reported them -----------

    def test_a_later_probe_does_not_overwrite_another_endpoints_ladder(self) -> None:
        ladder_a = ["off", "low", "high", "xhigh"]
        ladder_b = ["off", "low", "medium", "max"]

        self._adapter(PROXY_A + "/chat/completions", compute_row(efforts=ladder_a))
        self._adapter(PROXY_B + "/chat/completions", compute_row(efforts=ladder_b))

        self.assertEqual(
            get_available_efforts("hli-api", MODEL, allowed_backends=[self._row(PROXY_A)]),
            ladder_a,
        )
        self.assertEqual(
            get_available_efforts("hli-api", MODEL, allowed_backends=[self._row(PROXY_B)]),
            ladder_b,
        )

    def test_the_same_model_on_an_endpoint_without_a_report_keeps_the_default(self) -> None:
        self._adapter(PROXY_A + "/chat/completions", compute_row(efforts=["off", "high"]))
        other = {"engine": "hli-api", "hli_url": "https://gw.local/elsewhere/v1", "model_efforts": {}}

        self.assertNotIn(
            get_available_efforts("hli-api", MODEL, allowed_backends=[other]),
            (["off", "high"],),
        )

    def test_a_record_without_an_endpoint_still_answers_a_row_without_one(self) -> None:
        record_discovered_model_efforts("hli-api", MODEL, ["off", "low"])

        self.assertEqual(get_available_efforts("hli-api", MODEL, allowed_backends=[]), ["off", "low"])

    # -- P1: the contract and the adapter name an endpoint one way -------

    def test_a_resolved_record_is_found_from_hli_url(self) -> None:
        self._adapter(PROXY_A + "/chat/completions", compute_row(image="supported"))

        self.assertTrue(
            resolve_input_capability(
                "hli-api", MODEL, config={"hli_url": PROXY_A}
            ).supports("image")
        )

    def test_the_key_name_does_not_change_the_endpoint_identity(self) -> None:
        self._adapter(PROXY_A + "/chat/completions", compute_row(image="supported"))

        for key in ("hli_url", "chat_completions_url", "base_url"):
            with self.subTest(key=key):
                self.assertTrue(
                    resolve_input_capability(
                        "hli-api", MODEL, config={key: PROXY_A}
                    ).supports("image")
                )

    def test_a_proxy_path_prefix_keeps_two_endpoints_apart(self) -> None:
        self._adapter(PROXY_A + "/chat/completions", compute_row(image="supported"))

        self.assertTrue(
            resolve_input_capability("hli-api", MODEL, config={"hli_url": PROXY_A}).supports("image")
        )
        self.assertFalse(
            resolve_input_capability("hli-api", MODEL, config={"hli_url": PROXY_B}).supports("image")
        )

    def test_the_adapter_extra_block_names_the_same_endpoint(self) -> None:
        self._adapter(PROXY_A + "/chat/completions", compute_row(image="supported"))
        config = {"extra": {"hli_url": PROXY_A}, "base_url": "http://127.0.0.1:19446"}

        self.assertTrue(resolve_input_capability("hli-api", MODEL, config=config).supports("image"))

    def test_the_scope_keeps_the_path_prefix(self) -> None:
        self.assertEqual(endpoint_scope(PROXY_A), "https://gw.local/hashi-a/v1/chat/completions")
        self.assertNotEqual(endpoint_scope(PROXY_A), endpoint_scope(PROXY_B))


if __name__ == "__main__":
    unittest.main()
