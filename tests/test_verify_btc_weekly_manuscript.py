"""Exercise the public manuscript verification command on isolated source copies."""
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "paper"
BASELINE = SOURCE / "verification/baseline.json"
BLOCKS = SOURCE / "verification/historical_intervals.json"
SCRIPT = ROOT / "scripts/verify_btc_weekly_manuscript.py"


class ManuscriptGuardTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.results = BLOCKS
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.tex = self.directory / "report.tex"
        shutil.copyfile(SOURCE / "report.tex", self.tex)
        shutil.copytree(SOURCE / "exhibits", self.directory / "exhibits")

    def run_guard(self, *messages, defaults=False):
        cmd = [sys.executable, "-B", str(SCRIPT), "--tex", str(self.tex)]
        if not defaults:
            cmd += ["--bundle-dir", str(ROOT), "--limits-baseline", str(BASELINE),
                    "--block-results", str(self.results)]
        result = subprocess.run(cmd, cwd=self.directory, capture_output=True, text=True)
        if not messages:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("18 tables (9 inline, 9 external)", result.stdout)
            self.assertRegex(result.stdout, r"All editable prose: sentences=\d+, mean=\d+\.\d+, SD=\d+\.\d+, min=\d+, max=\d+")
        else:
            self.assertNotEqual(result.returncode, 0)
            for message in messages:
                self.assertIn(message, result.stderr)

    def change(self, old, new, path=None):
        path = path or self.tex
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1))

    def test_current_manuscript(self):
        self.run_guard(defaults=True)

    def test_inline_interval(self):
        self.change("[2,804.02, 96,888.87]", "[2,804.02, 96,888.78]")
        self.run_guard("tab:hist-paired", "2 weeks (post hoc)", "column 2", "expected", "96,888.78")

    def test_external_metric(self):
        self.change("573.67", "573.76", self.directory / "exhibits/H3_paired.tex")
        self.run_guard("tab:hist-method-paired", "Fixed OLS", "column 3 (RMSE (bp))", "573.67", "573.76")

    def test_each_table_rejects_a_changed_cell(self):
        inline = {
            "weekly-main": "728.27", "deepseek": "896.00", "btc-split-sensitivity": "712.02",
            "hist-paired": "48,912.98", "weights": "36.70", "q-sensitivity": "812.14",
            "block-sensitivity": "-9,403.70", "llm-concentration": "47.1", "fresh-mismatch": "-123",
        }
        original = self.tex.read_text()
        for label, value in inline.items():
            with self.subTest(table=label):
                start = original.index(r"\label{tab:" + label + "}")
                before, after = original[:start], original[start:]
                self.assertIn(value, after)
                self.tex.write_text(before + after.replace(value, "99999", 1))
                self.run_guard("tab:" + label, "column", "99999")
        self.tex.write_text(original)
        external = [
            ("hist-coverage", "H1_execution_coverage", "90"),
            ("hist-method-paired", "H3_paired", "570.96"),
            ("hist-concentration", "H4_llm_output_diagnostics", "58.9"),
            ("period-comparison", "H5_development_comparison", "728.27"),
            ("period-concentration", "H5_development_concentration", "47.1"),
            ("mechanism", "prompt_controls", "104"),
            ("mechanism-accuracy", "prompt_controls_accuracy", "725.45"),
            ("deepseek-lineage", "deepseek_run_lineage", "20:48:34"),
            ("control-receipt-timing", "control_receipt_timing", "22:04:00.875"),
        ]
        for label, exhibit, value in external:
            with self.subTest(table=label):
                path = self.directory / "exhibits" / (exhibit + ".tex")
                text = path.read_text()
                self.change(value, "99999", path)
                self.run_guard("tab:" + label, "column", "99999")
                path.write_text(text)

    def test_row_identity(self):
        self.change("Online Kalman & 763.20", "Fixed OLS & 763.20")
        self.run_guard("tab:weekly-main", "column 1", "Online Kalman", "Fixed OLS")

    def test_missing_table(self):
        self.change(r"\label{tab:hist-paired}", r"\label{tab:renamed}")
        self.run_guard("missing", "hist-paired", "extra", "renamed")

    def test_abstract_swapped_rmse(self):
        self.change("573.67 basis points", "614.82 basis points")
        self.run_guard("Abstract", "expected", "573.67", "actual")

    def test_intro_control_count(self):
        self.change("bp on 103 of 104 weeks", "bp on 102 of 104 weeks")
        self.run_guard("Introduction", "103", "102")

    def test_discussion_counts(self):
        self.change("103 of 104 weekly forecasts changing", "104 of 104 weekly forecasts changing")
        self.run_guard("Discussion", "103", "actual")

    def test_discussion_process_variance_rmse(self):
        self.change("812.14 bp against 812.15 bp", "812.15 bp against 812.14 bp")
        self.run_guard("Discussion", "812.14", "812.15", "actual")

    def test_conclusion_count(self):
        self.change("against 11 for a query-sign", "against nine for a query-sign")
        self.run_guard("Conclusion", "11", "actual")

    def test_numeric_aliases(self):
        self.change("nine for reversing the first seven examples and one for repeating", "9 for reversing the first seven examples and one for repeating")
        self.change("one for repeating identical", "1 for repeating identical")
        self.run_guard()

    def test_result_claims(self):
        original = self.tex.read_text()
        cases = [
            ("Development", "725.18 bp on RMSE", "725.81 bp on RMSE"),
            ("Development", "715.61 bp.", "715.16 bp."),
            ("Historical", "Original-order DeepSeek scored 571.61~bp", "Original-order DeepSeek scored 571.16~bp"),
            ("Historical", "and 79 of its 90", "and 78 of its 90"),
            ("Controls", "inversion gave an RMSE of 725.08", "inversion gave an RMSE of 725.80"),
            ("Controls", "unmodified run scored 725.45", "unmodified run scored 725.54"),
            ("Controls", "raised RMSE to 745.52", "raised RMSE to 745.25"),
            ("Discussion", "SD rose from 83.48", "SD rose from 83.84"),
            ("Discussion", "to 236.29 bp at", "to 236.92 bp at"),
        ]
        for section, before, after in cases:
            with self.subTest(value=before):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard(section, "expected", "actual")

    def test_control_assignment_with_unchanged_numbers(self):
        self.change("11 after query-sign reversal, nine after reversing the first seven examples",
                    "11 after reversing the first seven examples, nine after query-sign reversal")
        self.run_guard("Abstract", "expected", "actual")

    def test_development_loss_claims(self):
        original = self.tex.read_text()
        for before, after in [
            ("averaged 60,305.35", "averaged 60,305.53"),
            ("more loss than fixed OLS", "less loss than fixed OLS"),
            ("paired interval spans zero", "paired interval excludes zero"),
            ("-8{,}616.21", "8{,}616.21"),
            ("an RMSE of 718.82", "an RMSE of 718.28"),
            ("was 65,764.37", "was 65,674.37"),
            ("4{,}758.50", "-4{,}758.50"),
            (r"Fixing the forecast at \(+304\)", r"Fixing the forecast at \(+311\)"),
        ]:
            with self.subTest(before=before):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard("Development §5.2")

    def test_historical_primary_gap(self):
        self.change("exceeded fixed OLS by 48,912.98", "exceeded fixed OLS by 48,912.89")
        self.run_guard("Historical §6.2", "48,912.98")

    def test_historical_lower_endpoint_sign(self):
        self.change(r"\([3,873.58,\,93,678.72]", r"\([-3,873.58,\,93,678.72]")
        self.run_guard("Historical §6.2", "3,873.58")

    def test_historical_comparison_direction(self):
        self.change("exceeded fixed OLS by", "fell below fixed OLS by")
        self.run_guard("Historical §6.2", "exceeded")

    def test_historical_interval_direction(self):
        self.change("interval stayed above zero", "interval stayed below zero")
        self.run_guard("Historical §6.2", "above zero")

    def test_historical_secondary_gap(self):
        self.change("averaged 43,721.78", "averaged 43,721.87")
        self.run_guard("Historical §6.2", "43,721.78")

    def test_controls_count(self):
        self.change("final label moved 103 forecasts", "final label moved 102 forecasts")
        self.run_guard("Controls", "103")

    def test_controls_reference(self):
        original = self.tex.read_text()
        for before, after, section in [
            ("(C-BASE) over those", "(D-ARCH) over those", "Abstract"),
            ("(C-BASE), reversing", "(D-ARCH), reversing", "Introduction"),
            ("takes the first unmodified session", "takes the original archive", "Controls"),
            ("differ from C-BASE", "differ from D-ARCH", "Controls"),
            ("relative to the unmodified run", "relative to D-ARCH", "Controls"),
        ]:
            with self.subTest(before=before):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard(section)

    def test_seed_in_table_note(self):
        self.change("seed reset to 20261208", "seed reset to 20261209")
        self.run_guard("Table 5 bootstrap seed")

    def test_seed_in_protocol(self):
        self.change("seed 20261208 and requires", "seed 20261207 and requires")
        self.run_guard("Appendix B bootstrap seed")

    def test_draws_in_evaluation_design(self):
        self.change("4,000 draws of circular", "4,001 draws of circular")
        self.run_guard("Evaluation design")

    def test_paired_loss_operator(self):
        self.change("\n  -\n", "\n  +\n")
        self.run_guard("paired loss formula")

    def test_missing_graphics(self):
        for path in sorted((self.directory / "exhibits").glob("*.pdf")):
            with self.subTest(figure=path.name):
                contents = path.read_bytes()
                path.unlink()
                self.run_guard("includegraphics", path.name)
                path.write_bytes(contents)

    def test_changed_graphic(self):
        figure = self.directory / "exhibits/H1_weekly_and_cumulative_loss.pdf"
        figure.write_bytes(figure.read_bytes() + b"changed")
        self.run_guard("Changed includegraphics file", figure.name)

    def test_external_header(self):
        self.change("RMSE (bp)", "RMSE (percent)", self.directory / "exhibits/H3_paired.tex")
        self.run_guard("tab:hist-method-paired", "header", "RMSE (percent)")

    def test_extra_missing_graphic(self):
        self.change(r"\end{document}", "\\includegraphics{exhibits/missing.pdf}\n" + r"\end{document}")
        self.run_guard("includegraphics", "missing.pdf")

    def test_table_and_record_modified_together(self):
        original = self.tex.read_text()
        self.results = self.directory / "results.json"
        for key in ("fixed_ols", "expanding_ols"):
            for block in ("2", "4", "8"):
                with self.subTest(reference=key, block=block):
                    record = json.loads(BLOCKS.read_bytes())
                    pair = record["comparisons"][key]["nominal_95_percent_interval_bp_squared"][block]
                    self.tex.write_text(original)
                    self.change(f"[{pair[0]:,.2f}, {pair[1]:,.2f}]", f"[{pair[0]+1:,.2f}, {pair[1]:,.2f}]")
                    pair[0] += 1
                    self.results.write_text(json.dumps(record))
                    self.run_guard("tab:hist-paired", f"{block} weeks", "expected", "actual")

    def test_modified_record_only(self):
        self.results = self.directory / "results.json"
        record = json.loads(BLOCKS.read_bytes())
        record["comparisons"]["fixed_ols"]["nominal_95_percent_interval_bp_squared"]["8"][0] += 0.001
        self.results.write_text(json.dumps(record))
        self.run_guard("independent 90-week recomputation")

    def test_nonconsecutive_or_incomplete_pairs(self):
        paired_losses = runpy.run_path(str(SCRIPT))["bootstrap"].paired_losses
        rows = json.loads((SOURCE / "ledger.json").read_bytes())["rows"]
        with self.assertRaisesRegex(ValueError, "90 consecutive"):
            paired_losses(rows[:-1])
        with self.assertRaisesRegex(ValueError, "90 consecutive"):
            paired_losses([rows[1], *rows[1:]])
        rows[0]["forecasts"]["fixed_ols"]["status"] = "abstained"
        with self.assertRaisesRegex(ValueError, "fixed_ols"):
            paired_losses(rows)

    def test_historical_training_label(self):
        self.change(r"and \(+311\)~bp, matched", r"and \(+313\)~bp, matched")
        self.run_guard("Historical §6.3", "+311")

    def test_copying_claim(self):
        self.change("answers matched the new last label", "answers copied the new last label")
        self.run_guard("Development §5.3")

    def test_graphic_in_external_source(self):
        path = self.directory / "exhibits/H1_execution_coverage.tex"
        self.change(r"\endgroup", r"\includegraphics{exhibits/absent.pdf}\endgroup", path)
        self.run_guard("includegraphics", "absent.pdf")

    def test_historical_coverage_claims(self):
        original = self.tex.read_text()
        for before, after in [("0 abstentions, 0 invalid", "1 abstention, 0 invalid"),
                              ("22 completion tokens", "23 completion tokens"),
                              ("plots Kalman minus fixed OLS", "plots fixed OLS minus Kalman"),
                              ("976,502.72 squared", "976,502.27 squared")]:
            with self.subTest(before=before):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard("Historical §6.2")

    def test_revised_evidence_links(self):
        original = self.tex.read_text()
        for before, after, section in [
            ("nine LLM forecast series", "ten LLM forecast series", "Appendix A"),
            ("2026-12-10.zip", "2026-12-12.zip", "Appendix A"),
            ("H4_llm_output_diagnostics.json", "H4_diagnostics.json", "Figure 2"),
            ("paired weekly responses", "weekly distributions", "Conclusion"),
            (r"\ref{tab:block-sensitivity}", r"\ref{tab:deepseek}", "Evaluation design"),
            (r"\ref{tab:control-receipt-timing}", r"\ref{tab:deepseek}", "Appendix A"),
        ]:
            with self.subTest(before=before):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard(section)

    def test_explicit_paths(self):
        self.run_guard()

    def test_pairing_direction(self):
        self.change("The paired loss-difference intervals for Kalman minus fixed OLS lay above zero",
                    "The paired loss-difference intervals for fixed OLS minus Kalman lay above zero")
        self.run_guard("Conclusion", "expected", "actual")

    def test_summary_interval_sign(self):
        self.change("also lay above zero", "also lay below zero")
        self.run_guard("Abstract", "expected", "actual")

    def test_sentence_measurement(self):
        lengths = runpy.run_path(str(SCRIPT))["sentence_lengths"]
        sample = r"""
        \begin{document}
        \begin{abstract}
        Returns vary. The RMSE was 573.67 bp.
        \end{abstract}
        \section{Discussion}
        With \(q=0\), estimates move.
        \begin{table}This table is excluded.\end{table}
        \subsection{Limits of the evidence}These sentences are exempt.
        \section{Conclusion}
        Requests matched.
        \begin{thebibliography}{1}A title.\end{thebibliography}
        \end{document}
        """
        self.assertEqual(lengths(sample), {"Abstract": [2, 5], "Discussion": [4], "Conclusion": [2]})

    def test_archive_claims(self):
        original = self.tex.read_text()
        for before, after, section in [
            ("312 paired requests", "311 paired requests", "Controls"),
            ("log contains no exceptions", "log contains two exceptions", "Historical"),
        ]:
            with self.subTest(claim=before):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard(section)

    def test_limits_byte_comparison(self):
        self.change("The sample covers", "The sample  covers")
        self.run_guard("Limits of the evidence", "byte")

    def test_limits_line_endings(self):
        text = self.tex.read_bytes()
        self.tex.write_bytes(text.replace(b"The sample covers", b"\rThe sample covers"))
        self.run_guard("Limits of the evidence")

    def test_style_patterns(self):
        original = self.tex.read_text()
        for phrase in ("We measured", "OUR results", "Delve", "underscores", "pivotal", "groundbreaking",
                       "it is worth noting", "to the best of our knowledge", "unfortunately", "fails to surpass",
                       "further validation\nis needed", "would require contemporaneous",
                       "without a weekly tuning criterion", "unadjusted for multiple", "---", "—", r"\textemdash"):
            with self.subTest(phrase=phrase):
                self.tex.write_text(original.replace(r"\end{abstract}", phrase + "\n" + r"\end{abstract}"))
                self.run_guard("Style:", "report.tex:")

    def test_reviewed_claims_cannot_recur(self):
        original = self.tex.read_text()
        for marker, phrase in [
            (r"\section{Background and Related Work}", "Prompt controls expose label copying."),
            (r"\end{document}", "Setup times date the digest observations."),
            (r"\end{document}", "Setup times date the\ndigest observations."),
        ]:
            with self.subTest(phrase=phrase):
                self.tex.write_text(original.replace(marker, phrase + "\n" + marker))
                self.run_guard("Style:", "report.tex:")

    def test_ratio_and_observed_label(self):
        original = self.tex.read_text()
        for before, after, section in [
            ("ratio " + r"\(q/R=0.0125\)", "ratio " + r"\(q/R=0.125\)", "Abstract"),
            (r"produced \(-56\)~bp on 103", r"produced \(+56\)~bp on 103", "Introduction"),
            (r"changing to the new label, \(-56\)", r"changing to the new label, \(+56\)", "Discussion"),
        ]:
            with self.subTest(section=section):
                self.tex.write_text(original)
                self.change(before, after)
                self.run_guard(section, "expected", "actual")

    def test_section_sd(self):
        self.change(r"\end{abstract}", "Forecasts vary. " * 100 + r"\end{abstract}")
        self.run_guard("Abstract", "SD >= 8")

    def test_styles_in_referenced_tables(self):
        path = self.directory / "exhibits/H1_execution_coverage.tex"
        self.change(r"\endgroup", r"Unfortunately.\endgroup", path)
        self.run_guard("Style:", "H1_execution_coverage.tex:")

    def test_bibliography_exemption(self):
        self.change(r"\end{thebibliography}", "Our work---a title.\n" + r"\end{thebibliography}")
        self.run_guard()


if __name__ == "__main__":
    unittest.main()
