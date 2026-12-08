"""A queued L2 report keeps the snippet the administrator authorised."""

import unittest

from orchestrator import supervision_privacy as privacy


class QueuedSnippetTest(unittest.TestCase):
    def test_a_queued_l2_report_keeps_the_authorised_snippet(self):
        kind = sorted(privacy.REPORT_SCHEMAS)[0]
        payload = {"event": "violation", "snippet": "words the owner agreed to share"}
        allowed = privacy.queue_entry(
            "r1", kind, payload, privacy.LEVEL_L2, 1.0, allow_snippet=True
        )
        refused = privacy.queue_entry("r2", kind, payload, privacy.LEVEL_L2, 1.0)
        self.assertIn("snippet", allowed["payload"])
        self.assertNotIn("snippet", refused["payload"])

    def test_l3_never_queues_a_snippet(self):
        kind = sorted(privacy.REPORT_SCHEMAS)[0]
        payload = {"event": "violation", "snippet": "words the owner agreed to share"}
        entry = privacy.queue_entry(
            "r3", kind, payload, privacy.LEVEL_L3, 1.0, allow_snippet=True
        )
        self.assertNotIn("snippet", entry["payload"])


if __name__ == "__main__":
    unittest.main()
