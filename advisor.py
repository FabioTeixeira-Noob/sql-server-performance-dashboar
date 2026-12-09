"""Motor de diagnóstico do Assistente de Performance.

Recebe os dados lidos das DMVs (plan cache, planos de execução, missing index
DMVs, memory grants) e produz diagnósticos com: severidade, causa provável,
evidências e recomendações técnicas.

Importante: tudo aqui é análise. Nenhuma recomendação é executada pelo painel;
os scripts DDL sugeridos são apenas texto para o DBA validar.
"""

import re
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd

SEVERITIES = ["Crítica", "Alta", "Média", "Baixa", "Info"]
SEVERITY_ORDER = {s: i for i, s in enumerate(SEVERITIES)}
SEVERITY_ICON = {"Crítica": "🔴", "Alta": "🟠", "Média": "🟡", "Baixa": "🔵", "Info": "⚪"}

SHOWPLAN_NS = "http://schemas.microsoft.com/sqlserver/2004/07/showplan"

# Consultas de monitorização/ferramentas que não interessam ao diagnóstico
MONITORING_RE = re.compile(
    r"sys\.dm_(?:exec|os|io|db|xe|server)_|sp_server_diagnostics|msdb\.dbo\.sysjob|"
    r"sys\.master_files|sys\.databases|SERVERPROPERTY",
    re.IGNORECASE,
)

NUMERIC_COLUMNS = [
    "execution_count", "total_cpu_ms", "min_cpu_ms", "max_cpu_ms", "last_cpu_ms",
    "total_elapsed_ms", "min_elapsed_ms", "max_elapsed_ms", "last_elapsed_ms",
    "total_logical_reads", "min_logical_reads", "max_logical_reads",
    "total_logical_writes", "total_physical_reads", "total_rows", "max_rows",
    "max_grant_kb", "max_used_grant_kb", "plan_count", "tot_cpu", "tot_elapsed", "tot_reads",
    "rk_cpu", "rk_elapsed", "rk_reads", "rk_mem",
]


# ---------------------------------------------------------------------------
# Preparação dos dados do plan cache
# ---------------------------------------------------------------------------
def _safe_div(a, b):
    a = pd.to_numeric(a, errors="coerce")
    b = pd.to_numeric(b, errors="coerce")
    return (a / b.where(b != 0)).replace([np.inf, -np.inf], np.nan)


def _short_text(text, size=140):
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat if len(flat) <= size else flat[: size - 1] + "…"


def enrich_queries(df, exclude_monitoring=True):
    """Calcula médias, quotas e rácios a partir do resultado de ADVISOR_TOP_QUERIES."""
    if df is None or df.empty:
        return pd.DataFrame()

    out = df.copy()
    for col in NUMERIC_COLUMNS:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")
        else:
            out[col] = np.nan

    out["statement_text"] = out.get("statement_text", "").fillna("").astype(str)
    if "database_name" not in out.columns:
        out["database_name"] = None

    if exclude_monitoring:
        out = out[~out["statement_text"].str.contains(MONITORING_RE)].copy()
    if out.empty:
        return out

    runs = out["execution_count"].clip(lower=1)
    out["avg_cpu_ms"] = out["total_cpu_ms"] / runs
    out["avg_elapsed_ms"] = out["total_elapsed_ms"] / runs
    out["avg_reads"] = out["total_logical_reads"] / runs
    out["avg_rows"] = out["total_rows"] / runs

    out["cpu_share"] = _safe_div(out["total_cpu_ms"] * 1000.0, out["tot_cpu"]).fillna(0)
    out["elapsed_share"] = _safe_div(out["total_elapsed_ms"] * 1000.0, out["tot_elapsed"]).fillna(0)
    out["reads_share"] = _safe_div(out["total_logical_reads"], out["tot_reads"]).fillna(0)

    out["grant_mb"] = out["max_grant_kb"] / 1024.0
    out["used_grant_mb"] = out["max_used_grant_kb"] / 1024.0
    out["grant_used_pct"] = _safe_div(out["max_used_grant_kb"], out["max_grant_kb"]) * 100

    out["cpu_ratio"] = _safe_div(out["max_cpu_ms"], out["avg_cpu_ms"])
    out["elapsed_ratio"] = _safe_div(out["max_elapsed_ms"], out["avg_elapsed_ms"])
    out["reads_ratio"] = _safe_div(out["max_logical_reads"], out["avg_reads"])

    out["short_text"] = out["statement_text"].map(_short_text)
    hashes = out.get("query_hash_hex", pd.Series([""] * len(out), index=out.index)).fillna("")
    out["query_label"] = [
        f"{(db or '-')} · {h[:12] or 'sem-hash'}" for db, h in zip(out["database_name"], hashes)
    ]
    return out.reset_index(drop=True)


