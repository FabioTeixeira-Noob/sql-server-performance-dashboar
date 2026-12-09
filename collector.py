"""Recolha periódica e leve de métricas das instâncias SQL Server.

Cada amostra é UMA única consulta read-only (DMVs em memória, sem varrer
tabelas de utilizador). As métricas acumuladas (batch requests, I/O, deadlocks)
são convertidas em taxas/latências por intervalo, através da diferença entre
duas amostras consecutivas.

As amostras são guardadas no SQLite local (history_store.py).
"""

import logging
import math
import threading
import time

import history_store

logger = logging.getLogger("sqlmon.collector")

DEFAULT_INTERVAL_SECONDS = 60
DEFAULT_RETENTION_DAYS = 14

# Uma linha por amostra. Tudo vem de DMVs em memória.
SNAPSHOT_SQL = r"""
SET NOCOUNT ON;

SELECT
    cpu.sql_cpu,
    cpu.system_idle,
    pm.sql_memory_mb,
    ss.user_sessions,
    ss.sleeping_sessions,
    rq.active_requests,
    rq.blocked_requests,
    rq.max_block_wait_ms,
    rq.max_request_elapsed_ms,
    pc.page_life_expectancy,
    pc.memory_grants_pending,
    pc.batch_requests,
    pc.deadlocks,
    pc.log_used_pct_max,
    io.io_reads,
    io.io_writes,
    io.read_stall_ms,
    io.write_stall_ms,
    fs.data_mb,
    fs.log_mb,
    si.sqlserver_start_time
FROM sys.dm_os_sys_info AS si
OUTER APPLY (
    SELECT
        x.rx.value('(./Record/SchedulerMonitorEvent/SystemHealth/ProcessUtilization)[1]', 'int') AS sql_cpu,
        x.rx.value('(./Record/SchedulerMonitorEvent/SystemHealth/SystemIdle)[1]', 'int') AS system_idle
    FROM (
        SELECT TOP (1) CONVERT(xml, record) AS rx
        FROM sys.dm_os_ring_buffers
        WHERE ring_buffer_type = N'RING_BUFFER_SCHEDULER_MONITOR'
          AND record LIKE N'%<SystemHealth>%'
        ORDER BY [timestamp] DESC
    ) AS x
) AS cpu
OUTER APPLY (
    SELECT physical_memory_in_use_kb / 1024.0 AS sql_memory_mb
    FROM sys.dm_os_process_memory
) AS pm
OUTER APPLY (
    SELECT
        COUNT(*) AS user_sessions,
        ISNULL(SUM(CASE WHEN status = N'sleeping' THEN 1 ELSE 0 END), 0) AS sleeping_sessions
    FROM sys.dm_exec_sessions
    WHERE is_user_process = 1
) AS ss
OUTER APPLY (
    SELECT
        COUNT(*) AS active_requests,
        ISNULL(SUM(CASE WHEN r.blocking_session_id <> 0 THEN 1 ELSE 0 END), 0) AS blocked_requests,
        ISNULL(MAX(CASE WHEN r.blocking_session_id <> 0 THEN r.wait_time END), 0) AS max_block_wait_ms,
        ISNULL(MAX(r.total_elapsed_time), 0) AS max_request_elapsed_ms
    FROM sys.dm_exec_requests AS r
    JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id
    WHERE s.is_user_process = 1
      AND r.session_id <> @@SPID
) AS rq
OUTER APPLY (
    SELECT
        MAX(CASE WHEN RTRIM(counter_name) = N'Page life expectancy'
                  AND RTRIM(object_name) LIKE N'%Buffer Manager' THEN cntr_value END) AS page_life_expectancy,
        MAX(CASE WHEN RTRIM(counter_name) = N'Memory Grants Pending'
                  AND RTRIM(object_name) LIKE N'%Memory Manager' THEN cntr_value END) AS memory_grants_pending,
        MAX(CASE WHEN RTRIM(counter_name) = N'Batch Requests/sec'
                  AND RTRIM(object_name) LIKE N'%SQL Statistics' THEN cntr_value END) AS batch_requests,
        MAX(CASE WHEN RTRIM(counter_name) = N'Number of Deadlocks/sec'
                  AND RTRIM(object_name) LIKE N'%Locks'
                  AND RTRIM(instance_name) = N'_Total' THEN cntr_value END) AS deadlocks,
        MAX(CASE WHEN RTRIM(counter_name) = N'Percent Log Used'
                  AND RTRIM(object_name) LIKE N'%Databases'
                  AND RTRIM(instance_name) NOT IN (N'_Total', N'mssqlsystemresource') THEN cntr_value END) AS log_used_pct_max
    FROM sys.dm_os_performance_counters
    WHERE RTRIM(counter_name) IN (
        N'Page life expectancy', N'Memory Grants Pending', N'Batch Requests/sec',
        N'Number of Deadlocks/sec', N'Percent Log Used'
    )
) AS pc
OUTER APPLY (
    SELECT
        SUM(CAST(num_of_reads AS bigint)) AS io_reads,
        SUM(CAST(num_of_writes AS bigint)) AS io_writes,
        SUM(CAST(io_stall_read_ms AS bigint)) AS read_stall_ms,
        SUM(CAST(io_stall_write_ms AS bigint)) AS write_stall_ms
    FROM sys.dm_io_virtual_file_stats(NULL, NULL)
) AS io
OUTER APPLY (
    SELECT
        SUM(CASE WHEN type = 0 THEN CAST(size AS bigint) END) * 8.0 / 1024 AS data_mb,
        SUM(CASE WHEN type = 1 THEN CAST(size AS bigint) END) * 8.0 / 1024 AS log_mb
    FROM sys.master_files
) AS fs;
"""

