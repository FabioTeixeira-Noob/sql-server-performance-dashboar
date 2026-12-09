import unittest

import pandas as pd

from tests import helpers
import advisor


def by_title(findings, text):
    return [f for f in findings if text in f["title"]]


class AdvisorTests(unittest.TestCase):
    def setUp(self):
        self.raw = helpers.make_query_rows()
        self.queries = advisor.enrich_queries(self.raw)

    def test_monitoring_queries_are_excluded(self):
        self.assertEqual(len(self.raw), 6)
        self.assertEqual(len(self.queries), 5)
        kept = advisor.enrich_queries(self.raw, exclude_monitoring=False)
        self.assertEqual(len(kept), 6)

    def test_derived_columns(self):
        row = self.queries[self.queries["plan_handle_hex"] == "0x01"].iloc[0]
        self.assertAlmostEqual(row["cpu_share"], 0.45, places=2)
        self.assertAlmostEqual(row["avg_cpu_ms"], 225.0)
        row4 = self.queries[self.queries["plan_handle_hex"] == "0x04"].iloc[0]
        self.assertAlmostEqual(row4["grant_mb"], 2_500_000 / 1024)
        self.assertLess(row4["grant_used_pct"], 5)

    def test_cpu_dominant_is_critical(self):
        findings = advisor.build_findings(self.queries)
        cpu = by_title(findings, "Consumo dominante de CPU")
        self.assertEqual(len(cpu), 1)
        self.assertEqual(cpu[0]["severity"], "Crítica")
        self.assertTrue(any("45" in e for e in cpu[0]["evidence"]))

    def test_reads_vs_rows_and_text_patterns(self):
        findings = advisor.build_findings(self.queries)
        reads = by_title(findings, "Leituras desproporcionais")
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0]["severity"], "Crítica")  # 800k leituras médias
        patterns = by_title(findings, "Padrões de escrita")
        self.assertTrue(patterns)
        joined = " ".join(e for f in patterns for e in f["evidence"])
        self.assertIn("SELECT *", joined)
        self.assertIn("wildcard", joined)

    def test_parameter_sniffing_detected(self):
        findings = advisor.build_findings(self.queries)
        sniff = by_title(findings, "parameter sniffing")
        self.assertEqual(len(sniff), 1)
        self.assertEqual(sniff[0]["severity"], "Alta")
        self.assertTrue(any("2 planos" in e for e in sniff[0]["evidence"]))
        self.assertTrue(any("OPTION (RECOMPILE)" in r for r in sniff[0]["recommendation"]))

    def test_no_sniffing_on_stable_query(self):
        stable = advisor.enrich_queries(self.raw.iloc[[0]].assign(max_cpu_ms=300.0, min_cpu_ms=200.0))
        findings = advisor.analyze_query_row(stable.iloc[0])
        self.assertFalse(by_title(findings, "parameter sniffing"))

    def test_memory_and_wait_findings(self):
        findings = advisor.build_findings(self.queries)
        grant = by_title(findings, "Memory grant elevado")
        self.assertEqual(grant[0]["severity"], "Alta")
        self.assertTrue(by_title(findings, "Memory grant excessivo"))
        waits = by_title(findings, "dominada por espera")
        self.assertEqual(waits[0]["severity"], "Alta")

    def test_plan_analysis(self):
        analysis = advisor.analyze_plan(helpers.PLAN_XML)
        self.assertTrue(analysis["ok"])
        self.assertEqual(analysis["statement_cost"], 12.5)
        self.assertEqual(len(analysis["scans"]), 1)
        self.assertEqual(analysis["scans"][0]["table"], "[dbo].[Orders]")
        self.assertTrue(analysis["scans"][0]["has_predicate"])
        self.assertEqual(len(analysis["lookups"]), 1)
        self.assertAlmostEqual(analysis["lookups"][0]["cost_share"], 0.4)
        self.assertEqual(analysis["missing_indexes"][0]["equality"], ["[CustomerId]"])
        self.assertEqual(analysis["parameters"][0]["compiled"], "(5)")
        self.assertEqual(analysis["implicit_conversions"][0]["issue"], "Seek Plan")
        self.assertEqual(analysis["no_statistics"], ["[Status]"])

    def test_plan_findings_and_severity_order(self):
        row = self.queries.iloc[0]
        items = advisor.plan_findings(row, advisor.analyze_plan(helpers.PLAN_XML))
        sev = {f["title"].split(" ")[0] + f["category"]: f["severity"] for f in items}
        titles = " | ".join(f["title"] for f in items)
        self.assertIn("Clustered Index Scan", titles)
        self.assertIn("Key Lookup", titles)
        self.assertIn("Índice em falta", titles)
        self.assertIn("Conversão implícita", titles)
        self.assertIn("sem estatísticas", titles)
        scan = by_title(items, "Clustered Index Scan")[0]
        self.assertEqual(scan["severity"], "Alta")
        lookup = by_title(items, "Key Lookup")[0]
        self.assertEqual(lookup["severity"], "Média")
        self.assertEqual(by_title(items, "Conversão implícita")[0]["severity"], "Alta")

        combined = advisor.build_findings(self.queries, {"0x01": advisor.analyze_plan(helpers.PLAN_XML)})
        order = [advisor.SEVERITY_ORDER[f["severity"]] for f in combined]
        self.assertEqual(order, sorted(order))

    def test_plan_edge_cases(self):
        self.assertFalse(advisor.analyze_plan(None)["ok"])
        self.assertFalse(advisor.analyze_plan("<not-xml")["ok"])
        self.assertEqual(advisor.plan_findings(self.queries.iloc[0], advisor.analyze_plan("")), [])

    def test_missing_index_ddl_and_findings(self):
        table = advisor.missing_index_table(helpers.make_missing_indexes())
        ddl = table.iloc[0]["ddl_sugerido"]
        self.assertTrue(ddl.startswith("CREATE NONCLUSTERED INDEX"))
        self.assertIn("([CustomerId], [Status], [Date])", ddl)
        self.assertIn("INCLUDE ([Total])", ddl)
        self.assertEqual(table.iloc[1]["ddl_sugerido"], "")
        findings = advisor.missing_index_findings(helpers.make_missing_indexes())
        self.assertEqual(findings[0]["severity"], "Alta")
        self.assertEqual(findings[1]["severity"], "Baixa")

    def test_grants_and_cache_health(self):
        grants = advisor.memory_grant_findings(helpers.make_grants())
        self.assertEqual(grants[0]["severity"], "Crítica")  # 90 s à espera
        cache = advisor.cache_health_findings(helpers.make_cache_health())
        self.assertEqual(cache[0]["severity"], "Média")

    def test_counts_and_export(self):
        findings = advisor.build_findings(
            self.queries, {}, helpers.make_missing_indexes(), helpers.make_grants(), helpers.make_cache_health()
        )
        counts = advisor.severity_counts(findings)
        self.assertGreater(counts["Crítica"], 0)
        self.assertEqual(sum(counts.values()), len(findings))
        df = advisor.findings_to_dataframe(findings)
        self.assertEqual(len(df), len(findings))
        self.assertIn("Recomendações", df.columns)

    def test_empty_inputs(self):
        self.assertEqual(advisor.build_findings(pd.DataFrame()), [])
        self.assertTrue(advisor.enrich_queries(pd.DataFrame()).empty)


