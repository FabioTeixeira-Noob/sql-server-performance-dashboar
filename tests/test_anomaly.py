import unittest

import numpy as np
import pandas as pd

from tests import helpers  # noqa: F401  (ajusta sys.path)
import anomaly as an


class AnomalyTests(unittest.TestCase):
    def setUp(self):
        self.history = helpers.make_metric_history(spike=True)

    def test_detects_injected_anomalies(self):
        res = an.detect_anomalies(self.history, window=30, z_threshold=3.0, min_samples=12)
        eps = res["episodes"]
        active = eps[eps["Estado"] == "Ativa"]
        metrics = set(active["metric"])
        for expected in ("cpu_pct", "page_life_expectancy", "blocked_requests", "read_latency_ms"):
            self.assertIn(expected, metrics, f"{expected} deveria estar anómala")
        cpu = active[active["metric"] == "cpu_pct"].iloc[0]
        self.assertIn(cpu["Severidade"], ("Crítica", "Alta"))
        self.assertGreaterEqual(cpu["Z-score"], 3.0)
        self.assertIn("Z-score", cpu["Evidência"])
        self.assertTrue(cpu["Recomendações"].startswith("•"))

    def test_growth_spike_is_resolved_episode(self):
        res = an.detect_anomalies(self.history)
        eps = res["episodes"]
        growth = eps[eps["metric"] == "data_size_mb"]
        self.assertEqual(len(growth), 1)
        self.assertEqual(growth.iloc[0]["Estado"], "Resolvida")

    def test_no_false_positives_on_stable_data(self):
        res = an.detect_anomalies(helpers.make_metric_history(spike=False))
        self.assertTrue(res["episodes"].empty, res["episodes"][["Métrica", "Z-score"]])

    def test_insufficient_history_is_reported(self):
        short = self.history[self.history["ts"] < self.history["ts"].min() + pd.Timedelta(minutes=6)]
        res = an.detect_anomalies(short, min_samples=12)
        self.assertEqual(res["frames"], {})
        self.assertTrue(res["insufficient"])

    def test_regime_change_is_adopted(self):
        """Uma subida permanente deixa de ser anómala depois de uma janela completa."""
        values = pd.Series(np.r_[np.full(60, 20.0) + np.random.default_rng(0).normal(0, 1, 60), np.full(120, 80.0)])
        values.index = pd.date_range("2026-12-01", periods=len(values), freq="min")
        frame = an.compute_bands(values, an.METRICS["cpu_pct"], window=30, z_threshold=3.0, min_periods=10)
        self.assertEqual(frame["flag"].iloc[60], 2)
        self.assertEqual(frame["flag"].iloc[-1], 0)

    def test_classify_levels(self):
        self.assertEqual(an.classify(5.5, 1, 3.0), "Crítica")
        self.assertEqual(an.classify(4.2, 1, 3.0), "Alta")
        self.assertEqual(an.classify(3.1, 1, 3.0), "Média")
        self.assertEqual(an.classify(3.1, 6, 3.0), "Alta")  # persistência escala

    def test_direction_down_only_flags_drops(self):
        mdef = an.METRICS["page_life_expectancy"]
        series = pd.Series(np.r_[np.full(40, 3000.0), [6000.0, 400.0]],
                           index=pd.date_range("2026-12-01", periods=42, freq="min"))
        frame = an.compute_bands(series, mdef, window=30, z_threshold=3.0, min_periods=10)
        self.assertEqual(frame["flag"].iloc[-2], 0)  # subida não é anomalia para PLE
        self.assertEqual(frame["flag"].iloc[-1], 2)

    def test_compare_with_history(self):
        table = an.compare_with_history(self.history)
        self.assertFalse(table.empty)
        row = table[table["Métrica"].str.contains("CPU")].iloc[0]
        self.assertGreater(row["Atual"], row["Média 24h"])
        self.assertGreater(row["Variação vs 24h (%)"], 50)

    def test_all_metrics_have_recommendations(self):
        for mdef in an.METRICS.values():
            self.assertTrue(mdef.recommendations, mdef.key)
            self.assertIn(mdef.group, an.GROUPS)


if __name__ == "__main__":
    unittest.main()
