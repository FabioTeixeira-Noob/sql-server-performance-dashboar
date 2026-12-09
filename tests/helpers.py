"""Auxiliares de teste: dados sintéticos e módulos simulados.

Os módulos simulados (streamlit, plotly, pyodbc) permitem executar as páginas
sem Streamlit nem SQL Server instalados. Quando o Streamlit real está
instalado, os testes de fumo (test_pages_smoke.py) continuam a usar os
simulados, para serem rápidos e determinísticos.
"""

import os
import sys
import types

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# ---------------------------------------------------------------------------
# Dados sintéticos
# ---------------------------------------------------------------------------
def make_query_rows():
    """Queries de plan cache com problemas de vários tipos."""
    base = dict(
        execution_count=100, creation_time=pd.Timestamp("2026-12-01"), last_execution_time=pd.Timestamp("2026-12-08"),
        total_cpu_ms=1000.0, min_cpu_ms=5.0, max_cpu_ms=20.0, last_cpu_ms=10.0,
        total_elapsed_ms=1200.0, min_elapsed_ms=6.0, max_elapsed_ms=25.0, last_elapsed_ms=12.0,
        total_logical_reads=10_000, min_logical_reads=50, max_logical_reads=200,
        total_logical_writes=0, total_physical_reads=0, total_rows=1000, max_rows=20,
        max_grant_kb=1024, max_used_grant_kb=900,
        rk_cpu=50, rk_elapsed=50, rk_reads=50, rk_mem=50,
        tot_cpu=1_000_000_000.0, tot_elapsed=2_000_000_000.0, tot_reads=1_000_000_000.0,
        plan_count=1, plan_handle_hex="0x01", query_hash_hex="0xAAAA000000000001", query_plan_hash_hex="0xBBBB",
        statement_start_offset=0, statement_end_offset=-1, database_name="Vendas",
        statement_text="SELECT id FROM dbo.t WHERE id = @p",
    )
    rows = []

    # 1) CPU dominante (45% do CPU total)
    rows.append(dict(base, plan_handle_hex="0x01", query_hash_hex="0xAAAA000000000001", rk_cpu=1,
                     execution_count=2000, total_cpu_ms=450_000.0, max_cpu_ms=300.0, min_cpu_ms=150.0,
                     total_elapsed_ms=600_000.0, statement_text="SELECT * FROM dbo.Orders o WHERE UPPER(o.Code) = @c"))
    # 2) Muitas leituras por poucas linhas
    rows.append(dict(base, plan_handle_hex="0x02", query_hash_hex="0xAAAA000000000002", rk_reads=1,
                     execution_count=50, total_logical_reads=50 * 800_000, max_logical_reads=900_000,
                     min_logical_reads=700_000, total_rows=50 * 2, statement_text="SELECT name FROM dbo.Clients WHERE note LIKE '%abc'"))
    # 3) Parameter sniffing (2 planos, max >> média)
    rows.append(dict(base, plan_handle_hex="0x03", query_hash_hex="0xAAAA000000000003", rk_elapsed=1,
                     execution_count=500, total_elapsed_ms=500 * 200.0, min_elapsed_ms=2.0, max_elapsed_ms=40_000.0,
                     total_cpu_ms=500 * 50.0, max_cpu_ms=9000.0, min_cpu_ms=1.0, plan_count=2,
                     statement_text="EXEC dbo.GetOrders @CustomerId"))
    # 4) Memory grant elevado e mal usado
    rows.append(dict(base, plan_handle_hex="0x04", query_hash_hex="0xAAAA000000000004", rk_mem=1,
                     max_grant_kb=2_500_000, max_used_grant_kb=100_000, statement_text="SELECT id FROM dbo.Big ORDER BY x"))
    # 5) Duração dominada por espera
    rows.append(dict(base, plan_handle_hex="0x05", query_hash_hex="0xAAAA000000000005", rk_elapsed=2,
                     execution_count=10, total_elapsed_ms=10 * 15_000.0, total_cpu_ms=10 * 100.0,
                     max_elapsed_ms=16_000.0, min_elapsed_ms=14_000.0, statement_text="UPDATE dbo.Stock SET q = q - 1 WHERE id = @i"))
    # 6) Query de monitorização (deve ser ignorada)
    rows.append(dict(base, plan_handle_hex="0x06", query_hash_hex="0xAAAA000000000006",
                     statement_text="SELECT * FROM sys.dm_exec_requests"))
    return pd.DataFrame(rows)


