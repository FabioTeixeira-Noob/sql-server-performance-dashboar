"""Consultas read-only dos módulos Assistente de Performance e SQL Server Agent.

Todas as consultas leem DMVs/tabelas de sistema em memória ou do msdb.
Nenhuma altera dados, índices ou configuração.

Permissões
----------
* DMVs de desempenho: VIEW SERVER STATE (ou VIEW SERVER PERFORMANCE STATE no
  SQL Server 2022+).
* SQL Server Agent: o login precisa de acesso à base msdb e de pertencer a
  SQLAgentReaderRole (ver todos os jobs) ou SQLAgentOperatorRole.
"""

# ---------------------------------------------------------------------------
# Assistente de Performance
# ---------------------------------------------------------------------------
# Principais consumidores no plan cache por CPU, duração, logical reads e
# memória (grant). Versão atual (SQL Server 2016+, com colunas de memory grant).
ADVISOR_TOP_QUERIES = r"""
SET NOCOUNT ON;

;WITH base AS
(
    SELECT
        qs.sql_handle, qs.plan_handle,
        qs.statement_start_offset, qs.statement_end_offset,
        qs.query_hash, qs.query_plan_hash,
        qs.execution_count, qs.creation_time, qs.last_execution_time,
        qs.total_worker_time, qs.min_worker_time, qs.max_worker_time, qs.last_worker_time,
        qs.total_elapsed_time, qs.min_elapsed_time, qs.max_elapsed_time, qs.last_elapsed_time,
        qs.total_logical_reads, qs.min_logical_reads, qs.max_logical_reads,
        qs.total_logical_writes, qs.total_physical_reads,
        qs.total_rows, qs.max_rows,
        qs.max_grant_kb, qs.max_used_grant_kb
    FROM sys.dm_exec_query_stats AS qs
),
totals AS
(
    SELECT
        CAST(SUM(CAST(total_worker_time AS decimal(38,0))) AS float) AS tot_cpu,
        CAST(SUM(CAST(total_elapsed_time AS decimal(38,0))) AS float) AS tot_elapsed,
        CAST(SUM(CAST(total_logical_reads AS decimal(38,0))) AS float) AS tot_reads
    FROM base
),
plan_counts AS
(
    SELECT query_hash, COUNT(DISTINCT query_plan_hash) AS plan_count
    FROM base
    WHERE query_hash <> 0x0
    GROUP BY query_hash
),
ranked AS
(
    SELECT
        b.*,
        ROW_NUMBER() OVER (ORDER BY b.total_worker_time  DESC) AS rk_cpu,
        ROW_NUMBER() OVER (ORDER BY b.total_elapsed_time DESC) AS rk_elapsed,
        ROW_NUMBER() OVER (ORDER BY b.total_logical_reads DESC) AS rk_reads,
        ROW_NUMBER() OVER (ORDER BY b.max_grant_kb DESC)       AS rk_mem
    FROM base AS b
),
cand AS
(
    SELECT * FROM ranked
    WHERE rk_cpu <= 15 OR rk_elapsed <= 15 OR rk_reads <= 15 OR rk_mem <= 15
)
SELECT
    c.execution_count,
    c.creation_time,
    c.last_execution_time,
    c.total_worker_time  / 1000.0 AS total_cpu_ms,
    c.min_worker_time    / 1000.0 AS min_cpu_ms,
    c.max_worker_time    / 1000.0 AS max_cpu_ms,
    c.last_worker_time   / 1000.0 AS last_cpu_ms,
    c.total_elapsed_time / 1000.0 AS total_elapsed_ms,
    c.min_elapsed_time   / 1000.0 AS min_elapsed_ms,
    c.max_elapsed_time   / 1000.0 AS max_elapsed_ms,
    c.last_elapsed_time  / 1000.0 AS last_elapsed_ms,
    c.total_logical_reads,
    c.min_logical_reads,
    c.max_logical_reads,
    c.total_logical_writes,
    c.total_physical_reads,
    c.total_rows,
    c.max_rows,
    c.max_grant_kb,
    c.max_used_grant_kb,
    c.rk_cpu, c.rk_elapsed, c.rk_reads, c.rk_mem,
    t.tot_cpu, t.tot_elapsed, t.tot_reads,
    ISNULL(pcn.plan_count, 1) AS plan_count,
    CONVERT(varchar(130), c.plan_handle, 1) AS plan_handle_hex,
    CONVERT(varchar(34),  c.query_hash, 1) AS query_hash_hex,
    CONVERT(varchar(34),  c.query_plan_hash, 1) AS query_plan_hash_hex,
    c.statement_start_offset,
    c.statement_end_offset,
    DB_NAME(pa.dbid) AS database_name,
    SUBSTRING(
        txt.text,
        (c.statement_start_offset / 2) + 1,
        (
            CASE c.statement_end_offset
                WHEN -1 THEN DATALENGTH(txt.text)
                ELSE c.statement_end_offset
            END - c.statement_start_offset
        ) / 2 + 1
    ) AS statement_text
FROM cand AS c
CROSS JOIN totals AS t
LEFT JOIN plan_counts AS pcn ON pcn.query_hash = c.query_hash
OUTER APPLY sys.dm_exec_sql_text(c.sql_handle) AS txt
OUTER APPLY
(
    SELECT TOP (1) CONVERT(int, value) AS dbid
    FROM sys.dm_exec_plan_attributes(c.plan_handle)
    WHERE attribute = N'dbid'
) AS pa
ORDER BY c.total_worker_time DESC;
"""

