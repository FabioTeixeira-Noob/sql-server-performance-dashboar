import streamlit as st

from connections import load_servers, test_connection
from dashboard_utils import render_server_selector
from collector import ensure_background_collector


st.set_page_config(
    page_title="Painel de Desempenho SQL Server",
    page_icon="📊",
    layout="wide"
)

st.title("Painel de Desempenho SQL Server")
st.caption("Monitorização centralizada e análise de desempenho de SQL Server.")

# Carregar servidores configurados
servers = load_servers()

# Arranca a recolha de histórico em segundo plano (alimenta a Deteção de Anomalias).
# Uma falha aqui nunca deve impedir o painel de abrir.
try:
    ensure_background_collector()
except Exception:
    pass

# Seleção de servidor
selected_server = render_server_selector(servers)

if selected_server:

    st.sidebar.divider()

    if st.sidebar.button("Testar ligação", use_container_width=True):

        with st.spinner("A testar a ligação ao SQL Server..."):
            result = test_connection(selected_server)

        if result["status"] == "Connected":
            st.sidebar.success("Ligação efetuada com sucesso")
            st.success(
                f"Ligado a {result['server']} "
                f"com o login {result['login']}"
            )
        else:
            st.sidebar.error("Falha na ligação")
            st.error(result["error"])

    st.subheader("Área de monitorização")

    st.write("Selecione um módulo no menu lateral:")

    st.markdown("""
    - **Visão Geral:** Estado do servidor, bases de dados e sessões.
    - **Desempenho de Queries:** Queries ativas e mais dispendiosas.
    - **Bloqueios e Deadlocks:** Cadeias de bloqueio e evidências de deadlocks.
    - **Armazenamento e I/O:** Tamanho dos ficheiros das bases de dados e latência de I/O.
    - **Estatísticas de Espera:** Categorias de espera do SQL Server.
    - **Assistente de Performance:** Diagnóstico de queries, planos, índices e memória, por severidade.
    - **SQL Agent Jobs:** Estado, histórico, falhas e durações anormais dos jobs.
    - **Deteção de Anomalias:** Comparação com o histórico (média móvel, desvio padrão e Z-score).
    """)

    st.info(
        f"Servidor selecionado: {selected_server['name']} "
        f"({selected_server['server']})"
    )

    st.caption(
        "O painel faz apenas monitorização em modo de leitura. "
        "Não altera bases de dados nem a configuração do servidor."
    )

else:
    st.warning("Configure pelo menos um servidor SQL Server para continuar.")
