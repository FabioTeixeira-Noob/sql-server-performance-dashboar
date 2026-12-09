"""Teste de fumo: executa app.py e as 8 páginas com Streamlit/Plotly/pyodbc simulados.

Garante que imports, nomes de funções, colunas das consultas e chamadas entre
módulos são compatíveis. Não valida o aspeto visual nem o SQL contra um servidor real.
"""
import glob
import os
import runpy
import tempfile
import time
import unittest

import numpy as np
import pandas as pd

from tests import helpers


def synthetic_frames(now):
    import queries as q
    import queries_advanced as qa
    import collector

    start = pd.Timestamp("2026-12-01")
    overview = [
        pd.DataFrame([dict(server_name="SRV01", product_version="16.0", edition="Enterprise", sqlserver_start_time=start)]),
        pd.DataFrame([dict(sql_memory_mb=8000.5, committed_memory_mb=9000.0, process_physical_memory_low=0, process_virtual_memory_low=0)]),
        pd.DataFrame([dict(user_sessions=40, sleeping_sessions=30)]),
        pd.DataFrame([dict(active_requests=5, blocked_requests=1, active_cpu_ms=300)]),
        pd.DataFrame([dict(name="Vendas", state_desc="ONLINE", recovery_model_desc="FULL", compatibility_level=160)]),
        pd.DataFrame([dict(sql_process_cpu_percent=35, system_idle_percent=60)]),
    ]
    live = pd.DataFrame([dict(session_id=55, login_name="a", host_name="h", program_name="p", database_name="Vendas",
                              status="running", command="SELECT", cpu_ms=120, elapsed_ms=900, logical_reads=5000,
                              physical_reads=10, writes=0, wait_type=None, wait_ms=0, wait_resource=None,
                              blocking_session_id=0, statement_text="SELECT 1")])
    cached = pd.DataFrame([dict(execution_count=10, total_cpu_ms=1000.0, avg_cpu_ms=100.0, total_elapsed_ms=2000.0,
                                avg_elapsed_ms=200.0, total_logical_reads=100, avg_logical_reads=10,
                                database_name="Vendas", statement_text="SELECT 2")])
    blocking = pd.DataFrame([dict(session_id=60, blocking_session_id=55, database_name="Vendas", status="suspended",
                                  wait_type="LCK_M_X", wait_ms=5000, wait_resource="KEY", login_name="a",
                                  host_name="h", program_name="p", batch_text="UPDATE")])
    deadlocks = pd.DataFrame([dict(event_time=now, deadlock_xml="<deadlock/>")])
    io = pd.DataFrame([dict(database_name="Vendas", logical_file_name="v_data", file_type="ROWS", physical_name="C:\\v.mdf",
                            num_of_reads=1000, num_of_writes=500, avg_read_latency_ms=4.5, avg_write_latency_ms=2.0,
                            size_on_disk_mb=1024.0)])
    files = pd.DataFrame([dict(database_name="Vendas", logical_file_name="v_data", file_type="ROWS", physical_name="C:\\v.mdf",
                               allocated_size_mb=1024.0, max_size_mb="UNLIMITED", growth=128, is_percent_growth=0)])
    waits = pd.DataFrame([dict(wait_type="PAGEIOLATCH_SH", waiting_tasks_count=100, wait_time_ms=5000,
                               signal_wait_time_ms=100, resource_wait_time_ms=4900, pct_of_captured_waits=40.0),
                          dict(wait_type="CXPACKET", waiting_tasks_count=50, wait_time_ms=2000,
                               signal_wait_time_ms=50, resource_wait_time_ms=1950, pct_of_captured_waits=16.0)])
    plan = pd.DataFrame([dict(query_plan=helpers.PLAN_XML)])
    snapshot = pd.DataFrame([dict(
        sql_cpu=40, system_idle=55, sql_memory_mb=8000.0, user_sessions=50, sleeping_sessions=40, active_requests=4,
        blocked_requests=0, max_block_wait_ms=0, max_request_elapsed_ms=1500, page_life_expectancy=3000,
        memory_grants_pending=0, batch_requests=int(time.time()) * 10, deadlocks=0, log_used_pct_max=12,
        io_reads=int(time.time()) * 5, io_writes=int(time.time()) * 2, read_stall_ms=int(time.time()) * 20,
        write_stall_ms=int(time.time()) * 4, data_mb=10000.0, log_mb=2000.0, sqlserver_start_time=start)])
    service = pd.DataFrame([dict(servicename="SQL Server Agent (MSSQLSERVER)", status_desc="Running",
                                 startup_type_desc="Automatic", last_startup_time=start)])
    step_failures = pd.DataFrame([dict(job_name="ETL_Noite", step_id=2, step_name="Carga", run_date=20261209,
                                       run_time=20000, sql_message_id=0, sql_severity=0, message="Erro")])

    return {
        q.OVERVIEW: overview, q.ACTIVE_QUERIES: [live], q.TOP_CACHED_QUERIES: [cached], q.BLOCKING: [blocking],
        q.DEADLOCKS: [deadlocks], q.IO_STATS: [io], q.DATABASE_FILES: [files], q.WAIT_STATS: [waits],
        qa.ADVISOR_TOP_QUERIES: [helpers.make_query_rows()], qa.ADVISOR_PLAN_XML: [plan],
        qa.ADVISOR_MISSING_INDEXES: [helpers.make_missing_indexes()], qa.ADVISOR_MEMORY_GRANTS: [helpers.make_grants()],
        qa.ADVISOR_PLAN_CACHE_HEALTH: [helpers.make_cache_health()],
        qa.AGENT_JOBS: [helpers.make_jobs(now)], qa.AGENT_ACTIVITY: [helpers.make_job_activity(now)],
        qa.AGENT_HISTORY: [helpers.make_job_history(now)], qa.AGENT_STEP_FAILURES: [step_failures],
        qa.AGENT_SERVICE: [service], collector.SNAPSHOT_SQL: [snapshot],
    }


class PagesSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        helpers.purge_project_modules()
        secrets = {"servers": {"S1": {"name": "Teste", "server": "localhost", "database": "master",
                                      "driver": "ODBC Driver 18 for SQL Server"}},
                   "history": {"sample_interval_seconds": 60, "retention_days": 14,
                               "background_collector": False}}
        helpers.install_fakes(secrets, force=True)
        import sys
        sys.modules["streamlit"].secrets = secrets  # load_servers lê st.secrets

        import connections
        import dashboard_utils
        import history_store as hs

        cls.tmp = tempfile.mkdtemp()
        hs.configure(os.path.join(cls.tmp, "h.db"))

        # histórico sintético que termina "agora", com anomalias no fim
        n = 240
        hist = helpers.make_metric_history(n=n, start=(pd.Timestamp.now() - pd.Timedelta(minutes=n)).floor("min"))
        key = hs.server_key(secrets["servers"]["S1"])
        for ts, group in hist.groupby("ts"):
            hs.save_metrics(key, int(ts.timestamp()), dict(zip(group["metric"], group["value"])))

        cls.now = pd.Timestamp.now().floor("s")
        cls.frames = synthetic_frames(cls.now)
        cls.sql_seen = []

        def fake_run(cfg, sql, params=None):
            cls.sql_seen.append(sql)
            if sql not in cls.frames:
                raise AssertionError(f"SQL sem dados sintéticos: {sql[:80]!r}")
            return [f.copy() for f in cls.frames[sql]]

        connections.run_query_sets = fake_run
        dashboard_utils.run_query_sets = fake_run

    def run_script(self, path):
        runpy.run_path(os.path.join(helpers.ROOT, path), run_name="__main__")

    def test_home_page(self):
        self.run_script("app.py")

    def test_existing_pages_still_work(self):
        pages = sorted(glob.glob(os.path.join(helpers.ROOT, "pages", "[1-5]_*.py")))
        self.assertEqual(len(pages), 5)
        for page in pages:
            with self.subTest(page=os.path.basename(page)):
                runpy.run_path(page, run_name="__main__")

    def tearDown(self):
        helpers.FakeStreamlit.overrides = {}

    def test_performance_advisor_page(self):
        self.run_script("pages/6_Assistente_de_Performance.py")
        import queries_advanced as qa
        self.assertIn(qa.ADVISOR_PLAN_XML, self.sql_seen)  # análise automática de planos

    def test_performance_advisor_all_paths(self):
        for metric in ("CPU", "Duração", "Logical reads", "Memória (grant)"):
            with self.subTest(metric=metric):
                helpers.FakeStreamlit.overrides = {"adv_plan_load": True, "adv_top_metric": metric}
                self.run_script("pages/6_Assistente_de_Performance.py")
        helpers.FakeStreamlit.overrides = {"adv_auto_plans": 0, "adv_exclude_monitoring": False}
        self.run_script("pages/6_Assistente_de_Performance.py")

    def test_agent_jobs_page(self):
        self.run_script("pages/7_SQL_Agent_Jobs.py")

    def test_agent_jobs_all_paths(self):
        for job in ("ETL_Noite", "Backup_Log", "Reindex"):
            with self.subTest(job=job):
                helpers.FakeStreamlit.overrides = {"agent_hist_job": job, "agent_days": 3, "agent_z": 2.0}
                self.run_script("pages/7_SQL_Agent_Jobs.py")

    def test_anomaly_page(self):
        self.run_script("pages/8_Deteccao_de_Anomalias.py")

    def test_anomaly_all_paths(self):
        import anomaly
        for period in ("Última hora", "Últimos 7 dias"):
            with self.subTest(period=period):
                helpers.FakeStreamlit.overrides = {
                    "anom_period": period, "anom_groups": list(anomaly.GROUPS), "anom_z": 2.0, "anom_window": 10,
                }
                self.run_script("pages/8_Deteccao_de_Anomalias.py")

    def test_every_page_file_is_covered(self):
        names = sorted(os.path.basename(p) for p in glob.glob(os.path.join(helpers.ROOT, "pages", "*.py")))
        self.assertEqual([n.split("_")[0] for n in names], ["1", "2", "3", "4", "5", "6", "7", "8"])


if __name__ == "__main__":
    unittest.main()
