# RippleProof

**Rename a PostgreSQL column and get the dbt repairs as pull requests, with a refusal wherever the evidence is not enough.**

[![tests](https://github.com/itxcrusher/ripple-proof/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/itxcrusher/ripple-proof/actions/workflows/tests.yml)

**See it: <https://itxcrusher.github.io/ripple-proof/>**

RippleProof is a command-line tool. Give it a table and a rename. It reads column-level lineage and owners from DataHub through the DataHub MCP server, finds the dbt models that use the column, and writes the SQL and contract changes across repositories. It can build the changed projects in isolated copies and open review-only pull requests. It never merges, and it never touches the source database.

This is a finished portfolio project, built for a hackathon in July and August 2026. It is not maintained. It received an Honourable Mention at [Build with DataHub: The Agent Hackathon](https://datahub.devpost.com/project-gallery).

## How far it reaches on real projects

On real projects it leaves most of the repairs to you. In December 2026 it was measured on 43 public dbt projects: every public GitHub repository, forks aside, with one of five dbt-related topics, at least 80 stars and at least 10 models. For each model that reads another model or a source, RippleProof was asked to rename every column the model uses, one at a time.

| Models that read another model or a source | Models | With at least one repair |
| --- | --- | --- |
| Outside test and example folders | 839 | 97 (12%) |
| Outside those folders, reading a raw table | 88 | 17 (19%) |
| In test and example folders | 855 | 220 (26%) |
| All | 1,694 | 317 (19%) |

Counted by column, it repaired 1,312 of 12,507 (10%), and 352 of 8,493 (4%) outside test and example folders. That count leaves out 243 models that a separate SQL parser, SQLGlot, could not read as one SELECT. RippleProof refused all but five of them. In 21 of the 43 projects it repaired nothing.

No wrong repair was found. SQLGlot made the same rename in those 1,312 and agreed every time. The 37 repairs in the five models it could not read were read by hand and are right.

The main reason for a refusal is a join, a CTE or a set operation, in 983 models. That includes the staging model that dbt recommends, which starts with a CTE. On most projects RippleProof gives you the list of what a rename touches and a few of the repairs. The rest is yours to write.

The result for every model is in [`evaluation/reach`](evaluation/reach), with each repository pinned to a commit. To repeat it (needs the GitHub CLI, signed in):

```bash
python -m pip install sqlglot
python scripts/measure_reach.py fetch
python scripts/measure_reach.py measure
```

**Limits of the measurement.** It covers the SQL repair, not the lineage: the planner was told which outputs use the column, where a live run would ask DataHub. It used the default mode, which keeps the output names of a repaired model. The repairs were compared as SQL and not built. Repositories with a dbt topic are not a random sample of dbt projects.

**A use it cannot see.** A macro can name a column in its own file. RippleProof reads the model and not the macros it calls, so it does not notice that use.

## Correction, December 2026

The version submitted to the hackathon said that it refuses what it cannot prove. The same measurement flagged 14 of its 1,332 compared repairs. Read by hand, 11 would have broken the model or renamed an output, and 3 were right. Another 134 repairs could not be compared. The flagged ones are listed in [`evaluation/reach/hackathon-version.csv`](evaluation/reach/hackathon-version.csv).

| The old name was also | For example | What it wrote |
| --- | --- | --- |
| A type | `date::date`, renaming `date` to `order_date` | `order_date::order_date` |
| A macro argument | `{{ truncate('visit_class', 50) }}` | the macro kept the old name |
| The name of another output | `cast(loaded_at as date) as shipped_on` | the output was renamed too |
| A field name beside `select *` | `select *, struct(amount as amount)` | the field was renamed too |

The final version refuses all 14. It accepts a name only where a column can stand, and refuses the model otherwise.

## What it repairs and what it refuses

A checked corpus of 14 cases runs with the test suite: six it repairs or protects, and eight it refuses. Run it with `ripple-proof evaluate --corpus evaluation/corpus.json`.

| Case | Decision |
| --- | --- |
| Direct downstream model, confirmed column evidence | repair |
| Quoted identifiers, with inert text left untouched | repair |
| Declared dbt contract propagation | repair |
| DataHub asset resolved through a dbt manifest alias | repair |
| Code and contracts across two repositories | repair |
| Transitive consumer behind a stable contract | protected, no change needed |
| One asset mapped to several dbt models | refuse |
| Complex projection where the output alias cannot be proven | refuse |
| Duplicate destination column in a dbt contract | refuse |
| Model that names the column only in text or comments | refuse |
| Dashboard reached without column evidence | refuse |
| Consumer type it does not support | refuse |
| Preserve mode without hop distance | refuse |
| No model found for a confirmed asset | refuse |

A refusal is recorded in the campaign's manifest with its reason. It also re-reads DataHub before anything leaves the machine, past the lineage cache, and stops when the graph has changed since the plan.

## A complete run

One campaign renames `analytics.orders.user_id` to `customer_id` across five sample dbt projects made for the hackathon. RippleProof wrote eight files in four repositories, four SQL repairs and four contract updates, and all four projects built in isolated DuckDB copies. One asset matched two candidate models, so it stopped until a person chose. A Looker dashboard was reachable with no proof that it used the column, so it went to manual review.

The four pull requests are open as evidence and will not be merged: [analytics #6](https://github.com/itxcrusher/ripple-proof-dbt-analytics/pull/6), [finance #6](https://github.com/itxcrusher/ripple-proof-dbt-finance/pull/6), [growth #5](https://github.com/itxcrusher/ripple-proof-dbt-growth/pull/5), [operations #5](https://github.com/itxcrusher/ripple-proof-dbt-operations/pull/5). [Every captured run](https://itxcrusher.github.io/ripple-proof/examples/) can be read end to end, including one whose dbt build fails.

To check the captured evidence yourself with Python 3.11 and nothing else (no install, account or network call):

```bash
git clone https://github.com/itxcrusher/ripple-proof.git
cd ripple-proof
PYTHONPATH=src python -S -m lineage_agent.cli demo
```

In PowerShell, set `$env:PYTHONPATH = 'src'` first and leave the prefix out. Expect `CAMPAIGN AUDIT: PASSED`, 11 of 11 checks. This checks the integrity and internal consistency of the captured evidence. It does not establish that DataHub or GitHub are reachable, or that they still hold the same state.

## Run it on your own project

You need Python 3.11, a running DataHub with column-level lineage for the table, and a dbt project on disk.

```bash
python -m pip install "ripple-proof[live] @ git+https://github.com/itxcrusher/ripple-proof@v1.0.0"

export DATAHUB_GMS_URL="http://localhost:8080"
export DATAHUB_GMS_TOKEN="your DataHub token"

ripple-proof doctor
ripple-proof plan \
  --asset-urn "urn:li:dataset:(urn:li:dataPlatform:postgres,analytics.orders,PROD)" \
  --instruction "rename user_id to customer_id" \
  --target-repo ../your-dbt-project \
  --bundle-dir ../ripple-proof-review
```

`plan` writes the migration, the repaired models, their diffs and a report to a new folder, `../ripple-proof-review`. It changes nothing in your repositories. [`docs/operating.md`](docs/operating.md) has the setup, the validation options, pull-request delivery and the DataHub decision record.

## What went upstream

- [`acryldata/mcp-server-datahub#190`](https://github.com/acryldata/mcp-server-datahub/pull/190), merged in October 2026 and released in 0.8.0: an agent can read lineage past DataHub's search cache. RippleProof needed this, because a cached read had returned an edge that no longer existed.
- [`datahub-project/datahub-skills#125`](https://github.com/datahub-project/datahub-skills/pull/125), open.

## License

[Apache 2.0](LICENSE)