def make_missing_indexes():
    return pd.DataFrame([
        dict(database_name="Vendas", table_name="[Vendas].[dbo].[Orders]", equality_columns="[CustomerId], [Status]",
             inequality_columns="[Date]", included_columns="[Total]", user_seeks=500, user_scans=20,
             avg_total_user_cost=12.0, avg_user_impact=92.0, last_user_seek=pd.Timestamp("2026-12-08"),
             improvement_measure=5_000_000.0),
        dict(database_name="Vendas", table_name="[Vendas].[dbo].[Items]", equality_columns=None,
             inequality_columns=None, included_columns=None, user_seeks=2, user_scans=0,
             avg_total_user_cost=1.0, avg_user_impact=20.0, last_user_seek=pd.Timestamp("2026-12-07"),
             improvement_measure=40.0),
    ])


def make_grants():
    return pd.DataFrame([dict(session_id=77, login_name="app", program_name="web", dop=4,
                              requested_memory_kb=2_000_000, granted_memory_kb=0, used_memory_kb=0,
                              max_used_memory_kb=0, query_cost=900.0, wait_time_ms=90_000, is_waiting=1)])


def make_cache_health():
    return pd.DataFrame([dict(plan_count=5000, single_use_plans=3500, single_use_mb=800.0, total_mb=1500.0, optimize_adhoc=0)])


PLAN_XML = """<?xml version="1.0" encoding="utf-16"?>
<ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan" Version="1.5">
 <BatchSequence><Batch><Statements>
  <StmtSimple StatementEstRows="10" StatementSubTreeCost="12.5">
   <QueryPlan DegreeOfParallelism="1" CompileCPU="12">
    <MissingIndexes>
     <MissingIndexGroup Impact="85.3">
      <MissingIndex Database="[Vendas]" Schema="[dbo]" Table="[Orders]">
       <ColumnGroup Usage="EQUALITY"><Column Name="[CustomerId]" ColumnId="2"/></ColumnGroup>
       <ColumnGroup Usage="INCLUDE"><Column Name="[Total]" ColumnId="5"/></ColumnGroup>
      </MissingIndex>
     </MissingIndexGroup>
    </MissingIndexes>
    <Warnings>
     <PlanAffectingConvert ConvertIssue="Seek Plan" Expression="CONVERT_IMPLICIT(nvarchar(50),[o].[Code],0)"/>
     <ColumnsWithNoStatistics><ColumnReference Column="[Status]"/></ColumnsWithNoStatistics>
    </Warnings>
    <RelOp NodeId="0" PhysicalOp="Nested Loops" LogicalOp="Inner Join" EstimateRows="10" EstimatedTotalSubtreeCost="12.5">
     <NestedLoops>
      <RelOp NodeId="1" PhysicalOp="Clustered Index Scan" LogicalOp="Clustered Index Scan" EstimateRows="500000"
             TableCardinality="2000000" EstimatedTotalSubtreeCost="8.0">
       <IndexScan Ordered="0"><Object Database="[Vendas]" Schema="[dbo]" Table="[Orders]" Index="[PK_Orders]" IndexKind="Clustered"/><Predicate/></IndexScan>
      </RelOp>
      <RelOp NodeId="2" PhysicalOp="Key Lookup" LogicalOp="Key Lookup" EstimateRows="1" EstimatedTotalSubtreeCost="5.0">
       <IndexScan Lookup="1"><Object Database="[Vendas]" Schema="[dbo]" Table="[Orders]" Index="[PK_Orders]" IndexKind="Clustered"/></IndexScan>
      </RelOp>
     </NestedLoops>
    </RelOp>
    <ParameterList><ColumnReference Column="@p1" ParameterDataType="int" ParameterCompiledValue="(5)"/></ParameterList>
   </QueryPlan>
  </StmtSimple>
 </Statements></Batch></BatchSequence>
</ShowPlanXML>"""


def make_jobs(now):
    return pd.DataFrame([
        dict(job_id="A", job_name="Backup_Log", enabled=1, category="Database Maintenance", owner_name="sa",
             date_created=now, date_modified=now, notify_level_email=0, notify_level_eventlog=2,
             enabled_schedules=1, total_schedules=1, schedule_names="Cada 15 min", server_now=now),
        dict(job_id="B", job_name="ETL_Noite", enabled=1, category="ETL", owner_name="sa",
             date_created=now, date_modified=now, notify_level_email=2, notify_level_eventlog=2,
             enabled_schedules=1, total_schedules=1, schedule_names="Diário 02:00", server_now=now),
        dict(job_id="C", job_name="Limpeza", enabled=0, category="", owner_name="sa",
             date_created=now, date_modified=now, notify_level_email=0, notify_level_eventlog=2,
             enabled_schedules=0, total_schedules=0, schedule_names="", server_now=now),
        dict(job_id="D", job_name="Reindex", enabled=1, category="", owner_name="sa",
             date_created=now, date_modified=now, notify_level_email=0, notify_level_eventlog=2,
             enabled_schedules=1, total_schedules=1, schedule_names="Semanal", server_now=now),
    ])


