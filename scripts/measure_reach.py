"""Measure what RippleProof repairs, refuses and gets wrong on public dbt projects.

For every model in the selected repositories, and for every column the model
reads, this asks the real planner to rename that column. Each repair is then
compared with an independent rewrite of the same model made by SQLGlot's parser.

    python scripts/measure_reach.py select    choose repositories, pin commits
    python scripts/measure_reach.py fetch     download the pinned model files
    python scripts/measure_reach.py measure   write evaluation/reach/models.csv
    python scripts/measure_reach.py report    print the totals

`select` starts a new sample. To repeat the published one, run the other three.
`select` and `fetch` need the GitHub CLI, signed in. `measure` needs `sqlglot`.
The `hackathon-*.csv` files come from the same `measure` on the source at tag
`v1.0.0-hackathon`. `hackathon-totals.csv` holds its counts. `hackathon-version.csv`
lists every repair it flagged, in models that read a model or a source and that
SQLGlot can read, with a reading of each case by hand.

The model files stay in the cache folder (REACH_CACHE, default .reach-cache)
because they belong to their authors: only names and counts are published.
"""

from __future__ import annotations

import collections
import csv
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "evaluation" / "reach"
CACHE = Path(os.environ.get("REACH_CACHE", ROOT / ".reach-cache"))

TOPICS = ("dbt", "dbt-core", "dbt-packages", "dbt-project", "analytics-engineering")
MINIMUM_STARS = 80
MINIMUM_MODELS = 10
NEW_NAME = "zz_new"

# A folder with one of these words holds test or demonstration models.
TEST_FOLDER = re.compile(
    r"test|example|fixture|eval|demo|sample|jaffle|sandbox|playground|mock|spec", re.I
)
JINJA_CODE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
# Words a parser would tell apart from columns, for the models it cannot read.
NOT_COLUMNS = {"null", "case", "true", "false", "current_date", "current_timestamp"}
REPOSITORY_FIELDS = ("repository", "stars", "commit", "models")
MODEL_FIELDS = (
    "repository", "path", "reads_model", "reads_source", "test_folder",
    "read_by_sqlglot", "columns", "repaired", "wrong", "not_compared", "main_refusal",
)
# First match wins. The key is a fragment of the planner's own reason.
REFUSALS = (
    ("joins, CTEs", "join, CTE or set operation"),
    ("nested or multi-query", "nested query"),
    ("contains `*`", "select star"),
    ("multiple FROM", "several relations"),
    ("multiple relation qualifiers", "several relations"),
    ("not a single SELECT", "not a single SELECT"),
    ("inside a Jinja", "column named inside Jinja"),
    ("other than a column", "name used for something else"),
    ("already in use", "new name already in use"),
    ("dialects read differently", "text that dialects read differently"),
    ("belongs to the model's", "relation used as a value or field"),
    ("could not be read", "unreadable SQL"),
    ("single unambiguous identifier", "output needs a hand-written alias"),
)


def github(*arguments: str, body: str | None = None) -> str:
    result = subprocess.run(
        ["gh", "api", *arguments], input=body, capture_output=True, text=True,
        encoding="utf-8", timeout=120, check=False,
    )
    # A GraphQL reply can hold usable data next to an error, so keep stdout.
    if result.returncode and not result.stdout.startswith('{"data"'):
        raise RuntimeError(f"gh api {arguments[0]}: {result.stderr.strip()[:200]}")
    return result.stdout


def read_csv(name: str) -> list[dict[str, str]]:
    with (RESULTS / name).open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(name: str, fields: tuple[str, ...], rows: list[dict]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with (RESULTS / name).open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fields, lineterminator="\n", restval="")
        writer.writeheader()
        writer.writerows(rows)


def is_model(path: str) -> bool:
    return bool(
        path.endswith(".sql")
        and re.search(r"(^|/)models/", path)
        and not re.search(r"(^|/)(dbt_packages|dbt_modules|target)/", path)
    )


