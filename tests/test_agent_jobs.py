import unittest

import numpy as np
import pandas as pd

from tests import helpers
import agent_jobs as aj


class AgentJobsTests(unittest.TestCase):
    def setUp(self):
        self.now = pd.Timestamp("2026-12-09 12:00:00")
        self.jobs = helpers.make_jobs(self.now)
        self.history = aj.prepare_history(helpers.make_job_history(self.now))
        self.activity = aj.prepare_activity(helpers.make_job_activity(self.now))
        self.summary, self.alerts, self.server_now = aj.analyze_jobs(self.jobs, self.activity, self.history)
        self.by_name = {r["Job"]: r for _, r in self.summary.iterrows()}

    def test_msdb_conversions(self):
        self.assertEqual(aj.parse_agent_datetime(20261209, 93005), pd.Timestamp("2026-12-09 09:30:05"))
        self.assertEqual(aj.parse_agent_datetime(20261209, 5), pd.Timestamp("2026-12-09 00:00:05"))
        self.assertTrue(pd.isna(aj.parse_agent_datetime(0, 0)))
        self.assertTrue(pd.isna(aj.parse_agent_datetime(None, 1)))
        self.assertEqual(aj.duration_to_seconds(13045), 1 * 3600 + 30 * 60 + 45)
        self.assertEqual(aj.duration_to_seconds(75), 75)
        self.assertEqual(aj.format_duration(3725), "1h 02m 05s")
        self.assertEqual(aj.format_duration(float("nan")), "—")

    def test_states(self):
        self.assertEqual(self.by_name["Reindex"]["Estado"], "Em execução")
        self.assertEqual(self.by_name["ETL_Noite"]["Estado"], "Falha")
        self.assertEqual(self.by_name["Backup_Log"]["Estado"], "Sucesso")
        self.assertEqual(self.by_name["Limpeza"]["Estado"], "Desabilitado")

    def test_consecutive_failures(self):
        self.assertEqual(self.by_name["ETL_Noite"]["Falhas consecutivas"], 3)
        self.assertEqual(self.by_name["Backup_Log"]["Falhas consecutivas"], 0)
        self.assertEqual(aj.consecutive_failures([0, 0, 1, 0]), 2)
        self.assertEqual(aj.consecutive_failures([1, 0, 0]), 0)

    def test_alerts(self):
        titles = {(a["job"], a["title"]): a["severity"] for a in self.alerts}
        self.assertEqual(titles[("ETL_Noite", "3 falhas consecutivas")], "Crítica")
        self.assertEqual(titles[("Backup_Log", "Última execução com duração anormal")], "Média")
        self.assertEqual(titles[("Backup_Log", "Execução agendada em atraso")], "Alta")
        order = [aj.SEVERITY_ORDER[a["severity"]] for a in self.alerts]
        self.assertEqual(order, sorted(order))
        for alert in self.alerts:
            self.assertTrue(alert["evidence"] and alert["recommendation"])

    def test_abnormal_duration_flags(self):
        self.assertTrue(self.by_name["Backup_Log"]["Duração anormal"])
        self.assertFalse(self.by_name["ETL_Noite"]["Duração anormal"])

    def test_running_job_abnormal(self):
        activity = helpers.make_job_activity(self.now)
        activity.loc[0, "start_execution_date"] = self.now - pd.Timedelta(hours=10)  # Reindex ~120 s normalmente
        summary, alerts, _ = aj.analyze_jobs(self.jobs, activity, self.history)
        match = [a for a in alerts if a["job"] == "Reindex"]
        self.assertTrue(match)
        self.assertEqual(match[0]["severity"], "Alta")
        self.assertIn("há muito mais tempo", match[0]["title"])

    def test_duration_baseline_rules(self):
        baseline = aj.duration_baseline([60, 62, 58, 61, 59])
        self.assertEqual(aj.duration_is_abnormal(600, baseline), (True, aj.duration_is_abnormal(600, baseline)[1]))
        self.assertFalse(aj.duration_is_abnormal(65, baseline)[0])
        self.assertFalse(aj.duration_is_abnormal(600, aj.duration_baseline([60, 61]))[0])  # poucas amostras

    def test_stats_and_recommendations(self):
        stats = aj.global_stats(self.summary)
        self.assertEqual(stats["total"], 4)
        self.assertEqual(stats["running"], 1)
        self.assertEqual(stats["disabled"], 1)
        self.assertEqual(stats["consecutive"], 1)
        self.assertEqual(stats["abnormal"], 1)
        recs = aj.dba_recommendations(self.summary, self.alerts)
        self.assertTrue(any(sev == "Crítica" and "ETL_Noite" in text for sev, text in recs))

    def test_agent_service_stopped_is_critical(self):
        service = pd.DataFrame([{"servicename": "SQL Server Agent (MSSQLSERVER)", "status_desc": "Stopped"}])
        recs = aj.dba_recommendations(self.summary, self.alerts, service)
        self.assertEqual(recs[0][0], "Crítica")

    def test_empty_inputs(self):
        summary, alerts, _ = aj.analyze_jobs(pd.DataFrame(), pd.DataFrame(), pd.DataFrame())
        self.assertTrue(summary.empty)
        self.assertEqual(aj.global_stats(summary)["total"], 0)
        no_hist, _, _ = aj.analyze_jobs(self.jobs, None, pd.DataFrame())
        self.assertEqual(no_hist.loc[no_hist["Job"] == "Backup_Log", "Estado"].iloc[0], "Nunca executado")

    def test_daily_counts(self):
        daily = aj.daily_status_counts(self.history)
        self.assertEqual(daily["execucoes"].sum(), len(self.history))


if __name__ == "__main__":
    unittest.main()
