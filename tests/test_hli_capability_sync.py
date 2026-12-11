"""Auto-sync of Compute `/v1/model-capabilities` into HASHI capability decisions."""

from __future__ import annotations

import unittest

from adapters.hli_api import HLIAdapter
from orchestrator import multimodal_contract
from orchestrator import runtime_effort_options
from orchestrator.endpoint_identity import endpoint_scope
from orchestrator.multimodal_contract import resolve_input_capability
from orchestrator.runtime_effort_options import get_available_efforts

MODEL = "qwen4-35b-a3b-ud-q6-k-xl"

# The shape Hashi Compute really reports for a model with mmproj loaded.
COMPUTE_ROW = {
    "id": MODEL,
    "modalities": {"input": {"image": "supported", "text": "supported"}},
    "capabilities": ["completion", "thinking", "tools", "vision"],
    "reasoning_efforts": ["off", "low", "high", "xhigh"],
}

DEFAULT_EFFORTS = ["off", "medium", "max"]  # stands in for the 6-level ladder


class CapabilitySyncTest(unittest.TestCase):
    def setUp(self) -> None:
        multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES.clear()
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()

    def _adapter(self):
        # The helper only needs itself; bypass __init__ (no network, no config).
        adapter = object.__new__(HLIAdapter)
        # A real instance always carries its endpoint; records are scoped by it.
        adapter._endpoint = "http://127.0.0.1:8080/v1/chat/completions"
        return adapter

    # -- vision ---------------------------------------------------------
    def test_image_modality_enables_native_data_url_input(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, COMPUTE_ROW)

        capability = resolve_input_capability("hli-api", MODEL)

        self.assertTrue(capability.supports("image"))
        self.assertEqual(capability.input_transports.get("image"), ("data_url",))
        self.assertEqual(capability.source, "dynamic_hashi_compute")

    def test_an_explicit_declaration_still_wins(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, COMPUTE_ROW)

        capability = resolve_input_capability(
            "hli-api", MODEL, config={"input_modalities": ["text"]}
        )

        self.assertFalse(capability.supports("image"))

    def test_a_node_without_modalities_keeps_failing_closed(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, {"id": MODEL})

        capability = resolve_input_capability("hli-api", MODEL)

        self.assertFalse(capability.supports("image"))
        self.assertEqual(multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES, {})

    def test_an_unsupported_modality_is_recorded_as_a_withdrawal(self) -> None:
        # Contract change from the round-2 review: an endpoint that explicitly
        # withdraws vision must retire its earlier record, so the declaration is
        # persisted with `image: "unsupported"` instead of being ignored.
        row = {"id": MODEL, "modalities": {"input": {"image": "unsupported"}}}

        self._adapter()._record_hli_input_capabilities(MODEL, row)

        entry = multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES[
            ("hli-api", MODEL, endpoint_scope("http://127.0.0.1:8080/v1/chat/completions"))
        ]
        self.assertEqual(entry["modality_status"], {"image": "unsupported"})
        self.assertNotIn("image", entry["input_modalities"])
        self.assertFalse(
            resolve_input_capability(
                "hli-api",
                MODEL,
                config={"base_url": "http://127.0.0.1:8080/v1/chat/completions"},
            ).supports("image")
        )

    # -- reasoning efforts ----------------------------------------------
    def test_model_efforts_narrow_the_ladder(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, COMPUTE_ROW)

        self.assertEqual(
            get_available_efforts("hli-api", MODEL),
            ["off", "low", "high", "xhigh"],
        )

    def test_configured_model_efforts_still_win(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, COMPUTE_ROW)

        efforts = get_available_efforts(
            "hli-api",
            MODEL,
            allowed_backends=[{"engine": "hli-api", "model_efforts": {MODEL: ["low"]}}],
        )

        self.assertEqual(efforts, ["low"])

    def test_a_node_without_efforts_keeps_the_default_ladder(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, {"id": MODEL})

        expected = get_available_efforts("hli-api", "some-other-model")

        self.assertEqual(get_available_efforts("hli-api", MODEL), expected)
        self.assertNotEqual(get_available_efforts("hli-api", MODEL), ["off", "low", "high", "xhigh"])

    def test_recording_is_idempotent(self) -> None:
        adapter = self._adapter()
        adapter._record_hli_input_capabilities(MODEL, COMPUTE_ROW)
        before = dict(runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS)

        adapter._record_hli_input_capabilities(MODEL, COMPUTE_ROW)

        self.assertEqual(dict(runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS), before)

    def test_a_non_mapping_model_row_is_ignored(self) -> None:
        self._adapter()._record_hli_input_capabilities(MODEL, ["not", "a", "row"])

        self.assertEqual(multimodal_contract.HASHI_DYNAMIC_INPUT_CAPABILITIES, {})


if __name__ == "__main__":
    unittest.main()
