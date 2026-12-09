"""Componentes de interface partilhados pelos novos módulos."""

import streamlit as st

SEVERITY_ICON = {"Crítica": "🔴", "Alta": "🟠", "Média": "🟡", "Baixa": "🔵", "Info": "⚪"}
SEVERITIES = ["Crítica", "Alta", "Média", "Baixa", "Info"]


def severity_text(severity):
    return f"{SEVERITY_ICON.get(severity, '')} {severity}"


def render_severity_summary(counts, show=("Crítica", "Alta", "Média", "Baixa")):
    """Linha de métricas com o número de ocorrências por severidade."""
    columns = st.columns(len(show) + 1)
    columns[0].metric("Total", sum(counts.get(s, 0) for s in SEVERITIES))
    for column, severity in zip(columns[1:], show):
        column.metric(severity_text(severity), counts.get(severity, 0))


def render_bullets(items):
    for item in items:
        st.markdown(f"- {item}")


def render_finding(finding, expanded=False):
    """Mostra um diagnóstico do Assistente de Performance."""
    header = f"{severity_text(finding['severity'])} · {finding['category']} · {finding['title']}"
    with st.expander(header, expanded=expanded):
        meta = []
        if finding.get("database"):
            meta.append(f"Base de dados: **{finding['database']}**")
        if finding.get("query_label"):
            meta.append(f"Query: `{finding['query_label']}`")
        meta.append(f"Origem: {finding.get('source', 'cache')}")
        st.caption(" · ".join(meta))

        st.markdown(f"**Causa provável:** {finding['cause']}")
        st.markdown("**Evidências**")
        render_bullets(finding["evidence"])
        st.markdown("**Recomendações**")
        render_bullets(finding["recommendation"])
        if finding.get("statement"):
            with st.container():
                st.caption("Texto da instrução")
                st.code(str(finding["statement"])[:2000], language="sql")


def render_alert(alert, expanded=False):
    """Mostra um alerta de job do SQL Server Agent."""
    header = f"{severity_text(alert['severity'])} · {alert['job']} · {alert['title']}"
    with st.expander(header, expanded=expanded):
        st.markdown("**Evidências**")
        render_bullets(alert["evidence"])
        st.markdown("**Recomendações**")
        render_bullets(alert["recommendation"])


def download_button_csv(df, filename, label, key=None):
    if df is None or df.empty:
        return
    st.download_button(
        label,
        df.to_csv(index=False).encode("utf-8-sig"),
        filename,
        "text/csv",
        key=key,
    )