def top_by(df, metric, n=15):
    """Top N linhas por métrica ('cpu', 'duration', 'reads', 'memory')."""
    mapping = {
        "cpu": "total_cpu_ms",
        "duration": "total_elapsed_ms",
        "reads": "total_logical_reads",
        "memory": "max_grant_kb",
    }
    column = mapping[metric]
    if df.empty or column not in df.columns:
        return df.iloc[0:0]
    ranked = df.dropna(subset=[column])
    return ranked.sort_values(column, ascending=False).head(n)


# ---------------------------------------------------------------------------
# Auxiliares de diagnóstico
# ---------------------------------------------------------------------------
def _finding(severity, category, title, cause, evidence, recommendation, row=None, source="cache", score=0.0):
    row = row if row is not None else {}
    return {
        "severity": severity,
        "category": category,
        "title": title,
        "cause": cause,
        "evidence": list(evidence),
        "recommendation": list(recommendation),
        "database": row.get("database_name") if hasattr(row, "get") else None,
        "query_label": row.get("query_label") if hasattr(row, "get") else None,
        "statement": row.get("statement_text") if hasattr(row, "get") else None,
        "plan_handle": row.get("plan_handle_hex") if hasattr(row, "get") else None,
        "source": source,
        "score": float(score or 0),
    }


