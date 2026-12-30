"""Build reviewable migration bundles without modifying downstream projects."""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DATASET_URN_RE = re.compile(
    r"^urn:li:dataset:\(urn:li:dataPlatform:([^,]+),(.+),([^)]+)\)$"
)
IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?")
JINJA_CODE_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
STAR_MACRO_RE = re.compile(
    r"\b(?:star|get_(?:filtered_)?columns_in_(?:relation|query))\s*\("
)
JINJA_CALL_RE = re.compile(r"\{\{-?\s*(config|ref|source)\s*\(")
DATE_FUNCTION_RE = re.compile(r"date|time|trunc|last_day|next_day")
DATE_PARTS = frozenset(
    "year quarter month week day hour minute second millisecond microsecond "
    "isoyear isoweek weekday dayofweek dayofyear epoch date time".split()
)
# A word that can stand directly before, or directly after, a column reference.
# A name in any other position is an alias, a type, a relation, or a date part.
WORDS_BEFORE_A_COLUMN = frozenset(
    "select distinct all where and or not on by when then else case in like ilike "
    "rlike regexp between having qualify from for div mod".split()
)
WORDS_AFTER_A_COLUMN = frozenset(
    "from as where and or is not in like ilike rlike regexp between when then else "
    "end group order having qualify window limit offset fetch asc desc nulls ignore "
    "respect rows range groups at for collate div mod".split()
)
DOLLAR_QUOTE_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
IGNORED_MODEL_DIRECTORIES = {"dbt_packages", "logs", "target", ".git"}


@dataclass(frozen=True)
class ModelPatch:
    asset_urn: str
    asset_name: str
    source_path: Path
    relative_path: Path
    replacement_count: int
    preserved_output_aliases: int
    remaining_executable_old_identifiers: int
    original_sql: str
    proposed_sql: str
    unified_diff: str
    original_sha256: str
    proposed_sha256: str
    repository: str = ""
    discovery: str = "filename"


@dataclass(frozen=True)
class UnresolvedAsset:
    asset_urn: str
    asset_name: str
    reason: str


def _sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _consume_quoted(sql: str, start: int, quote: str) -> int:
    index = start + 1
    while index < len(sql):
        if sql[index] != quote:
            index += 1
            continue
        if index + 1 < len(sql) and sql[index + 1] == quote:
            index += 2
            continue
        return index + 1
    raise ValueError(f"Unterminated {quote} quote in downstream SQL")


def _consume_until(sql: str, start: int, closing: str, label: str) -> int:
    end = sql.find(closing, start)
    if end == -1:
        raise ValueError(f"Unterminated {label} in downstream SQL")
    return end + len(closing)


def replace_sql_identifier(sql: str, old: str, new: str) -> tuple[str, int]:
    """Replace executable SQL identifiers while preserving inert text.

    String literals, SQL comments, dollar-quoted bodies, and dbt/Jinja blocks are
    copied byte-for-byte. PostgreSQL double-quoted identifiers are eligible.
    """
    output: list[str] = []
    index = 0
    replacements = 0
    old_folded = old.casefold()

    while index < len(sql):
        if sql.startswith("--", index):
            end = sql.find("\n", index)
            end = len(sql) if end == -1 else end
            output.append(sql[index:end])
            index = end
            continue

        if sql.startswith("/*", index):
            end = _consume_until(sql, index + 2, "*/", "block comment")
            output.append(sql[index:end])
            index = end
            continue

        jinja_closing = None
        if sql.startswith("{{", index):
            jinja_closing = "}}"
        elif sql.startswith("{%", index):
            jinja_closing = "%}"
        elif sql.startswith("{#", index):
            jinja_closing = "#}"
        if jinja_closing:
            end = _consume_until(sql, index + 2, jinja_closing, "Jinja block")
            output.append(sql[index:end])
            index = end
            continue

        if sql[index] == "'":
            end = _consume_quoted(sql, index, "'")
            output.append(sql[index:end])
            index = end
            continue

        if sql[index] == '"':
            end = _consume_quoted(sql, index, '"')
            quoted = sql[index + 1 : end - 1].replace('""', '"')
            if quoted.casefold() == old_folded:
                escaped = new.replace('"', '""')
                output.append(f'"{escaped}"')
                replacements += 1
            else:
                output.append(sql[index:end])
            index = end
            continue

        dollar_match = DOLLAR_QUOTE_RE.match(sql, index)
        if dollar_match:
            delimiter = dollar_match.group(0)
            end = _consume_until(
                sql,
                dollar_match.end(),
                delimiter,
                "dollar-quoted body",
            )
            output.append(sql[index:end])
            index = end
            continue

        identifier_match = IDENTIFIER_RE.match(sql, index)
        if identifier_match:
            identifier = identifier_match.group(0)
            if identifier.casefold() == old_folded:
                output.append(new)
                replacements += 1
            else:
                output.append(identifier)
            index = identifier_match.end()
            continue

        output.append(sql[index])
        index += 1

    return "".join(output), replacements