def select() -> None:
    """Keep every public dbt repository above the star and model minimums."""
    found: dict[str, dict] = {}
    for topic in TOPICS:
        pages = github(
            "--paginate", "-X", "GET", "search/repositories",
            "-f", f"q=topic:{topic} fork:false stars:>={MINIMUM_STARS}",
            "-f", "sort=stars", "-f", "per_page=100",
            "--jq", ".items[] | [.full_name, .stargazers_count, .default_branch] | @json",
        )
        for line in pages.splitlines():
            name, stars, branch = json.loads(line)
            if name != "itxcrusher/ripple-proof":
                found[name] = {"repository": name, "stars": stars, "branch": branch}

    def inspect(entry: dict) -> tuple[dict, list[str]]:
        name = entry["repository"]
        entry["commit"] = github(
            f"repos/{name}/commits/{entry['branch']}", "--jq", ".sha"
        ).strip()
        tree = json.loads(github(f"repos/{name}/git/trees/{entry['commit']}?recursive=1"))
        if tree.get("truncated"):
            print(f"  {name}: GitHub returned a partial file list")
        paths = [item["path"] for item in tree["tree"] if item["type"] == "blob"]
        if not any(path.endswith("dbt_project.yml") for path in paths):
            return entry, []
        return entry, [path for path in paths if is_model(path)]

    with ThreadPoolExecutor(10) as pool:
        inspected = list(pool.map(inspect, found.values()))
    kept = [(entry, paths) for entry, paths in inspected if len(paths) >= MINIMUM_MODELS]
    kept.sort(key=lambda item: (-item[0]["stars"], item[0]["repository"].lower()))
    write_csv("repositories.csv", REPOSITORY_FIELDS, [
        {key: {**entry, "models": len(paths)}[key] for key in REPOSITORY_FIELDS}
        for entry, paths in kept
    ])
    write_csv("models.csv", MODEL_FIELDS, [
        {"repository": entry["repository"], "path": path}
        for entry, paths in kept for path in paths
    ])
    print(f"{len(found)} candidates, {len(kept)} kept, {sum(len(p) for _, p in kept)} models")


def cached(repository: str, path: str) -> Path:
    return CACHE / (hashlib.sha1(f"{repository}|{path}".encode()).hexdigest() + ".sql")


def fetch() -> None:
    commits = {row["repository"]: row["commit"] for row in read_csv("repositories.csv")}
    CACHE.mkdir(parents=True, exist_ok=True)
    missing = collections.defaultdict(list)
    for row in read_csv("models.csv"):
        if not cached(row["repository"], row["path"]).exists():
            missing[row["repository"]].append(row["path"])
    batches = [
        (name, paths[start : start + 60])
        for name, paths in missing.items() for start in range(0, len(paths), 60)
    ]

    def download(batch: tuple[str, list[str]]) -> None:
        name, paths = batch
        owner, repository = name.split("/")
        files = " ".join(
            f"f{index}:object(expression:{json.dumps(f'{commits[name]}:{path}')})"
            "{...on Blob{text}}"
            for index, path in enumerate(paths)
        )
        query = (
            f"query{{repository(owner:{json.dumps(owner)},name:{json.dumps(repository)})"
            f"{{{files}}}}}"
        )
        reply = json.loads(github("graphql", "--input", "-", body=json.dumps({"query": query})))
        for index, path in enumerate(paths):
            blob = reply["data"]["repository"].get(f"f{index}")
            if blob and blob.get("text") is not None:
                text = blob["text"].replace("\r\n", "\n")
                cached(name, path).write_text(text, encoding="utf-8", newline="")

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(download, batches))
    absent = [
        row for row in read_csv("models.csv")
        if not cached(row["repository"], row["path"]).exists()
    ]
    print(f"{len(batches)} requests, {len(absent)} files not available")


def without_jinja(sql: str) -> str:
    """Replace each Jinja value with a name so that a SQL parser can read the model."""
    sql = re.sub(r"\{#.*?#\}", " ", sql, flags=re.S)
    sql = re.sub(r"\{\{\s*-?\s*config\s*\(.*?\)\s*-?\s*\}\}", " ", sql, flags=re.S)
    counter = iter(range(1, 100_000))
    sql = re.sub(r"\{\{.*?\}\}", lambda _: f" jinja_{next(counter)} ", sql, flags=re.S)
    return re.sub(r"\{%.*?%\}", " ", sql, flags=re.S)


