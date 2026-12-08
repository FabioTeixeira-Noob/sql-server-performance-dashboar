import streamlit as st
from connections import load_servers
from dashboard_utils import inject_css, get_selected_server, run_single, show_query_error, configure_refresh
from queries import BLOCKING, DEADLOCKS

st.set_page_config(page_title="Bloqueios e Deadlocks | SQL Monitor", layout="wide")
inject_css()
st.title("Bloqueios e Deadlocks")
st.caption("Identificar pedidos bloqueados e analisar deadlocks registados pela sessão system_health")

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)

left, right = st.columns(2)
try:
    blocking = run_single(cfg, BLOCKING)
    with left:
        st.metric("Pedidos bloqueados agora", len(blocking))
    with right:
        st.metric("Sessões bloqueadoras distintas", int(blocking["blocking_session_id"].nunique()) if not blocking.empty else 0)

    st.subheader("Bloqueios atuais")
    if blocking.empty:
        st.success("Não foram detetados pedidos bloqueados no momento da recolha.")
    else:
        st.warning("Um bloqueio é uma observação pontual. Volte a verificar antes de tomar qualquer ação.")
        st.dataframe(blocking, use_container_width=True, hide_index=True)
        st.download_button("Transferir relatório de bloqueios", blocking.to_csv(index=False), "relatorio_bloqueios.csv", "text/csv")

    st.subheader("Deadlocks recentes")
    try:
        deadlocks = run_single(cfg, DEADLOCKS)
        if deadlocks.empty:
            st.info("Não foram encontrados deadlocks no ring buffer da sessão system_health. Os eventos mais antigos podem já ter sido substituídos.")
        else:
            st.dataframe(deadlocks, use_container_width=True, hide_index=True)
            st.download_button("Transferir eventos de deadlock", deadlocks.to_csv(index=False), "eventos_deadlock.csv", "text/csv")
            with st.expander("Ver XML dos deadlocks"):
                for idx, row in deadlocks.iterrows():
                    st.markdown(f"**Evento {idx + 1} · {row['event_time']}**")
                    st.code(str(row["deadlock_xml"]), language="xml")
    except Exception as deadlock_exc:
        st.warning("Não foi possível ler o histórico de deadlocks. A sessão system_health ou as permissões necessárias podem não estar disponíveis.")
        with st.expander("Detalhe técnico"):
            st.code(str(deadlock_exc))
except Exception as exc:
    show_query_error(exc)
