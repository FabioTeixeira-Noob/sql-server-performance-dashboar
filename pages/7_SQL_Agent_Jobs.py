import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

import agent_jobs as aj
from connections import load_servers
from dashboard_utils import (
    configure_refresh,
    get_selected_server,
    inject_css,
    run_single,
    show_query_error,
)
from history_store import server_key
from queries_advanced import (
    AGENT_ACTIVITY,
    AGENT_HISTORY,
    AGENT_JOBS,
    AGENT_SERVICE,
    AGENT_STEP_FAILURES,
)
from ui_components import (
    download_button_csv,
    render_alert,
    render_severity_summary,
    severity_text,
)

st.set_page_config(page_title="SQL Agent Jobs | SQL Monitor", layout="wide")
inject_css()
st.title("SQL Server Agent e Automação")
st.caption(
    "Estado, histórico e anomalias dos jobs do SQL Server Agent (msdb). "
    "Apenas leitura: o painel não inicia, para nem altera jobs."
)

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)
key = server_key(cfg)

st.sidebar.divider()
st.sidebar.subheader("Opções dos jobs")
days = st.sidebar.select_slider(
    "Histórico analisado (dias)", options=[3, 7, 14, 30, 60, 90], value=14, key="agent_days"
)
z_threshold = st.sidebar.slider(
    "Sensibilidade (Z-score) para duração anormal", 2.0, 5.0, 3.0, 0.5, key="agent_z",
    help="Um job é considerado anormal quando a duração excede a média histórica em Z desvios padrão.",
)


@st.cache_data(ttl=120, show_spinner=False)
def load_history(server_id, _cfg, period):
    return run_single(_cfg, AGENT_HISTORY, [int(period)])


@st.cache_data(ttl=120, show_spinner=False)
def load_step_failures(server_id, _cfg, period):
    return run_single(_cfg, AGENT_STEP_FAILURES, [int(period)])


def fmt_ts(value):
    return value.strftime("%Y-%m-%d %H:%M:%S") if pd.notna(value) else "—"


try:
    with st.spinner("A ler jobs do SQL Server Agent..."):
        jobs = run_single(cfg, AGENT_JOBS)
        activity = run_single(cfg, AGENT_ACTIVITY)
        history_raw = load_history(key, cfg, days)
except Exception as exc:
    message = str(exc)
    if "msdb" in message.lower() or "sysjob" in message.lower() or "(229)" in message or "(916)" in message:
        st.error("Sem acesso aos dados do SQL Server Agent (msdb).")
        st.info(
            "O login de monitorização precisa de acesso à base msdb e de pertencer a SQLAgentReaderRole "
            "(para ver todos os jobs). Peça ao DBA para validar, por exemplo:\n\n"
            "`USE msdb; CREATE USER [login] FOR LOGIN [login]; ALTER ROLE SQLAgentReaderRole ADD MEMBER [login];`\n\n"
            "Em edições sem SQL Server Agent (Express) ou em Azure SQL Database este módulo não está disponível."
        )
        with st.expander("Detalhe técnico"):
            st.code(message)
    else:
        show_query_error(exc)
    st.stop()

try:
    service = run_single(cfg, AGENT_SERVICE)
except Exception:
    service = pd.DataFrame()

try:
    step_failures = load_step_failures(key, cfg, days)
except Exception:
    step_failures = pd.DataFrame()

history = aj.prepare_history(history_raw)
activity_p = aj.prepare_activity(activity)
summary, alerts, server_now = aj.analyze_jobs(jobs, activity_p, history, z_threshold)
stats = aj.global_stats(summary)

if jobs.empty:
    st.info("Não existem jobs configurados neste servidor.")
    st.stop()

# Estado do serviço
if not service.empty:
    row = service.iloc[0]
    running_service = "running" in str(row["status_desc"]).lower()
    if running_service:
        st.success(f"SQL Server Agent em execução (arranque: {row['last_startup_time']}).")
    else:
        st.error(f"SQL Server Agent não está em execução ({row['status_desc']}). Os jobs agendados não serão iniciados.")

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("Jobs", stats["total"], f"{stats['enabled']} ativos", delta_color="off")
k2.metric("Em execução", stats["running"])
k3.metric("Última execução falhou", stats["failed_last"])
k4.metric("Falhas consecutivas (≥2)", stats["consecutive"])
k5.metric("Duração anormal", stats["abnormal"])
k6.metric(
    f"Sucesso ({days} d)",
    f"{stats['success_rate']:.1f}%" if not np.isnan(stats["success_rate"]) else "N/D",
)

counts = {s: 0 for s in aj.SEVERITIES}
for alert in alerts:
    counts[alert["severity"]] += 1

tab_over, tab_jobs, tab_hist, tab_run, tab_steps, tab_stats = st.tabs(
    ["Alertas e recomendações", "Jobs", "Histórico", "Em execução e agendamentos", "Falhas de passos", "Estatísticas"]
)

