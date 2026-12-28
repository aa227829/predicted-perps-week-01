"""Unit tests for bot.py (stdlib unittest, no network, no API key).

Run: python3 -m unittest discover -s tests -v
Covers: the moving-average signal (including the warm-up None and the
threshold edges), quantity flooring, tag shape and monotonicity, state
round-tripping, and the fill-reconcile logic against a fake client.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot  # noqa: E402


class SignalTests(unittest.TestCase):
    def test_warmup_returns_none(self):
        self.assertIsNone(bot.compute_signal([100.0] * 11))
        self.assertIsNone(bot.compute_signal([]))

    def test_flat_returns_zero(self):
        self.assertEqual(bot.compute_signal([100.0] * 12), 0)

    def test_uptrend_returns_one(self):
        closes = [100.0] * 8 + [101.0, 101.0, 101.0, 101.0]
        self.assertEqual(bot.compute_signal(closes), 1)

    def test_downtrend_returns_minus_one(self):
        closes = [100.0] * 8 + [99.0, 99.0, 99.0, 99.0]
        self.assertEqual(bot.compute_signal(closes), -1)

    def test_small_move_below_threshold_is_zero(self):
        # fast/slow diff is 0.2%, under the 0.4% threshold.
        closes = [100.0] * 8 + [100.3, 100.3, 100.3, 100.3]
        self.assertEqual(bot.compute_signal(closes), 0)

    def test_threshold_edge(self):
        # fast = 100.7, slow = (8*100 + 4*100.7)/12 = 100.2333,
        # diff = 0.466% > 0.4% threshold, so the signal fires.
        closes = [100.0] * 8 + [100.7, 100.7, 100.7, 100.7]
        self.assertEqual(bot.compute_signal(closes), 1)


class QtyTests(unittest.TestCase):
    def test_floor_qty_rounds_down(self):
        self.assertEqual(bot.floor_qty(1.239), "1.23")
        self.assertEqual(bot.floor_qty(1.2), "1.20")
        self.assertEqual(bot.floor_qty(0.009), "0.00")

    def test_floor_qty_exact(self):
        self.assertEqual(bot.floor_qty(2.5), "2.50")


class TagTests(unittest.TestCase):
    def test_tag_shape_and_monotonic(self):
        st = bot.State()
        t1 = bot.next_tag(st, "abcdef12")
        t2 = bot.next_tag(st, "abcdef12")
        self.assertEqual(t1, "mf1.abcdef12.1")
        self.assertEqual(t2, "mf1.abcdef12.2")
        self.assertRegex(t1, r"^mf1\.[0-9a-f]{8}\.\d+$")


class StateTests(unittest.TestCase):
    def test_round_trip(self):
        st = bot.State(tag_seq=7, fills=3, fees_total=1.25,
                       start_equity=100000.0,
                       history={"BTC-PERP.HYPERLIQUID": [1.0, 2.0]},
                       history_ts={"BTC-PERP.HYPERLIQUID": 123.0})
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            store = bot.StateStore(path)
            store.data = st
            store.save()
            back = bot.StateStore(path).data
        self.assertEqual(back.tag_seq, 7)
        self.assertEqual(back.fills, 3)
        self.assertAlmostEqual(back.fees_total, 1.25)
        self.assertEqual(back.history["BTC-PERP.HYPERLIQUID"], [1.0, 2.0])
        self.assertEqual(back.history_ts["BTC-PERP.HYPERLIQUID"], 123.0)

    def test_missing_file_starts_fresh(self):
        with tempfile.TemporaryDirectory() as td:
            back = bot.StateStore(Path(td) / "nope.json").data
        self.assertEqual(back.tag_seq, 0)
        self.assertEqual(back.fills, 0)


class ReconcileTests(unittest.TestCase):
    class FakeClient:
        """First poll: accepted, filled 0. Second poll: filled."""

        def __init__(self):
            self.calls = 0

        def find_order_by_tag(self, tag):
            self.calls += 1
            if self.calls < 2:
                return {"client_order_id": tag, "status": "accepted",
                        "filled_qty": "0", "fees": "0"}
            return {"client_order_id": tag, "status": "filled",
                    "filled_qty": "0.5", "fees": "0.75",
                    "avg_fill_price": "90000"}

    def test_reconcile_waits_for_fill(self):
        client = self.FakeClient()
        order = bot.reconcile_fill(client, "mf1.abcdef12.1", tries=5, delay=0)
        self.assertIsNotNone(order)
        self.assertEqual(order["filled_qty"], "0.5")
        self.assertEqual(client.calls, 2)

    def test_reconcile_returns_none_when_cancelled(self):
        class DeadClient:
            def find_order_by_tag(self, tag):
                return {"client_order_id": tag, "status": "cancelled",
                        "filled_qty": "0", "fees": "0"}
        self.assertIsNone(bot.reconcile_fill(DeadClient(), "mf1.abcdef12.9",
                                             tries=3, delay=0))

    def test_record_fill_counts_fees(self):
        st = bot.State()
        bot.record_fill(st, {"filled_qty": "0.5", "fees": "0.75"})
        self.assertEqual(st.fills, 1)
        self.assertAlmostEqual(st.fees_total, 0.75)
        bot.record_fill(st, {"filled_qty": "0", "fees": "9"})
        self.assertEqual(st.fills, 1)


class ConfigTests(unittest.TestCase):
    def test_defaults_when_no_file(self):
        cfg = bot.Config.load(Path("/nonexistent/config.json"))
        self.assertEqual(cfg.symbols[0], "BTC-PERP.HYPERLIQUID")
        self.assertAlmostEqual(cfg.max_pos_frac, 0.10)

    def test_load_overrides(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.json"
            path.write_text(json.dumps({"max_pos_frac": 0.05,
                                        "symbols": ["ETH-PERP.HYPERLIQUID"]}))
            cfg = bot.Config.load(path)
        self.assertAlmostEqual(cfg.max_pos_frac, 0.05)
        self.assertEqual(cfg.symbols, ["ETH-PERP.HYPERLIQUID"])

    def test_read_commit8_rejects_placeholder_shape(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "commit8.txt").write_text("ZZZZZZZZ\n")
            cfg = bot.Config()
            self.assertEqual(bot.read_commit8(repo, cfg), "00000000")


if __name__ == "__main__":
    unittest.main()