def _sql_structure_tokens(sql: str) -> tuple[tuple[str, str], ...]:
    """Return executable identifiers, structural punctuation, and value markers.

    This intentionally is not a SQL parser. It supplies a conservative preflight
    that can reject relation-scoped shapes before the lexical rewriter is used.
    """
    tokens: list[tuple[str, str]] = []
    index = 0
    while index < len(sql):
        if sql.startswith("--", index):
            end = sql.find("\n", index)
            index = len(sql) if end == -1 else end
            continue
        if sql.startswith("/*", index):
            index = _consume_until(sql, index + 2, "*/", "block comment")
            continue

        jinja_closing = None
        if sql.startswith("{{", index):
            jinja_closing = "}}"
        elif sql.startswith("{%", index):
            jinja_closing = "%}"
        elif sql.startswith("{#", index):
            jinja_closing = "#}"
        if jinja_closing:
            index = _consume_until(sql, index + 2, jinja_closing, "Jinja block")
            if jinja_closing == "}}":
                tokens.append(("value", "jinja"))
            continue

        if sql[index] == "'":
            index = _consume_quoted(sql, index, "'")
            tokens.append(("value", "string"))
            continue
        if sql[index] == '"':
            end = _consume_quoted(sql, index, '"')
            identifier = sql[index + 1 : end - 1].replace('""', '"')
            tokens.append(("identifier", identifier.casefold()))
            index = end
            continue

        dollar_match = DOLLAR_QUOTE_RE.match(sql, index)
        if dollar_match:
            delimiter = dollar_match.group(0)
            index = _consume_until(
                sql,
                dollar_match.end(),
                delimiter,
                "dollar-quoted body",
            )
            tokens.append(("value", "string"))
            continue

        number_match = NUMBER_RE.match(sql, index)
        if number_match:
            tokens.append(("value", "number"))
            index = number_match.end()
            continue

        identifier_match = IDENTIFIER_RE.match(sql, index)
        if identifier_match:
            tokens.append(("identifier", identifier_match.group(0).casefold()))
            index = identifier_match.end()
            continue
        if sql[index : index + 2] in {"::", "=>"}:
            tokens.append(("punctuation", sql[index : index + 2]))
            index += 2
            continue
        if sql[index] in ".,()*":
            tokens.append(("punctuation", sql[index]))
        elif not sql[index].isspace() and sql[index] not in ";`":
            tokens.append(("operator", sql[index]))
        index += 1
    return tuple(tokens)


def _projects_star(sql: str, tokens: tuple[tuple[str, str], ...]) -> bool:
    """Report a `*` projection, but not `count(*)` or a multiplication.

    A multiplication has an operand on both sides, so a `*` that starts a select
    item, follows a dot, or ends a select item is a projection. The last case
    covers `select distinct on (id) *`.
    """
    if any(STAR_MACRO_RE.search(code) for code in JINJA_CODE_RE.findall(sql)):
        return True
    starts = {
        ("identifier", "select"),
        ("identifier", "distinct"),
        ("identifier", "all"),
        ("punctuation", ","),
        ("punctuation", "."),
    }
    ends = {("punctuation", ","), ("identifier", "from"), None}
    padded = (None, *tokens, None)
    return any(
        token == ("punctuation", "*") and (before in starts or after in ends)
        for before, token, after in zip(padded, padded[1:], padded[2:])
    )


