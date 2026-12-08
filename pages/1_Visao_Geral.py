import streamlit as st
from connections import load_servers
from dashboard_utils import inject_css, get_selected_server, run_query, show_query_error, configure_refresh
from queries import OVERVIEW

st.set_page_config(page_title="Visão Geral | SQL Monitor", layout="wide")
inject_css()
st.title("Visão Geral")
st.caption("Estado atual da instância e disponibilidade das bases de dados")

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)

try:
    frames = run_query(cfg, OVERVIEW)
    if len(frames) < 6:
        st.warning("O servidor devolveu menos conjuntos de resultados do que o esperado. Verifique as permissões DMV e a versão do SQL Server.")
        st.stop()

    info, memory, sessions, requests, databases, cpu = frames[:6]
    server = info.iloc[0] if not info.empty else {}
    mem = memory.iloc[0] if not memory.empty else {}
    sess = sessions.iloc[0] if not sessions.empty else {}
    req = requests.iloc[0] if not requests.empty else {}
    cpu_row = cpu.iloc[0] if not cpu.empty else {}

    st.subheader(server.get("server_name", cfg["name"]))
    st.caption(f"Versão: {server.get('product_version', 'N/D')} · Edição: {server.get('edition', 'N/D')}")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("CPU do processo SQL", f"{cpu_row.get('sql_process_cpu_percent', 'N/D')}%")
    c2.metric("Memória SQL", f"{mem.get('sql_memory_mb', 0):,.0f} MB")
    c3.metric("Sessões de utilizador", int(sess.get("user_sessions", 0)))
    c4.metric("Pedidos ativos", int(req.get("active_requests", 0)))

    c5, c6, c7 = st.columns(3)
    c5.metric("Pedidos bloqueados", int(req.get("blocked_requests", 0)))
    c6.metric("Sessões inativas (sleeping)", int(sess.get("sleeping_sessions", 0)))
    c7.metric("Sistema inativo", f"{cpu_row.get('system_idle_percent', 'N/D')}%")

    st.subheader("Estado das bases de dados")
    st.dataframe(databases, use_container_width=True, hide_index=True)
    st.caption(f"Hora de arranque do SQL Server: {server.get('sqlserver_start_time', 'N/D')}")
except Exception as exc:
    show_query_error(exc)