def _hist_rows(job_id, name, statuses, durations_s, now):
    rows = []
    for i, (st_, dur) in enumerate(zip(statuses, durations_s)):
        when = now - pd.Timedelta(hours=(len(statuses) - i))
        hh, mm, ss = dur // 3600, (dur // 60) % 60, dur % 60
        rows.append(dict(
            instance_id=hash((job_id, i)) % 10**6, job_id=job_id, job_name=name, run_status=st_,
            run_date=int(when.strftime("%Y%m%d")), run_time=int(when.strftime("%H%M%S")),
            run_duration=int(hh * 10000 + mm * 100 + ss), retries_attempted=0,
            message="Falhou: timeout" if st_ == 0 else "OK",
        ))
    return rows


def make_job_history(now):
    rows = []
    # A: estável, 10 sucessos de ~60 s, última com 600 s (anormal)
    rows += _hist_rows("A", "Backup_Log", [1] * 10 + [1], [60, 62, 58, 61, 59, 60, 63, 57, 60, 61, 600], now)
    # B: 3 falhas consecutivas no fim
    rows += _hist_rows("B", "ETL_Noite", [1, 1, 1, 1, 1, 0, 0, 0], [300, 310, 295, 305, 300, 20, 25, 22], now)
    # D: sucessos normais
    rows += _hist_rows("D", "Reindex", [1] * 6, [120, 118, 125, 122, 119, 121], now)
    return pd.DataFrame(rows)


def make_job_activity(now):
    return pd.DataFrame([
        dict(job_id="D", job_name="Reindex", start_execution_date=now - pd.Timedelta(seconds=100), stop_execution_date=pd.NaT,
             last_executed_step_id=1, current_step="Rebuild", next_scheduled_run_date=now + pd.Timedelta(days=7)),
        dict(job_id="A", job_name="Backup_Log", start_execution_date=pd.NaT, stop_execution_date=pd.NaT,
             last_executed_step_id=None, current_step=None, next_scheduled_run_date=now - pd.Timedelta(minutes=30)),
    ])


def make_metric_history(n=240, start="2026-12-08 04:00", spike=True, seed=7):
    """Histórico longo de métricas com picos injetados no final."""
    rng = np.random.default_rng(seed)
    ts = pd.date_range(start, periods=n, freq="min")
    out = []

    def add(metric, values):
        out.append(pd.DataFrame({"ts": ts, "metric": metric, "value": values}))

    cpu = rng.normal(25, 3, n)
    ple = rng.normal(3000, 100, n)
    blocked = np.zeros(n)
    batches = rng.normal(400, 20, n)
    read_lat = rng.normal(5, 0.5, n)
    if spike:
        cpu[-8:] = [70, 85, 88, 90, 92, 91, 89, 90]
        ple[-20:] = 400
        blocked[-10:] = [3, 4, 5, 6, 5, 4, 5, 6, 5, 4]
        read_lat[-6:] = 60
    add("cpu_pct", cpu)
    add("page_life_expectancy", ple)
    add("blocked_requests", blocked)
    add("batch_requests_per_sec", batches)
    add("read_latency_ms", read_lat)
    add("memory_mb", rng.normal(8000, 50, n))
    add("user_sessions", rng.normal(60, 3, n))
    size = np.full(n, 10_000.0)
    if spike:
        size[-30:] += 900
    add("data_size_mb", size)
    return pd.concat(out, ignore_index=True)


# ---------------------------------------------------------------------------
# Módulos simulados
# ---------------------------------------------------------------------------
class StopScript(Exception):
    """Simula st.stop()."""


class Fake:
    """Objeto que aceita qualquer atributo, chamada ou uso como contexto."""

    def __init__(self, name="fake"):
        self._name = name

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        return Fake(f"{self._name}.{item}")

    def __call__(self, *args, **kwargs):
        return Fake(f"{self._name}()")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(())


def _overridable(func):
    def wrapper(self, *args, **kwargs):
        key = kwargs.get("key")
        if key in FakeStreamlit.overrides:
            return FakeStreamlit.overrides[key]
        return func(self, *args, **kwargs)

    return wrapper


