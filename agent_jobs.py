"""Análise de SQL Server Agent Jobs (msdb), em modo read-only.

Converte os formatos próprios do msdb (datas/horas/durações em inteiros),
calcula estatísticas por job e gera alertas com recomendações para o DBA.
"""

import numpy as np
import pandas as pd

SEVERITIES = ["Crítica", "Alta", "Média", "Baixa", "Info"]
SEVERITY_ORDER = {s: i for i, s in enumerate(SEVERITIES)}
SEVERITY_ICON = {"Crítica": "🔴", "Alta": "🟠", "Média": "🟡", "Baixa": "🔵", "Info": "⚪"}

RUN_STATUS = {0: "Falha", 1: "Sucesso", 2: "Repetição", 3: "Cancelado", 4: "Em execução"}
STATUS_ICON = {
    "Sucesso": "✅", "Falha": "❌", "Em execução": "▶️", "Cancelado": "⏹️",
    "Repetição": "🔁", "Desabilitado": "⏸️", "Nunca executado": "➖",
}


def _int(value, default=0):
    """Converte para int tolerando None/NaN."""
    try:
        if value is None or (isinstance(value, float) and np.isnan(value)):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Conversões dos formatos do msdb
# ---------------------------------------------------------------------------
def parse_agent_datetime(run_date, run_time):
    """run_date=20261208, run_time=93005 (hhmmss) -> Timestamp (ou NaT)."""
    try:
        date = int(run_date)
        time_ = int(run_time)
    except (TypeError, ValueError):
        return pd.NaT
    if date <= 0:
        return pd.NaT
    year, month, day = date // 10000, (date // 100) % 100, date % 100
    hour, minute, second = time_ // 10000, (time_ // 100) % 100, time_ % 100
    try:
        return pd.Timestamp(year, month, day, hour, minute, second)
    except ValueError:
        return pd.NaT