# Variante para versões sem colunas de memory grant em dm_exec_query_stats
# (anteriores ao SQL Server 2016). As colunas de memória ficam a NULL.
ADVISOR_TOP_QUERIES_LEGACY = ADVISOR_TOP_QUERIES.replace(
    "qs.max_grant_kb, qs.max_used_grant_kb",
    "CAST(NULL AS bigint) AS max_grant_kb, CAST(NULL AS bigint) AS max_used_grant_kb",
)

# Plano de execução (texto XML) de UMA instrução, a partir do plan handle.
# Parâmetros: plan_handle_hex, statement_start_offset, statement_end_offset
ADVISOR_PLAN_XML = r"""
SELECT query_plan
FROM sys.dm_exec_text_query_plan(CONVERT(varbinary(64), ?, 1), ?, ?);
"""

ADVISOR_MISSING_INDEXES = r"""
SELECT TOP (15)
    DB_NAME(mid.database_id) AS database_name,
    mid.statement AS table_name,
    mid.equality_columns,
    mid.inequality_columns,
    mid.included_columns,
    migs.user_seeks,
    migs.user_scans,
    migs.avg_total_user_cost,
    migs.avg_user_impact,
    migs.last_user_seek,
    CAST(migs.avg_total_user_cost * migs.avg_user_impact
         * (migs.user_seeks + migs.user_scans) AS decimal(38,2)) AS improvement_measure
FROM sys.dm_db_missing_index_group_stats AS migs
JOIN sys.dm_db_missing_index_groups  AS mig ON mig.index_group_handle = migs.group_handle
JOIN sys.dm_db_missing_index_details AS mid ON mid.index_handle = mig.index_handle
WHERE mid.database_id > 4
ORDER BY improvement_measure DESC;
"""

ADVISOR_MEMORY_GRANTS = r"""
SELECT TOP (20)
    mg.session_id,
    s.login_name,
    s.program_name,
    mg.dop,
    mg.requested_memory_kb,
    mg.granted_memory_kb,
    mg.used_memory_kb,
    mg.max_used_memory_kb,
    mg.query_cost,
    mg.wait_time_ms,
    CASE WHEN mg.grant_time IS NULL THEN 1 ELSE 0 END AS is_waiting
FROM sys.dm_exec_query_memory_grants AS mg
LEFT JOIN sys.dm_exec_sessions AS s ON s.session_id = mg.session_id
WHERE mg.session_id <> @@SPID
ORDER BY mg.requested_memory_kb DESC;
"""

ADVISOR_PLAN_CACHE_HEALTH = r"""
SELECT
    COUNT(*) AS plan_count,
    ISNULL(SUM(CASE WHEN usecounts = 1 THEN 1 ELSE 0 END), 0) AS single_use_plans,
    CAST(ISNULL(SUM(CASE WHEN usecounts = 1 THEN CAST(size_in_bytes AS bigint) ELSE 0 END), 0)
         / 1048576.0 AS decimal(18,2)) AS single_use_mb,
    CAST(ISNULL(SUM(CAST(size_in_bytes AS bigint)), 0) / 1048576.0 AS decimal(18,2)) AS total_mb,
    (SELECT CONVERT(int, value_in_use)
     FROM sys.configurations
     WHERE name = N'optimize for ad hoc workloads') AS optimize_adhoc
FROM sys.dm_exec_cached_plans
WHERE cacheobjtype = N'Compiled Plan';
"""

