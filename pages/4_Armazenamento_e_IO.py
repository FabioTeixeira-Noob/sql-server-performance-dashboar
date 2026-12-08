import streamlit as st
import plotly.express as px
from connections import load_servers
from dashboard_utils import inject_css, get_selected_server, run_single, show_query_error, configure_refresh
from queries import IO_STATS, DATABASE_FILES

st.set_page_config(page_title="Armazenamento e I/O | SQL Monitor", layout="wide")
inject_css()
st.title("Armazenamento e I/O")
st.caption("Latência de I/O por ficheiro e armazenamento alocado no SQL Server")

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)

try:
    io = run_single(cfg, IO_STATS)
    files = run_single(cfg, DATABASE_FILES)

    c1, c2, c3 = st.columns(3)
    c1.metric("Ficheiros monitorizados", len(io))
    c2.metric("Total de leituras", f"{int(io['num_of_reads'].sum()):,}" if not io.empty else "0")
    c3.metric("Total de escritas", f"{int(io['num_of_writes'].sum()):,}" if not io.empty else "0")

    st.subheader("Latência média de I/O por ficheiro")
    st.caption("As médias são acumuladas desde o arranque do SQL Server ou do último reset das DMVs. Compare amostras ao longo do tempo para obter a latência de um intervalo específico.")
    if not io.empty:
        latency = io.melt(
            id_vars=["database_name", "logical_file_name", "file_type"],
            value_vars=["avg_read_latency_ms", "avg_write_latency_ms"],
            var_name="operation",
            value_name="latency_ms",
        )
        latency["operation"] = latency["operation"].map({
            "avg_read_latency_ms": "Leitura",
            "avg_write_latency_ms": "Escrita",
        })
        latency["file"] = latency["database_name"] + " / " + latency["logical_file_name"]
        fig = px.bar(
            latency, x="file", y="latency_ms", color="operation", barmode="group",
            hover_data=["file_type"],
            labels={"operation": "Operação"},
        )
        fig.update_layout(height=420, xaxis_title="Base de dados / ficheiro", yaxis_title="Latência média (ms)")
        st.plotly_chart(fig, use_container_width=True)
        st.dataframe(io, use_container_width=True, hide_index=True)
        st.download_button("Transferir métricas de I/O", io.to_csv(index=False), "metricas_io.csv", "text/csv")
    else:
        st.info("Não foram devolvidas estatísticas de I/O por ficheiro.")

    st.subheader("Alocação de ficheiros das bases de dados")
    st.dataframe(files, use_container_width=True, hide_index=True)
    st.download_button("Transferir ficheiros das bases de dados", files.to_csv(index=False), "ficheiros_bd.csv", "text/csv")
except Exception as exc:
    show_query_error(exc)
