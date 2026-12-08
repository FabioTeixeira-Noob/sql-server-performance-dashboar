import streamlit as st
import plotly.express as px
from connections import load_servers
from dashboard_utils import inject_css, get_selected_server, run_single, show_query_error, configure_refresh
from queries import WAIT_STATS

st.set_page_config(page_title="Estatísticas de Espera | SQL Monitor", layout="wide")
inject_css()
st.title("Estatísticas de Espera")
st.caption("Categorias de espera acumuladas registadas pela instância SQL Server")

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)

try:
    waits = run_single(cfg, WAIT_STATS)
    if waits.empty:
        st.info("Não foram devolvidas estatísticas de espera.")
    else:
        total_wait = int(waits["wait_time_ms"].sum())
        total_tasks = int(waits["waiting_tasks_count"].sum())
        a, b, c = st.columns(3)
        a.metric("Categorias de espera", len(waits))
        b.metric("Tempo de espera registado", f"{total_wait / 1000:,.1f} s")
        c.metric("Tarefas em espera", f"{total_tasks:,}")

        st.subheader("Principais esperas por duração acumulada")
        fig = px.bar(
            waits.head(20).sort_values("wait_time_ms"),
            x="wait_time_ms",
            y="wait_type",
            orientation="h",
            hover_data=["waiting_tasks_count", "signal_wait_time_ms", "resource_wait_time_ms", "pct_of_captured_waits"],
        )
        fig.update_layout(height=600, xaxis_title="Tempo de espera (ms)", yaxis_title="Tipo de espera")
        st.plotly_chart(fig, use_container_width=True)
        st.dataframe(waits, use_container_width=True, hide_index=True)
        st.download_button("Transferir estatísticas de espera (CSV)", waits.to_csv(index=False), "estatisticas_espera.csv", "text/csv")

        st.warning(
            "As estatísticas de espera são acumuladas, não uma taxa em tempo real de 30 segundos. "
            "Interprete-as em conjunto com o tempo de atividade, a carga de trabalho, as esperas benignas conhecidas e as variações entre intervalos."
        )
except Exception as exc:
    show_query_error(exc)