# ---------------------------------------------------------------------------
# Alertas e recomendações
# ---------------------------------------------------------------------------
with tab_over:
    st.subheader("Alertas")
    render_severity_summary(counts)
    if not alerts:
        st.success("Nenhum problema detetado nos jobs com os critérios atuais.")
    for idx, alert in enumerate(alerts[:50]):
        render_alert(alert, expanded=(idx < 2 and alert["severity"] in ("Crítica", "Alta")))

    st.subheader("Recomendações para o DBA")
    for severity, text in aj.dba_recommendations(summary, alerts, service):
        st.markdown(f"- {severity_text(severity)} — {text}")
    st.caption(
        "A duração anormal compara cada execução com a média histórica de execuções com sucesso "
        "(mínimo de 5 execuções). Os alertas são indícios: confirme antes de intervir."
    )

# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
with tab_jobs:
    st.subheader("Todos os jobs")
    f1, f2, f3 = st.columns([2, 2, 1])
    estados = sorted(summary["Estado"].unique())
    selected_states = f1.multiselect("Estado", estados, default=estados, key="agent_filter_state")
    text_filter = f2.text_input("Filtrar por nome", "", key="agent_filter_name")
    only_enabled = f3.checkbox("Só ativos", value=False, key="agent_only_enabled")

    view = summary[summary["Estado"].isin(selected_states)]
    if text_filter:
        view = view[view["Job"].str.contains(text_filter, case=False, na=False)]
    if only_enabled:
        view = view[view["Habilitado"]]

    display = pd.DataFrame(
        {
            "Job": view["Job"],
            "Estado": [f"{aj.STATUS_ICON.get(s, '')} {s}" for s in view["Estado"]],
            "Ativo": view["Habilitado"].map({True: "Sim", False: "Não"}),
            "Última execução": view["Última execução"].map(fmt_ts),
            "Duração última": view["Duração última (s)"].map(aj.format_duration),
            "Duração média": view["Duração média (s)"].map(aj.format_duration),
            "P95": view["P95 (s)"].map(aj.format_duration),
            "Anormal": view["Duração anormal"].map({True: "⚠️ Sim", False: ""}),
            "Falhas consec.": view["Falhas consecutivas"],
            "Sucesso (%)": view["Taxa de sucesso (%)"].round(1),
            "Próxima execução": view["Próxima execução"].map(fmt_ts),
            "Agendamento": view["Agendamentos"],
        }
    )
    st.dataframe(display, use_container_width=True, hide_index=True)
    download_button_csv(summary.drop(columns=["job_id"]), "sql_agent_jobs.csv", "Transferir resumo dos jobs (CSV)", key="agent_dl_jobs")

# ---------------------------------------------------------------------------
# Histórico
# ---------------------------------------------------------------------------
with tab_hist:
    st.subheader("Histórico de execuções")
    if history.empty:
        st.info(f"Não há execuções registadas nos últimos {days} dias.")
    else:
        names = ["(Todos os jobs)"] + sorted(history["job_name"].unique())
        chosen = st.selectbox("Job", names, key="agent_hist_job")

        if chosen == "(Todos os jobs)":
            daily = aj.daily_status_counts(history)
            fig = px.bar(
                daily, x="dia", y="execucoes", color="estado",
                color_discrete_map={"Sucesso": "#2f9e44", "Falha": "#e03131", "Cancelado": "#868e96", "Repetição": "#f08c00"},
                labels={"dia": "Dia", "execucoes": "Execuções", "estado": "Estado"},
            )
            fig.update_layout(height=380, barmode="stack")
            st.plotly_chart(fig, use_container_width=True)
            subset = history
        else:
            subset = history[history["job_name"] == chosen].sort_values("inicio")
            ok = subset[subset["run_status"] == 1]
            baseline = aj.duration_baseline(ok["duracao_s"].tolist())

            fig = go.Figure()
            fig.add_trace(go.Scatter(
                x=ok["inicio"], y=ok["duracao_s"], mode="lines+markers", name="Duração (sucesso)",
            ))
            failed = subset[subset["run_status"] == 0]
            if not failed.empty:
                fig.add_trace(go.Scatter(
                    x=failed["inicio"], y=failed["duracao_s"], mode="markers", name="Falha",
                    marker=dict(color="#e03131", size=11, symbol="x"),
                ))
            if baseline:
                upper = baseline["mean"] + z_threshold * baseline["std_eff"]
                fig.add_hline(y=baseline["mean"], line_dash="dash", annotation_text="Média")
                fig.add_hline(y=upper, line_dash="dot", line_color="#f08c00", annotation_text=f"Limite (Z={z_threshold:g})")
            fig.update_layout(height=380, xaxis_title="Início da execução", yaxis_title="Duração (s)")
            st.plotly_chart(fig, use_container_width=True)

        table = subset[["job_name", "estado", "inicio", "duracao_s", "retries_attempted", "message"]].copy()
        table["estado"] = table["estado"].map(lambda s: f"{aj.STATUS_ICON.get(s, '')} {s}")
        table["duracao_s"] = table["duracao_s"].map(aj.format_duration)
        table = table.rename(
            columns={"job_name": "Job", "estado": "Estado", "inicio": "Início", "duracao_s": "Duração",
                     "retries_attempted": "Repetições", "message": "Mensagem"}
        )
        st.dataframe(table.head(500), use_container_width=True, hide_index=True)
        download_button_csv(table, "historico_jobs.csv", "Transferir histórico (CSV)", key="agent_dl_hist")

