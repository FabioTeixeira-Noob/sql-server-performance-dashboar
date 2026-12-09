import os
import tempfile
import time
import unittest

from tests import helpers  # noqa: F401
import collector
import history_store as hs


class StoreAndCollectorTests(unittest.TestCase):
    def setUp(self):
        helpers.install_fakes()
        self.tmp = tempfile.mkdtemp()
        hs.configure(os.path.join(self.tmp, "h.db"))
        self.row = dict(
            sql_cpu=40, sql_memory_mb=1000.0, page_life_expectancy=500, memory_grants_pending=0, user_sessions=20,
            sleeping_sessions=5, active_requests=3, blocked_requests=0, max_block_wait_ms=0, max_request_elapsed_ms=2000,
            batch_requests=1000, deadlocks=1, log_used_pct_max=10, io_reads=1000, io_writes=500, read_stall_ms=5000,
            write_stall_ms=1000, data_mb=1000.0, log_mb=200.0, sqlserver_start_time="2026-12-01",
        )

    def test_first_sample_has_no_rates(self):
        metrics, counters, stamp = collector.derive_metrics(self.row, {}, 1000)
        self.assertNotIn("batch_requests_per_sec", metrics)
        self.assertEqual(metrics["cpu_pct"], 40)
        self.assertEqual(metrics["max_request_elapsed_s"], 2.0)
        self.assertEqual(counters["batch_requests"], 1000)

    def test_deltas_between_samples(self):
        _, counters, stamp = collector.derive_metrics(self.row, {}, 1000)
        prev = {k: (1000, v, stamp) for k, v in counters.items()}
        row2 = dict(self.row, batch_requests=1600, io_reads=1300, io_writes=700, read_stall_ms=8000,
                    write_stall_ms=2000, deadlocks=3)
        m, _, _ = collector.derive_metrics(row2, prev, 1060)
        self.assertAlmostEqual(m["batch_requests_per_sec"], 10.0)
        self.assertAlmostEqual(m["io_ops_per_sec"], 500 / 60)
        self.assertAlmostEqual(m["read_latency_ms"], 3000 / 300)
        self.assertAlmostEqual(m["write_latency_ms"], 1000 / 200)
        self.assertEqual(m["deadlocks_delta"], 2)

    def test_restart_discards_deltas(self):
        _, counters, stamp = collector.derive_metrics(self.row, {}, 1000)
        prev = {k: (1000, v, stamp) for k, v in counters.items()}
        restarted = dict(self.row, sqlserver_start_time="2026-12-08", batch_requests=10, io_reads=5)
        m, _, _ = collector.derive_metrics(restarted, prev, 1060)
        self.assertNotIn("batch_requests_per_sec", m)
        self.assertNotIn("read_latency_ms", m)

    def test_counter_reset_without_restart_is_ignored(self):
        _, counters, stamp = collector.derive_metrics(self.row, {}, 1000)
        prev = {k: (1000, v, stamp) for k, v in counters.items()}
        m, _, _ = collector.derive_metrics(dict(self.row, batch_requests=5), prev, 1060)
        self.assertNotIn("batch_requests_per_sec", m)

    def test_store_roundtrip_and_purge(self):
        key = hs.server_key({"name": "A", "server": "srv"})
        now = int(time.time())
        hs.save_metrics(key, now - 100, {"cpu_pct": 10, "x": None, "y": float("nan")})
        hs.save_metrics(key, now, {"cpu_pct": 20})
        hs.save_metrics(key, now - 40 * 86400, {"cpu_pct": 99})
        df = hs.load_history(key)
        self.assertEqual(set(df["metric"]), {"cpu_pct"})
        self.assertEqual(len(df), 3)
        self.assertEqual(hs.purge(14), 1)
        self.assertEqual(hs.sample_stats(key)["samples"], 2)
        recent = hs.load_history(key, since_seconds=50)
        self.assertEqual(len(recent), 1)
        hs.clear_server(key)
        self.assertEqual(hs.sample_stats(key)["samples"], 0)

    def test_collect_snapshot_and_dedup(self):
        import pandas as pd
        import connections

        calls = []

        def fake_run(cfg, sql, params=None):
            calls.append(sql)
            return [pd.DataFrame([self.row])]

        original = connections.run_query_sets
        connections.run_query_sets = fake_run
        try:
            cfg = {"name": "T", "server": "localhost"}
            first = collector.collect_if_due(cfg, 60)
            second = collector.collect_if_due(cfg, 60)  # demasiado cedo
        finally:
            connections.run_query_sets = original
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(len(calls), 1)
        self.assertEqual(hs.sample_stats(hs.server_key(cfg))["samples"], 1)

    def test_background_collector_isolates_failures(self):
        import pandas as pd
        import connections

        def fake_run(cfg, sql, params=None):
            if cfg["server"] == "bad":
                raise RuntimeError("sem ligação")
            return [pd.DataFrame([self.row])]

        original = connections.run_query_sets
        connections.run_query_sets = fake_run
        servers = {"ok": {"name": "ok", "server": "good"}, "ko": {"name": "ko", "server": "bad"}}
        try:
            worker = collector.BackgroundCollector(60, 14, servers_loader=lambda: servers)
            worker.run_once()
        finally:
            connections.run_query_sets = original
        self.assertEqual(hs.sample_stats(hs.server_key(servers["ok"]))["samples"], 1)
        self.assertEqual(hs.sample_stats(hs.server_key(servers["ko"]))["samples"], 0)
        self.assertIn("ko", worker.last_error)


if __name__ == "__main__":
    unittest.main()
