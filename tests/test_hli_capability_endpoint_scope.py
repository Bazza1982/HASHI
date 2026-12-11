"""Endpoint-scoped Compute capability records and explicit-withdrawal handling.

Round-2 review of PR #396 asked for three things:

* capability records must be isolated per endpoint + model, and an explicit
  withdrawal (``image: "unsupported"``) must retire an earlier ``supported``
  record instead of leaving it in force;
* an explicit ``context_window_tokens`` must keep its value **and** still let
  vision/effort discovery run (the three capabilities are independent);
* the tests must drive the real ``/v1/model-capabilities`` envelope and leave
  the default effort ladder alone when the model reports no efforts.
"""

from __future__ import annotations

import asyncio
import logging
import unittest
from types import SimpleNamespace

from adapters.hli_api import HASHI_MODEL_CAPACITY_PROFILES, HLIAdapter
from orchestrator import multimodal_contract, runtime_effort_options
from orchestrator.endpoint_identity import endpoint_scope
from orchestrator.multimodal_contract import resolve_input_capability
from orchestrator.runtime_effort_options import get_available_efforts

MODEL = "qwen4-35b-a3b-ud-q6-k-xl"
ENDPOINT_A = "http://10.0.0.5:8080/v1/chat/completions"
ENDPOINT_B = "http://10.0.0.6:8080/v1/chat/completions"


def compute_row(*, image: str | None = "supported", efforts=None, served=131072):
    """The row shape Hashi Compute really reports for one model."""

    row = {
        "id": MODEL,
        "service_id": "llamacpp",
        "available": True,
        "capabilities": ["completion", "thinking", "tools", "vision"],
        "modalities": {"input": {"text": "supported", "image": image},
                       "output": {"text": "supported"}},
        "context": {"served_context_tokens": served, "requested_context_tokens": 32768},
    }
    if image is None:
        row["modalities"] = {"input": {"text": "supported"}}
    if efforts is not None:
        row["reasoning_efforts"] = efforts
    return row


class _Response:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class _Client:
    """Stands in for the aiohttp client: records the probe, answers the row."""

    def __init__(self, row):
        self.row = row
        self.calls: list[tuple[str, dict]] = []

    async def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return _Response({"model": self.row})