def _name_uses(tokens: tuple[tuple[str, str], ...], old: str) -> frozenset[str]:
    """Report what the old name stands for in a single-relation SELECT.

    `output`: a select item that is only the column, so the model exposes it.
    `alias`: the output name of an expression that reads the column.
    `other`: anything not proven to be the column, such as a cast type, a date
    part, a relation, or the output name of an unrelated expression.
    """
    name = ("identifier", old.casefold())
    openers: list[int] = []
    uses: set[str] = set()
    projecting = True
    in_relation = False
    item_start = 1
    item_reads_column = False
    aliases: list[bool] = []

    def close_item(end: int) -> None:
        nonlocal item_start, item_reads_column
        for valid in aliases:
            uses.add("alias" if valid and item_reads_column else "other")
        item = tokens[item_start:end]
        if item and item[0][1] in {"distinct", "all"}:
            item = item[1:]
        if item_reads_column and (item == (name,) or (
            len(item) == 3 and item[1] == ("punctuation", ".") and item[2] == name
        )):
            uses.add("output")
        aliases.clear()
        item_start = end + 1
        item_reads_column = False

    for index, token in enumerate(tokens):
        kind, value = token
        if value in {"(", "["}:
            openers.append(index)
        elif value in {")", "]"} and openers:
            openers.pop()
        elif not openers and projecting and token == ("punctuation", ","):
            close_item(index)
        elif not openers and token == ("identifier", "from"):
            close_item(index)
            projecting = False
            in_relation = True
        elif not openers and in_relation and _starts_clause(tokens, index):
            in_relation = False
        if token != name:
            continue

        after = tokens[index + 1] if index + 1 < len(tokens) else None
        start = index
        while start >= 2 and tokens[start - 1] == ("punctuation", "."):
            start -= 2
        before = tokens[start - 1] if start else None
        function = ""
        if openers and openers[-1] and tokens[openers[-1] - 1][0] == "identifier":
            function = tokens[openers[-1] - 1][1]

        follows_expression = before is not None and (
            before[0] in {"identifier", "operator"}
            or before == ("punctuation", ",")
            or before[1] in {"(", "*", "=>"}
        )
        if before is not None and before[0] == "identifier":
            follows_expression = before[1] in WORDS_BEFORE_A_COLUMN
        if before in {("operator", ":"), ("operator", "]")}:
            follows_expression = False

        ends_expression = (
            after is None
            or after[0] == "operator"
            or after[1] in {",", ")", "*", "::"}
            or (after[0] == "identifier" and after[1] in WORDS_AFTER_A_COLUMN)
        )
        if after is not None and after[0] == "identifier" and not ends_expression:
            # `o.user_id buyer`: an output name written without `as`.
            following = tokens[index + 2] if index + 2 < len(tokens) else None
            ends_expression = projecting and not openers and following in {
                ("punctuation", ","),
                ("identifier", "from"),
                None,
            }

        is_date_part = start == index and (
            (function == "extract" and after == ("identifier", "from"))
            or (
                name[1].removesuffix("s") in DATE_PARTS
                and DATE_FUNCTION_RE.search(function) is not None
                and before is not None
                and before[1] in {"(", ","}
                and after is not None
                and after[1] in {")", ","}
            )
        )
        if in_relation or is_date_part:
            uses.add("other")
        elif follows_expression and ends_expression:
            item_reads_column = True
        elif projecting and not openers and start == index and not follows_expression:
            aliases.append(after in {
                ("punctuation", ","), ("identifier", "from"), None
            })
        else:
            uses.add("other")
    close_item(len(tokens))
    return frozenset(uses)


def _starts_clause(tokens: tuple[tuple[str, str], ...], index: int) -> bool:
    """Report a real clause boundary after FROM, not a relation alias.

    `where` and `having` are unambiguous clause starts. `group` and `order` are
    only clause starts when followed by `by`, which separates a real `order by`
    clause from a relation aliased `order`. `qualify` is not a PostgreSQL
    keyword, so `from orders qualify, profiles p` uses it as an alias: it starts
    a clause only when an expression follows.
    """
    clauses = {"where", "having", "window", "limit", "offset", "fetch"}
    kind, value = tokens[index]
    if kind != "identifier":
        return False
    if value in clauses:
        return True
    following = tokens[index + 1] if index + 1 < len(tokens) else None
    if value in {"group", "order"}:
        return following == ("identifier", "by")
    if value == "qualify" and following is not None:
        return following == ("punctuation", "(") or (
            following[0] == "identifier"
            and following[1] not in clauses | {"group", "order", "tablesample"}
        )
    return False


