import streamlit as st
import plotly.express as px
from connections import load_servers
from dashboard_utils import inject_css, get_selected_server, run_single, show_query_error, configure_refresh
from queries import ACTIVE_QUERIES, TOP_CACHED_QUERIES

st.set_page_config(page_title="Desempenho de Queries | SQL Monitor", layout="wide")
inject_css()
st.title("Desempenho de Queries")
st.caption("Pedidos em execução e estatísticas de desempenho das queries em cache")

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)

try:
    live = run_single(cfg, ACTIVE_QUERIES)
    cached = run_single(cfg, TOP_CACHED_QUERIES)

    a, b, c = st.columns(3)
    a.metric("Pedidos em execução", len(live))
    a.metric("Amostras de queries em cache", len(cached))
    b.metric("CPU em tempo real (ms)", int(live["cpu_ms"].sum()) if not live.empty else 0)
    c.metric("Leituras lógicas em tempo real", int(live["logical_reads"].sum()) if not live.empty else 0)

    st.subheader("Pedidos em execução")
    if live.empty:
        st.success("Não há pedidos de utilizador em execução neste momento.")
    else:
        st.dataframe(live, use_container_width=True, hide_index=True)
        st.download_button("Transferir pedidos ativos (CSV)", live.to_csv(index=False), "pedidos_ativos.csv", "text/csv")

    st.subheader("Queries em cache com maior CPU total")
    st.caption("Estes valores são acumulados para os planos atualmente presentes na cache de planos; não correspondem a um relatório de janela temporal fixa.")
    if not cached.empty:
        metric = st.selectbox("Ordenar queries em cache por", ["total_cpu_ms", "avg_cpu_ms", "avg_elapsed_ms", "avg_logical_reads"])
        chart_data = cached.head(15).copy()
        chart_data["query_label"] = chart_data.index.astype(str)
        fig = px.bar(chart_data, x="query_label", y=metric, hover_data=["database_name", "execution_count", "statement_text"])
        fig.update_layout(xaxis_title="Linha da query em cache", yaxis_title=metric, height=380)
        st.plotly_chart(fig, use_container_width=True)
        st.dataframe(cached, use_container_width=True, hide_index=True)
        st.download_button("Transferir queries em cache (CSV)", cached.to_csv(index=False), "queries_em_cache.csv", "text/csv")
    else:
        st.info("Não foram devolvidas estatísticas de queries em cache.")
except Exception as exc:
    show_query_error(exc)
