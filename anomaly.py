"""Deteção estatística de anomalias em séries temporais de métricas.

Método
------
Para cada métrica, o valor de cada amostra é comparado com uma linha de base
calculada sobre as N amostras anteriores (janela móvel):

    baseline = média móvel (Moving Average)
    sigma    = desvio padrão da janela (Standard Deviation), com um piso mínimo
    z        = (valor - baseline) / sigma                     (Z-Score)

Há anomalia quando |z| >= limiar na direção relevante da métrica e o desvio é
materialmente relevante (min_effect), para evitar alertas em variações
irrelevantes (ex.: CPU de 2% para 6%).

Os pontos anómalos são "winsorizados" na linha de base (substituídos pela
média) para que um incidente não contamine a baseline e esconda a continuação
do problema. Se a anomalia persistir por mais de uma janela completa, assume-se
uma mudança de regime e a baseline passa a adaptar-se ao novo normal.
"""

from dataclasses import dataclass

import numpy as np
import pandas as pd

SEVERITIES = ["Crítica", "Alta", "Média", "Baixa"]
SEVERITY_ICON = {"Crítica": "🔴", "Alta": "🟠", "Média": "🟡", "Baixa": "🔵"}


@dataclass(frozen=True)
class MetricDef:
    key: str
    label: str
    group: str
    unit: str
    direction: str  # "up" | "down" | "both"
    floor_abs: float = 0.0  # desvio padrão mínimo (absoluto)
    floor_rel: float = 0.0  # desvio padrão mínimo (fração da média)
    min_value: float = 0.0  # valor mínimo para sinalizar subidas
    min_effect: float = 0.0  # desvio mínimo (absoluto) face à baseline
    min_effect_rel: float = 0.0  # desvio mínimo (fração da baseline)
    use_diff: bool = False  # analisa a variação entre amostras (ex.: crescimento)
    recommendations: tuple = ()


GROUPS = ["CPU", "Memória", "Consultas", "Sessões", "I/O", "Armazenamento", "Bloqueios"]