def _by_threshold(value, tiers):
    """tiers = [(limite, severidade), ...] por ordem decrescente de limite."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    for limit, severity in tiers:
        if value >= limit:
            return severity
    return None


def _fmt_ms(ms):
    if ms is None or (isinstance(ms, float) and np.isnan(ms)):
        return "N/D"
    if ms >= 60000:
        return f"{ms / 60000:.1f} min"
    if ms >= 1000:
        return f"{ms / 1000:.1f} s"
    return f"{ms:.0f} ms"


def _fmt_int(value):
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return "N/D"
    return f"{value:,.0f}"


TEXT_PATTERNS = [
    (r"select\s+\*", "SELECT * (traz todas as colunas e impede índices cobertos)"),
    (r"like\s+N?'%[^']", "LIKE com wildcard inicial (impede Index Seek)"),
    (r"with\s*\(\s*nolock\s*\)|\(nolock\)", "Hint NOLOCK (leituras sujas; mascara problemas de bloqueio)"),
    (r"\bdeclare\s+\w+\s+cursor\b|\bopen\s+\w+\s*;\s*fetch", "Uso de cursor (processamento linha a linha)"),
    (r"where[^;]*\b(upper|lower|year|month|isnull|convert|cast|substring|left|right)\s*\(\s*[\w\.\[\]]+\s*[\),]",
     "Função aplicada a coluna no WHERE (não SARGable)"),
]


def detect_text_patterns(text):
    found = []
    flat = re.sub(r"\s+", " ", str(text or ""))
    for pattern, description in TEXT_PATTERNS:
        if re.search(pattern, flat, re.IGNORECASE):
            found.append(description)
    return found


# ---------------------------------------------------------------------------
# Regras sobre o plan cache
# ---------------------------------------------------------------------------
def analyze_query_row(row):
    """Gera diagnósticos a partir das estatísticas acumuladas de uma query."""
    findings = []
    runs = float(row.get("execution_count") or 0)
    rank_tags = []
    for col, label in (("rk_cpu", "CPU"), ("rk_elapsed", "duração"), ("rk_reads", "logical reads"), ("rk_mem", "memória")):
        value = row.get(col)
        if value is not None and not pd.isna(value) and value <= 15:
            rank_tags.append(f"#{int(value)} em {label}")

    base_evidence = [
        f"Execuções em cache: {_fmt_int(runs)} (último uso: {row.get('last_execution_time')})",
    ]
    if rank_tags:
        base_evidence.append("Ranking: " + ", ".join(rank_tags))

    avg_cpu = row.get("avg_cpu_ms")
    avg_elapsed = row.get("avg_elapsed_ms")
    avg_reads = row.get("avg_reads")
    avg_rows = row.get("avg_rows")

    # --- CPU dominante -----------------------------------------------------
    share = row.get("cpu_share") or 0
    severity = _by_threshold(share, [(0.40, "Crítica"), (0.25, "Alta"), (0.10, "Média")])
    if severity:
        frequent = runs >= 10000 and avg_cpu is not None and avg_cpu < 50
        findings.append(
            _finding(
                severity, "CPU", f"Consumo dominante de CPU ({share:.0%} do total em cache)",
                "A query concentra uma fatia desproporcionada do CPU acumulado dos planos em cache."
                + (" Individualmente é leve, mas é executada com altíssima frequência." if frequent else ""),
                base_evidence + [
                    f"CPU total: {_fmt_ms(row.get('total_cpu_ms'))} · média por execução: {_fmt_ms(avg_cpu)}",
                    f"Quota do CPU total em cache: {share:.1%}",
                ],
                (
                    ["Reduza a frequência de chamadas (cache na aplicação, batching, eliminação de loops N+1).",
                     "Confirme se a chamada frequente é esperada pela aplicação."]
                    if frequent
                    else ["Analise o plano de execução (aba Planos) à procura de scans, lookups e conversões implícitas.",
                          "Avalie índices adequados aos predicados e joins e reescreva a query se necessário.",
                          "Atualize estatísticas das tabelas envolvidas e valide o plano com dados representativos."]
                ),
                row, score=share * 100,
            )
        )

    # --- Logical reads -----------------------------------------------------
    severity = _by_threshold(avg_reads, [(1_000_000, "Crítica"), (100_000, "Alta"), (20_000, "Média")])
    if severity:
        findings.append(
            _finding(
                severity, "Logical reads", f"Muitas leituras lógicas por execução ({_fmt_int(avg_reads)})",
                "Leituras lógicas elevadas indicam varrimentos (scans) de grandes volumes, lookups repetidos "
                "ou ausência de índice adequado.",
                base_evidence + [
                    f"Média por execução: {_fmt_int(avg_reads)} páginas (≈ {avg_reads * 8 / 1024:,.0f} MB lidos)",
                    f"Quota dos logical reads totais em cache: {row.get('reads_share', 0):.1%}",
                ],
                ["Procure Table/Index Scan e Key Lookup no plano.",
                 "Considere índice cobrindo os predicados (ver separador Índices) e filtros mais seletivos.",
                 "Evite SELECT * e devolva apenas as colunas necessárias."],
                row, score=min(avg_reads / 10_000, 100),
            )
        )

    # --- Leituras desproporcionadas face às linhas devolvidas -------------------
    if (
        avg_rows is not None and not pd.isna(avg_rows) and avg_rows <= 10
        and avg_reads is not None and not pd.isna(avg_reads) and avg_reads >= 50_000
    ):
        findings.append(
            _finding(
                "Crítica" if avg_reads >= 500_000 else "Alta", "Índices",
                "Leituras desproporcionais ao número de linhas devolvidas",
                "A query lê muitas páginas para devolver poucas linhas: padrão típico de scan sem índice útil "
                "ou predicado não SARGable.",
                base_evidence + [
                    f"Média de linhas devolvidas: {avg_rows:,.1f}",
                    f"Média de logical reads: {_fmt_int(avg_reads)}",
                ],
                ["Verifique se o predicado usa colunas indexadas sem funções/conversões.",
                 "Crie/ajuste um índice nas colunas do WHERE/JOIN (validar com o DBA).",
                 "Verifique conversões implícitas de tipo entre parâmetro e coluna."],
                row, score=min(avg_reads / 10_000, 100),
            )
        )

    # --- Duração -----------------------------------------------------------
    severity = _by_threshold(avg_elapsed, [(60_000, "Crítica"), (10_000, "Alta"), (2_000, "Média")])
    if severity:
        findings.append(
            _finding(
                severity, "Duração", f"Duração média elevada ({_fmt_ms(avg_elapsed)})",
                "A query demora muito tempo por execução, o que prolonga bloqueios e consome workers.",
                base_evidence + [
                    f"Duração média: {_fmt_ms(avg_elapsed)} · máxima: {_fmt_ms(row.get('max_elapsed_ms'))}",
                    f"CPU média: {_fmt_ms(avg_cpu)}",
                ],
                ["Compare duração com CPU: se a duração for muito maior, há espera (bloqueios, I/O, memory grant).",
                 "Consulte Estatísticas de Espera e Bloqueios no mesmo período."],
                row, score=min(avg_elapsed / 1000, 100),
            )
        )

    # --- Espera dominante (duração >> CPU) ---------------------------------
    if (
        avg_elapsed is not None and not pd.isna(avg_elapsed) and avg_elapsed >= 1_000
        and avg_cpu is not None and not pd.isna(avg_cpu) and avg_elapsed >= 5 * max(avg_cpu, 1)
    ):
        findings.append(
            _finding(
                "Alta" if avg_elapsed >= 10_000 else "Média", "Esperas",
                "Duração dominada por espera (não por CPU)",
                "O tempo decorrido é pelo menos 5× o tempo de CPU: a query passa a maior parte do tempo à espera "
                "de bloqueios, I/O ou memória.",
                base_evidence + [
                    f"Duração média {_fmt_ms(avg_elapsed)} vs CPU média {_fmt_ms(avg_cpu)} "
                    f"(rácio {avg_elapsed / max(avg_cpu, 1):.1f}×)",
                ],
                ["Verifique cadeias de bloqueio e latência de I/O nos módulos respetivos.",
                 "Confirme se há RESOURCE_SEMAPHORE (memory grants) ou PAGEIOLATCH nas esperas."],
                row, score=min(avg_elapsed / 1000, 100),
            )
        )

    # --- Memória -----------------------------------------------------------
    grant_mb = row.get("grant_mb")
    severity = _by_threshold(grant_mb, [(4096, "Crítica"), (1024, "Alta"), (256, "Média")])
    if severity:
        findings.append(
            _finding(
                severity, "Memória", f"Memory grant elevado ({grant_mb:,.0f} MB)",
                "A query pede grandes concessões de memória (sorts, hash joins), reduzindo a memória disponível "
                "para outras queries e podendo causar esperas RESOURCE_SEMAPHORE.",
                base_evidence + [f"Maior grant observado: {grant_mb:,.0f} MB (usado: {row.get('used_grant_mb', 0):,.0f} MB)"],
                ["Reveja sorts/hash no plano e a seletividade dos filtros.",
                 "Atualize estatísticas para corrigir estimativas de cardinalidade.",
                 "Avalie Resource Governor ou limites de grant apenas após análise do DBA."],
                row, score=min(grant_mb / 100, 100),
            )
        )

    used_pct = row.get("grant_used_pct")
    if (
        grant_mb is not None and not pd.isna(grant_mb) and grant_mb >= 128
        and used_pct is not None and not pd.isna(used_pct) and used_pct < 25
    ):
        findings.append(
            _finding(
                "Alta" if grant_mb >= 1024 else "Média", "Memória",
                "Memory grant excessivo face ao utilizado",
                "O grant pedido é muito superior ao realmente usado: indica sobrestimação de cardinalidade "
                "(estatísticas desatualizadas ou parameter sniffing).",
                base_evidence + [f"Grant {grant_mb:,.0f} MB vs usado {row.get('used_grant_mb', 0):,.0f} MB ({used_pct:.0f}%)"],
                ["Atualize estatísticas (com amostragem adequada).",
                 "Verifique parameter sniffing e estimativas de linhas no plano."],
                row, score=min(grant_mb / 100, 100) / 2,
            )
        )

    # --- Parameter sniffing -------------------------------------------------
    sniff = _parameter_sniffing_evidence(row)
    if sniff:
        ratio_max, details = sniff
        plans = int(row.get("plan_count") or 1)
        severity = "Alta" if (ratio_max >= 50 or plans > 1) else "Média"
        evidence = base_evidence + details
        if plans > 1:
            evidence.append(f"Existem {plans} planos distintos em cache para a mesma query (query_hash).")
        findings.append(
            _finding(
                severity, "Parameter sniffing", "Possível parameter sniffing",
                "Há uma variação extrema entre a execução mais rápida e a mais lenta da mesma query. É a assinatura "
                "típica de um plano compilado para um valor de parâmetro atípico (muito seletivo ou pouco seletivo). "
                "Os indícios são estatísticos e não provam a causa: confirme com os valores reais dos parâmetros.",
                evidence,
                ["Compare o plano (ParameterCompiledValue) com execuções lentas e rápidas, de preferência no Query Store.",
                 "Opções a validar em ambiente de teste: OPTION (RECOMPILE), OPTIMIZE FOR UNKNOWN / OPTIMIZE FOR (valor), "
                 "ou separar a lógica em procedimentos por perfil de dados.",
                 "No SQL Server 2022 (compat. 160) avalie Parameter Sensitive Plan optimization.",
                 "Mantenha as estatísticas atualizadas nas colunas com distribuição assimétrica."],
                row, score=min(ratio_max, 100) / 2,
            )
        )

    # --- Padrões no texto ---------------------------------------------------
    patterns = detect_text_patterns(row.get("statement_text"))
    if patterns:
        heavy = (avg_reads is not None and not pd.isna(avg_reads) and avg_reads >= 20_000) or share >= 0.10
        findings.append(
            _finding(
                "Média" if heavy else "Baixa", "Má otimização",
                "Padrões de escrita que prejudicam a otimização",
                "O texto da query contém construções conhecidas por gerar planos pouco eficientes.",
                base_evidence + [f"Padrão: {p}" for p in patterns],
                ["Reescreva as construções assinaladas (colunas explícitas, predicados SARGable, set-based em vez de cursores).",
                 "Valide o resultado com o plano de execução antes e depois."],
                row, score=5 if not heavy else 20,
            )
        )

    return findings


def _parameter_sniffing_evidence(row):
    runs = float(row.get("execution_count") or 0)
    if runs < 5:
        return None
    candidates = []

    def ratio_ok(ratio, big_value, floor):
        return (
            ratio is not None and not pd.isna(ratio) and ratio >= 10
            and big_value is not None and not pd.isna(big_value) and big_value >= floor
        )

    if ratio_ok(row.get("elapsed_ratio"), row.get("max_elapsed_ms"), 1_000):
        candidates.append(
            (row["elapsed_ratio"],
             f"Duração: mín {_fmt_ms(row.get('min_elapsed_ms'))} · média {_fmt_ms(row.get('avg_elapsed_ms'))} · "
             f"máx {_fmt_ms(row.get('max_elapsed_ms'))} (máx = {row['elapsed_ratio']:.0f}× a média)")
        )
    if ratio_ok(row.get("cpu_ratio"), row.get("max_cpu_ms"), 500):
        candidates.append(
            (row["cpu_ratio"],
             f"CPU: mín {_fmt_ms(row.get('min_cpu_ms'))} · média {_fmt_ms(row.get('avg_cpu_ms'))} · "
             f"máx {_fmt_ms(row.get('max_cpu_ms'))} (máx = {row['cpu_ratio']:.0f}× a média)")
        )
    if ratio_ok(row.get("reads_ratio"), row.get("max_logical_reads"), 10_000):
        candidates.append(
            (row["reads_ratio"],
             f"Logical reads: mín {_fmt_int(row.get('min_logical_reads'))} · média {_fmt_int(row.get('avg_reads'))} · "
             f"máx {_fmt_int(row.get('max_logical_reads'))} (máx = {row['reads_ratio']:.0f}× a média)")
        )
    if not candidates:
        return None
    return max(c[0] for c in candidates), [c[1] for c in candidates]


# ---------------------------------------------------------------------------
# Análise de planos de execução (XML)
# ---------------------------------------------------------------------------
def _tag(name):
    return f"{{{SHOWPLAN_NS}}}{name}"


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _strip_xml_declaration(text):
    return re.sub(r"^\s*<\?xml[^>]*\?>", "", text or "").strip()


def analyze_plan(xml_text):
    """Extrai de um showplan XML os elementos relevantes para diagnóstico."""
    result = {
        "ok": False, "error": None, "statement_cost": 0.0, "est_rows": None, "dop": None,
        "compile_cpu_ms": None, "early_abort": None, "operators": {}, "scans": [], "lookups": [],
        "sorts": [], "spools": [], "warnings": [], "implicit_conversions": [], "no_statistics": [],
        "spills": [], "missing_indexes": [], "parameters": [], "memory": {},
    }
    if not xml_text:
        result["error"] = "Plano indisponível (pode ter saído da cache)."
        return result

    try:
        root = ET.fromstring(_strip_xml_declaration(str(xml_text)))
    except ET.ParseError as exc:
        result["error"] = f"XML do plano inválido: {exc}"
        return result

    stmt = root.find(f".//{_tag('StmtSimple')}")
    if stmt is not None:
        result["statement_cost"] = _float(stmt.get("StatementSubTreeCost"))
        result["est_rows"] = _float(stmt.get("StatementEstRows"), None)
        result["early_abort"] = stmt.get("StatementOptmEarlyAbortReason")

    qp = root.find(f".//{_tag('QueryPlan')}")
    if qp is not None:
        result["dop"] = qp.get("DegreeOfParallelism")
        result["compile_cpu_ms"] = _float(qp.get("CompileCPU"), None)
        grant = qp.find(_tag("MemoryGrantInfo"))
        if grant is not None:
            result["memory"] = {k: _float(v) for k, v in grant.attrib.items()}

    counts = {}
    total_cost = result["statement_cost"] or 0.0
    for relop in root.iter(_tag("RelOp")):
        physical = relop.get("PhysicalOp", "")
        logical = relop.get("LogicalOp", "")
        counts[physical] = counts.get(physical, 0) + 1
        est_rows = _float(relop.get("EstimateRows"))
        cost = _float(relop.get("EstimatedTotalSubtreeCost"))

        detail = None
        for child_name in ("IndexScan", "TableScan"):
            child = relop.find(_tag(child_name))
            if child is not None:
                detail = child
                break
        obj = detail.find(_tag("Object")) if detail is not None else None
        table = None
        index = None
        if obj is not None:
            table = ".".join(x for x in (obj.get("Schema"), obj.get("Table")) if x)
            index = obj.get("Index")
        info = {
            "table": table, "index": index, "est_rows": est_rows,
            "table_cardinality": _float(relop.get("TableCardinality"), None),
            "has_predicate": detail is not None and detail.find(_tag("Predicate")) is not None,
            "cost": cost,
        }

        if physical in ("Table Scan", "Clustered Index Scan", "Index Scan"):
            result["scans"].append({**info, "operator": physical})
        elif physical in ("Key Lookup", "RID Lookup"):
            result["lookups"].append({**info, "operator": physical, "cost_share": cost / total_cost if total_cost else 0.0})
        elif physical == "Sort":
            result["sorts"].append({"est_rows": est_rows, "cost": cost})
        elif "Spool" in physical:
            result["spools"].append({"operator": physical, "logical": logical, "est_rows": est_rows})

    result["operators"] = counts

    for warnings in root.iter(_tag("Warnings")):
        for key, value in warnings.attrib.items():
            result["warnings"].append(f"{key}={value}")
        for child in warnings:
            name = child.tag.split("}")[-1]
            if name == "PlanAffectingConvert":
                result["implicit_conversions"].append(
                    {"issue": child.get("ConvertIssue"), "expression": child.get("Expression")}
                )
            elif name == "ColumnsWithNoStatistics":
                cols = [c.get("Column") for c in child if c.get("Column")]
                result["no_statistics"].extend(cols)
            elif name in ("SpillToTempDb", "SortSpillDetails", "HashSpillDetails"):
                result["spills"].append(name)
            else:
                result["warnings"].append(name)

    for group in root.iter(_tag("MissingIndexGroup")):
        impact = _float(group.get("Impact"))
        for mi in group.findall(_tag("MissingIndex")):
            columns = {"EQUALITY": [], "INEQUALITY": [], "INCLUDE": []}
            for col_group in mi.findall(_tag("ColumnGroup")):
                usage = col_group.get("Usage")
                for col in col_group.findall(_tag("Column")):
                    columns.setdefault(usage, []).append(col.get("Name"))
            result["missing_indexes"].append(
                {
                    "impact": impact,
                    "database": mi.get("Database"),
                    "table": ".".join(x for x in (mi.get("Schema"), mi.get("Table")) if x),
                    "equality": columns.get("EQUALITY", []),
                    "inequality": columns.get("INEQUALITY", []),
                    "include": columns.get("INCLUDE", []),
                }
            )

    for plist in root.iter(_tag("ParameterList")):
        for col in plist.findall(_tag("ColumnReference")):
            result["parameters"].append(
                {
                    "name": col.get("Column"),
                    "type": col.get("ParameterDataType"),
                    "compiled": col.get("ParameterCompiledValue"),
                    "runtime": col.get("ParameterRuntimeValue"),
                }
            )

    result["ok"] = True
    return result


def plan_findings(row, analysis):
    """Converte a análise de um plano em diagnósticos."""
    if not analysis or not analysis.get("ok"):
        return []

    findings = []
    base = [f"Custo estimado da instrução: {analysis['statement_cost']:.2f}"] if analysis["statement_cost"] else []
    if analysis.get("dop"):
        base.append(f"Grau de paralelismo do plano: {analysis['dop']}")

    # Scans
    for scan in sorted(analysis["scans"], key=lambda s: s["cost"], reverse=True)[:3]:
        cardinality = scan.get("table_cardinality") or 0
        est = scan.get("est_rows") or 0
        severity = None
        if cardinality >= 1_000_000 or est >= 100_000:
            severity = "Alta"
        elif cardinality >= 100_000 or est >= 10_000:
            severity = "Média"
        if not severity:
            continue
        target = scan["table"] or "tabela"
        findings.append(
            _finding(
                severity, "Índices", f"{scan['operator']} em {target}",
                "O plano varre a tabela/índice inteiro em vez de usar um Index Seek."
                + (" Existe predicado residual aplicado após a leitura." if scan["has_predicate"] else ""),
                base + [
                    f"Operador: {scan['operator']} · índice: {scan['index'] or 'heap'}",
                    f"Linhas estimadas: {_fmt_int(est)} · cardinalidade da tabela: {_fmt_int(cardinality)}",
                    f"Custo do operador: {scan['cost']:.2f}",
                ],
                ["Crie/ajuste um índice nas colunas do predicado/JOIN (validar com o DBA).",
                 "Garanta predicados SARGable (sem funções sobre colunas, tipos coerentes).",
                 "Se o scan é esperado (tabela pequena ou leitura total), confirme que o custo é aceitável."],
                row, source="plano", score=scan["cost"],
            )
        )

    # Key lookups
    for lookup in analysis["lookups"]:
        share = lookup.get("cost_share") or 0
        severity = _by_threshold(share, [(0.50, "Alta"), (0.30, "Média")])
        if not severity:
            continue
        findings.append(
            _finding(
                severity, "Índices", f"{lookup['operator']} custoso em {lookup['table'] or 'tabela'}",
                "Para cada linha encontrada no índice não cobrido, o motor volta à tabela base para obter colunas "
                "em falta.",
                base + [f"O lookup representa {share:.0%} do custo estimado da instrução.",
                        f"Linhas estimadas: {_fmt_int(lookup['est_rows'])}"],
                ["Adicione as colunas em falta como INCLUDE no índice usado (validar tamanho/escritas).",
                 "Reduza as colunas selecionadas se possível."],
                row, source="plano", score=lookup["cost"],
            )
        )

    # Missing indexes
    for mi in analysis["missing_indexes"]:
        severity = _by_threshold(mi["impact"], [(70, "Alta"), (40, "Média"), (0, "Baixa")])
        findings.append(
            _finding(
                severity or "Baixa", "Índices", f"Índice em falta sugerido pelo plano em {mi['table']}",
                "O otimizador indica que um índice reduziria o custo desta instrução.",
                base + [
                    f"Impacto estimado: {mi['impact']:.0f}%",
                    f"Chave (igualdade): {', '.join(mi['equality']) or '-'}",
                    f"Chave (desigualdade): {', '.join(mi['inequality']) or '-'}",
                    f"Incluídas: {', '.join(mi['include']) or '-'}",
                ],
                ["Avalie o script sugerido (separador Índices), custo de manutenção e sobreposição com índices existentes.",
                 "Teste em ambiente não produtivo antes de criar."],
                row, source="plano", score=mi["impact"],
            )
        )

    # Conversões implícitas
    for conv in analysis["implicit_conversions"]:
        severity = "Alta" if conv["issue"] and "Seek" in conv["issue"] else "Média"
        findings.append(
            _finding(
                severity, "Má otimização", "Conversão implícita que afeta o plano",
                "Tipos diferentes entre coluna e parâmetro/expressão obrigam o motor a converter dados, "
                "podendo impedir Index Seek ou degradar estimativas.",
                base + [f"Tipo de problema: {conv['issue']}", f"Expressão: {conv['expression']}"],
                ["Alinhe o tipo do parâmetro/literal com o tipo da coluna.",
                 "Evite comparar colunas varchar com parâmetros nvarchar (e vice-versa)."],
                row, source="plano", score=40 if severity == "Alta" else 20,
            )
        )

    if analysis["spills"]:
        findings.append(
            _finding(
                "Alta", "Memória", "Spill para o tempdb",
                "Sort/hash excederam a memória concedida e foram escritos em tempdb, aumentando I/O e duração.",
                base + [f"Avisos: {', '.join(sorted(set(analysis['spills'])))}"],
                ["Atualize estatísticas para melhorar o dimensionamento do grant.",
                 "Reveja o plano: reduza dados ordenados/agregados e valide índices que evitem o sort."],
                row, source="plano", score=40,
            )
        )

    if analysis["no_statistics"]:
        findings.append(
            _finding(
                "Média", "Estatísticas", "Colunas sem estatísticas",
                "O otimizador não tem estatísticas nessas colunas e usa estimativas genéricas.",
                base + [f"Colunas: {', '.join(sorted(set(analysis['no_statistics'])))}"],
                ["Verifique AUTO_CREATE_STATISTICS e crie/atualize as estatísticas (validar com o DBA)."],
                row, source="plano", score=15,
            )
        )

    if analysis.get("early_abort"):
        findings.append(
            _finding(
                "Média", "Má otimização", f"Otimização interrompida ({analysis['early_abort']})",
                "O otimizador desistiu de procurar um plano melhor: a query é demasiado complexa.",
                base, ["Simplifique a query (CTEs/joins/views aninhadas) ou divida em passos com tabelas temporárias."],
                row, source="plano", score=15,
            )
        )

    for sort in analysis["sorts"]:
        if (sort.get("est_rows") or 0) >= 1_000_000:
            findings.append(
                _finding(
                    "Média", "Memória", "Sort sobre grande volume de linhas",
                    "Ordenar milhões de linhas exige grants grandes e pode derramar para tempdb.",
                    base + [f"Linhas estimadas no Sort: {_fmt_int(sort['est_rows'])}"],
                    ["Avalie um índice que devolva os dados já ordenados ou reduza o volume antes do ORDER BY."],
                    row, source="plano", score=15,
                )
            )
            break

    for spool in analysis["spools"]:
        if "Eager" in (spool.get("logical") or ""):
            findings.append(
                _finding(
                    "Média", "Má otimização", "Eager Spool no plano",
                    "O Eager Spool materializa dados em tempdb e costuma indicar planos subótimos (ex.: protecção de Halloween).",
                    base, ["Analise índices/estatísticas das tabelas envolvidas e a estrutura da query."],
                    row, source="plano", score=10,
                )
            )
            break

    return findings


# ---------------------------------------------------------------------------
# Índices em falta (DMV), memory grants e saúde da cache
# ---------------------------------------------------------------------------
def _clean_cols(text):
    """Lista de colunas a partir do texto do DMV (tolera NULL/NaN)."""
    if text is None or (isinstance(text, float) and np.isnan(text)):
        return []
    return [c.strip() for c in str(text).split(",") if c.strip()]


def build_index_ddl(table, equality, inequality, include):
    """Gera o texto de um CREATE INDEX a apresentar (nunca é executado)."""
    key_cols = list(equality) + list(inequality)
    if not key_cols:
        return None
    short_table = re.sub(r"[^A-Za-z0-9_]", "", str(table).split(".")[-1])
    short_cols = "_".join(re.sub(r"[^A-Za-z0-9_]", "", c) for c in key_cols)[:60]
    name = f"IX_{short_table}_{short_cols}"
    ddl = f"CREATE NONCLUSTERED INDEX [{name}]\n    ON {table} ({', '.join(key_cols)})"
    if include:
        ddl += f"\n    INCLUDE ({', '.join(include)})"
    return ddl + ";"


def missing_index_table(df):
    """Adiciona o DDL sugerido e a prioridade ao resultado de ADVISOR_MISSING_INDEXES."""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    ddls = []
    for _, row in out.iterrows():
        ddls.append(
            build_index_ddl(
                row.get("table_name"),
                _clean_cols(row.get("equality_columns")),
                _clean_cols(row.get("inequality_columns")),
                _clean_cols(row.get("included_columns")),
            )
            or ""  # texto vazio (e não None) para não virar NaN, que é "verdadeiro"
        )
    out["ddl_sugerido"] = ddls
    return out


def missing_index_findings(df):
    findings = []
    if df is None or df.empty:
        return findings
    for _, row in missing_index_table(df).iterrows():
        impact = float(row.get("avg_user_impact") or 0)
        uses = float(row.get("user_seeks") or 0) + float(row.get("user_scans") or 0)
        if impact >= 80 and uses >= 100:
            severity = "Alta"
        elif impact >= 50 and uses >= 20:
            severity = "Média"
        else:
            severity = "Baixa"
        findings.append(
            _finding(
                severity, "Índices", f"Índice em falta em {row.get('table_name')}",
                "O SQL Server registou pedidos de índices que melhorariam consultas desta tabela.",
                [
                    f"Impacto médio estimado: {impact:.0f}%",
                    f"Utilizações (seeks + scans): {_fmt_int(uses)}",
                    f"Custo médio da query: {float(row.get('avg_total_user_cost') or 0):.2f}",
                    f"Medida de melhoria: {float(row.get('improvement_measure') or 0):,.0f}",
                    f"Último uso: {row.get('last_user_seek')}",
                ],
                ["Valide o DDL sugerido (separador Índices): reutilize índices existentes quando possível.",
                 "Considere custo de escrita/armazenamento e teste antes de criar. O painel não executa DDL."],
                {"database_name": row.get("database_name")}, source="dmv",
                score=float(row.get("improvement_measure") or 0) ** 0.25,
            )
        )
    return findings


def memory_grant_findings(df):
    findings = []
    if df is None or df.empty:
        return findings
    waiting = df[pd.to_numeric(df["is_waiting"], errors="coerce") == 1]
    for _, row in waiting.iterrows():
        wait_ms = float(row.get("wait_time_ms") or 0)
        if wait_ms < 5_000:
            continue
        findings.append(
            _finding(
                "Crítica" if wait_ms >= 60_000 else "Alta", "Memória",
                f"Sessão {int(row['session_id'])} à espera de memory grant",
                "A query espera memória para iniciar (RESOURCE_SEMAPHORE) há bastante tempo.",
                [
                    f"Espera: {_fmt_ms(wait_ms)} · pedido: {float(row.get('requested_memory_kb') or 0) / 1024:,.0f} MB",
                    f"Login: {row.get('login_name')} · programa: {row.get('program_name')}",
                ],
                ["Verifique quem consome os grants (separador Memória e cache) e reduza grants excessivos.",
                 "Avalie max server memory e a concorrência de queries pesadas."],
                {}, source="dmv", score=min(wait_ms / 1000, 100),
            )
        )
    return findings


def cache_health_findings(df):
    findings = []
    if df is None or df.empty:
        return findings
    row = df.iloc[0]
    plans = float(row.get("plan_count") or 0)
    single = float(row.get("single_use_plans") or 0)
    if plans < 200:
        return findings
    ratio = single / plans if plans else 0
    optimize = row.get("optimize_adhoc")
    optimize_on = bool(optimize) and not pd.isna(optimize) and int(optimize) == 1
    severity = _by_threshold(ratio, [(0.5, "Média"), (0.3, "Baixa")])
    if not severity or optimize_on and ratio < 0.5:
        return findings
    findings.append(
        _finding(
            severity, "Plan cache", f"{ratio:.0%} dos planos em cache são de utilização única",
            "Muitas queries ad hoc não parametrizadas ocupam memória do plan cache com planos que nunca são reutilizados.",
            [
                f"Planos de utilização única: {_fmt_int(single)} de {_fmt_int(plans)} "
                f"({float(row.get('single_use_mb') or 0):,.0f} MB de {float(row.get('total_mb') or 0):,.0f} MB)",
                f"'optimize for ad hoc workloads': {'ativado' if optimize_on else 'desativado'}",
            ],
            ["Parametrize as queries na aplicação (sp_executesql, ORM com parâmetros).",
             "Avalie ativar 'optimize for ad hoc workloads' (validar com o DBA)."],
            {}, source="dmv", score=ratio * 20,
        )
    )
    return findings


# ---------------------------------------------------------------------------
# Agregação
# ---------------------------------------------------------------------------
def build_findings(queries_df, plan_analyses=None, missing_df=None, grants_df=None, cache_df=None):
    """Junta todos os diagnósticos, ordenados por severidade e relevância."""
    plan_analyses = plan_analyses or {}
    findings = []

    if queries_df is not None and not queries_df.empty:
        for _, row in queries_df.iterrows():
            findings.extend(analyze_query_row(row))
            analysis = plan_analyses.get(row.get("plan_handle_hex"))
            if analysis:
                findings.extend(plan_findings(row, analysis))

    findings.extend(missing_index_findings(missing_df))
    findings.extend(memory_grant_findings(grants_df))
    findings.extend(cache_health_findings(cache_df))

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), -f["score"]))
    return findings


def severity_counts(findings):
    counts = {s: 0 for s in SEVERITIES}
    for f in findings:
        counts[f["severity"]] = counts.get(f["severity"], 0) + 1
    return counts


def findings_to_dataframe(findings):
    return pd.DataFrame(
        [
            {
                "Severidade": f"{SEVERITY_ICON.get(f['severity'], '')} {f['severity']}",
                "Categoria": f["category"],
                "Diagnóstico": f["title"],
                "Base de dados": f.get("database"),
                "Query": f.get("query_label"),
                "Origem": f.get("source"),
                "Causa provável": f["cause"],
                "Evidências": " | ".join(f["evidence"]),
                "Recomendações": " | ".join(f["recommendation"]),
            }
            for f in findings
        ]
    )
