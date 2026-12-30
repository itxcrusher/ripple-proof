"""Build reviewable migration bundles without modifying downstream projects."""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DATASET_URN_RE = re.compile(
    r"^urn:li:dataset:\(urn:li:dataPlatform:([^,]+),(.+),([^)]+)\)$"
)
IDENTIFIER_RE = re.compile(r"[^\W\d][\w$]*")
NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?")
JINJA_CODE_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
STAR_MACRO_RE = re.compile(
    r"\b(?:star|get_(?:filtered_)?columns_in_(?:relation|query))\s*\("
)
JINJA_CALL_RE = re.compile(r"\{\{-?\s*(config|ref|source)\s*\(")
DATE_FUNCTION_RE = re.compile(r"date|time|trunc|last_day|next_day")
DATE_PARTS = frozenset(
    "year quarter month week day hour minute second millisecond microsecond "
    "isoyear isoweek weekday dayofweek dayofyear epoch".split()
)
# A bare column inside these names a field of the result.
FIELD_NAMING_FUNCTIONS = frozenset({"struct", "struct_pack"})
# PostgreSQL names an unaliased cast after the column in it.
CAST_FUNCTIONS = frozenset({"cast", "try_cast", "safe_cast"})
# A string that SQL dialects end in different places.
AMBIGUOUS_TEXT_RE = re.compile(r"\\['\"]")
RELATION_CALL_RE = re.compile(r"\b(?:ref|source)\s*\(([^)]*)\)")
# A word that can stand directly before, or directly after, a column reference.
# A name in any other position is an alias, a type, a relation, or a date part.
WORDS_BEFORE_A_COLUMN = frozenset(
    "select distinct all where and or not on by when then else case in like ilike "
    "rlike regexp between having qualify from for div mod".split()
)
WORDS_AFTER_A_COLUMN = frozenset(
    "from as where and or is not in like ilike rlike regexp between when then else "
    "end group order having qualify window limit offset fetch asc desc nulls ignore "
    "respect rows range groups at for collate div mod isnull notnull similar".split()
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
    """Return the tokens of `_positioned_tokens` without their positions."""
    return _positioned_tokens(sql)[0]


def _positioned_tokens(
    sql: str,
) -> tuple[tuple[tuple[str, str], ...], tuple[int, ...]]:
    """Return executable identifiers, structural punctuation, and value markers.

    The second tuple holds where each token starts.

    This intentionally is not a SQL parser. It supplies a conservative preflight
    that can reject relation-scoped shapes before the lexical rewriter is used.
    """
    tokens: list[tuple[str, str]] = []
    starts: list[int] = []
    begin = index = 0
    while index < len(sql):
        if len(starts) < len(tokens):
            starts.append(begin)
        begin = index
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
        if sql[index : index + 2] in {"::", "=>", ":=", "//"}:
            tokens.append(("punctuation", sql[index : index + 2]))
            index += 2
            continue
        if sql[index] in ".,()*":
            tokens.append(("punctuation", sql[index]))
        elif not sql[index].isspace() and sql[index] not in ";`":
            tokens.append(("operator", sql[index]))
        index += 1
    if len(starts) < len(tokens):
        starts.append(begin)
    return tuple(tokens), tuple(starts)


def _projects_star(sql: str, tokens: tuple[tuple[str, str], ...]) -> bool:
    """Report a `*` that stands for columns, but not `count(*)` or a multiplication.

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
    padded = (None, None, *tokens, None)
    return any(
        token == ("punctuation", "*")
        and (
            before in starts
            or after in ends
            or (before == ("punctuation", "(") and function != ("identifier", "count"))
        )
        for function, before, token, after in zip(padded, padded[1:], padded[2:], padded[3:])
    )


@dataclass
class _NameUses:
    """What the old name stands for in a single-relation SELECT."""

    # Where a select item is only the column, so the model exposes it.
    outputs: list[int] = field(default_factory=list)
    # The output name of an expression that reads the column.
    alias: bool = False
    # An expression with no output name, which can take the column's name.
    unnamed: bool = False
    # Not proven to be the column: a type, a date part, a relation, another output.
    other: bool = False


def _name_uses(sql: str, old: str) -> _NameUses:
    tokens, starts = _positioned_tokens(sql)
    name = ("identifier", old.casefold())
    uses = _NameUses()
    if name not in tokens or ("identifier", "select") not in tokens:
        return uses

    first_item = tokens.index(("identifier", "select")) + 1
    while tokens[first_item : first_item + 1] in {
        (("identifier", "distinct"),), (("identifier", "all"),)
    }:
        first_item += 1
    if tokens[first_item : first_item + 2] == (("identifier", "on"), ("punctuation", "(")):
        first_item = _closing(tokens, first_item + 1) + 1

    openers: list[int] = []
    projecting = True
    in_relation = False
    item_start = first_item
    reads_column = False
    aliases: list[bool] = []

    def close_item(end: int) -> None:
        nonlocal item_start, reads_column
        for valid in aliases:
            if valid and reads_column:
                uses.alias = True
            else:
                uses.other = True
        item = tokens[item_start:end]
        if reads_column and not aliases:
            if _is_column(item, name):
                uses.outputs.append(starts[end - 1])
            elif not _has_own_name(item):
                uses.unnamed = True
        aliases.clear()
        item_start = end + 1
        reads_column = False

    for index, token in enumerate(tokens):
        value = token[1]
        if value in {"(", "[", "{"}:
            openers.append(index)
        elif value in {")", "]", "}"} and openers:
            openers.pop()
        elif not openers and projecting and token == ("punctuation", ","):
            close_item(index)
        elif not openers and projecting and token == ("identifier", "from"):
            close_item(index)
            projecting = False
            in_relation = True
        elif not openers and in_relation and _starts_clause(tokens, index):
            in_relation = False
        if token != name:
            continue

        after = tokens[index + 1] if index + 1 < len(tokens) else None
        following = tokens[index + 2] if index + 2 < len(tokens) else None
        start = index
        while start >= 2 and tokens[start - 1] == ("punctuation", "."):
            start -= 2
        before = tokens[start - 1] if start else None
        opener = openers[-1] if openers else None
        function = tokens[opener - 1][1] if opener else ""

        if start == first_item:
            follows = True
        elif before is None:
            follows = False
        elif before[0] == "identifier":
            follows = before[1] in WORDS_BEFORE_A_COLUMN
        elif before[0] == "operator":
            follows = before[1] not in {":", "]"}
        else:
            follows = before[1] in {",", "(", "*", "=>", ":="}

        ends = (
            after is None
            or after[0] == "operator"
            or after[1] in {",", ")", "*", "::"}
            or (after[0] == "identifier" and after[1] in WORDS_AFTER_A_COLUMN)
        )
        item_ends = {("punctuation", ","), ("identifier", "from"), None}
        if after is not None and after[0] == "identifier" and not ends:
            # `o.user_id buyer`: an output name written without `as`.
            ends = projecting and not openers and following in item_ends

        whole_argument = (
            opener is not None
            and before in {("punctuation", "("), ("punctuation", ",")}
            and after in {("punctuation", ")"), ("punctuation", ",")}
        )
        names_something_else = (
            in_relation
            or before in {("punctuation", "::"), ("operator", ":")}
            or any(tokens[position][1] == "{" for position in openers)
            or _is_type_argument(before, after, following)
            or (function in FIELD_NAMING_FUNCTIONS and whole_argument)
            or (function in {"convert", "try_convert"} and before == ("punctuation", "("))
            or (function == "extract" and after == ("identifier", "from"))
            or (
                start == index
                and whole_argument
                and name[1].removesuffix("s") in DATE_PARTS
                and DATE_FUNCTION_RE.search(function) is not None
                and not _starts_with_date_part(sql, starts, opener)
            )
        )
        if names_something_else:
            uses.other = True
        elif follows and ends:
            # `distinct on (user_id)` comes before the first select item.
            reads_column = reads_column or index >= first_item
        elif projecting and not openers and start == index and not follows:
            aliases.append(after in item_ends)
        else:
            uses.other = True
    if projecting:
        close_item(len(tokens))
    return uses


def _is_type_argument(
    before: tuple[str, str] | None,
    after: tuple[str, str] | None,
    following: tuple[str, str] | None,
) -> bool:
    """Report `date` in `array<date>` or `struct<date: string>`."""
    if before == ("operator", "<") and after == ("operator", ":"):
        return True
    return (
        before in {("operator", "<"), ("punctuation", ",")}
        and after == ("operator", ">")
        and (following is None or following[1] in {")", ",", ">", "[", "as", "from"})
    )


def _closing(tokens: tuple[tuple[str, str], ...], opener: int) -> int:
    depth = 0
    for index in range(opener, len(tokens)):
        depth += (tokens[index][1] in {"(", "["}) - (tokens[index][1] in {")", "]"})
        if depth == 0:
            return index
    return len(tokens)


def _is_column(item: tuple[tuple[str, str], ...], name: tuple[str, str]) -> bool:
    """Report `user_id` or `orders.user_id`, with nothing around it."""
    return item[-1:] == (name,) and all(
        token == ("punctuation", ".") for token in item[-2::-2]
    )


def _has_own_name(item: tuple[tuple[str, str], ...]) -> bool:
    """Report a select item whose output name cannot come from the column.

    PostgreSQL names an unaliased cast, collation, subscript, or CASE after the
    column in it. An alias, or a function call around everything, rules that out.
    """
    depth = 0
    for token in item:
        depth += (token[1] in {"(", "["}) - (token[1] in {")", "]"})
        if depth == 0 and token == ("identifier", "as"):
            return True
    if ("identifier", "collate") in item:
        return False
    if (
        item[0][0] == "identifier"
        and item[0][1] not in CAST_FUNCTIONS
        and item[1:2] == (("punctuation", "("),)
    ):
        rest = item[_closing(item, 1) + 1 :]
        while rest and rest[0][1] in {"over", "filter"} and rest[1:2] == (
            ("punctuation", "("),
        ):
            rest = rest[_closing(rest, 1) + 1 :]
        if not rest:
            return True
    # `user_id buyer`: two names in a row, the second one an output name.
    return (
        len(item) >= 2
        and item[-1][0] == "identifier"
        and item[-1][1] not in WORDS_AFTER_A_COLUMN
        and (item[-2][0] == "identifier" or item[-2][1] in {")", "]"})
        and item[-2][1] not in WORDS_BEFORE_A_COLUMN
        and ("punctuation", "::") not in item
    )


def _starts_with_date_part(sql: str, starts: tuple[int, ...], opener: int) -> bool:
    """Report `date_trunc('month', ...`, which leaves no unquoted date part."""
    match = re.match(r"\(\s*'(\w+)'", sql[starts[opener] :])
    return bool(match) and match.group(1).casefold().removesuffix("s") in DATE_PARTS


def _relation_names(sql: str, tokens: tuple[tuple[str, str], ...]) -> frozenset[str]:
    """Names that can qualify a column: the relation, its parts, and its alias."""
    names: set[str] = set()
    for code in JINJA_CODE_RE.findall(sql):
        for arguments in RELATION_CALL_RE.findall(code):
            quoted = re.findall(r"['\"]([^'\"]+)['\"]", arguments)
            names.update(part.casefold() for part in quoted)
    depth = 0
    in_relation = False
    for index, token in enumerate(tokens):
        depth += (token[1] in {"(", "["}) - (token[1] in {")", "]"})
        if depth == 0 and token == ("identifier", "from"):
            in_relation = True
        elif depth == 0 and in_relation and _starts_clause(tokens, index):
            break
        elif in_relation and depth == 0 and token[0] == "identifier":
            names.add(token[1])
    return frozenset(names - {"as"})


def _uses_relation_oddly(sql: str, tokens: tuple[tuple[str, str], ...], old: str) -> bool:
    """Report a qualifier that is not the relation, or a relation used as a value.

    `payload.user_id` can be a field of a column, and `to_jsonb(orders)` or
    `orders as row` carries every column under its own name.
    """
    names = _relation_names(sql, tokens)
    padded = (*tokens, None)
    depth = 0
    in_relation = False
    for index, token in enumerate(tokens):
        depth += (token[1] in {"(", "["}) - (token[1] in {")", "]"})
        if depth == 0 and token == ("identifier", "from"):
            in_relation = True
        elif depth == 0 and in_relation and _starts_clause(tokens, index):
            in_relation = False
        if token[0] != "identifier":
            continue
        before, after = tokens[index - 1] if index else None, padded[index + 1]
        qualified = before == ("punctuation", ".")
        if token[1] == old.casefold():
            if qualified and index >= 2 and tokens[index - 2][1] not in names:
                return True
            continue
        if token[1] not in names or in_relation or qualified:
            continue
        is_output_name = before is not None and (
            before[1] in {")", "]"}
            or (before[0] == "identifier" and before[1] not in WORDS_BEFORE_A_COLUMN)
        )
        if not is_output_name and after not in {("punctuation", "."), ("punctuation", "(")}:
            return True
    return False


def _reads_differently(sql: str, tokens: tuple[tuple[str, str], ...], old: str) -> bool:
    """Report text whose meaning depends on the SQL dialect.

    A backslash before a quote, `//` and `#` end strings or start comments in
    some dialects. `"user_id"` is a column in PostgreSQL and a string in
    BigQuery, so it is trusted only when no unquoted use contradicts it.
    """
    if AMBIGUOUS_TEXT_RE.search(sql) or ("punctuation", "//") in tokens:
        return True
    quoted: set[bool] = set()
    for token, start in zip(tokens, _positioned_tokens(sql)[1]):
        if token == ("operator", "#") and sql[start + 1 : start + 2] not in {">", "-"}:
            return True
        if token != ("identifier", old.casefold()):
            continue
        quoted.add(sql[start] == '"')
        if sql[start] == '"' and sql[start + 1 : start + 1 + len(old)] != old:
            return True
    return len(quoted) > 1


def _takes_new_name(tokens: tuple[tuple[str, str], ...], old: str, new: str) -> bool:
    """Report a new name already in use, except in `old as new`.

    There the output already has the new name and holds the renamed column.
    """
    old_name, new_name = ("identifier", old.casefold()), ("identifier", new.casefold())
    if old_name == new_name or new_name not in tokens:
        return False
    named = [
        index for index, token in enumerate(tokens)
        if token == new_name and tokens[index - 1] == ("identifier", "as")
    ]
    if len(named) != 1 or tokens[named[0] - 2] != old_name:
        return True
    start = named[0] - 2
    while tokens[start - 1] == ("punctuation", "."):
        start -= 2
    return tokens[start - 1] not in {("identifier", "select"), ("punctuation", ",")}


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
        rf"(?<![\w$]){re.escape(old)}(?![\w$])", re.IGNORECASE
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
    if _reads_differently(sql, tokens, old):
        return (
            "Automatic repair found a string, a comment, or a quoted name that SQL "
            "dialects read differently."
        )
    if _uses_relation_oddly(sql, tokens, old):
        return (
            f"Automatic repair cannot prove that `{old}` belongs to the model's "
            "relation, or that the relation is not used as a whole."
        )
    uses = _name_uses(sql, old)
    writes_old_name = bool(uses.outputs or uses.alias or uses.unnamed)
    if _takes_new_name(tokens, old, new) or (
        # Propagate mode would give a second output the new name.
        downstream_mode == "propagate"
        and writes_old_name
        and old_folded != new.casefold()
        and new.casefold() in identifiers
    ):
        return (
            f"Automatic repair found `{new}` already in use in the model, so the "
            "renamed column could be confused with it."
        )
    if uses.other:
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
    position: int,
) -> tuple[str, int]:
    """Keep the output name of the select item at `position`.

    The item must stand alone on its line. Anything else is deliberately
    rejected by returning zero, and the caller keeps the asset for manual review.
    """
    line_number = original.count("\n", 0, position)
    original_line = original.split("\n")[line_number]
    proposed_lines = proposed.split("\n")
    old_pattern = re.escape(old)
    match = re.fullmatch(
        rf"(?P<indent>[ \t]*)"
        rf"(?P<qualifier>(?:(?:[^\W\d][\w$]*|\"[^\"]+\")[ \t]*\.[ \t]*)*)"
        rf"(?P<column>{old_pattern}|\"{old_pattern}\")"
        rf"(?P<comma>[ \t]*,?)"
        rf"(?P<trailing>[ \t]*(?:--.*)?)",
        original_line.rstrip("\r"),
        re.IGNORECASE,
    )
    if not match:
        return proposed, 0
    quoted = match.group("column").startswith('"')
    new_reference = f'"{new}"' if quoted else new
    preserved_alias = f'"{old}"' if quoted else old
    newline = "\r" if original_line.endswith("\r") else ""
    proposed_lines[line_number] = (
        f"{match.group('indent')}{match.group('qualifier')}{new_reference} "
        f"as {preserved_alias}{match.group('comma')}{match.group('trailing')}{newline}"
    )
    return "\n".join(proposed_lines), 1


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


def _repair_model(
    original: str,
    old: str,
    new: str,
    downstream_mode: str,
    derived_columns: set[str],
) -> tuple[str, int, int] | str:
    """Return the new SQL with its two counts, or the reason for a refusal."""
    unsupported_reason = _unsupported_automatic_repair(original, old, new, downstream_mode)
    if unsupported_reason:
        return unsupported_reason
    proposed, replacements = replace_sql_identifier(original, old, new)
    if replacements == 0:
        return f"The model contains no executable `{old}` identifier."

    preserved = 0
    if downstream_mode == "preserve":
        # The SQL decides too: lineage can miss an output that the model exposes.
        uses = _name_uses(original, old)
        if (
            uses.outputs or uses.alias or uses.unnamed or old.casefold() in derived_columns
        ):
            if len(uses.outputs) == 1 and not uses.alias and not uses.unnamed:
                proposed, preserved = _preserve_simple_output_alias(
                    original, proposed, old, new, uses.outputs[0]
                )
            if preserved == 0:
                return (
                    "The downstream output uses the renamed column, but its SELECT "
                    "projection is not a single unambiguous identifier that can be "
                    "aliased safely."
                )

    _unchanged, remaining = replace_sql_identifier(proposed, old, new)
    if remaining != preserved:
        return (
            f"The finished patch did not pass its own check: {remaining} executable "
            f"old identifier(s) remain, but {preserved} preserved output alias(es) "
            "were expected."
        )
    return proposed, replacements, preserved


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
        try:
            original = source_path.read_text(encoding="utf-8")
            repair = _repair_model(
                original,
                old_column,
                new_column,
                downstream_mode,
                {str(column).casefold() for column in (asset.get("columns") or ())},
            )
        except ValueError as error:
            repair = f"The model's SQL could not be read: {error}."
        if isinstance(repair, str):
            unresolved.append(UnresolvedAsset(asset_urn, asset_name, repair))
            continue
        proposed, replacement_count, preserved_aliases = repair

        relative_path = source_path.relative_to(root)
        patches.append(
            ModelPatch(
                asset_urn=asset_urn,
                asset_name=asset_name,
                source_path=source_path,
                relative_path=relative_path,
                replacement_count=replacement_count,
                preserved_output_aliases=preserved_aliases,
                remaining_executable_old_identifiers=preserved_aliases,
                original_sql=original,
                proposed_sql=proposed,
                unified_diff=_diff(relative_path, original, proposed),
                original_sha256=_sha256(original),
                proposed_sha256=_sha256(proposed),
            )
        )

    return tuple(patches), tuple(unresolved)