METRICS = {
    m.key: m
    for m in [
        MetricDef(
            "cpu_pct", "CPU do processo SQL (%)", "CPU", "%", "up",
            floor_abs=3, min_value=30, min_effect=15,
            recommendations=(
                "Em Desempenho de Queries, identifique as queries com maior CPU no momento.",
                "Verifique compilações/recompilações, planos regredidos e scans em tabelas grandes.",
                "Confirme se há tarefas pesadas agendadas (backups, reindexação, jobs) na mesma janela.",
            ),
        ),
        MetricDef(
            "memory_mb", "Memória usada pelo SQL Server (MB)", "Memória", "MB", "both",
            floor_rel=0.02, min_effect=256, min_effect_rel=0.05,
            recommendations=(
                "Compare com max server memory e com a memória total do host.",
                "Uma queda brusca pode indicar pressão de memória do SO ou reinício; uma subida, nova carga ou grants grandes.",
                "Verifique Page Life Expectancy e Memory Grants Pending.",
            ),
        ),
        MetricDef(
            "page_life_expectancy", "Page Life Expectancy (s)", "Memória", "s", "down",
            floor_abs=30, floor_rel=0.1, min_effect=60, min_effect_rel=0.3,
            recommendations=(
                "Queda súbita de PLE indica que a buffer pool está a ser esvaziada por leituras grandes (scans).",
                "Procure queries com muitos logical reads e índices em falta.",
                "Avalie se houve restauro, DBCC ou carga em lote no período.",
            ),
        ),
        MetricDef(
            "memory_grants_pending", "Memory Grants Pending", "Memória", "", "up",
            floor_abs=0.5, min_value=1, min_effect=1,
            recommendations=(
                "Existem queries à espera de memória (RESOURCE_SEMAPHORE). Veja Memória e cache no Assistente de Performance.",
                "Procure queries com grants excessivos (estimativas de cardinalidade más, sorts/hash grandes).",
            ),
        ),
        MetricDef(
            "batch_requests_per_sec", "Batch Requests/seg", "Consultas", "/s", "both",
            floor_abs=5, floor_rel=0.1, min_effect=20, min_effect_rel=0.3,
            recommendations=(
                "Subida: nova carga de aplicação, loop de chamadas ou pico de utilizadores.",
                "Queda abrupta: possível indisponibilidade de aplicações, bloqueios generalizados ou problema de rede.",
            ),
        ),
        MetricDef(
            "active_requests", "Pedidos ativos", "Consultas", "", "up",
            floor_abs=2, min_value=5, min_effect=5, min_effect_rel=0.3,
            recommendations=(
                "Mais pedidos simultâneos do que o habitual: verifique bloqueios e esperas dominantes.",
                "Veja Desempenho de Queries para os pedidos em execução.",
            ),
        ),
        MetricDef(
            "max_request_elapsed_s", "Pedido mais longo em execução (s)", "Consultas", "s", "up",
            floor_abs=5, min_value=30, min_effect=20,
            recommendations=(
                "Há um pedido a correr muito mais tempo do que o normal: identifique-o em Desempenho de Queries.",
                "Confirme se é uma tarefa de manutenção legítima (backup, rebuild) antes de agir.",
            ),
        ),
        MetricDef(
            "deadlocks_delta", "Deadlocks no intervalo", "Consultas", "", "up",
            floor_abs=0.5, min_value=1, min_effect=1,
            recommendations=(
                "Analise o XML dos deadlocks em Bloqueios e Deadlocks.",
                "Padronize a ordem de acesso às tabelas e reduza a duração das transações.",
            ),
        ),
        MetricDef(
            "user_sessions", "Sessões de utilizador", "Sessões", "", "up",
            floor_abs=5, floor_rel=0.05, min_value=10, min_effect=10, min_effect_rel=0.2,
            recommendations=(
                "Possível fuga de ligações (connection leak) ou pool mal configurado numa aplicação.",
                "Agrupe por login/host/programa (sys.dm_exec_sessions) para localizar a origem.",
            ),
        ),
        MetricDef(
            "io_ops_per_sec", "Operações de I/O por segundo", "I/O", "IOPS", "up",
            floor_abs=20, floor_rel=0.1, min_value=200, min_effect=100, min_effect_rel=0.5,
            recommendations=(
                "Pico de I/O: procure scans, backups, reindexações ou cargas em lote.",
                "Cruze com a latência de leitura/escrita para ver se o storage está saturado.",
            ),
        ),
        MetricDef(
            "read_latency_ms", "Latência média de leitura (ms)", "I/O", "ms", "up",
            floor_abs=2, floor_rel=0.1, min_value=20, min_effect=10,
            recommendations=(
                "Latência de leitura acima do habitual: verifique saturação do storage/SAN e picos de I/O.",
                "Em Armazenamento e I/O identifique os ficheiros mais afetados.",
            ),
        ),
        MetricDef(
            "write_latency_ms", "Latência média de escrita (ms)", "I/O", "ms", "up",
            floor_abs=2, floor_rel=0.1, min_value=20, min_effect=10,
            recommendations=(
                "Latência de escrita alta, sobretudo em ficheiros de log, impacta diretamente as transações.",
                "Verifique o disco do log, replicação/AG síncrono e picos de escrita.",
            ),
        ),
        MetricDef(
            "data_size_mb", "Crescimento de ficheiros de dados (MB/intervalo)", "Armazenamento", "MB", "up",
            floor_abs=16, min_value=100, min_effect=100, use_diff=True,
            recommendations=(
                "Crescimento invulgar de dados: identifique a base de dados em Armazenamento e I/O.",
                "Valide autogrowth, espaço livre nos discos e cargas em lote.",
            ),
        ),
        MetricDef(
            "log_size_mb", "Crescimento de ficheiros de log (MB/intervalo)", "Armazenamento", "MB", "up",
            floor_abs=16, min_value=100, min_effect=100, use_diff=True,
            recommendations=(
                "O log está a crescer: verifique transações longas, modelo de recuperação e backups de log.",
                "Confirme log_reuse_wait_desc em sys.databases.",
            ),
        ),
        MetricDef(
            "log_used_pct_max", "Maior % de log utilizado", "Armazenamento", "%", "up",
            floor_abs=2, min_value=60, min_effect=10,
            recommendations=(
                "Uma base de dados está a encher o log: procure transações abertas e falhas de backup de log.",
                "Aumente a frequência de backups de log se o modelo for FULL.",
            ),
        ),
        MetricDef(
            "blocked_requests", "Pedidos bloqueados", "Bloqueios", "", "up",
            floor_abs=0.5, min_value=1, min_effect=1,
            recommendations=(
                "Identifique a sessão bloqueadora (cabeça da cadeia) em Bloqueios e Deadlocks.",
                "Evite terminar sessões sem confirmar o impacto; avalie transações longas/abertas.",
            ),
        ),
        MetricDef(
            "max_block_wait_ms", "Maior espera por bloqueio (ms)", "Bloqueios", "ms", "up",
            floor_abs=1000, min_value=5000, min_effect=3000,
            recommendations=(
                "Há pedidos à espera de bloqueio há muito tempo: investigue a cadeia de bloqueios.",
                "Considere RCSI/SNAPSHOT para reduzir bloqueios leitor/escritor (após validação).",
            ),
        ),
    ]
}


