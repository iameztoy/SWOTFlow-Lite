"""Run progress is observational and scoped to the selected endpoint."""
import unittest
from unittest.mock import patch

from swotflow_lite.progress_data import BatchProgress


class BatchProgressTests(unittest.TestCase):
    def test_credit_is_unique_and_eta_excludes_restored_work(self):
        batches = [
            dict(id="old", groups=8),
            dict(id="fresh", groups=2, tile="UTM35N", start="2026-01-01", end="2026-01-03"),
            dict(id="pending", groups=4),
        ]
        updates = []
        meter = BatchProgress(batches, True, updates.append)
        meter.verified({"old"})
        self.assertEqual((updates[-1].done, updates[-1].total, updates[-1].remaining), (8, 14, None))
        with patch("swotflow_lite.progress_data.time.monotonic", side_effect=[100, 160]):
            meter.starting(batches[1], 2, True)
            self.assertIsNone(updates[-1].remaining)
            self.assertIn("2/3", updates[-1].detail)
            meter.verified({"old", "fresh"})
        meter.complete(batches[1])
        self.assertEqual((updates[-1].done, updates[-1].remaining), (10, 120))
        meter.verified({"fresh"})
        self.assertEqual(updates[-1].done, 2)

    def test_resumed_or_empty_batch_does_not_supply_an_eta(self):
        updates = []
        BatchProgress([], False, updates.append).display()
        self.assertEqual((updates[-1].done, updates[-1].total), (0, 0))
        batch = dict(id="resume", groups=3, tile="UTM35S", start="2026-01-01", end="2026-01-02")
        meter = BatchProgress([batch, dict(id="other", groups=1)], False, updates.append)
        meter.starting(batch, 1, False)
        meter.complete(batch)
        self.assertEqual((updates[-1].done, updates[-1].total, updates[-1].remaining), (3, 4, None))
        self.assertIn("prepared", updates[-1].label)
