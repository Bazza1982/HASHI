"""The HLI default endpoint is an endpoint, not "unknown".

A row that names no URL still connects to the adapter default
(``127.0.0.1:19446``). Vision and effort lookups used to treat that row as
"endpoint unknown", so they borrowed another endpoint's record for the same
model name - or fell back to the six-step default ladder right after probing
the local default.
"""

import unittest

from adapters.hli_api import DEFAULT_HLI_URL
from orchestrator.endpoint_identity import (
    DEFAULT_CHAT_COMPLETIONS_URLS,
    endpoint_scope,
    scope_from_config,
)
from orchestrator.multimodal_contract import (
    HASHI_DYNAMIC_INPUT_CAPABILITIES,
    record_discovered_input_capability,
    resolve_input_capability,
)
from orchestrator.runtime_effort_options import (
    HASHI_DISCOVERED_MODEL_EFFORTS,
    get_available_efforts,
    record_discovered_model_efforts,
)

MODEL = "qwen4-35b-a3b-ud-q6-k-xl"
LOCAL = endpoint_scope(DEFAULT_HLI_URL)
REMOTE = "https://compute.remote.test/hashi-b/v1/chat/completions"
LOCAL_LADDER = ("off", "low", "high", "xhigh")
REMOTE_LADDER = ("off", "low", "medium", "high", "xhigh", "max")


class DefaultEndpointScope(unittest.TestCase):
    def setUp(self):
        self._caps = dict(HASHI_DYNAMIC_INPUT_CAPABILITIES)
        self._efforts = dict(HASHI_DISCOVERED_MODEL_EFFORTS)
        HASHI_DYNAMIC_INPUT_CAPABILITIES.clear()
        HASHI_DISCOVERED_MODEL_EFFORTS.clear()

    def tearDown(self):
        HASHI_DYNAMIC_INPUT_CAPABILITIES.clear()
        HASHI_DYNAMIC_INPUT_CAPABILITIES.update(self._caps)
        HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        HASHI_DISCOVERED_MODEL_EFFORTS.update(self._efforts)

    def test_a_row_without_a_url_names_the_adapter_default(self):
        self.assertTrue(LOCAL.endswith("127.0.0.1:19446/v1/chat/completions"))
        self.assertEqual(
            DEFAULT_CHAT_COMPLETIONS_URLS["hli-api"], DEFAULT_HLI_URL
        )
        self.assertEqual(scope_from_config({}, engine="hli-api"), LOCAL)
        self.assertEqual(scope_from_config({"extra": {}}, engine="hli-api"), LOCAL)

    def test_no_other_engine_gains_an_invented_default(self):
        self.assertEqual(scope_from_config({}, engine="openrouter-api"), "")
        self.assertEqual(scope_from_config(None, engine="hli-api"), "")

    def test_an_explicit_url_still_wins_over_the_default(self):
        scope = scope_from_config({"hli_url": REMOTE}, engine="hli-api")
        self.assertEqual(scope, endpoint_scope(REMOTE))

    def test_efforts_come_from_the_probed_default_not_a_remote_row(self):
        record_discovered_model_efforts(
            "hli-api", MODEL, list(LOCAL_LADDER), endpoint=DEFAULT_HLI_URL
        )
        record_discovered_model_efforts(
            "hli-api", MODEL, list(REMOTE_LADDER), endpoint=REMOTE
        )
        self.assertEqual(
            get_available_efforts(
                "hli-api", MODEL, allowed_backends=[{"engine": "hli-api", "extra": {}}]
            ),
            list(LOCAL_LADDER),
        )

    def test_vision_comes_from_the_probed_default_not_a_remote_row(self):
        record_discovered_input_capability(
            "hli-api",
            MODEL,
            endpoint=DEFAULT_HLI_URL,
            input_modalities=("text", "image"),
            input_transports={"image": ("data_url",)},
        )
        record_discovered_input_capability(
            "hli-api", MODEL, endpoint=REMOTE, input_modalities=("text",)
        )
        capability = resolve_input_capability("hli-api", MODEL, config={})
        self.assertTrue(capability.supports("image"))

    def test_a_remote_only_record_is_not_borrowed_by_the_default_endpoint(self):
        record_discovered_input_capability(
            "hli-api",
            MODEL,
            endpoint=REMOTE,
            input_modalities=("text", "image"),
            input_transports={"image": ("data_url",)},
        )
        self.assertFalse(
            resolve_input_capability("hli-api", MODEL, config={}).supports("image")
        )
        self.assertTrue(
            resolve_input_capability(
                "hli-api", MODEL, config={"hli_url": REMOTE}
            ).supports("image")
        )

    def test_an_empty_extra_does_not_shadow_the_rows_own_url(self):
        # ``agents.json`` rows often carry ``extra: {}`` next to a top-level
        # ``hli_url``. An empty mapping must not answer "the default endpoint"
        # and short-circuit the URL the row really connects to.
        record_discovered_model_efforts(
            "hli-api", MODEL, list(REMOTE_LADDER), endpoint=REMOTE
        )
        row = {"engine": "hli-api", "extra": {}, "hli_url": REMOTE}
        self.assertEqual(
            scope_from_config(row, engine="hli-api"), endpoint_scope(REMOTE)
        )
        self.assertEqual(
            get_available_efforts("hli-api", MODEL, allowed_backends=[row]),
            list(REMOTE_LADDER),
        )

if __name__ == "__main__":
    unittest.main()