class EndpointScopedCapabilityTest(unittest.TestCase):
    def setUp(self) -> None:
        multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES.clear()
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        HASHI_MODEL_CAPACITY_PROFILES.clear()

    # -- helpers ---------------------------------------------------------
    def _adapter(self, endpoint: str = ENDPOINT_A):
        adapter = object.__new__(HLIAdapter)
        adapter._endpoint = endpoint
        return adapter

    def _observed(self, endpoint: str, row) -> HLIAdapter:
        """Drive the real probe path (fetch + record), not the recorder alone."""

        adapter = self._adapter(endpoint)
        adapter.client = _Client(row)
        adapter.logger = logging.getLogger("test-hli-capability")
        adapter._hli_capacity_probes = {}
        adapter.config = SimpleNamespace(model=MODEL, extra={})
        asyncio.run(adapter._observe_model_context())
        return adapter

    # -- P1: endpoint isolation -----------------------------------------
    def test_two_endpoints_never_share_a_vision_view(self) -> None:
        self._adapter(ENDPOINT_A)._record_hli_input_capabilities(MODEL, compute_row())
        self._adapter(ENDPOINT_B)._record_hli_input_capabilities(
            MODEL, compute_row(image="unsupported")
        )

        on_a = resolve_input_capability("hli-api", MODEL, config={"base_url": ENDPOINT_A})
        on_b = resolve_input_capability("hli-api", MODEL, config={"base_url": ENDPOINT_B})

        self.assertTrue(on_a.supports("image"))
        self.assertFalse(on_b.supports("image"))

    def test_an_unknown_endpoint_borrows_no_other_endpoints_record(self) -> None:
        self._adapter(ENDPOINT_A)._record_hli_input_capabilities(MODEL, compute_row())

        elsewhere = resolve_input_capability(
            "hli-api", MODEL, config={"base_url": "http://10.0.0.7:8080/v1/chat/completions"}
        )

        self.assertFalse(elsewhere.supports("image"))

    def test_conflicting_records_without_an_endpoint_hint_fail_closed(self) -> None:
        self._adapter(ENDPOINT_A)._record_hli_input_capabilities(MODEL, compute_row())
        self._adapter(ENDPOINT_B)._record_hli_input_capabilities(
            MODEL, compute_row(image="unsupported")
        )

        ambiguous = resolve_input_capability("hli-api", MODEL)

        self.assertFalse(ambiguous.supports("image"))

    # -- P1: explicit withdrawal ----------------------------------------
    def test_an_endpoint_withdrawing_vision_retires_its_earlier_record(self) -> None:
        adapter = self._adapter(ENDPOINT_A)
        adapter._record_hli_input_capabilities(MODEL, compute_row())
        self.assertTrue(
            resolve_input_capability("hli-api", MODEL,
                                     config={"base_url": ENDPOINT_A}).supports("image")
        )

        adapter._record_hli_input_capabilities(MODEL, compute_row(image="unsupported"))

        after = resolve_input_capability("hli-api", MODEL, config={"base_url": ENDPOINT_A})
        self.assertFalse(after.supports("image"))
        self.assertEqual(after.source, "dynamic_hashi_compute")
        entry = multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES[
            ("hli-api", MODEL.casefold(), endpoint_scope(ENDPOINT_A))
        ]
        self.assertEqual(entry["modality_status"], {"image": "unsupported"})

    def test_reported_but_unknown_image_status_stays_fail_closed(self) -> None:
        self._adapter(ENDPOINT_A)._record_hli_input_capabilities(
            MODEL, compute_row(image="unknown")
        )

        capability = resolve_input_capability(
            "hli-api", MODEL, config={"base_url": ENDPOINT_A}
        )

        self.assertFalse(capability.supports("image"))

    # -- P2: explicit window must not skip the other two probes ---------
    def test_an_explicit_window_keeps_its_value_and_still_discovers(self) -> None:
        adapter = self._adapter(ENDPOINT_A)
        adapter.client = _Client(
            compute_row(efforts=["off", "low", "high", "xhigh"], served=131072)
        )
        adapter.logger = logging.getLogger("test-hli-capability")
        adapter._hli_capacity_probes = {}
        adapter.config = SimpleNamespace(
            model=MODEL,
            extra={"model_capabilities": {MODEL: {"context_window_tokens": 65536}}},
        )

        asyncio.run(adapter._observe_model_context())

        # The probe ran at all (the old early return never contacted Compute).
        self.assertEqual(len(adapter.client.calls), 1)
        self.assertTrue(adapter.client.calls[0][0].endswith("/v1/model-capabilities"))
        # Vision was discovered even though the window came from configuration.
        self.assertTrue(
            resolve_input_capability("hli-api", MODEL,
                                     config={"base_url": ENDPOINT_A}).supports("image")
        )
        # Efforts were narrowed for this model.
        self.assertEqual(
            get_available_efforts("hli-api", MODEL, provider=True),
            ["off", "low", "high", "xhigh"],
        )
        # The explicit window was not overwritten by discovery.
        self.assertNotIn(f"{ENDPOINT_A}|{MODEL}", HASHI_MODEL_CAPACITY_PROFILES)

    # -- P2: real envelope, defaults preserved --------------------------
    def test_the_real_envelope_drives_both_capabilities(self) -> None:
        self._observed(ENDPOINT_A, compute_row(efforts=["off", "low", "high", "xhigh"]))

        self.assertTrue(
            resolve_input_capability("hli-api", MODEL,
                                     config={"base_url": ENDPOINT_A}).supports("image")
        )
        self.assertEqual(
            get_available_efforts("hli-api", MODEL, provider=True),
            ["off", "low", "high", "xhigh"],
        )
        profile = HASHI_MODEL_CAPACITY_PROFILES[f"{ENDPOINT_A}|{MODEL}"]
        self.assertEqual(profile["context_window_tokens"], 131072)

    def test_a_row_without_efforts_keeps_the_default_ladder(self) -> None:
        default = get_available_efforts("hli-api", MODEL, provider=True)
        self.assertTrue(default)

        self._observed(ENDPOINT_A, compute_row(efforts=None))

        self.assertEqual(get_available_efforts("hli-api", MODEL, provider=True), default)
        self.assertEqual(runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS, {})

    def test_a_row_without_modalities_records_nothing(self) -> None:
        self._observed(ENDPOINT_A, compute_row(image=None))

        self.assertEqual(multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES, {})
        self.assertFalse(
            resolve_input_capability("hli-api", MODEL,
                                     config={"base_url": ENDPOINT_A}).supports("image")
        )


if __name__ == "__main__":
    unittest.main()