def _named_in_jinja(sql: str, old: str, downstream_mode: str) -> bool:
    """Report the old column inside Jinja, which is copied and never rewritten.

    `ref` and `source` name relations. A `config` value that is exactly the
    column, such as `unique_key='user_id'`, names an output of this model, so it
    stays correct in preserve mode and goes stale in propagate mode.
    """
    name = re.compile(
        rf"(?<![A-Za-z0-9_$]){re.escape(old)}(?![A-Za-z0-9_$])", re.IGNORECASE
    )
    output_name = re.compile(rf"(['\"]){re.escape(old)}\1", re.IGNORECASE)
    for code in JINJA_CODE_RE.findall(sql):
        call = JINJA_CALL_RE.match(code)
        if call and call.group(1) in {"ref", "source"}:
            continue
        if call and downstream_mode == "preserve":
            code = output_name.sub("", code)
        if name.search(code):
            return True
    return False


def _unsupported_automatic_repair(
    sql: str,
    old: str,
    new: str,
    downstream_mode: str,
) -> str | None:
    """Fail closed when lexical replacement cannot prove column ownership."""
    tokens = _sql_structure_tokens(sql)
    old_folded = old.casefold()
    identifiers = [value for kind, value in tokens if kind == "identifier"]
    if old_folded not in identifiers:
        return None

    # A dbt model body is a query. UPDATE/INSERT/DELETE/MERGE introduce their
    # own relation scoping (UPDATE ... FROM, DELETE ... USING, MERGE ... USING)
    # that lexical rewriting cannot prove, so refuse anything that does not
    # begin as a SELECT or a CTE.
    if identifiers and identifiers[0] not in {"select", "with"}:
        return (
            "Automatic repair cannot prove column ownership in SQL that is not "
            "a single SELECT statement."
        )

    relation_scoped_keywords = {
        "with",
        "join",
        "lateral",
        "union",
        "intersect",
        "except",
    }
    if relation_scoped_keywords.intersection(identifiers):
        return (
            "Automatic repair cannot prove column ownership in SQL containing "
            "joins, CTEs, set operations, or lateral relations."
        )
    if identifiers.count("select") > 1:
        return (
            "Automatic repair cannot prove column ownership across nested or "
            "multi-query SQL."
        )
    # Count only relation-introducing FROM keywords. `extract(year from x)`,
    # `substring(x from 1)`, and `trim(both ' ' from x)` all put FROM inside a
    # function call, where it introduces no relation.
    relation_from_count = 0
    depth = 0
    for token in tokens:
        if token == ("punctuation", "("):
            depth += 1
        elif token == ("punctuation", ")"):
            depth = max(0, depth - 1)
        elif token == ("identifier", "from") and depth == 0:
            relation_from_count += 1
    if relation_from_count > 1:
        return (
            "Automatic repair cannot prove column ownership across nested or "
            "multi-query SQL."
        )

    # A star carries the column through under its new name, which no lexical
    # edit can see.
    if _projects_star(sql, tokens):
        return (
            "Automatic repair cannot prove the model's output columns when its "
            "projection contains `*`."
        )

    qualifiers: set[str] = set()
    for index in range(2, len(tokens)):
        if tokens[index] != ("identifier", old_folded):
            continue
        if (
            tokens[index - 1] == ("punctuation", ".")
            and tokens[index - 2][0] == "identifier"
        ):
            qualifiers.add(tokens[index - 2][1])
    if len(qualifiers) > 1:
        return (
            "Automatic repair found the renamed column under multiple relation "
            "qualifiers and cannot determine which relation owns it."
        )

    from_indexes = [
        index
        for index, token in enumerate(tokens)
        if token == ("identifier", "from")
    ]
    if from_indexes:
        # Only commas inside the FROM clause separate relations; GROUP BY and
        # ORDER BY lists also contain depth-0 commas but appear after it.
        #
        # Terminate on a clause keyword only in keyword position. These words
        # are matched as bare identifiers, so a relation aliased `qualify` (not
        # a PostgreSQL keyword) previously ended the scan early and let an
        # unrelated relation's column be rewritten. A relation alias always
        # directly follows the relation name (or its closing paren/quote), so
        # requiring the previous token to be a comma, a keyword, or the FROM
        # itself distinguishes `from orders qualify, profiles p` from a real
        # `where`/`group` boundary.
        depth = 0
        for position in range(from_indexes[0] + 1, len(tokens)):
            token = tokens[position]
            if token == ("punctuation", "("):
                depth += 1
                continue
            if token == ("punctuation", ")"):
                depth = max(0, depth - 1)
                continue
            if token == ("punctuation", ",") and depth == 0:
                return (
                    "Automatic repair cannot prove column ownership across "
                    "multiple FROM relations."
                )
            if depth == 0 and _starts_clause(tokens, position):
                break

    if _named_in_jinja(sql, old, downstream_mode):
        return (
            f"Automatic repair found `{old}` inside a Jinja expression, which it "
            "copies and does not rewrite."
        )
    if new.casefold() != old_folded and new.casefold() in identifiers:
        return (
            f"Automatic repair found `{new}` already in use in the model, so the "
            "renamed column could be confused with it."
        )
    if "other" in _name_uses(tokens, old):
        return (
            f"Automatic repair found `{old}` used as something other than a column, "
            "such as a type, a date part, a relation, or the name of an unrelated "
            "output."
        )
    return None