def duration_to_seconds(value):
    """run_duration no formato hhmmss (inteiro) -> segundos."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return np.nan
    if number < 0:
        return np.nan
    return (number // 10000) * 3600 + ((number // 100) % 100) * 60 + number % 100


def format_duration(seconds):
    if seconds is None or (isinstance(seconds, float) and np.isnan(seconds)):
        return "—"
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def prepare_history(history):
    """Adiciona colunas calculadas ao histórico de execuções (step_id = 0)."""
    if history is None or history.empty:
        return pd.DataFrame(
            columns=["job_id", "job_name", "run_status", "estado", "inicio", "duracao_s", "message", "retries_attempted"]
        )
    out = history.copy()
    out["run_status"] = pd.to_numeric(out["run_status"], errors="coerce")
    out["estado"] = out["run_status"].map(RUN_STATUS).fillna("Desconhecido")
    out["inicio"] = [parse_agent_datetime(d, t) for d, t in zip(out["run_date"], out["run_time"])]
    out["duracao_s"] = out["run_duration"].map(duration_to_seconds)
    out["inicio"] = pd.to_datetime(out["inicio"])
    return out.sort_values("inicio", ascending=False).reset_index(drop=True)


def prepare_activity(activity):
    if activity is None or activity.empty:
        return pd.DataFrame(
            columns=["job_id", "job_name", "start_execution_date", "stop_execution_date",
                     "current_step", "next_scheduled_run_date", "em_execucao"]
        )
    out = activity.copy()
    for col in ("start_execution_date", "stop_execution_date", "next_scheduled_run_date"):
        out[col] = pd.to_datetime(out[col], errors="coerce")
    out["em_execucao"] = out["start_execution_date"].notna() & out["stop_execution_date"].isna()
    return out


# ---------------------------------------------------------------------------
# Estatísticas por job
# ---------------------------------------------------------------------------
def consecutive_failures(statuses):
    """Conta falhas consecutivas desde a execução mais recente.

    statuses -- lista de run_status ordenada da mais recente para a mais antiga.
    """
    count = 0
    for status in statuses:
        if status == 0:
            count += 1
        else:
            break
    return count


def duration_baseline(durations):
    """Média e desvio padrão (com piso) de uma lista de durações, em segundos."""
    values = np.asarray([d for d in durations if d is not None and not np.isnan(d)], dtype=float)
    if len(values) == 0:
        return None
    mean = float(values.mean())
    std = float(values.std())
    std_eff = max(std, 0.1 * mean, 5.0)
    return {"mean": mean, "std": std, "std_eff": std_eff, "median": float(np.median(values)),
            "p95": float(np.percentile(values, 95)), "n": len(values)}


def duration_is_abnormal(duration_s, baseline, z_threshold=3.0, min_samples=5):
    """Anómala quando Z >= limiar, >= 1,5× a média e >= 30 s acima da média."""
    if baseline is None or baseline["n"] < min_samples or duration_s is None or np.isnan(duration_s):
        return False, np.nan
    z = (duration_s - baseline["mean"]) / baseline["std_eff"]
    abnormal = z >= z_threshold and duration_s >= 1.5 * baseline["mean"] and (duration_s - baseline["mean"]) >= 30
    return bool(abnormal), float(z)


def analyze_jobs(jobs, activity, history, z_threshold=3.0):
    """Cria a tabela de resumo por job e a lista de alertas.

    jobs     -- resultado de AGENT_JOBS
    activity -- resultado de AGENT_ACTIVITY (preparado ou não)
    history  -- resultado de AGENT_HISTORY (preparado ou não)
    Devolve (summary_df, alerts_list, server_now)
    """
    if jobs is None or jobs.empty:
        return pd.DataFrame(), [], pd.Timestamp.now()

    activity = activity if "em_execucao" in getattr(activity, "columns", []) else prepare_activity(activity)
    history = history if "duracao_s" in getattr(history, "columns", []) else prepare_history(history)

    server_now = pd.to_datetime(jobs["server_now"].iloc[0]) if "server_now" in jobs.columns else pd.Timestamp.now()

    act_by_job = {r["job_id"]: r for _, r in activity.iterrows()} if not activity.empty else {}
    hist_by_job = {jid: g for jid, g in history.groupby("job_id")} if not history.empty else {}

    rows = []
    alerts = []

    for _, job in jobs.iterrows():
        jid = job["job_id"]
        name = job["job_name"]
        enabled = bool(job["enabled"])
        runs = hist_by_job.get(jid)
        act = act_by_job.get(jid)
        running = bool(act is not None and act["em_execucao"])

        total = succ = fail = 0
        last_start = pd.NaT
        last_status = None
        last_duration = np.nan
        last_message = ""
        consec = 0
        baseline = None
        abnormal_last = False
        z_last = np.nan

        if runs is not None and not runs.empty:
            runs = runs.sort_values("inicio", ascending=False)
            total = len(runs)
            succ = int((runs["run_status"] == 1).sum())
            fail = int((runs["run_status"] == 0).sum())
            latest = runs.iloc[0]
            last_start = latest["inicio"]
            last_status = latest["estado"]
            last_duration = latest["duracao_s"]
            consec = consecutive_failures(list(runs["run_status"]))
            failed_runs = runs[runs["run_status"] == 0]
            if not failed_runs.empty:
                last_message = str(failed_runs.iloc[0]["message"] or "")
            ok_durations = runs[runs["run_status"] == 1]["duracao_s"].tolist()
            # baseline sem a execução mais recente (para a comparar com o histórico)
            baseline_values = ok_durations[1:] if (last_status == "Sucesso" and ok_durations) else ok_durations
            baseline = duration_baseline(baseline_values)
            if last_status == "Sucesso":
                abnormal_last, z_last = duration_is_abnormal(last_duration, baseline, z_threshold)

        # Estado atual
        if running:
            state = "Em execução"
        elif last_status:
            state = last_status
        elif not enabled:
            state = "Desabilitado"
        else:
            state = "Nunca executado"

        running_elapsed = np.nan
        running_abnormal = False
        running_z = np.nan
        if running:
            running_elapsed = (server_now - act["start_execution_date"]).total_seconds()
            running_abnormal, running_z = duration_is_abnormal(running_elapsed, baseline, z_threshold)

        next_run = act["next_scheduled_run_date"] if act is not None else pd.NaT

        success_rate = (succ / total * 100) if total else np.nan
        stats = baseline or {}

        rows.append(
            {
                "job_id": jid,
                "Job": name,
                "Habilitado": enabled,
                "Estado": state,
                "Última execução": last_start,
                "Último resultado": last_status or "—",
                "Duração última (s)": last_duration,
                "Duração média (s)": stats.get("mean", np.nan),
                "Mediana (s)": stats.get("median", np.nan),
                "P95 (s)": stats.get("p95", np.nan),
                "Z-score duração": running_z if running else z_last,
                "Duração anormal": bool(abnormal_last or running_abnormal),
                "Em execução há (s)": running_elapsed,
                "Próxima execução": next_run,
                "Execuções": total,
                "Sucessos": succ,
                "Falhas": fail,
                "Taxa de sucesso (%)": success_rate,
                "Falhas consecutivas": consec,
                "Agendamentos ativos": _int(job.get("enabled_schedules")),
                "Agendamentos": job.get("schedule_names") or "",
                "Categoria": job.get("category"),
                "Proprietário": job.get("owner_name"),
                "Última mensagem de falha": last_message,
            }
        )

        # ---------------- alertas ----------------
        def alert(sev, title, evidence, recommendation):
            alerts.append(
                {"severity": sev, "job": name, "title": title, "evidence": evidence, "recommendation": recommendation}
            )

        if consec >= 3:
            alert(
                "Crítica", f"{consec} falhas consecutivas",
                [f"Última falha: {last_start}", f"Mensagem: {last_message[:300] or 'sem mensagem'}"],
                ["Analise o histórico do passo que falha (secção Falhas de passos).",
                 "Corrija a causa antes de voltar a executar: falhas repetidas podem acumular dados incompletos.",
                 "Configure notificações por operador (email) para estes jobs."],
            )
        elif consec == 2:
            alert(
                "Alta", "2 falhas consecutivas",
                [f"Última falha: {last_start}", f"Mensagem: {last_message[:300] or 'sem mensagem'}"],
                ["Verifique o passo que falhou e as dependências (permissões, espaço, disponibilidade de servidores)."],
            )
        elif consec == 1 and not running:
            alert(
                "Média", "Última execução falhou",
                [f"Execução: {last_start}", f"Mensagem: {last_message[:300] or 'sem mensagem'}"],
                ["Confirme se a falha foi pontual; acompanhe a próxima execução."],
            )

        if running and running_abnormal:
            sev = "Alta" if (running_z >= z_threshold + 1 or running_elapsed >= 3 * baseline["mean"]) else "Média"
            alert(
                sev, "Job em execução há muito mais tempo do que o habitual",
                [f"A correr há {format_duration(running_elapsed)} (média {format_duration(baseline['mean'])}, "
                 f"P95 {format_duration(baseline['p95'])})", f"Z-score {running_z:+.1f}",
                 f"Passo atual: {act['current_step'] if 'current_step' in act else '—'}"],
                ["Verifique bloqueios e esperas das sessões do job (Bloqueios e Deadlocks).",
                 "Confirme o volume de dados processado e se há contenção com outros jobs.",
                 "Evite parar o job sem avaliar o impacto (rollback pode demorar)."],
            )
        elif abnormal_last:
            alert(
                "Média", "Última execução com duração anormal",
                [f"Duração {format_duration(last_duration)} vs média {format_duration(baseline['mean'])} "
                 f"(Z-score {z_last:+.1f})"],
                ["Compare o volume de dados e a concorrência no período.",
                 "Verifique se houve crescimento de dados ou plano de execução alterado."],
            )

        if total >= 10 and success_rate < 90 and consec < 2:
            alert(
                "Média", f"Taxa de sucesso baixa ({success_rate:.0f}%)",
                [f"{fail} falhas em {total} execuções no período"],
                ["Falhas intermitentes: procure padrões de horário ou dependências (rede, deadlocks, timeouts)."],
            )

        if enabled and not running:
            if _int(job.get("enabled_schedules")) == 0:
                if total == 0:
                    alert(
                        "Baixa", "Job habilitado sem agendamento ativo e sem execuções",
                        ["Não há schedule ativo nem histórico no período."],
                        ["Confirme se o job é manual/por alerta; caso contrário, associe ou ative um schedule."],
                    )
            elif pd.notna(next_run) and next_run < server_now - pd.Timedelta(minutes=10):
                alert(
                    "Alta", "Execução agendada em atraso",
                    [f"Próxima execução devia ter ocorrido em {next_run} (hora do servidor: {server_now})"],
                    ["Verifique se o serviço SQL Server Agent está ativo e se há jobs a bloquear o scheduler.",
                     "Confirme se o job está a ser ignorado por estar já em execução."],
                )

        if consec >= 2 and _int(job.get("notify_level_email")) == 0:
            alert(
                "Baixa", "Falhas sem notificação por email",
                ["notify_level_email = 0"],
                ["Configure um operador e notificação 'On failure' para este job."],
            )

    summary = pd.DataFrame(rows)
    alerts.sort(key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), a["job"]))
    return summary, alerts, server_now


def global_stats(summary):
    if summary is None or summary.empty:
        return {"total": 0, "enabled": 0, "disabled": 0, "running": 0, "failed_last": 0,
                "consecutive": 0, "success_rate": np.nan, "abnormal": 0}
    runs = summary["Execuções"].sum()
    succ = summary["Sucessos"].sum()
    return {
        "total": len(summary),
        "enabled": int(summary["Habilitado"].sum()),
        "disabled": int((~summary["Habilitado"]).sum()),
        "running": int((summary["Estado"] == "Em execução").sum()),
        "failed_last": int((summary["Último resultado"] == "Falha").sum()),
        "consecutive": int((summary["Falhas consecutivas"] >= 2).sum()),
        "success_rate": (succ / runs * 100) if runs else np.nan,
        "abnormal": int(summary["Duração anormal"].sum()),
    }


def dba_recommendations(summary, alerts, service_status=None):
    """Lista de recomendações gerais para o DBA com base nos resultados."""
    recs = []
    stats = global_stats(summary)

    if service_status is not None and not service_status.empty:
        not_running = service_status[~service_status["status_desc"].astype(str).str.contains("Running", case=False)]
        if not not_running.empty:
            recs.append(("Crítica", "O serviço SQL Server Agent não está em execução: nenhum job agendado será iniciado."))

    critical = [a for a in alerts if a["severity"] == "Crítica"]
    if critical:
        names = ", ".join(sorted({a["job"] for a in critical})[:5])
        recs.append(("Crítica", f"Priorize os jobs com falhas repetidas: {names}."))

    if stats["abnormal"]:
        recs.append(("Média", f"{stats['abnormal']} job(s) com duração anormal: investigue crescimento de dados, bloqueios e planos."))

    if stats["total"] and summary["Taxa de sucesso (%)"].dropna().lt(90).any():
        recs.append(("Média", "Existem jobs com taxa de sucesso inferior a 90%: analise falhas intermitentes."))

    no_notify = [a for a in alerts if a["title"] == "Falhas sem notificação por email"]
    if no_notify:
        recs.append(("Baixa", "Configure operadores e notificações em jobs críticos para ser avisado de falhas."))

    if stats["disabled"]:
        recs.append(("Info", f"{stats['disabled']} job(s) desabilitado(s): confirme que continuam a ser necessários."))

    recs.append(("Info", "Mantenha o histórico do Agent (sysjobhistory) com retenção suficiente para análise de tendências."))
    recs.append(("Info", "Escalone jobs pesados (backups, reindexações, ETL) para evitar sobreposição de janelas."))
    return recs


def daily_status_counts(history):
    """Execuções por dia e estado (para gráfico)."""
    if history is None or history.empty:
        return pd.DataFrame(columns=["dia", "estado", "execucoes"])
    tmp = history.dropna(subset=["inicio"]).copy()
    tmp["dia"] = tmp["inicio"].dt.normalize()
    return tmp.groupby(["dia", "estado"]).size().reset_index(name="execucoes")
