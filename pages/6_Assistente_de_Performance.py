import pandas as pd
import plotly.express as px
import streamlit as st

import advisor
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
    ADVISOR_MEMORY_GRANTS,
    ADVISOR_MISSING_INDEXES,
    ADVISOR_PLAN_CACHE_HEALTH,
    ADVISOR_PLAN_XML,
    ADVISOR_TOP_QUERIES,
    ADVISOR_TOP_QUERIES_LEGACY,
)
from ui_components import (
    download_button_csv,
    render_bullets,
    render_finding,
    render_severity_summary,
    severity_text,
)

st.set_page_config(page_title="Assistente de Performance | SQL Monitor", layout="wide")
inject_css()
st.title("Assistente de Performance")
st.caption(
    "Diagnóstico de queries, planos de execução, índices e memória, com causas prováveis, "
    "evidências e recomendações. Apenas leitura: nenhuma recomendação é executada."
)

servers = load_servers()
if not servers:
    st.warning("Configure os servidores em .streamlit/secrets.toml.")
    st.stop()
cfg = get_selected_server(servers)
configure_refresh(30)
key = server_key(cfg)

st.sidebar.divider()
st.sidebar.subheader("Opções do assistente")
exclude_monitoring = st.sidebar.checkbox(
    "Ignorar queries de monitorização", value=True, key="adv_exclude_monitoring",
    help="Remove da análise as queries que leem DMVs do sistema (como as deste painel).",
)
auto_plans = st.sidebar.slider(
    "Planos a analisar automaticamente", 0, 10, 5, key="adv_auto_plans",
    help="Lê o plano das N queries mais relevantes. Cada plano é uma leitura pontual, guardada em cache 5 minutos.",
)


# ---------------------------------------------------------------------------
# Leituras (em cache para não repetir consultas a cada refresh de 30 s)
# ---------------------------------------------------------------------------
@st.cache_data(ttl=60, show_spinner=False)
def load_cache_stats(server_id, _cfg):
    try:
        return run_single(_cfg, ADVISOR_TOP_QUERIES)
    except Exception as exc:
        message = str(exc)
        if "(207)" in message or "Invalid column" in message:  # SQL Server anterior a 2016
            return run_single(_cfg, ADVISOR_TOP_QUERIES_LEGACY)
        raise


@st.cache_data(ttl=300, show_spinner=False)
def load_plan_xml(server_id, _cfg, plan_hex, start_offset, end_offset):
    frame = run_single(_cfg, ADVISOR_PLAN_XML, [plan_hex, int(start_offset), int(end_offset)])
    if frame.empty:
        return None
    value = frame.iloc[0, 0]
    return None if value is None else str(value)


@st.cache_data(ttl=120, show_spinner=False)
def load_optional(server_id, _cfg, name):
    sql = {
        "missing": ADVISOR_MISSING_INDEXES,
        "grants": ADVISOR_MEMORY_GRANTS,
        "cache": ADVISOR_PLAN_CACHE_HEALTH,
    }[name]
    return run_single(_cfg, sql)


try:
    with st.spinner("A ler estatísticas do plan cache..."):
        raw = load_cache_stats(key, cfg)
except Exception as exc:
    show_query_error(exc)
    st.stop()

queries = advisor.enrich_queries(raw, exclude_monitoring)

# Leituras opcionais: um erro de permissões numa não impede as restantes
optional = {}
optional_errors = []
for name, label in (("missing", "índices em falta"), ("grants", "memory grants"), ("cache", "saúde do plan cache")):
    try:
        optional[name] = load_optional(key, cfg, name)
    except Exception as exc:
        optional[name] = pd.DataFrame()
        optional_errors.append((label, str(exc)))