# ---------------------------------------------------------------------------
# SQL Server Agent (msdb)
# ---------------------------------------------------------------------------
AGENT_JOBS = r"""
SELECT
    CONVERT(varchar(36), j.job_id) AS job_id,
    j.name AS job_name,
    j.enabled,
    c.name AS category,
    SUSER_SNAME(j.owner_sid) AS owner_name,
    j.date_created,
    j.date_modified,
    j.notify_level_email,
    j.notify_level_eventlog,
    (
        SELECT COUNT(*)
        FROM msdb.dbo.sysjobschedules AS js
        JOIN msdb.dbo.sysschedules AS s ON s.schedule_id = js.schedule_id
        WHERE js.job_id = j.job_id AND s.enabled = 1
    ) AS enabled_schedules,
    (
        SELECT COUNT(*) FROM msdb.dbo.sysjobschedules AS js WHERE js.job_id = j.job_id
    ) AS total_schedules,
    STUFF((
        SELECT N'; ' + s.name
        FROM msdb.dbo.sysjobschedules AS js
        JOIN msdb.dbo.sysschedules AS s ON s.schedule_id = js.schedule_id
        WHERE js.job_id = j.job_id
        FOR XML PATH(''), TYPE
    ).value('.', 'nvarchar(max)'), 1, 2, N'') AS schedule_names,
    GETDATE() AS server_now
FROM msdb.dbo.sysjobs AS j
LEFT JOIN msdb.dbo.syscategories AS c ON c.category_id = j.category_id
ORDER BY j.name;
"""

AGENT_ACTIVITY = r"""
SELECT
    CONVERT(varchar(36), ja.job_id) AS job_id,
    j.name AS job_name,
    ja.start_execution_date,
    ja.stop_execution_date,
    ja.last_executed_step_id,
    st.step_name AS current_step,
    ja.next_scheduled_run_date
FROM msdb.dbo.sysjobactivity AS ja
JOIN msdb.dbo.sysjobs AS j ON j.job_id = ja.job_id
LEFT JOIN msdb.dbo.sysjobsteps AS st
       ON st.job_id = ja.job_id
      AND st.step_id = ISNULL(ja.last_executed_step_id, 0) + 1
WHERE ja.session_id = (
    SELECT TOP (1) session_id FROM msdb.dbo.syssessions ORDER BY agent_start_date DESC
);
"""

# Parâmetro: número de dias de histórico
AGENT_HISTORY = r"""
SELECT TOP (20000)
    h.instance_id,
    CONVERT(varchar(36), h.job_id) AS job_id,
    j.name AS job_name,
    h.run_status,
    h.run_date,
    h.run_time,
    h.run_duration,
    h.retries_attempted,
    LEFT(h.message, 400) AS message
FROM msdb.dbo.sysjobhistory AS h
JOIN msdb.dbo.sysjobs AS j ON j.job_id = h.job_id
WHERE h.step_id = 0
  AND h.run_date >= CONVERT(int, CONVERT(char(8), DATEADD(DAY, 0 - ?, GETDATE()), 112))
ORDER BY h.instance_id DESC;
"""

# Parâmetro: número de dias de histórico
AGENT_STEP_FAILURES = r"""
SELECT TOP (300)
    j.name AS job_name,
    h.step_id,
    h.step_name,
    h.run_date,
    h.run_time,
    h.sql_message_id,
    h.sql_severity,
    LEFT(h.message, 600) AS message
FROM msdb.dbo.sysjobhistory AS h
JOIN msdb.dbo.sysjobs AS j ON j.job_id = h.job_id
WHERE h.step_id > 0
  AND h.run_status = 0
  AND h.run_date >= CONVERT(int, CONVERT(char(8), DATEADD(DAY, 0 - ?, GETDATE()), 112))
ORDER BY h.instance_id DESC;
"""

AGENT_SERVICE = r"""
SELECT servicename, status_desc, startup_type_desc, last_startup_time
FROM sys.dm_server_services
WHERE servicename LIKE N'SQL Server Agent%';
"""
