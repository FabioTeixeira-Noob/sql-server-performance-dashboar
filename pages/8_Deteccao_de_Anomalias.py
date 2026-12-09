import time

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import anomaly as an
import collector
import history_store as hs
from connections import load_servers
from dashboard_utils import configure_refresh, get_selected_server, inject_css, show_query_error
from ui_components import download_button_csv, render_bullets, render_severity_summary, severity_text

st.set_page_config(page_title="Deteção de Anomalias | SQL Monitor", layout="wide")
inject_css()
st.title("Deteção de Anomalias")
st.caption(
    "Compara as métricas atuais com o histórico recolhido (média móvel, desvio padrão e Z-score) "
    "para detetar consumos e degradações fora do normal. Apenas leitura nas instâncias SQL Server."
)

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)
key = hs.server_key(cfg)

settings = collector.get_history_settings()
interval = settings["sample_interval_seconds"]
worker = collector.ensure_background_collector()

# ---------------------------------------------------------------------------
# Parâmetros
# ---------------------------------------------------------------------------
st.sidebar.divider()
st.sidebar.subheader("Parâmetros de deteção")
PERIODS = {"Última hora": 3600, "Últimas 6 horas": 6 * 3600, "Últimas 24 horas": 24 * 3600, "Últimos 7 dias": 7 * 86400}
period_label = st.sidebar.selectbox("Período", list(PERIODS), index=1, key="anom_period")
period_seconds = PERIODS[period_label]
window = st.sidebar.slider(
    "Janela da média móvel (amostras)", 10, 120, 30, 5, key="anom_window",
    help="Número de amostras anteriores usadas para calcular a linha de base.",
)
z_threshold = st.sidebar.slider(
    "Limiar de Z-score", 2.0, 6.0, 3.0, 0.5, key="anom_z",
    help="Quanto maior, menos sensível. 3 corresponde a ~99,7% das variações normais.",
)
min_samples = st.sidebar.slider("Mínimo de amostras", 8, 60, 12, 2, key="anom_min_samples")

if st.sidebar.button("Recolher amostra agora", use_container_width=True, key="anom_collect_now"):
    try:
        with st.spinner("A recolher amostra..."):
            collector.collect_snapshot(cfg)
        st.sidebar.success("Amostra recolhida.")
    except Exception as exc:
        st.sidebar.error("Falha na recolha.")
        show_query_error(exc, "Não foi possível recolher a amostra")

# Garante pelo menos uma amostra recente mesmo que a thread de fundo ainda não tenha corrido
try:
    collector.collect_if_due(cfg, interval)
except Exception as exc:
    show_query_error(exc, "Não foi possível recolher uma amostra neste servidor")

# ---------------------------------------------------------------------------
# Estado do histórico
# ---------------------------------------------------------------------------
info = hs.sample_stats(key)
samples = info["samples"]
first = pd.to_datetime(info["first_ts"], unit="s") if info["first_ts"] else None
st.caption(
    f"Histórico local: **{samples}** amostra(s) · intervalo de recolha **{interval}s** · "
    f"retenção **{settings['retention_days']} dias** · "
    + (f"desde {pd.Timestamp(first).strftime('%Y-%m-%d %H:%M')} (UTC)" if first is not None else "sem dados ainda")
    + (" · recolha em segundo plano ativa" if worker is not None else " · recolha em segundo plano desativada")
)

if samples < min_samples:
    st.info(
        f"A construir a linha de base: {samples} de {min_samples} amostras necessárias "
        f"(~{max(0, min_samples - samples) * interval // 60 + 1} min). "
        "A deteção começa automaticamente quando houver histórico suficiente. "
        "Para manter o histórico a crescer com o painel fechado, execute `python collector_service.py`."
    )
    st.progress(min(samples / max(min_samples, 1), 1.0))

load_seconds = period_seconds + window * interval * 2
history = hs.load_history(key, since_seconds=load_seconds)
cutoff = pd.Timestamp.now() - pd.Timedelta(seconds=period_seconds)