def _preserve_simple_output_alias(
    original: str,
    proposed: str,
    old: str,
    new: str,
) -> tuple[str, int]:
    """Preserve one unambiguous, line-oriented SELECT output alias.

    Complex projection expressions are deliberately rejected by returning zero;
    callers then retain the asset for manual review instead of guessing.
    """
    original_lines = original.splitlines(keepends=True)
    proposed_lines = proposed.splitlines(keepends=True)
    old_pattern = re.escape(old)
    projection_re = re.compile(
        rf"^(?P<indent>[ \t]*)"
        rf"(?P<qualifier>(?:[A-Za-z_][A-Za-z0-9_$]*|\"[^\"]+\")[ \t]*\.[ \t]*)?"
        rf"(?P<column>{old_pattern}|\"{old_pattern}\")"
        rf"(?P<comma>[ \t]*,?)"
        rf"(?P<trailing>[ \t]*(?:--.*)?)$",
        re.IGNORECASE,
    )
    in_projection = False
    matches: list[tuple[int, re.Match[str], str]] = []

    depth = 0
    for index, line in enumerate(original_lines):
        body = line.rstrip("\r\n")
        newline = line[len(body) :]
        stripped = body.strip()
        if not in_projection:
            if re.fullmatch(r"select", stripped, re.IGNORECASE):
                in_projection = True
            continue
        if depth == 0 and re.match(r"^from\b", stripped, re.IGNORECASE):
            break
        # Only a line at paren depth zero is an output column. A bare column
        # nested inside a multi-line function call is an argument, and
        # rewriting it as `fn(new as old, ...)` is invalid SQL that also
        # renames the real output column.
        match = projection_re.fullmatch(body) if depth == 0 else None
        if match:
            matches.append((index, match, newline))
        depth = max(0, depth + body.count("(") - body.count(")"))

    if len(matches) != 1:
        return proposed, 0

    index, match, newline = matches[0]
    qualifier, _qualifier_replacements = replace_sql_identifier(
        match.group("qualifier") or "",
        old,
        new,
    )
    quoted = match.group("column").startswith('"')
    new_reference = f'"{new}"' if quoted else new
    preserved_alias = f'"{old}"' if quoted else old
    proposed_lines[index] = (
        f"{match.group('indent')}{qualifier}{new_reference} as {preserved_alias}"
        f"{match.group('comma')}{match.group('trailing')}{newline}"
    )
    return "".join(proposed_lines), 1


def _dataset_name(asset: dict[str, Any]) -> str:
    name = str(asset.get("name") or "").strip()
    if not name:
        match = DATASET_URN_RE.match(str(asset.get("urn") or ""))
        if match:
            name = match.group(2)
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    return leaf


def _model_files(project_root: Path) -> tuple[Path, ...]:
    models_root = project_root / "models"
    if not models_root.is_dir():
        raise ValueError(f"No dbt models directory found at {models_root}")
    return tuple(
        path
        for path in sorted(models_root.rglob("*.sql"))
        if not any(part in IGNORED_MODEL_DIRECTORIES for part in path.parts)
    )


def _diff(relative_path: Path, original: str, proposed: str) -> str:
    relative = relative_path.as_posix()
    return "".join(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            proposed.splitlines(keepends=True),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
        )
    )


