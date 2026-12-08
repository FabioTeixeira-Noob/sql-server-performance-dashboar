"""Read-only SQL Server monitoring queries.

Some DMVs require VIEW SERVER STATE. On SQL Server 2022+, selected DMVs may
require VIEW SERVER PERFORMANCE STATE instead. Grant only the permissions
needed for the SQL Server version and monitoring scope.
"""

OVERVIEW = r"""
SET NOCOUNT ON;

SELECT
    CAST(SERVERPROPERTY('ServerName') AS nvarchar(256)) AS server_name,
    CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(128)) AS product_version,
    CAST(SERVERPROPERTY('Edition') AS nvarchar(256)) AS edition,
    sqlserver_start_time
FROM sys.dm_os_sys_info;

SELECT
    physical_memory_in_use_kb / 1024.0 AS sql_memory_mb,
    virtual_address_space_committed_kb / 1024.0 AS committed_memory_mb,
    process_physical_memory_low,
    process_virtual_memory_low
FROM sys.dm_os_process_memory;

SELECT
    COUNT(*) AS user_sessions,
    SUM(CASE WHEN status = 'sleeping' THEN 1 ELSE 0 END) AS sleeping_sessions
FROM sys.dm_exec_sessions
WHERE is_user_process = 1;

SELECT
    COUNT(*) AS active_requests,
    SUM(CASE WHEN blocking_session_id <> 0 THEN 1 ELSE 0 END) AS blocked_requests,
    SUM(cpu_time) AS active_cpu_ms
FROM sys.dm_exec_requests
WHERE session_id <> @@SPID;

SELECT
    name,
    state_desc,
    recovery_model_desc,
    compatibility_level
FROM sys.databases
WHERE database_id > 4
ORDER BY name;

-- Recent CPU utilisation from the ring buffer. This is an approximate
-- SQL Server host-level sample, not a per-database measurement.
;WITH rb AS
(
    SELECT TOP (1)
        CONVERT(xml, record) AS record_xml
    FROM sys.dm_os_ring_buffers
    WHERE ring_buffer_type = N'RING_BUFFER_SCHEDULER_MONITOR'
      AND record LIKE '%<SystemHealth>%'
    ORDER BY [timestamp] DESC
)
SELECT
    record_xml.value('(./Record/SchedulerMonitorEvent/SystemHealth/ProcessUtilization)[1]', 'int')
        AS sql_process_cpu_percent,
    record_xml.value('(./Record/SchedulerMonitorEvent/SystemHealth/SystemIdle)[1]', 'int')
        AS system_idle_percent
FROM rb;
"""

ACTIVE_QUERIES = r"""
SELECT
    r.session_id,
    s.login_name,
    s.host_name,
    s.program_name,
    DB_NAME(r.database_id) AS database_name,
    r.status,
    r.command,
    r.cpu_time AS cpu_ms,
    r.total_elapsed_time AS elapsed_ms,
    r.logical_reads,
    r.reads AS physical_reads,
    r.writes,
    r.wait_type,
    r.wait_time AS wait_ms,
    r.wait_resource,
    r.blocking_session_id,
    SUBSTRING(
        txt.text,
        (r.statement_start_offset / 2) + 1,
        (
            CASE r.statement_end_offset
                WHEN -1 THEN DATALENGTH(txt.text)
                ELSE r.statement_end_offset
            END - r.statement_start_offset
        ) / 2 + 1
    ) AS statement_text
FROM sys.dm_exec_requests AS r
JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) AS txt
WHERE r.session_id <> @@SPID
ORDER BY r.total_elapsed_time DESC;
"""

TOP_CACHED_QUERIES = r"""
SELECT TOP (25)
    qs.execution_count,
    qs.total_worker_time / 1000.0 AS total_cpu_ms,
    (qs.total_worker_time / NULLIF(qs.execution_count, 0)) / 1000.0 AS avg_cpu_ms,
    qs.total_elapsed_time / 1000.0 AS total_elapsed_ms,
    (qs.total_elapsed_time / NULLIF(qs.execution_count, 0)) / 1000.0 AS avg_elapsed_ms,
    qs.total_logical_reads,
    qs.total_logical_reads / NULLIF(qs.execution_count, 0) AS avg_logical_reads,
    DB_NAME(txt.dbid) AS database_name,
    SUBSTRING(
        txt.text,
        (qs.statement_start_offset / 2) + 1,
        (
            CASE qs.statement_end_offset
                WHEN -1 THEN DATALENGTH(txt.text)
                ELSE qs.statement_end_offset
            END - qs.statement_start_offset
        ) / 2 + 1
    ) AS statement_text
FROM sys.dm_exec_query_stats AS qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) AS txt
ORDER BY qs.total_worker_time DESC;
"""

