"""Armazenamento histórico local (SQLite) das amostras de métricas.

O histórico é guardado num ficheiro SQLite no computador onde o painel corre.
Nada é escrito nas instâncias SQL Server monitorizadas: a monitorização
continua 100% read-only do lado do SQL Server.
"""

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime

import pandas as pd

DEFAULT_DB_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "metrics_history.db"
)

_db_path = os.environ.get("SQLMON_HISTORY_DB") or DEFAULT_DB_PATH
_write_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    ts         INTEGER NOT NULL,
    server_key TEXT    NOT NULL,
    metric     TEXT    NOT NULL,
    value      REAL,
    PRIMARY KEY (server_key, metric, ts)
);
CREATE INDEX IF NOT EXISTS ix_metrics_server_ts ON metrics (server_key, ts);

CREATE TABLE IF NOT EXISTS counters (
    server_key  TEXT NOT NULL,
    name        TEXT NOT NULL,
    ts          INTEGER NOT NULL,
    value       REAL,
    start_stamp TEXT,
    PRIMARY KEY (server_key, name)
);
"""


def configure(db_path=None):
    """Define o ficheiro da base de dados de histórico (opcional)."""
    global _db_path
    if db_path:
        _db_path = os.path.abspath(db_path)


def get_db_path():
    return _db_path


def server_key(cfg):
    """Identificador estável de um servidor, usado em todas as tabelas."""
    name = cfg.get("name") or cfg.get("server") or "?"
    return f"{name}|{cfg.get('server', '?')}"


@contextmanager
def _connect():
    path = get_db_path()
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(path, timeout=20)
    try:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Escrita
# ---------------------------------------------------------------------------
def save_metrics(key, ts, metrics):
    """Guarda um dicionário {metrica: valor}. Valores None/NaN são ignorados."""
    rows = []
    for metric, value in metrics.items():
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number != number:  # NaN
            continue
        rows.append((int(ts), key, metric, number))
    if not rows:
        return 0
    with _write_lock, _connect() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO metrics (ts, server_key, metric, value) VALUES (?,?,?,?)",
            rows,
        )
    return len(rows)


def save_counters(key, ts, counters, start_stamp):
    rows = [
        (key, name, int(ts), float(value), str(start_stamp))
        for name, value in counters.items()
        if value is not None
    ]
    if not rows:
        return
    with _write_lock, _connect() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO counters (server_key, name, ts, value, start_stamp) VALUES (?,?,?,?,?)",
            rows,
        )


def purge(retention_days):
    """Remove amostras mais antigas do que o período de retenção."""
    limit = int(time.time() - retention_days * 86400)
    with _write_lock, _connect() as conn:
        cur = conn.execute("DELETE FROM metrics WHERE ts < ?", (limit,))
        return cur.rowcount


def clear_server(key):
    with _write_lock, _connect() as conn:
        conn.execute("DELETE FROM metrics WHERE server_key = ?", (key,))
        conn.execute("DELETE FROM counters WHERE server_key = ?", (key,))


# ---------------------------------------------------------------------------
# Leitura
# ---------------------------------------------------------------------------
def get_counters(key):
    """Devolve {nome: (ts, valor, start_stamp)} da última amostra."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT name, ts, value, start_stamp FROM counters WHERE server_key = ?",
            (key,),
        ).fetchall()
    return {name: (ts, value, stamp) for name, ts, value, stamp in rows}


def last_sample_ts(key):
    with _connect() as conn:
        row = conn.execute(
            "SELECT MAX(ts) FROM metrics WHERE server_key = ?", (key,)
        ).fetchone()
    return row[0] if row and row[0] is not None else None


def sample_stats(key):
    """Resumo do histórico: número de amostras e intervalo de datas."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(DISTINCT ts), MIN(ts), MAX(ts) FROM metrics WHERE server_key = ?",
            (key,),
        ).fetchone()
    count, first, last = row if row else (0, None, None)
    return {
        "samples": int(count or 0),
        "first_ts": first,
        "last_ts": last,
    }


def _to_local_naive(epoch_series):
    """Converte epoch (UTC) para datetime local sem fuso (respeita o horário de verão)."""
    return pd.to_datetime(
        [datetime.fromtimestamp(float(t)) for t in epoch_series]
    )


def load_history(key, metrics=None, since_seconds=None):
    """Carrega o histórico em formato longo: colunas ts (datetime), metric, value."""
    query = "SELECT ts, metric, value FROM metrics WHERE server_key = ?"
    params = [key]
    if since_seconds:
        query += " AND ts >= ?"
        params.append(int(time.time() - since_seconds))
    if metrics:
        placeholders = ",".join("?" for _ in metrics)
        query += f" AND metric IN ({placeholders})"
        params.extend(metrics)
    query += " ORDER BY ts"

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()

    df = pd.DataFrame(rows, columns=["ts_epoch", "metric", "value"])
    if df.empty:
        df["ts"] = pd.to_datetime([])
        return df[["ts", "metric", "value", "ts_epoch"]]
    df["ts"] = _to_local_naive(df["ts_epoch"]).values
    return df[["ts", "metric", "value", "ts_epoch"]]