def plan_model_patches(
    project_root: str | Path,
    downstream: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    old_column: str,
    new_column: str,
    downstream_mode: str = "preserve",
    model_path_overrides: dict[str, Path] | None = None,
) -> tuple[tuple[ModelPatch, ...], tuple[UnresolvedAsset, ...]]:
    """Plan patches only for confirmed dbt dataset dependencies."""
    if downstream_mode not in {"preserve", "propagate"}:
        raise ValueError(f"Unsupported downstream column mode: {downstream_mode}")
    root = Path(project_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Target repository does not exist: {root}")
    model_files = _model_files(root)
    patches: list[ModelPatch] = []
    unresolved: list[UnresolvedAsset] = []

    for asset in downstream:
        asset_urn = str(asset.get("urn") or "unknown")
        asset_name = str(asset.get("name") or asset_urn)
        if asset.get("evidence") != "column":
            unresolved.append(
                UnresolvedAsset(
                    asset_urn,
                    asset_name,
                    "DataHub reports asset-level reachability but not column usage.",
                )
            )
            continue
        if str(asset.get("type") or "").upper() != "DATASET" or str(
            asset.get("platform") or ""
        ).casefold() != "dbt":
            unresolved.append(
                UnresolvedAsset(
                    asset_urn,
                    asset_name,
                    "Automatic patches currently support confirmed dbt datasets only.",
                )
            )
            continue

        model_name = _dataset_name(asset)
        override = (model_path_overrides or {}).get(asset_urn)
        if override is not None:
            resolved_override = override.expanduser().resolve()
            try:
                resolved_override.relative_to(root)
            except ValueError:
                raise ValueError(
                    f"Model path override escapes target repository: {resolved_override}"
                ) from None
            candidates = [resolved_override] if resolved_override.is_file() else []
        else:
            candidates = [
                path
                for path in model_files
                if path.stem.casefold() == model_name.casefold()
            ]
        if not candidates:
            unresolved.append(
                UnresolvedAsset(
                    asset_urn,
                    asset_name,
                    f"No dbt model file named {model_name}.sql was found.",
                )
            )
            continue
        if len(candidates) > 1:
            choices = ", ".join(path.relative_to(root).as_posix() for path in candidates)
            unresolved.append(
                UnresolvedAsset(
                    asset_urn,
                    asset_name,
                    f"Multiple dbt model files match {model_name}: {choices}.",
                )
            )
            continue

        source_path = candidates[0]
        original = source_path.read_text(encoding="utf-8")
        unsupported_reason = _unsupported_automatic_repair(
            original, old_column, new_column, downstream_mode
        )
        if unsupported_reason:
            unresolved.append(
                UnresolvedAsset(asset_urn, asset_name, unsupported_reason)
            )
            continue
        proposed, replacement_count = replace_sql_identifier(
            original,
            old_column,
            new_column,
        )
        if replacement_count == 0:
            unresolved.append(
                UnresolvedAsset(
                    asset_urn,
                    asset_name,
                    f"The model contains no executable `{old_column}` identifier.",
                )
            )
            continue

        derived_columns = {
            str(column).casefold() for column in (asset.get("columns") or ())
        }
        # The SQL decides too: lineage can miss an output that the model exposes.
        uses = _name_uses(_sql_structure_tokens(original), old_column)
        preserved_aliases = 0
        if downstream_mode == "preserve" and (
            old_column.casefold() in derived_columns or uses
        ):
            if "alias" not in uses:
                proposed, preserved_aliases = _preserve_simple_output_alias(
                    original,
                    proposed,
                    old_column,
                    new_column,
                )
            if preserved_aliases == 0:
                unresolved.append(
                    UnresolvedAsset(
                        asset_urn,
                        asset_name,
                        "The downstream output uses the renamed column, but its SELECT "
                        "projection is not a single unambiguous identifier that can be "
                        "aliased safely.",
                    )
                )
                continue

        _unchanged, remaining_old_identifiers = replace_sql_identifier(
            proposed,
            old_column,
            new_column,
        )
        if remaining_old_identifiers != preserved_aliases:
            raise RuntimeError(
                f"Patch validation failed for {source_path}: "
                f"{remaining_old_identifiers} executable old identifier(s) remain, "
                f"but {preserved_aliases} preserved output alias(es) were expected"
            )

        relative_path = source_path.relative_to(root)
        patches.append(
            ModelPatch(
                asset_urn=asset_urn,
                asset_name=asset_name,
                source_path=source_path,
                relative_path=relative_path,
                replacement_count=replacement_count,
                preserved_output_aliases=preserved_aliases,
                remaining_executable_old_identifiers=remaining_old_identifiers,
                original_sql=original,
                proposed_sql=proposed,
                unified_diff=_diff(relative_path, original, proposed),
                original_sha256=_sha256(original),
                proposed_sha256=_sha256(proposed),
            )
        )

    return tuple(patches), tuple(unresolved)

