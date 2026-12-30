import html
import importlib.util
import json
import re
import shlex
import unittest
from pathlib import Path

from lineage_agent import __version__
from lineage_agent.main import _arguments, parse_rename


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
        cls.reach = reach = importlib.util.module_from_spec(spec)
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
        everything, outside = self.totals["all"], self.totals["outside_tests"]
        raw = self.totals["raw_outside_tests"]
        in_tests = {key: everything[key] - outside[key] for key in ("models", "models_repaired")}
        compared, compared_outside = (
            group["repairs"] - group["not_compared"] for group in (everything, outside)
        )
        without_repair = self.repositories - everything["repositories_repaired"]

        def share(part, whole):
            return f"{round(100 * part / whole)}%"

        def row(group):
            repaired = group["models_repaired"]
            return f"| {group['models']:,} | {repaired} ({share(repaired, group['models'])}) |"

        for text in (
            f"<b>{self.repositories}</b><span>public repositories, {everything['models']:,} models",
            f"measured on {self.repositories} public dbt projects",
            f">{outside['models_repaired']} of {outside['models']}</b><span>models with at least",
            f">{without_repair}</b><span>of the {self.repositories} projects got no repair",
            f">{everything['wrong']}</b><span>wrong in the {compared:,} repairs",
            f"{everything['models_repaired']} of the {everything['models']:,} models got at least one "
            f"repair ({share(everything['models_repaired'], everything['models'])})",
            f"in {self.structural} of the models it left alone",
            f"at least {self.reach.MINIMUM_STARS} stars and at least {self.reach.MINIMUM_MODELS} models",
        ):
            self.assertIn(text, self.page)
        for text in (
            f"measured on {self.repositories} public dbt projects",
            f"| Outside test and example folders {row(outside)}",
            f"| Outside those folders, reading a raw table {row(raw)}",
            f"| In test and example folders {row(in_tests)}",
            f"| All {row(everything)}",
            f"it repaired {compared:,} of {everything['columns']:,} "
            f"({share(compared, everything['columns'])}), and {compared_outside} of "
            f"{outside['columns']:,} ({share(compared_outside, outside['columns'])}) outside",
            f"In {without_repair} of the {self.repositories} projects it repaired nothing",
            f"in those {compared:,} and agreed every time",
            f"{everything['not_compared']} repairs in five models",
            f"in {self.structural} models",
            f"at least {self.reach.MINIMUM_STARS} stars and at least {self.reach.MINIMUM_MODELS} models",
        ):
            self.assertIn(text, self.readme)
        self.assertEqual(everything["wrong"], 0)
        self.assertEqual(len(self.unread), 5)
        self.assertEqual(len(self.reach.TOPICS), 5)

    def test_the_wrong_repairs_of_the_hackathon_version_are_stated(self):
        flagged = len(self.before)
        wrong = sum(row["read_by_hand"] == "wrong" for row in self.before)
        for text, would in ((self.page, "of them would"), (self.readme, "would")):
            self.assertIn(f"flagged {flagged} of ", text)
            self.assertIn(f", {wrong} {would} have broken the model", text)
            self.assertIn(f"and {flagged - wrong} were right", text)
            self.assertIn(f"refuses all {flagged}", text)


class PublishedCommandTests(unittest.TestCase):
    """The commands a visitor copies must be accepted by the tool itself."""

    def test_plan_accepts_the_published_arguments(self):
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        copied = html.unescape(re.search(r'data-copy="(pip install[^"]*)"', page).group(1))
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        blocks = [
            block for block in re.findall(r"```bash\n(.*?)```", readme, re.S)
            if "ripple-proof plan" in block
        ]
        self.assertEqual(len(blocks), 1)
        for text in (copied, blocks[0]):
            commands = text.replace("\\\n", " ").splitlines()
            plan = next(line for line in commands if line.startswith("ripple-proof plan"))
            arguments = _arguments(shlex.split(plan)[2:])
            rename = parse_rename(arguments.instruction)
            self.assertEqual((rename.old_column, rename.new_column), ("user_id", "customer_id"))
            self.assertTrue(arguments.target_repo and arguments.bundle_dir)
            self.assertIn(f"ripple-proof@v{__version__}\"", text)

    def test_the_case_counts_match_the_corpus(self):
        cases = json.loads((ROOT / "evaluation/corpus.json").read_text(encoding="utf-8"))["cases"]
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        table = readme.split("| Case | Decision |")[1].split("\n\n")[0]
        self.assertEqual(table.count("| refuse |"), 8)
        self.assertEqual(table.count("\n| ") - 1, len(cases))
        self.assertIn(f"A checked corpus of {len(cases)} cases", readme)
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn(f"{len(cases)}/{len(cases)}</b>", page)


if __name__ == "__main__":
    unittest.main()