result = an.detect_anomalies(history, window=window, z_threshold=z_threshold, min_samples=min_samples)
frames = result["frames"]
episodes = result["episodes"]
if not episodes.empty:
    episodes = episodes[(episodes["Fim"] >= cutoff) | (episodes["Estado"] == "Ativa")].reset_index(drop=True)

active = episodes[episodes["Estado"] == "Ativa"] if not episodes.empty else episodes
counts = {s: 0 for s in an.SEVERITIES}
for sev in active["Severidade"] if not active.empty else []:
    counts[sev] += 1

render_severity_summary(counts)
m1, m2, m3 = st.columns(3)
m1.metric("Métricas analisadas", len(frames), f"de {len(an.METRICS)}", delta_color="off")
m2.metric("Episódios no período", len(episodes))
m3.metric("Amostras no período", int(history[history["ts"] >= cutoff]["ts"].nunique()) if not history.empty else 0)

tab_anom, tab_charts, tab_cmp, tab_data = st.tabs(
    ["Anomalias", "Gráficos por métrica", "Comparação com o histórico", "Dados"]
)

# ---------------------------------------------------------------------------
# Anomalias
# ---------------------------------------------------------------------------
with tab_anom:
    st.subheader("Anomalias ativas")
    if not frames:
        st.info("Sem histórico suficiente para detetar anomalias. Aguarde a recolha de mais amostras.")
    elif active.empty:
        st.success("Nenhuma anomalia ativa: as métricas estão dentro do comportamento histórico esperado.")
    else:
        for idx, row in active.iterrows():
            header = f"{severity_text(row['Severidade'])} · {row['Grupo']} · {row['Métrica']} · Z {row['Z-score']:+.1f}"
            with st.expander(header, expanded=(idx < 3 and row["Severidade"] in ("Crítica", "Alta"))):
                st.caption(f"Desde {row['Início']:%Y-%m-%d %H:%M:%S} · {row['Amostras']} amostra(s)")
                st.markdown("**Evidências**")
                st.markdown(f"- {row['Evidência']}")
                st.markdown("**Recomendações**")
                render_bullets([r.strip("• ").strip() for r in row["Recomendações"].split("• ") if r.strip()])

    st.subheader("Episódios no período")
    past = episodes[episodes["Estado"] != "Ativa"] if not episodes.empty else episodes
    if past.empty:
        st.info("Sem episódios resolvidos no período selecionado.")
    else:
        view = past[["Severidade", "Grupo", "Métrica", "Início", "Fim", "Amostras", "Pico", "Baseline", "Z-score", "Evidência"]].copy()
        view["Severidade"] = view["Severidade"].map(severity_text)
        view[["Pico", "Baseline", "Z-score"]] = view[["Pico", "Baseline", "Z-score"]].round(2)
        st.dataframe(view, use_container_width=True, hide_index=True)
    if not episodes.empty:
        download_button_csv(
            episodes.drop(columns=["metric"]), "anomalias.csv", "Transferir anomalias (CSV)", key="anom_dl"
        )

    if result["insufficient"]:
        labels = ", ".join(an.METRICS[k].label for k, _ in result["insufficient"])
        st.caption(f"Métricas ainda sem histórico suficiente: {labels}.")