BLOCKING = r"""
SELECT
    r.session_id,
    r.blocking_session_id,
    DB_NAME(r.database_id) AS database_name,
    r.status,
    r.wait_type,
    r.wait_time AS wait_ms,
    r.wait_resource,
    s.login_name,
    s.host_name,
    s.program_name,
    txt.text AS batch_text
FROM sys.dm_exec_requests AS r
JOIN sys.dm_exec_sessions AS s ON s.session_id = r.session_id
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) AS txt
WHERE r.blocking_session_id <> 0
ORDER BY r.wait_time DESC;
"""

DEADLOCKS = r"""
;WITH events AS
(
    SELECT CAST(t.target_data AS xml) AS target_xml
    FROM sys.dm_xe_sessions AS s
    JOIN sys.dm_xe_session_targets AS t
      ON s.address = t.event_session_address
    WHERE s.name = N'system_health'
      AND t.target_name = N'ring_buffer'
),
deadlocks AS
(
    SELECT
        n.value('@timestamp', 'datetime2') AS event_time,
        n.query('.') AS deadlock_xml
    FROM events
    CROSS APPLY target_xml.nodes('//event[@name="xml_deadlock_report"]') AS q(n)
)
SELECT TOP (20) event_time, deadlock_xml
FROM deadlocks
ORDER BY event_time DESC;
"""

IO_STATS = r"""
SELECT
    DB_NAME(vfs.database_id) AS database_name,
    mf.name AS logical_file_name,
    mf.type_desc AS file_type,
    mf.physical_name,
    vfs.num_of_reads,
    vfs.num_of_writes,
    CAST(vfs.io_stall_read_ms * 1.0 / NULLIF(vfs.num_of_reads, 0) AS decimal(12,2))
        AS avg_read_latency_ms,
    CAST(vfs.io_stall_write_ms * 1.0 / NULLIF(vfs.num_of_writes, 0) AS decimal(12,2))
        AS avg_write_latency_ms,
    CAST(vfs.size_on_disk_bytes / 1048576.0 AS decimal(18,2)) AS size_on_disk_mb
FROM sys.dm_io_virtual_file_stats(NULL, NULL) AS vfs
JOIN sys.master_files AS mf
  ON vfs.database_id = mf.database_id
 AND vfs.file_id = mf.file_id
ORDER BY (vfs.io_stall_read_ms + vfs.io_stall_write_ms) DESC;
"""

DATABASE_FILES = r"""
SELECT
    DB_NAME(database_id) AS database_name,
    name AS logical_file_name,
    type_desc AS file_type,
    physical_name,
    CAST(size * 8.0 / 1024 AS decimal(18,2)) AS allocated_size_mb,
    CASE WHEN max_size = -1 THEN 'UNLIMITED'
         ELSE CAST(max_size * 8.0 / 1024 AS varchar(30)) END AS max_size_mb,
    growth,
    is_percent_growth
FROM sys.master_files
ORDER BY database_name, file_type;
"""

WAIT_STATS = r"""
SELECT TOP (30)
    wait_type,
    waiting_tasks_count,
    wait_time_ms,
    signal_wait_time_ms,
    wait_time_ms - signal_wait_time_ms AS resource_wait_time_ms,
    CAST(100.0 * wait_time_ms / NULLIF(SUM(wait_time_ms) OVER (), 0) AS decimal(6,2))
        AS pct_of_captured_waits
FROM sys.dm_os_wait_stats
WHERE wait_type NOT LIKE 'SLEEP%'
  AND wait_type NOT IN (
      'BROKER_EVENTHANDLER', 'BROKER_RECEIVE_WAITFOR',
      'BROKER_TASK_STOP', 'BROKER_TO_FLUSH',
      'CHECKPOINT_QUEUE', 'CLR_AUTO_EVENT',
      'CLR_MANUAL_EVENT', 'LAZYWRITER_SLEEP',
      'REQUEST_FOR_DEADLOCK_SEARCH', 'LOGMGR_QUEUE',
      'SQLTRACE_BUFFER_FLUSH', 'XE_TIMER_EVENT',
      'XE_DISPATCHER_WAIT', 'WAITFOR',
      'SP_SERVER_DIAGNOSTICS_SLEEP'
  )
ORDER BY wait_time_ms DESC;
"""