# Planos de execução das queries mais relevantes
plan_analyses = {}
plan_failures = 0
if auto_plans and not queries.empty:
    priority = queries.assign(
        _p=queries["cpu_share"].fillna(0) + queries["reads_share"].fillna(0) + queries["elapsed_share"].fillna(0)
    ).sort_values("_p", ascending=False)
    chosen = priority.drop_duplicates("plan_handle_hex").head(auto_plans)
    with st.spinner("A analisar planos de execução..."):
        for _, row in chosen.iterrows():
            try:
                xml_text = load_plan_xml(
                    key, cfg, row["plan_handle_hex"], row["statement_start_offset"], row["statement_end_offset"]
                )
                plan_analyses[row["plan_handle_hex"]] = advisor.analyze_plan(xml_text)
            except Exception:
                plan_failures += 1

findings = advisor.build_findings(
    queries, plan_analyses, optional.get("missing"), optional.get("grants"), optional.get("cache")
)
counts = advisor.severity_counts(findings)

render_severity_summary(counts)
if queries.empty:
    st.info("O plan cache não devolveu queries de utilizador para analisar (ou todas foram filtradas).")
if plan_failures:
    st.caption(f"Não foi possível ler {plan_failures} plano(s): podem ter saído da cache entretanto.")
for label, message in optional_errors:
    st.caption(f"Leitura de {label} indisponível (permissões/versão): {message[:160]}")

tab_diag, tab_top, tab_plan, tab_idx, tab_mem = st.tabs(
    ["Diagnósticos", "Maiores consumidores", "Planos de execução", "Índices", "Memória e cache"]
)

# ---------------------------------------------------------------------------
# Diagnósticos
# ---------------------------------------------------------------------------
with tab_diag:
    st.subheader("Diagnósticos por severidade")
    if not findings:
        st.success("Nenhum problema relevante foi detetado com os limiares atuais.")
    else:
        categories = sorted({f["category"] for f in findings})
        f1, f2 = st.columns(2)
        selected_sev = f1.multiselect(
            "Severidade", advisor.SEVERITIES, default=["Crítica", "Alta", "Média", "Baixa"], key="adv_filter_sev"
        )
        selected_cat = f2.multiselect("Categoria", categories, default=categories, key="adv_filter_cat")
        visible = [f for f in findings if f["severity"] in selected_sev and f["category"] in selected_cat]

        st.caption(
            f"{len(visible)} diagnóstico(s). Os indícios são estatísticos e baseados no plan cache: "
            "valide antes de agir e nunca altere índices ou configuração apenas com base neste painel."
        )
        for idx, finding in enumerate(visible[:60]):
            render_finding(finding, expanded=(idx < 2 and finding["severity"] in ("Crítica", "Alta")))
        if len(visible) > 60:
            st.caption(f"A mostrar os 60 mais relevantes de {len(visible)}. Exporte o CSV para ver todos.")
        download_button_csv(advisor.findings_to_dataframe(visible), "diagnosticos_performance.csv", "Transferir diagnósticos (CSV)", key="adv_dl_findings")