# ---------------------------------------------------------------------------
# Gráficos
# ---------------------------------------------------------------------------
def build_chart(frame, mdef):
    frame = frame[frame.index >= cutoff]
    fig = go.Figure()
    if frame.empty:
        return fig
    fig.add_trace(go.Scatter(x=frame.index, y=frame["upper"], mode="lines", line=dict(width=0),
                             showlegend=False, hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=frame.index, y=frame["lower"], mode="lines", line=dict(width=0),
                             fill="tonexty", fillcolor="rgba(34,139,230,0.12)",
                             name=f"Banda ±{z_threshold:g}σ", hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=frame.index, y=frame["value"], mode="lines", name="Valor",
                             line=dict(color="#1c7ed6", width=2)))
    fig.add_trace(go.Scatter(x=frame.index, y=frame["ma"], mode="lines", name="Média móvel",
                             line=dict(color="#495057", dash="dash", width=1.5)))
    anomalous = frame[frame["flag"] == 2]
    if not anomalous.empty:
        fig.add_trace(go.Scatter(x=anomalous.index, y=anomalous["value"], mode="markers", name="Anomalia",
                                 marker=dict(color="#e03131", size=9)))
    warning = frame[frame["flag"] == 1]
    if not warning.empty:
        fig.add_trace(go.Scatter(x=warning.index, y=warning["value"], mode="markers", name="Aviso",
                                 marker=dict(color="#f08c00", size=7)))
    fig.update_layout(
        height=300, margin=dict(l=10, r=10, t=40, b=10), title=mdef.label,
        yaxis_title=mdef.unit or None, legend=dict(orientation="h", y=-0.2),
    )
    return fig


with tab_charts:
    st.subheader("Evolução e bandas de normalidade")
    if not frames:
        st.info("Sem histórico suficiente para desenhar as bandas.")
    else:
        groups = [g for g in an.GROUPS if any(an.METRICS[k].group == g and k in frames for k in an.METRICS)]
        selected_groups = st.multiselect("Grupos", groups, default=groups[:3], key="anom_groups")
        keys = [k for k, m in an.METRICS.items() if m.group in selected_groups and k in frames]
        for i in range(0, len(keys), 2):
            cols = st.columns(2)
            for col, k in zip(cols, keys[i : i + 2]):
                col.plotly_chart(build_chart(frames[k], an.METRICS[k]), use_container_width=True, key=f"anom_chart_{k}")
        st.caption(
            "A linha tracejada é a média móvel das amostras anteriores; a banda sombreada representa "
            f"±{z_threshold:g} desvios padrão. Pontos vermelhos são anomalias; laranja são avisos persistentes."
        )

# ---------------------------------------------------------------------------
# Comparação com o histórico
# ---------------------------------------------------------------------------
with tab_cmp:
    st.subheader("Valores atuais vs histórico")
    full_history = hs.load_history(key, since_seconds=7 * 86400)
    comparison = an.compare_with_history(full_history)
    if comparison.empty:
        st.info("Sem dados para comparar.")
    else:
        shown = comparison.copy()
        st.dataframe(shown.round(2), use_container_width=True, hide_index=True)
        st.caption(
            "As médias e percentis consideram apenas amostras anteriores à última. "
            "'Mesma hora' compara com a mesma hora do dia em dias anteriores (precisa de mais de 1 dia de histórico)."
        )

# ---------------------------------------------------------------------------
# Dados
# ---------------------------------------------------------------------------
with tab_data:
    st.subheader("Amostras recolhidas")
    if history.empty:
        st.info("Ainda não existem amostras.")
    else:
        wide = history.pivot_table(index="ts", columns="metric", values="value", aggfunc="last").sort_index(ascending=False)
        wide = wide.rename(columns={k: an.METRICS[k].label for k in wide.columns if k in an.METRICS})
        st.dataframe(wide.head(500).round(2), use_container_width=True)
        st.download_button(
            "Transferir histórico (CSV)", wide.reset_index().to_csv(index=False).encode("utf-8-sig"),
            "historico_metricas.csv", "text/csv", key="anom_dl_hist",
        )

    st.markdown("**Gestão do histórico local**")
    st.caption(f"Ficheiro: `{hs.get_db_path()}` (apenas no computador onde o painel corre).")
    confirm = st.checkbox("Confirmo que quero apagar o histórico DESTE servidor", key="anom_confirm_clear")
    if st.button("Apagar histórico deste servidor", disabled=not confirm, key="anom_clear"):
        hs.clear_server(key)
        st.success("Histórico apagado. A linha de base será reconstruída.")
        time.sleep(0.5)
        st.rerun()
