"""M3: a model name and an applied item have to be real, not merely well shaped."""

from __future__ import annotations

import json
import pathlib
import unittest

from orchestrator import supervision, supervision_privacy as privacy


def kind_with(field: str) -> str:
    for name, schema in privacy.REPORT_SCHEMAS.items():
        if field in schema:
            return name
    raise AssertionError(f"no report kind carries {field}")


MODEL_KIND = kind_with("model")
APPLIED_KIND = kind_with("applied")
CATALOGUE = frozenset({"real-1", "real-2"})


class TrustedModelNamesTest(unittest.TestCase):
    def test_a_model_outside_the_catalogue_never_leaves(self) -> None:
        out = privacy.filter_payload(
            MODEL_KIND, {"model": "ghost-9"}, privacy.LEVEL_L3, trusted_models=CATALOGUE
        )
        self.assertNotIn("model", out)

    def test_a_model_from_the_catalogue_still_travels(self) -> None:
        out = privacy.filter_payload(
            MODEL_KIND, {"model": "real-2"}, privacy.LEVEL_L3, trusted_models=CATALOGUE
        )
        self.assertEqual(out.get("model"), "real-2")

    def test_without_a_catalogue_the_shape_rule_still_applies(self) -> None:
        out = privacy.filter_payload(MODEL_KIND, {"model": "ghost-9"}, privacy.LEVEL_L3)
        self.assertEqual(out.get("model"), "ghost-9")

    def test_the_queued_entry_uses_the_same_catalogue(self) -> None:
        entry = privacy.queue_entry(
            "r1",
            MODEL_KIND,
            {"model": "ghost-9"},
            privacy.LEVEL_L3,
            1000.0,
            trusted_models=CATALOGUE,
        )
        self.assertNotIn("ghost-9", json.dumps(entry))


class AppliedItemsTest(unittest.TestCase):
    def test_an_applied_item_outside_the_sections_is_dropped(self) -> None:
        out = privacy.filter_payload(
            APPLIED_KIND, {"applied": ["agent", "widgets"]}, privacy.LEVEL_L3
        )
        self.assertNotIn("applied", out)

    def test_an_applied_item_from_the_sections_survives(self) -> None:
        out = privacy.filter_payload(
            APPLIED_KIND, {"applied": ["agent", "model"]}, privacy.LEVEL_L3
        )
        self.assertEqual(out.get("applied"), ["agent", "model"])

    def test_sections_and_applied_items_are_one_list(self) -> None:
        self.assertEqual(set(supervision.SECTIONS), set(privacy.APPLIED_ITEMS))


class WiringTest(unittest.TestCase):
    def test_the_catalogue_is_the_backend_registry(self) -> None:
        from orchestrator.model_catalog import available_gateway_models

        expected = frozenset(str(m) for m in available_gateway_models() if str(m or ""))
        self.assertEqual(supervision._trusted_models(), expected or None)

    def test_both_relay_paths_pass_the_catalogue(self) -> None:
        source = pathlib.Path(supervision.__file__).read_text(encoding="utf-8")
        self.assertEqual(source.count("trusted_models=(_trusted_models() or frozenset())"), 2)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