# ---------------------------------------------------------------------------
# Maiores consumidores
# ---------------------------------------------------------------------------
with tab_top:
    st.subheader("Queries com maior consumo")
    st.caption(
        "Valores acumulados para os planos atualmente em cache (não é uma janela temporal fixa). "
        "Reiniciar o serviço ou limpar a cache repõe estes valores."
    )
    if queries.empty:
        st.info("Sem queries para apresentar.")
    else:
        choice = st.radio(
            "Ordenar por",
            ["CPU", "Duração", "Logical reads", "Memória (grant)"],
            horizontal=True, key="adv_top_metric",
        )
        spec = {
            "CPU": ("cpu", "total_cpu_ms", "CPU total (ms)"),
            "Duração": ("duration", "total_elapsed_ms", "Duração total (ms)"),
            "Logical reads": ("reads", "total_logical_reads", "Logical reads totais"),
            "Memória (grant)": ("memory", "grant_mb", "Maior grant (MB)"),
        }[choice]
        top = advisor.top_by(queries, spec[0], 15)
        if top.empty or top[spec[1]].dropna().empty:
            st.info("Esta métrica não está disponível neste servidor (versão anterior ao SQL Server 2016?).")
        else:
            fig = px.bar(
                top.sort_values(spec[1]),
                x=spec[1], y="query_label", orientation="h",
                hover_data=["execution_count", "avg_cpu_ms", "avg_elapsed_ms", "avg_reads", "short_text"],
                labels={spec[1]: spec[2], "query_label": "Query"},
            )
            fig.update_layout(height=max(360, 28 * len(top) + 120), yaxis_title="Query (base · hash)")
            st.plotly_chart(fig, use_container_width=True)

            table = top[
                ["query_label", "execution_count", "total_cpu_ms", "avg_cpu_ms", "avg_elapsed_ms",
                 "avg_reads", "grant_mb", "cpu_share", "short_text"]
            ].rename(
                columns={
                    "query_label": "Query", "execution_count": "Execuções", "total_cpu_ms": "CPU total (ms)",
                    "avg_cpu_ms": "CPU média (ms)", "avg_elapsed_ms": "Duração média (ms)",
                    "avg_reads": "Logical reads médios", "grant_mb": "Grant (MB)",
                    "cpu_share": "Quota CPU", "short_text": "Instrução",
                }
            )
            st.dataframe(table, use_container_width=True, hide_index=True)
            download_button_csv(table, "maiores_consumidores.csv", "Transferir tabela (CSV)", key="adv_dl_top")

# ---------------------------------------------------------------------------
# Planos de execução
# ---------------------------------------------------------------------------
with tab_plan:
    st.subheader("Análise de plano de execução")
    st.caption(
        "Os planos vêm do plan cache (estimados, sem estatísticas de execução real). "
        "Pode abrir o ficheiro .sqlplan no SSMS para análise gráfica."
    )
    if queries.empty:
        st.info("Sem queries para apresentar.")
    else:
        options = {
            f"{row.query_label} · {row.short_text[:70]}": i for i, row in queries.reset_index(drop=True).iterrows()
        }
        label = st.selectbox("Query", list(options.keys()), key="adv_plan_query")
        selected = queries.reset_index(drop=True).iloc[options[label]]
        load_selected = st.checkbox("Carregar plano desta query", value=False, key="adv_plan_load")

        st.code(str(selected["statement_text"])[:2500], language="sql")

        if load_selected:
            try:
                xml_text = load_plan_xml(
                    key, cfg, selected["plan_handle_hex"], selected["statement_start_offset"],
                    selected["statement_end_offset"],
                )
                analysis = advisor.analyze_plan(xml_text)
            except Exception as exc:
                analysis = None
                show_query_error(exc, "Não foi possível ler o plano")

            if analysis and not analysis["ok"]:
                st.warning(analysis["error"])
            elif analysis:
                c1, c2, c3, c4 = st.columns(4)
                c1.metric("Custo estimado", f"{analysis['statement_cost']:.2f}")
                c2.metric("Paralelismo (DOP)", analysis["dop"] or "1")
                c3.metric("Operadores", sum(analysis["operators"].values()))
                c4.metric("Índices em falta", len(analysis["missing_indexes"]))

                if analysis["operators"]:
                    ops = pd.DataFrame(
                        sorted(analysis["operators"].items(), key=lambda kv: kv[1], reverse=True),
                        columns=["Operador", "Ocorrências"],
                    )
                    st.markdown("**Operadores do plano**")
                    st.plotly_chart(
                        px.bar(ops.head(15).sort_values("Ocorrências"), x="Ocorrências", y="Operador", orientation="h"),
                        use_container_width=True,
                    )

                if analysis["scans"]:
                    st.markdown("**Scans**")
                    st.dataframe(pd.DataFrame(analysis["scans"]), use_container_width=True, hide_index=True)
                if analysis["lookups"]:
                    st.markdown("**Lookups**")
                    st.dataframe(pd.DataFrame(analysis["lookups"]), use_container_width=True, hide_index=True)
                if analysis["parameters"]:
                    st.markdown("**Parâmetros (valores usados na compilação do plano)**")
                    st.dataframe(pd.DataFrame(analysis["parameters"]), use_container_width=True, hide_index=True)
                    st.caption(
                        "O valor de compilação (ParameterCompiledValue) é aquele para o qual o plano foi otimizado: "
                        "compare-o com valores de execuções lentas ao investigar parameter sniffing."
                    )

                plan_items = advisor.plan_findings(selected, analysis)
                st.markdown("**Diagnósticos deste plano**")
                if not plan_items:
                    st.success("Não foram detetados problemas relevantes neste plano.")
                for item in plan_items:
                    render_finding(item)

                if xml_text:
                    st.download_button(
                        "Transferir plano (.sqlplan)", xml_text.encode("utf-8"), "plano.sqlplan",
                        "application/xml", key="adv_dl_plan",
                    )
        else:
            st.info("Ative 'Carregar plano desta query' para ler e analisar o plano de execução.")