def parse(sql: str):
    import sqlglot

    for dialect in ("postgres", "duckdb", "snowflake", "bigquery", "tsql", "databricks"):
        try:
            tree = sqlglot.parse_one(without_jinja(sql), read=dialect)
        except Exception:  # noqa: BLE001 - any parser failure means "try the next dialect"
            continue
        if isinstance(tree, sqlglot.exp.Select):
            return tree, dialect
    return None, None


def correct_rewrite(tree, column: str, dialect: str) -> str:
    """Rename every reference to the column and keep every output name."""
    from sqlglot import exp

    tree = tree.copy()
    for item in list(tree.expressions):
        if isinstance(item, exp.Column) and item.name.casefold() == column:
            quoted = item.this.args.get("quoted")
            item.replace(exp.alias_(item.copy(), item.name, quoted=quoted))
    for reference in tree.find_all(exp.Column):
        if reference.name.casefold() == column:
            reference.this.set("this", NEW_NAME)
    return tree.sql(dialect=dialect, comments=False).casefold()


def output_name(item) -> str:
    """The name lineage reports, also where a macro after a column looks like its alias."""
    from sqlglot import exp

    if item.alias.startswith("jinja_") and isinstance(item.this, exp.Column):
        return item.this.name
    return item.alias_or_name


def named_in_macro(sql: str, column: str) -> bool:
    """A macro argument that still holds the old name after the rename."""
    word = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", re.I)
    return any(
        word.search(code) and not re.search(r"\b(config|source|ref)\s*\(", code)
        for code in JINJA_CODE.findall(sql)
    )


def loses_its_name(sql: str, proposed: str, column: str) -> bool:
    """A select item that was only the column and has no alias after the rename.

    SQLGlot reads a macro after a column as its alias, and it cannot read some
    models at all. This looks at the text alone, so it covers both.
    """
    before_macro = re.compile(rf"(?<![\w$]){re.escape(column)}\"?[ \t]*\{{\{{", re.I)
    if before_macro.search(sql):
        return True
    alone = re.compile(rf",?\s*(?:[\w\"]+\.)*\"?{NEW_NAME}\"?\s*,?")
    depth = 0
    previous = ""
    for line in proposed.splitlines():
        text = re.sub(r"--.*|\{%.*?%\}", "", line).strip()
        if depth == 0 and re.match(r"from\b", text, re.I):
            break
        starts_item = text.startswith(",") or previous.endswith(",") or (
            re.fullmatch(r"select(\s+distinct)?", previous, re.I) is not None
        )
        if depth == 0 and starts_item and alone.fullmatch(text):
            return True
        depth = max(0, depth + text.count("(") - text.count(")"))
        previous = text or previous
    return False