class FakeStreamlit:
    """Implementa o suficiente da API do Streamlit para executar as páginas."""

    overrides = {}  # {key_do_widget: valor} para forçar caminhos nos testes

    def __init__(self, secrets=None):
        self.session_state = {}
        self.secrets = secrets if secrets is not None else {}
        self.sidebar = self
        self.calls = []

    # --- widgets -------------------------------------------------------
    @_overridable
    def selectbox(self, label, options=(), index=0, **kw):
        options = list(options)
        return options[index] if options else None

    @_overridable
    def multiselect(self, label, options=(), default=None, **kw):
        return list(default) if default is not None else []

    @_overridable
    def radio(self, label, options=(), index=0, **kw):
        options = list(options)
        return options[index] if options else None

    @_overridable
    def checkbox(self, label, value=False, **kw):
        return value

    @_overridable
    def toggle(self, label, value=False, **kw):
        return value

    @_overridable
    def slider(self, label, min_value=None, max_value=None, value=None, step=None, **kw):
        return value if value is not None else min_value

    @_overridable
    def select_slider(self, label, options=(), value=None, **kw):
        options = list(options)
        return value if value is not None else options[0]

    @_overridable
    def text_input(self, label, value="", **kw):
        return value

    @_overridable
    def number_input(self, label, min_value=None, max_value=None, value=None, **kw):
        return value if value is not None else min_value

    def button(self, *a, **kw):
        return False

    def download_button(self, *a, **kw):
        return False

    # --- layout --------------------------------------------------------
    def columns(self, spec, **kw):
        n = spec if isinstance(spec, int) else len(spec)
        return [FakeStreamlit(self.secrets) for _ in range(n)]

    def tabs(self, labels):
        return [FakeStreamlit(self.secrets) for _ in labels]

    def expander(self, *a, **kw):
        return self

    def container(self, *a, **kw):
        return self

    def spinner(self, *a, **kw):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stop(self):
        raise StopScript()

    def rerun(self):
        return None

    # --- cache ---------------------------------------------------------
    def _cache(self, func=None, **kw):
        def wrap(f):
            def inner(*a, **k):
                return f(*a, **k)

            inner.clear = lambda: None
            return inner

        return wrap(func) if callable(func) else wrap

    cache_data = _cache
    cache_resource = _cache

    def __getattr__(self, item):
        if item.startswith("__"):
            raise AttributeError(item)
        return lambda *a, **k: Fake(item)


PROJECT_MODULES = (
    "connections", "dashboard_utils", "collector", "ui_components", "advisor",
    "agent_jobs", "anomaly", "history_store", "queries", "queries_advanced",
)


def purge_project_modules():
    """Remove módulos do projeto de sys.modules para voltarem a importar com os simulados."""
    for name in PROJECT_MODULES:
        sys.modules.pop(name, None)


def _missing(name):
    try:
        __import__(name)
        return False
    except ImportError:
        return True


def install_fakes(secrets=None, force=False):
    """Regista streamlit/plotly/pyodbc simulados em sys.modules.

    force=False só simula o que não estiver instalado; force=True simula sempre
    (usado pelos testes de fumo das páginas).
    """
    fake_st = FakeStreamlit(secrets)
    if force or _missing("streamlit"):
        st_module = types.ModuleType("streamlit")
        st_module.__dict__.update(
            {name: getattr(fake_st, name) for name in dir(fake_st) if not name.startswith("__")}
        )
        st_module.__getattr__ = lambda item: (lambda *a, **k: Fake(item))
        sys.modules["streamlit"] = st_module

    if force or _missing("pyodbc"):
        sys.modules["pyodbc"] = types.ModuleType("pyodbc")

    if force or _missing("streamlit_autorefresh"):
        refresh = types.ModuleType("streamlit_autorefresh")
        refresh.st_autorefresh = lambda *a, **k: 0
        sys.modules["streamlit_autorefresh"] = refresh

    if force or _missing("plotly"):
        plotly = types.ModuleType("plotly")
        px = types.ModuleType("plotly.express")
        go = types.ModuleType("plotly.graph_objects")
        px.__getattr__ = lambda item: (lambda *a, **k: Fake(item))
        go.__getattr__ = lambda item: (lambda *a, **k: Fake(item))
        plotly.express, plotly.graph_objects = px, go
        sys.modules.update({"plotly": plotly, "plotly.express": px, "plotly.graph_objects": go})
    return sys.modules["streamlit"]