if __name__ == "__main__":
    unittest.main()


class SqlSanityTests(unittest.TestCase):
    """Verificações estáticas do SQL (não executam contra um servidor)."""

    def test_legacy_query_replaces_grant_columns(self):
        import queries_advanced as qa
        self.assertNotEqual(qa.ADVISOR_TOP_QUERIES, qa.ADVISOR_TOP_QUERIES_LEGACY)
        self.assertIn("CAST(NULL AS bigint) AS max_grant_kb", qa.ADVISOR_TOP_QUERIES_LEGACY)
        self.assertNotIn("qs.max_grant_kb", qa.ADVISOR_TOP_QUERIES_LEGACY)

    def test_parameter_markers_match_python_calls(self):
        import queries_advanced as qa
        self.assertEqual(qa.ADVISOR_PLAN_XML.count("?"), 3)
        self.assertEqual(qa.AGENT_HISTORY.count("?"), 1)
        self.assertEqual(qa.AGENT_STEP_FAILURES.count("?"), 1)

    def test_queries_are_read_only(self):
        import re
        import collector
        import queries_advanced as qa
        forbidden = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|EXEC|MERGE|GRANT|KILL)\b", re.I)
        sources = {name: getattr(qa, name) for name in dir(qa) if name.isupper()}
        sources["SNAPSHOT_SQL"] = collector.SNAPSHOT_SQL
        for name, sql in sources.items():
            # remove comentários e literais antes de procurar comandos de escrita
            cleaned = re.sub(r"--.*", "", sql)
            cleaned = re.sub(r"N?'[^']*'", "''", cleaned)
            self.assertIsNone(forbidden.search(cleaned), f"{name} contém comando de escrita")