# ---------------------------------------------------------------------------
# Índices
# ---------------------------------------------------------------------------
with tab_idx:
    st.subheader("Índices em falta (sugeridos pelo SQL Server)")
    missing = advisor.missing_index_table(optional.get("missing"))
    if missing.empty:
        st.info("Não há índices em falta registados (ou a DMV não está acessível).")
    else:
        st.caption(
            "Estas sugestões são heurísticas do otimizador e podem duplicar índices existentes. "
            "O painel apenas mostra o script: não cria nada."
        )
        view = missing.drop(columns=["ddl_sugerido"]).rename(
            columns={
                "database_name": "Base de dados", "table_name": "Tabela", "equality_columns": "Igualdade",
                "inequality_columns": "Desigualdade", "included_columns": "Incluídas",
                "user_seeks": "Seeks", "user_scans": "Scans", "avg_total_user_cost": "Custo médio",
                "avg_user_impact": "Impacto médio (%)", "last_user_seek": "Último uso",
                "improvement_measure": "Medida de melhoria",
            }
        )
        st.dataframe(view, use_container_width=True, hide_index=True)
        download_button_csv(view, "indices_em_falta.csv", "Transferir índices em falta (CSV)", key="adv_dl_idx")

        st.markdown("**Scripts sugeridos (para validação do DBA)**")
        for _, row in missing.head(10).iterrows():
            if row["ddl_sugerido"]:
                with st.expander(f"{row['database_name']} · {row['table_name']}"):
                    st.code(row["ddl_sugerido"], language="sql")

# ---------------------------------------------------------------------------
# Memória e cache
# ---------------------------------------------------------------------------
with tab_mem:
    st.subheader("Memory grants ativos")
    grants = optional.get("grants")
    if grants is None or grants.empty:
        st.success("Não há memory grants ativos neste momento.")
    else:
        waiting = int((pd.to_numeric(grants["is_waiting"], errors="coerce") == 1).sum())
        g1, g2 = st.columns(2)
        g1.metric("Grants ativos", len(grants))
        g2.metric("À espera de memória", waiting)
        st.dataframe(grants, use_container_width=True, hide_index=True)

    st.subheader("Saúde do plan cache")
    cache = optional.get("cache")
    if cache is None or cache.empty:
        st.info("Sem dados do plan cache.")
    else:
        row = cache.iloc[0]
        plans = float(row["plan_count"] or 0)
        single = float(row["single_use_plans"] or 0)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Planos em cache", f"{plans:,.0f}")
        m2.metric("Utilização única", f"{single:,.0f}", f"{(single / plans if plans else 0):.0%}", delta_color="off")
        m3.metric("Memória do plan cache", f"{float(row['total_mb'] or 0):,.0f} MB")
        adhoc = row.get("optimize_adhoc")
        m4.metric("Optimize for ad hoc", "Ativado" if (pd.notna(adhoc) and int(adhoc) == 1) else "Desativado")

st.caption(
    "Leitura pontual do plan cache e DMVs. Evite agir apenas com base num instantâneo: "
    "confirme com Query Store, planos reais e a carga de trabalho do período."
)