def measure_model(row: dict[str, str]) -> dict:
    import logging

    from sqlglot import exp, parse_one

    from lineage_agent import bundling

    logging.disable(logging.CRITICAL)
    # The planner reads the same model once per column. Reading it once is enough.
    reader = (
        "_positioned_tokens" if hasattr(bundling, "_positioned_tokens")
        else "_sql_structure_tokens"
    )
    if not hasattr(getattr(bundling, reader), "cache_info"):
        setattr(bundling, reader, functools.lru_cache(4)(getattr(bundling, reader)))
    source = cached(row["repository"], row["path"])
    result = {
        "repository": row["repository"], "path": row["path"],
        "test_folder": int(bool(TEST_FOLDER.search(row["path"].rpartition("/")[0]))),
        "read_by_sqlglot": 0, "columns": 0, "repaired": 0, "wrong": 0, "not_compared": 0,
    }
    if not source.exists():
        return {**result, "main_refusal": "file not available"}
    sql = source.read_text(encoding="utf-8")
    jinja = " ".join(JINJA_CODE.findall(sql))
    result["reads_model"] = int(bool(re.search(r"\bref\s*\(", jinja)))
    result["reads_source"] = int(bool(re.search(r"\bsource\s*\(", jinja)))

    tree, dialect = parse(sql)
    if tree is None:
        # No tree to read columns from, so try every name in the file. They are not
        # all columns, so they stay out of the count of columns tried.
        try:
            tokens = bundling._sql_structure_tokens(sql)
        except ValueError:
            return {**result, "main_refusal": "unreadable SQL"}
        names = {value for kind, value in tokens if kind == "identifier"} - NOT_COLUMNS
    else:
        names = {column.name.casefold() for column in tree.find_all(exp.Column)}
    names = {name for name in names if name.strip("*") and not name.startswith("jinja_")}
    result["read_by_sqlglot"] = int(tree is not None)
    result["columns"] = len(names) if tree else 0

    refusals: collections.Counter[str] = collections.Counter()
    with tempfile.TemporaryDirectory() as directory:
        model = Path(directory) / "models" / "model.sql"
        model.parent.mkdir()
        model.write_text(sql, encoding="utf-8", newline="")
        for name in sorted(names):
            derived = [
                output_name(item) for item in (tree.expressions if tree else ())
                if any(c.name.casefold() == name for c in item.find_all(exp.Column))
            ]
            asset = {
                "urn": "urn:model", "name": "model", "type": "DATASET",
                "platform": "dbt", "evidence": "column", "columns": derived,
            }
            try:
                patches, unresolved = bundling.plan_model_patches(
                    directory, [asset], name, NEW_NAME
                )
            except (RuntimeError, ValueError) as error:
                refusals[f"error: {error}"[:60]] += 1
                continue
            if not patches:
                reason = unresolved[0].reason
                refusals[next((label for key, label in REFUSALS if key in reason), reason)] += 1
                continue
            result["repaired"] += 1
            proposed = patches[0].proposed_sql
            same = True
            if tree is None:
                result["not_compared"] += 1
            else:
                try:
                    same = parse_one(without_jinja(proposed), read=dialect).sql(
                        dialect=dialect, comments=False
                    ).casefold() == correct_rewrite(tree, name, dialect)
                except Exception:  # noqa: BLE001 - a repair that no longer parses is wrong
                    same = False
            if (
                not same
                or named_in_macro(sql, name)
                or loses_its_name(sql, proposed, name)
            ):
                result["wrong"] += 1
                print(f"  wrong: {row['repository']} {row['path']} {name}", flush=True)
    if refusals:
        result["main_refusal"] = refusals.most_common(1)[0][0]
    return result


def measure() -> None:
    from multiprocessing import Pool

    with Pool(min(5, os.cpu_count() or 1)) as pool:
        rows = pool.map(measure_model, read_csv("models.csv"), chunksize=10)
    write_csv("models.csv", MODEL_FIELDS, rows)
    report()


def totals(rows: list[dict[str, str]]) -> dict[str, dict[str, int]]:
    """The published numbers. The page and the README are tested against these."""
    reading = [r for r in rows if "1" in (r["reads_model"], r["reads_source"])]
    raw = [r for r in reading if r["reads_source"] == "1"]
    groups = {
        "all": reading,
        "outside_tests": [r for r in reading if r["test_folder"] == "0"],
        "raw": raw,
        "raw_outside_tests": [r for r in raw if r["test_folder"] == "0"],
    }
    return {
        name: {
            "models": len(group),
            "models_repaired": sum(int(r["repaired"]) > 0 for r in group),
            "repositories_repaired": len(
                {r["repository"] for r in group if int(r["repaired"]) > 0}
            ),
            "unread": sum(r["read_by_sqlglot"] == "0" for r in group),
            "columns": sum(int(r["columns"]) for r in group),
            "repairs": sum(int(r["repaired"]) for r in group),
            "wrong": sum(int(r["wrong"]) for r in group),
            "not_compared": sum(int(r["not_compared"]) for r in group),
            "repositories": len({r["repository"] for r in group}),
        }
        for name, group in groups.items()
    }


def report() -> None:
    rows = read_csv("models.csv")
    print(f"{len(read_csv('repositories.csv'))} repositories, {len(rows)} model files")
    for name, numbers in totals(rows).items():
        print(name, json.dumps(numbers))
    refused = collections.Counter(
        r["main_refusal"] for r in rows
        if "1" in (r["reads_model"], r["reads_source"]) and r["repaired"] == "0"
    )
    for reason, count in refused.most_common():
        print(f"{count:6} {reason or 'no named column, such as a bare select *'}")


if __name__ == "__main__":
    commands = {"select": select, "fetch": fetch, "measure": measure, "report": report}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    sys.path.insert(0, str(ROOT / "src"))
    commands[sys.argv[1]]()