# ---------------------------------------------------------------------------
# Cálculo
# ---------------------------------------------------------------------------
def _effect_ok(value, mean, mdef):
    min_effect = max(mdef.min_effect, mdef.min_effect_rel * abs(mean))
    return abs(value - mean) >= min_effect


def _level(value, mean, z, mdef, threshold):
    """0 = normal, 1 = aviso (z próximo do limiar), 2 = anomalia."""
    if not _effect_ok(value, mean, mdef):
        return 0

    def passes(limit):
        if mdef.direction == "up":
            return z >= limit and value >= mdef.min_value
        if mdef.direction == "down":
            return z <= -limit
        return abs(z) >= limit and (z < 0 or value >= mdef.min_value)

    if passes(threshold):
        return 2
    if passes(max(threshold - 0.5, 1.5)):
        return 1
    return 0


def compute_bands(values, mdef, window=30, z_threshold=3.0, min_periods=10):
    """Calcula baseline (MA), desvio padrão, Z-score e marcação de anomalias.

    values -- pd.Series numérica (indexada por tempo)
    Devolve um DataFrame com: value, ma, std, upper, lower, z, flag
    (flag: 0 normal, 1 aviso, 2 anomalia).
    """
    arr = np.asarray(values, dtype=float)
    n = len(arr)
    ma = np.full(n, np.nan)
    sd = np.full(n, np.nan)
    z = np.full(n, np.nan)
    flag = np.zeros(n, dtype=int)

    history = []
    consecutive = 0
    for i in range(n):
        x = arr[i]
        if np.isnan(x):
            continue
        if len(history) >= min_periods:
            window_values = np.asarray(history[-window:])
            mean = float(window_values.mean())
            std = float(window_values.std())
            floor = max(mdef.floor_abs, mdef.floor_rel * abs(mean), 1e-9)
            std_eff = max(std, floor)
            zi = (x - mean) / std_eff

            ma[i], sd[i], z[i] = mean, std_eff, zi
            level = _level(x, mean, zi, mdef, z_threshold)
            flag[i] = level

            if level == 2:
                consecutive += 1
                # Mudança de regime: depois de uma janela inteira anómala, adapta-se
                history.append(x if consecutive > window else mean)
            else:
                consecutive = 0
                history.append(x)
        else:
            history.append(x)

    out = pd.DataFrame(
        {
            "value": arr,
            "ma": ma,
            "std": sd,
            "upper": ma + z_threshold * sd,
            "lower": ma - z_threshold * sd,
            "z": z,
            "flag": flag,
        },
        index=values.index if isinstance(values, pd.Series) else None,
    )
    return out


def classify(z_abs, run_length, threshold):
    """Severidade com base na intensidade (|z|) e persistência."""
    if z_abs >= threshold + 2:
        level = 0
    elif z_abs >= threshold + 1:
        level = 1
    else:
        level = 2
    if run_length >= 5:
        level = max(0, level - 1)
    return SEVERITIES[level]


def prepare_series(history, mdef):
    """Extrai a série de uma métrica a partir do histórico em formato longo."""
    sub = history[history["metric"] == mdef.key].sort_values("ts")
    if sub.empty:
        return pd.Series(dtype=float)
    series = pd.Series(sub["value"].values, index=pd.DatetimeIndex(sub["ts"].values))
    series = series[~series.index.duplicated(keep="last")]
    if mdef.use_diff:
        series = series.diff().dropna()
    return series


def _format(value, unit):
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return "N/D"
    if abs(value) >= 1000:
        text = f"{value:,.0f}"
    elif abs(value) >= 100:
        text = f"{value:.0f}"
    else:
        text = f"{value:.1f}"
    return f"{text} {unit}".strip()