# Contadores acumulados -> convertidos em deltas
CUMULATIVE = ("batch_requests", "deadlocks", "io_reads", "io_writes", "read_stall_ms", "write_stall_ms")


def _num(value):
    """Converte para float; None/NaN/inválido -> None."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def derive_metrics(row, previous, now_ts):
    """Constrói as métricas e contadores de uma amostra.

    row       -- dict com as colunas devolvidas por SNAPSHOT_SQL
    previous  -- {nome: (ts, valor, start_stamp)} da amostra anterior (ou {})
    now_ts    -- epoch da amostra atual

    Devolve (metrics, counters, start_stamp).
    """
    start_stamp = str(row.get("sqlserver_start_time"))

    metrics = {
        "cpu_pct": _num(row.get("sql_cpu")),
        "memory_mb": _num(row.get("sql_memory_mb")),
        "page_life_expectancy": _num(row.get("page_life_expectancy")),
        "memory_grants_pending": _num(row.get("memory_grants_pending")),
        "user_sessions": _num(row.get("user_sessions")),
        "active_requests": _num(row.get("active_requests")),
        "blocked_requests": _num(row.get("blocked_requests")),
        "max_block_wait_ms": _num(row.get("max_block_wait_ms")),
        "data_size_mb": _num(row.get("data_mb")),
        "log_size_mb": _num(row.get("log_mb")),
        "log_used_pct_max": _num(row.get("log_used_pct_max")),
    }

    elapsed_ms = _num(row.get("max_request_elapsed_ms"))
    metrics["max_request_elapsed_s"] = elapsed_ms / 1000.0 if elapsed_ms is not None else None

    counters = {name: _num(row.get(name)) for name in CUMULATIVE}
    counters = {k: v for k, v in counters.items() if v is not None}

    # --- deltas entre amostras consecutivas ---------------------------------
    deltas = {}
    prev_ts_values = []
    for name, value in counters.items():
        prev = previous.get(name) if previous else None
        if not prev:
            continue
        prev_ts, prev_value, prev_stamp = prev
        if prev_stamp != start_stamp:  # reinício do SQL Server: contadores zerados
            continue
        delta = value - prev_value
        if delta < 0:
            continue
        deltas[name] = delta
        prev_ts_values.append(prev_ts)

    if deltas and prev_ts_values:
        dt = now_ts - max(prev_ts_values)
        if dt >= 5:
            if "batch_requests" in deltas:
                metrics["batch_requests_per_sec"] = deltas["batch_requests"] / dt
            if "deadlocks" in deltas:
                metrics["deadlocks_delta"] = deltas["deadlocks"]
            if "io_reads" in deltas and "io_writes" in deltas:
                metrics["io_ops_per_sec"] = (deltas["io_reads"] + deltas["io_writes"]) / dt
            if deltas.get("io_reads", 0) >= 50 and "read_stall_ms" in deltas:
                metrics["read_latency_ms"] = deltas["read_stall_ms"] / deltas["io_reads"]
            if deltas.get("io_writes", 0) >= 50 and "write_stall_ms" in deltas:
                metrics["write_latency_ms"] = deltas["write_stall_ms"] / deltas["io_writes"]

    return metrics, counters, start_stamp


# Evita recolhas simultâneas do mesmo servidor (thread de fundo + página aberta)
_locks = {}
_locks_guard = threading.Lock()


def _lock_for(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def collect_snapshot(cfg, now_ts=None):
    """Executa uma amostra no servidor e grava o resultado. Devolve as métricas."""
    from connections import run_query_sets  # import tardio

    key = history_store.server_key(cfg)
    now_ts = int(now_ts or time.time())

    frames = run_query_sets(cfg, SNAPSHOT_SQL)
    if not frames or frames[0].empty:
        raise RuntimeError("A consulta de amostragem não devolveu dados.")

    row = frames[0].iloc[0].to_dict()
    previous = history_store.get_counters(key)
    metrics, counters, start_stamp = derive_metrics(row, previous, now_ts)

    history_store.save_metrics(key, now_ts, metrics)
    history_store.save_counters(key, now_ts, counters, start_stamp)
    return metrics


def collect_if_due(cfg, interval_seconds=DEFAULT_INTERVAL_SECONDS):
    """Recolhe apenas se a última amostra for mais antiga que ~80% do intervalo.

    Devolve as métricas recolhidas ou None quando não era necessário recolher.
    """
    key = history_store.server_key(cfg)
    lock = _lock_for(key)
    if not lock.acquire(blocking=False):
        return None
    try:
        last = history_store.last_sample_ts(key)
        if last is not None and (time.time() - last) < interval_seconds * 0.8:
            return None
        return collect_snapshot(cfg)
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Configuração e thread de fundo
# ---------------------------------------------------------------------------
def load_servers_quiet():
    """Lê os servidores do secrets.toml sem escrever nada na interface."""
    try:
        import streamlit as st

        return {sid: dict(conf) for sid, conf in st.secrets["servers"].items()}
    except Exception:
        return {}


def get_history_settings():
    """Lê a secção opcional [history] do secrets.toml."""
    settings = {
        "sample_interval_seconds": DEFAULT_INTERVAL_SECONDS,
        "retention_days": DEFAULT_RETENTION_DAYS,
        "background_collector": True,
        "db_path": None,
    }
    try:
        import streamlit as st

        section = dict(st.secrets.get("history", {}))
    except Exception:
        section = {}

    for key in settings:
        if key in section:
            settings[key] = section[key]

    settings["sample_interval_seconds"] = max(15, int(settings["sample_interval_seconds"]))
    settings["retention_days"] = max(1, int(settings["retention_days"]))
    if settings["db_path"]:
        history_store.configure(settings["db_path"])
    return settings


class BackgroundCollector(threading.Thread):
    """Thread que recolhe amostras de todos os servidores configurados."""

    def __init__(self, interval_seconds, retention_days, servers_loader=load_servers_quiet):
        super().__init__(name="sqlmon-collector", daemon=True)
        self.interval_seconds = interval_seconds
        self.retention_days = retention_days
        self.servers_loader = servers_loader
        self.stop_event = threading.Event()
        self.last_error = {}
        self._last_purge = 0.0

    def run_once(self):
        for server_id, cfg in self.servers_loader().items():
            if self.stop_event.is_set():
                return
            try:
                collect_if_due(cfg, self.interval_seconds)
                self.last_error.pop(server_id, None)
            except Exception as exc:  # um servidor em baixo não pára os outros
                self.last_error[server_id] = str(exc)
                logger.warning("Falha ao recolher %s: %s", server_id, exc)

        if time.time() - self._last_purge > 3600:
            try:
                history_store.purge(self.retention_days)
            except Exception as exc:
                logger.warning("Falha ao limpar histórico: %s", exc)
            self._last_purge = time.time()

    def run(self):
        while not self.stop_event.is_set():
            self.run_once()
            self.stop_event.wait(self.interval_seconds)

    def stop(self):
        self.stop_event.set()


def ensure_background_collector():
    """Arranca (uma só vez por processo) a thread de recolha em segundo plano.

    Devolve a thread ou None se estiver desativada em [history].
    """
    import streamlit as st

    settings = get_history_settings()
    if not settings["background_collector"]:
        return None

    @st.cache_resource(show_spinner=False)
    def _start(interval, retention):
        worker = BackgroundCollector(interval, retention)
        worker.start()
        return worker

    worker = _start(settings["sample_interval_seconds"], settings["retention_days"])
    if not worker.is_alive():  # a thread morreu: recomeça
        _start.clear()
        worker = _start(settings["sample_interval_seconds"], settings["retention_days"])
    return worker
