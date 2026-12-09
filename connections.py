import pandas as pd
import pyodbc
import streamlit as st


def load_servers():
    try:
        return {
            server_id: dict(config)
            for server_id, config in st.secrets["servers"].items()
        }
    except (FileNotFoundError, KeyError):
        st.error("Nenhum servidor configurado em secrets.toml")
        return {}


def _yes_no(value, default="yes"):
    """Aceita True/False ou 'yes'/'no' vindos do secrets.toml."""
    if value is None:
        return default
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def get_connection(config):
    driver = config.get("driver", "ODBC Driver 18 for SQL Server")

    parts = [
        f"DRIVER={{{driver}}}",
        f"SERVER={config['server']}",
        f"DATABASE={config.get('database', 'master')}",
        f"Encrypt={_yes_no(config.get('encrypt'), 'yes')}",
        f"TrustServerCertificate={_yes_no(config.get('trust_server_certificate'), 'no')}",
        "ApplicationIntent=ReadOnly" if config.get("read_only_intent") else None,
    ]

    username = config.get("username")
    password = config.get("password")

    if username and password:
        parts.append(f"UID={username}")
        parts.append(f"PWD={password}")
    else:
        parts.append("Trusted_Connection=yes")

    connection_string = ";".join(p for p in parts if p) + ";"

    return pyodbc.connect(connection_string, timeout=10)


def test_connection(config):
    try:
        with get_connection(config) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT
                    @@SERVERNAME,
                    DB_NAME(),
                    SUSER_SNAME(),
                    GETDATE()
            """)
            result = cursor.fetchone()
            cursor.close()

            return {
                "status": "Connected",
                "server": result[0],
                "database": result[1],
                "login": result[2],
                "datetime": result[3],
            }
    except Exception as error:
        return {"status": "Failed", "error": str(error)}


def run_query_sets(config, sql, params=None):
    """Executa um batch SQL e devolve uma lista de DataFrames (um por result set)."""
    frames = []
    conn = get_connection(config)
    try:
        conn.timeout = 30
        cursor = conn.cursor()
        cursor.execute(sql, params or [])

        while True:
            if cursor.description:
                columns = [c[0] for c in cursor.description]
                rows = [tuple(r) for r in cursor.fetchall()]
                frames.append(pd.DataFrame.from_records(rows, columns=columns, coerce_float=True))
            if not cursor.nextset():
                break

        cursor.close()
    finally:
        conn.close()

    return frames