def _episodes_from_frame(frame, mdef, threshold, sample_gap_seconds):
    """Agrupa pontos anómalos consecutivos em episódios."""
    episodes = []
    flags = frame["flag"].values
    n = len(frame)
    i = 0
    last_index = n - 1
    while i < n:
        if flags[i] < 1:
            i += 1
            continue
        j = i
        while j + 1 < n and flags[j + 1] >= 1:
            j += 1
        segment = frame.iloc[i : j + 1]
        anomalous = segment[segment["flag"] == 2]
        run_len = len(segment)
        # Avisos (flag 1) só contam se forem persistentes
        if anomalous.empty and run_len < 3:
            i = j + 1
            continue

        ref = anomalous if not anomalous.empty else segment
        peak_idx = ref["z"].abs().idxmax()
        peak = ref.loc[peak_idx]
        z_abs = abs(float(peak["z"]))
        if anomalous.empty:
            severity = "Baixa"
        else:
            severity = classify(z_abs, len(anomalous), threshold)

        active = j == last_index
        evidence = (
            f"Valor {'atual' if active else 'no pico'}: {_format(float(peak['value']), mdef.unit)} "
            f"vs baseline {_format(float(peak['ma']), mdef.unit)} "
            f"(σ {_format(float(peak['std']), mdef.unit)}); "
            f"Z-score {float(peak['z']):+.1f}; {run_len} amostra(s) consecutiva(s)."
        )
        episodes.append(
            {
                "metric": mdef.key,
                "Métrica": mdef.label,
                "Grupo": mdef.group,
                "Severidade": severity,
                "Estado": "Ativa" if active else "Resolvida",
                "Início": segment.index[0],
                "Fim": segment.index[-1],
                "Amostras": run_len,
                "Pico": float(peak["value"]),
                "Baseline": float(peak["ma"]),
                "Z-score": float(peak["z"]),
                "Evidência": evidence,
                "Recomendações": " ".join(f"• {r}" for r in mdef.recommendations),
            }
        )
        i = j + 1
    return episodes


EPISODE_COLUMNS = [
    "metric", "Métrica", "Grupo", "Severidade", "Estado", "Início", "Fim",
    "Amostras", "Pico", "Baseline", "Z-score", "Evidência", "Recomendações",
]


def detect_anomalies(history, window=30, z_threshold=3.0, min_samples=12, metric_keys=None):
    """Executa a deteção em todas as métricas disponíveis.

    history -- DataFrame longo (ts, metric, value) vindo de history_store.load_history
    Devolve dict com:
        frames       {metric: DataFrame de bandas/Z-score}
        episodes     DataFrame de episódios (ativos e resolvidos)
        insufficient lista de (metrica, amostras) sem histórico suficiente
    """
    frames = {}
    rows = []
    insufficient = []

    keys = metric_keys or list(METRICS)
    for key in keys:
        mdef = METRICS[key]
        series = prepare_series(history, mdef)
        if len(series) < min_samples:
            if len(series) > 0:
                insufficient.append((key, len(series)))
            continue
        min_periods = min(max(min_samples - 2, 5), window)
        frame = compute_bands(series, mdef, window, z_threshold, min_periods)
        frames[key] = frame
        rows.extend(_episodes_from_frame(frame, mdef, z_threshold, None))

    episodes = pd.DataFrame(rows, columns=EPISODE_COLUMNS)
    if not episodes.empty:
        order = {s: i for i, s in enumerate(SEVERITIES)}
        episodes["_o"] = episodes["Severidade"].map(order)
        episodes["_a"] = (episodes["Estado"] != "Ativa").astype(int)
        episodes = (
            episodes.sort_values(["_a", "_o", "Fim"], ascending=[True, True, False])
            .drop(columns=["_o", "_a"])
            .reset_index(drop=True)
        )
    return {"frames": frames, "episodes": episodes, "insufficient": insufficient}


def compare_with_history(history, metric_keys=None):
    """Compara o valor atual com médias/máximos de 1h, 24h e da mesma hora em dias anteriores."""
    rows = []
    for key in metric_keys or list(METRICS):
        mdef = METRICS[key]
        series = prepare_series(history, mdef)
        if series.empty:
            continue
        now = series.index[-1]
        current = float(series.iloc[-1])

        def window_stats(hours):
            sub = series[(series.index >= now - pd.Timedelta(hours=hours)) & (series.index < now)]
            return sub

        last_hour = window_stats(1)
        last_day = window_stats(24)

        same_hour = series[
            (series.index.hour == now.hour)
            & (series.index.normalize() < now.normalize())
        ]

        mean_24 = float(last_day.mean()) if len(last_day) else np.nan
        change = (
            (current - mean_24) / abs(mean_24) * 100
            if len(last_day) and abs(mean_24) > 1e-9
            else np.nan
        )
        rows.append(
            {
                "Grupo": mdef.group,
                "Métrica": mdef.label,
                "Atual": current,
                "Média 1h": float(last_hour.mean()) if len(last_hour) else np.nan,
                "Média 24h": mean_24,
                "Máx 24h": float(last_day.max()) if len(last_day) else np.nan,
                "P95 24h": float(last_day.quantile(0.95)) if len(last_day) else np.nan,
                "Média mesma hora (dias anteriores)": float(same_hour.mean()) if len(same_hour) else np.nan,
                "Variação vs 24h (%)": change,
            }
        )
    return pd.DataFrame(rows)
