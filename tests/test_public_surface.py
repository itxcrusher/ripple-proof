import csv
import importlib.util
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PublicSurfaceTruthTests(unittest.TestCase):
    def test_manual_matches_current_operator_boundaries(self):
        manual = (ROOT / "docs/operating.md").read_text(encoding="utf-8")

        self.assertIn("ripple-proof doctor", manual)
        self.assertIn("strict deterministic parser by default", manual)
        self.assertIn("explicitly supplies `--generator llm`", manual)
        self.assertIn("integrity and internal consistency", manual)
        self.assertIn("does not establish", manual)
        self.assertIn("Fresh verification is a separate live step", manual)
        self.assertIn("Retry the exact same approved publish command", manual)
        self.assertIn("Retry the exact same approved command", manual)
        self.assertIn("five repository candidates", manual)
        self.assertIn("all four selected dbt validation roots", manual)
        self.assertIn("refusal when the destination column already exists", manual)
        self.assertIn("vulnerability auditing", manual)
        self.assertNotIn("default `auto`", manual)
        self.assertNotIn("--write-back", manual)
        self.assertNotIn("complete captured proof chain", manual)

    def test_env_example_cannot_implicitly_enable_llm(self):
        example = (ROOT / ".env.example").read_text(encoding="utf-8")

        self.assertIn("Planning always defaults to the strict", example)
        self.assertIn("only when you explicitly run RippleProof with --generator llm", example)
        self.assertNotIn("--generator auto", example)


class PublishedReachTests(unittest.TestCase):
    """The page and the README must state what the recorded measurement says."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "measure_reach", ROOT / "scripts/measure_reach.py"
        )
        reach = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reach)
        models = reach.read_csv("models.csv")
        cls.repositories = len(reach.read_csv("repositories.csv"))
        cls.totals = reach.totals(models)
        cls.unread = {
            row["path"] for row in models
            if int(row["not_compared"] or 0) and "1" in (row["reads_model"], row["reads_source"])
        }
        cls.structural = sum(
            row["main_refusal"].startswith("join") and row["repaired"] == "0"
            and "1" in (row["reads_model"], row["reads_source"])
            for row in models
        )
        cls.before = reach.read_csv("hackathon-version.csv")
        cls.page = (ROOT / "index.html").read_text(encoding="utf-8")
        cls.readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_page_and_readme_state_the_recorded_numbers(self):
        everything, outside = self.totals["all"], self.totals["raw_outside_tests"]
        compared = everything["repairs"] - everything["not_compared"]
        share = round(100 * everything["models_repaired"] / everything["models"])
        for text in (
            f"<b>{self.repositories}</b><span>public repositories, {everything['models']:,} models",
            f"{everything['models_repaired']}</b><span>models with at least one repair, {share}%",
            f"{outside['models_repaired']} of {outside['models']}</b>",
            f"{everything['wrong']}</b><span>wrong in the {compared:,} repairs",
            f"in {self.structural} of the models it left alone",
        ):
            self.assertIn(text, self.page)
        for text in (
            f"measured on {self.repositories} public dbt projects",
            f"| {everything['models']:,} | {everything['models_repaired']} ({share}%) |",
            f"| {self.totals['raw']['models']} | {self.totals['raw']['models_repaired']} (",
            f"| {outside['models']} | {outside['models_repaired']} (",
            f"It wrote {everything['repairs']:,} repairs.",
            f"in {compared:,} of them and agreed every time",
            f"the other {everything['not_compared']}, in five models",
            f"in {self.structural} models",
        ):
            self.assertIn(text, self.readme)
        self.assertEqual(everything["wrong"], 0)
        self.assertEqual(len(self.unread), 5)

    def test_the_wrong_repairs_of_the_hackathon_version_are_stated(self):
        flagged = len(self.before)
        wrong = sum(row["read_by_hand"] == "wrong" for row in self.before)
        for text in (self.page, self.readme):
            self.assertIn(f"flagged {flagged} of ", text)
            self.assertIn(f", {wrong} of them would have" if text is self.page else f", {wrong} would have", text)
            self.assertIn(f"refuses all {flagged}", text)


if __name__ == "__main__":
    unittest.main()
