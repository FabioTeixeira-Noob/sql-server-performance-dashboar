import pandas as pd
import streamlit as st

from connections import load_servers, run_query_sets

try:
    from streamlit_autorefresh import st_autorefresh
except ImportError:  # pacote opcional
    st_autorefresh = None


# ---------------------------------------------------------------------------
# Aparência
# ---------------------------------------------------------------------------
def inject_css():
    st.markdown(
        """
        <style>
        .block-container { padding-top: 2rem; padding-bottom: 2rem; }
        div[data-testid="stMetric"] {
            background: #f7f9fc;
            border: 1px solid #e3e8ef;
            border-radius: 10px;
            padding: 12px 16px;
        }
        div[data-testid="stMetricLabel"] { font-size: 0.85rem; color: #52606d; }
        </style>
        """,
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# Seleção de servidor
# ---------------------------------------------------------------------------
def render_server_selector(servers):
    """Mostra a lista de servidores na sidebar e devolve a config selecionada."""
    if not servers:
        st.sidebar.warning("Nenhum servidor configurado.")
        return None

    server_options = {}
    for server_id, config in servers.items():
        label = f"{config.get('name', server_id)} ({config.get('server', 'Unknown')})"
        server_options[label] = config

    selected_name = st.sidebar.selectbox(
        "Selecionar servidor SQL",
        options=list(server_options.keys()),
        key="selected_sql_server",
    )
    return server_options[selected_name]


def get_selected_server(servers=None):
    """Usada pelas páginas: mostra o seletor e devolve a config selecionada.
    Aceita a lista de servidores (opcional); se não vier, carrega do secrets.toml.
    Interrompe a página se não houver servidor configurado."""
    if servers is None:
        servers = load_servers()
    selected = render_server_selector(servers)
    if not selected:
        st.warning("Configure pelo menos um servidor SQL Server em .streamlit/secrets.toml.")
        st.stop()
    return selected


# ---------------------------------------------------------------------------
# Execução de queries
# ---------------------------------------------------------------------------
def _split_args(a, b):
    """Aceita (server, sql) ou (sql, server)."""
    if isinstance(a, str) and isinstance(b, dict):
        return b, a
    return a, b


def run_multi(server, sql, params=None):
    """Devolve lista de DataFrames (um por result set). Levanta exceção em erro."""
    server, sql = _split_args(server, sql)
    return run_query_sets(server, sql, params)


def run_query(server, sql, params=None):
    """Alias de run_multi: devolve lista de DataFrames (um por result set)."""
    return run_multi(server, sql, params)


def run_single(server, sql, params=None):
    """Devolve um único DataFrame (o primeiro result set). Levanta exceção em erro."""
    frames = run_multi(server, sql, params)
    return frames[0] if frames else pd.DataFrame()


def show_query_error(error, title="Não foi possível executar a consulta"):
    message = str(error)
    st.error(f"{title}.")

    lowered = message.lower()
    if "permission" in lowered or "view server" in lowered or "229" in message or "300" in message:
        st.info(
            "Parece ser falta de permissões. Peça ao DBA para validar a permissão "
            "mínima (VIEW SERVER STATE ou VIEW SERVER PERFORMANCE STATE, conforme a "
            "versão do SQL Server). Não use um login sysadmin como solução."
        )
    elif "timeout" in lowered:
        st.info("A consulta excedeu o tempo limite. Tente novamente ou aumente o intervalo de refresh.")

    with st.expander("Detalhe técnico"):
        st.code(message)


# ---------------------------------------------------------------------------
# Refresh automático
# ---------------------------------------------------------------------------
def configure_refresh(default_seconds=30, key="auto_refresh"):
    """Controlo de auto-refresh na sidebar. Devolve o intervalo em segundos (0 = desligado)."""
    st.sidebar.divider()
    enabled = st.sidebar.checkbox("Auto refresh", value=True, key=f"{key}_enabled")
    seconds = st.sidebar.slider(
        "Intervalo (s)", min_value=10, max_value=300, value=default_seconds,
        step=5, key=f"{key}_seconds", disabled=not enabled,
    )

    if st.sidebar.button("Atualizar agora", use_container_width=True, key=f"{key}_now"):
        st.rerun()

    if enabled and st_autorefresh is not None:
        st_autorefresh(interval=seconds * 1000, key=f"{key}_timer")
    elif enabled:
        st.sidebar.caption("Instale streamlit-autorefresh para refresh automático.")

    return seconds if enabled else 0


# ---------------------------------------------------------------------------
# Componentes genéricos
# ---------------------------------------------------------------------------
def render_page_header(title, description=""):
    st.title(title)
    if description:
        st.caption(description)


def render_metric(label, value, help_text=None):
    st.metric(label=label, value=value, help=help_text)


def show_error(message):
    st.error(message)


def show_success(message):
    st.success(message)


def download_csv_button(df, filename, label="Exportar CSV", key=None):
    if df is None or df.empty:
        return
    st.download_button(
        label=label,
        data=df.to_csv(index=False).encode("utf-8-sig"),
        file_name=filename,
        mime="text/csv",
        key=key,
    )
