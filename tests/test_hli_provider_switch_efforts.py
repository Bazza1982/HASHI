"""Round-4 review of PR #396: ladders follow the selected Provider, not its twin.

The reviewer's P1: after HERV3 switched to another ``hli-api`` Provider
(``compute-b``), the ladder lookup matched only engine and model, so it answered
with the first Provider's ladder (``compute-a``).  Two Providers that share one
adapter engine are different Providers; the lookup now resolves the actual
backend configuration of the selected Provider.
"""

import unittest
from collections.abc import Mapping

from orchestrator import runtime_effort_options
from orchestrator.endpoint_identity import endpoint_scope
from orchestrator.runtime_effort_options import get_available_efforts

MODEL = "qwen4-35b-a3b-ud-q6-k-xl"
URL_A = "https://compute-a.lan/v1/chat/completions"
URL_B = "https://compute-b.lan/v1/chat/completions"

LADDER_A = ["off", "low", "high", "xhigh"]
LADDER_B = ["off", "low"]


def provider_row(provider_id: str, url: str, efforts=None) -> Mapping:
    """A HERV3 Provider row: same adapter engine, its own identity and endpoint."""

    return {
        "engine": "hli-api",
        "provider_id": provider_id,
        "hli_url": url,
        "model_efforts": dict(efforts or {}),
    }


class ProviderSwitchEfforts(unittest.TestCase):
    def setUp(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        runtime_effort_options.record_discovered_model_efforts(
            "hli-api", MODEL, LADDER_A, endpoint=URL_A
        )
        runtime_effort_options.record_discovered_model_efforts(
            "hli-api", MODEL, LADDER_B, endpoint=URL_B
        )
        self.rows = [provider_row("compute-a", URL_A), provider_row("compute-b", URL_B)]

    def tearDown(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()

    # -- the reported P1 -------------------------------------------------

    def test_switching_to_provider_b_answers_with_b_ladder(self) -> None:
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=self.rows,
                provider=True,
                provider_id="compute-b",
            ),
            LADDER_B,
        )

    def test_provider_a_still_answers_with_a_ladder(self) -> None:
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=self.rows,
                provider=True,
                provider_id="compute-a",
            ),
            LADDER_A,
        )

    def test_the_endpoint_the_target_serves_wins_without_a_provider_id(self) -> None:
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=self.rows,
                provider=True,
                endpoint=URL_B,
            ),
            LADDER_B,
        )

    def test_a_lookup_that_names_no_provider_never_borrows_the_first_ladder(self) -> None:
        # Two Providers disagree: the first row must not answer for both.
        self.assertNotEqual(
            get_available_efforts(
                "hli-api", MODEL, allowed_backends=self.rows, provider=True
            ),
            LADDER_A,
        )

    # -- pinned ladders follow the same Provider -------------------------

    def test_pinned_ladders_of_two_providers_do_not_collide(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        rows = [
            provider_row("compute-a", URL_A, {MODEL: ["off", "high"]}),
            provider_row("compute-b", URL_B, {MODEL: ["off", "xhigh"]}),
        ]
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=rows,
                provider=True,
                provider_id="compute-b",
            ),
            ["off", "xhigh"],
        )
        self.assertEqual(
            get_available_efforts(
                "hli-api",
                MODEL,
                allowed_backends=rows,
                provider=True,
                provider_id="compute-a",
            ),
            ["off", "high"],
        )

    def test_the_single_provider_case_keeps_answering(self) -> None:
        runtime_effort_options.HASHI_DISCOVERED_MODEL_EFFORTS.clear()
        runtime_effort_options.record_discovered_model_efforts(
            "hli-api", MODEL, LADDER_B, endpoint=URL_B
        )
        self.assertEqual(
            get_available_efforts(
                "hli-api", MODEL, allowed_backends=[provider_row("compute-b", URL_B)], provider=True
            ),
            LADDER_B,
        )

    def test_provider_identity_is_the_scope_the_adapter_recorded(self) -> None:
        # The record lives at the Provider's own endpoint, not at a shared key.
        self.assertEqual(endpoint_scope(URL_B), endpoint_scope(URL_B))
        self.assertNotEqual(endpoint_scope(URL_A), endpoint_scope(URL_B))


if __name__ == "__main__":
    unittest.main()