# ---------------------------------------------------------------------------
# Em execução e agendamentos
# ---------------------------------------------------------------------------
with tab_run:
    st.subheader("Jobs em execução")
    running = summary[summary["Estado"] == "Em execução"]
    if running.empty:
        st.success("Nenhum job em execução neste momento.")
    else:
        step_by_job = (
            activity_p.set_index("job_id")["current_step"].to_dict() if "current_step" in activity_p.columns else {}
        )
        run_view = pd.DataFrame(
            {
                "Job": running["Job"],
                "Em execução há": running["Em execução há (s)"].map(aj.format_duration),
                "Duração média": running["Duração média (s)"].map(aj.format_duration),
                "P95": running["P95 (s)"].map(aj.format_duration),
                "Passo atual": running["job_id"].map(step_by_job),
                "Anormal": running["Duração anormal"].map({True: "⚠️ Sim", False: ""}),
            }
        )
        st.dataframe(run_view, use_container_width=True, hide_index=True)

    st.subheader("Próximas execuções agendadas")
    upcoming = summary[summary["Próxima execução"].notna() & summary["Habilitado"]].sort_values("Próxima execução")
    if upcoming.empty:
        st.info("Sem execuções futuras registadas pelo Agent.")
    else:
        st.caption(f"Hora atual do servidor: {fmt_ts(server_now)}")
        st.dataframe(
            pd.DataFrame(
                {
                    "Job": upcoming["Job"],
                    "Próxima execução": upcoming["Próxima execução"].map(fmt_ts),
                    "Agendamento": upcoming["Agendamentos"],
                    "Duração média": upcoming["Duração média (s)"].map(aj.format_duration),
                }
            ).head(50),
            use_container_width=True, hide_index=True,
        )

# ---------------------------------------------------------------------------
# Falhas de passos
# ---------------------------------------------------------------------------
with tab_steps:
    st.subheader("Falhas de passos recentes")
    if step_failures is None or step_failures.empty:
        st.success(f"Sem falhas de passos nos últimos {days} dias.")
    else:
        steps = step_failures.copy()
        steps["Quando"] = [aj.parse_agent_datetime(d, t) for d, t in zip(steps["run_date"], steps["run_time"])]
        steps = steps[["job_name", "step_id", "step_name", "Quando", "sql_message_id", "sql_severity", "message"]].rename(
            columns={"job_name": "Job", "step_id": "Passo", "step_name": "Nome do passo",
                     "sql_message_id": "Erro SQL", "sql_severity": "Severidade SQL", "message": "Mensagem"}
        )
        st.dataframe(steps, use_container_width=True, hide_index=True)
        download_button_csv(steps, "falhas_passos.csv", "Transferir falhas (CSV)", key="agent_dl_steps")

# ---------------------------------------------------------------------------
# Estatísticas
# ---------------------------------------------------------------------------
with tab_stats:
    st.subheader("Estatísticas por job")
    ran = summary[summary["Execuções"] > 0]
    if ran.empty:
        st.info("Sem execuções no período para calcular estatísticas.")
    else:
        c1, c2 = st.columns(2)
        slow = ran.dropna(subset=["Duração média (s)"]).sort_values("Duração média (s)", ascending=False).head(15)
        if not slow.empty:
            c1.markdown("**Jobs mais demorados (duração média)**")
            c1.plotly_chart(
                px.bar(slow.sort_values("Duração média (s)"), x="Duração média (s)", y="Job", orientation="h"),
                use_container_width=True,
            )
        low = ran.dropna(subset=["Taxa de sucesso (%)"]).sort_values("Taxa de sucesso (%)").head(15)
        c2.markdown("**Jobs com menor taxa de sucesso**")
        c2.plotly_chart(
            px.bar(low.sort_values("Taxa de sucesso (%)", ascending=False), x="Taxa de sucesso (%)", y="Job", orientation="h"),
            use_container_width=True,
        )

        stat_table = ran[
            ["Job", "Execuções", "Sucessos", "Falhas", "Taxa de sucesso (%)", "Duração média (s)",
             "Mediana (s)", "P95 (s)", "Falhas consecutivas"]
        ].round(1)
        st.dataframe(stat_table, use_container_width=True, hide_index=True)
        download_button_csv(stat_table, "estatisticas_jobs.csv", "Transferir estatísticas (CSV)", key="agent_dl_stats")

st.caption(
    "Datas e horas em hora do servidor SQL Server. Para tendências de longo prazo, aumente a retenção do "
    "histórico do Agent (sysjobhistory)."
)
