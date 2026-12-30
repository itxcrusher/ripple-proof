import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lineage_agent.bundling import plan_model_patches, replace_sql_identifier
from lineage_agent.campaign import (
    AMBIGUOUS_MODEL_PREFIX,
    build_change_bundle,
    parse_model_maps,
    plan_repair_campaign,
)
from lineage_agent.main import GeneratedChange, ImpactReport, RenameChange


SOURCE_URN = "urn:li:dataset:(urn:li:dataPlatform:postgres,analytics.orders,PROD)"
DBT_URN = "urn:li:dataset:(urn:li:dataPlatform:dbt,orders_daily,PROD)"
DASHBOARD_URN = "urn:li:dashboard:(looker,revenue_dashboard)"


def downstream_assets():
    return [
        {
            "urn": DBT_URN,
            "type": "DATASET",
            "name": "orders_daily",
            "platform": "dbt",
            "degree": 1,
            "columns": ("user_id",),
            "evidence": "column",
            "owners": (
                {
                    "urn": "urn:li:corpGroup:analytics-engineering",
                    "name": "Analytics Engineering",
                    "type": "TECHNICAL_OWNER",
                },
            ),
        },
        {
            "urn": DASHBOARD_URN,
            "type": "DASHBOARD",
            "name": "Revenue Dashboard",
            "platform": "Looker",
            "degree": 2,
            "columns": (),
            "evidence": "asset",
            "owners": (
                {
                    "urn": "urn:li:corpGroup:revenue-operations",
                    "name": "Revenue Operations",
                    "type": "TECHNICAL_OWNER",
                },
            ),
        },
    ]


def generated_change():
    return GeneratedChange(
        change_sql=(
            'ALTER TABLE "analytics"."orders" '
            'RENAME COLUMN "user_id" TO "customer_id";'
        ),
        impact=ImpactReport(
            downstream=downstream_assets(),
            summary="Tracked impact summary.",
        ),
        rename=RenameChange("user_id", "customer_id"),
        generator="deterministic parser",
        source_owners=(
            {
                "urn": "urn:li:corpGroup:platform-data",
                "name": "Platform Data",
                "type": "TECHNICAL_OWNER",
            },
        ),
    )


class SqlIdentifierReplacementTests(unittest.TestCase):
    def test_replaces_executable_identifiers_only(self):
        sql = (
            "select user_id, t.user_id, \"user_id\"\n"
            "from analytics.orders t\n"
            "where user_id is not null\n"
            "-- user_id in a comment\n"
            "and 'user_id' = 'user_id'\n"
            "/* user_id in a block comment */\n"
            "{{ config(alias='user_id') }}\n"
            "$tag$user_id$tag$\n"
        )

        proposed, count = replace_sql_identifier(sql, "user_id", "customer_id")

        self.assertEqual(count, 4)
        self.assertIn("select customer_id, t.customer_id, \"customer_id\"", proposed)
        self.assertIn("where customer_id is not null", proposed)
        self.assertIn("-- user_id in a comment", proposed)
        self.assertIn("'user_id' = 'user_id'", proposed)
        self.assertIn("/* user_id in a block comment */", proposed)
        self.assertIn("{{ config(alias='user_id') }}", proposed)
        self.assertIn("$tag$user_id$tag$", proposed)

    def test_does_not_replace_partial_identifiers(self):
        proposed, count = replace_sql_identifier(
            "select user_id_hash from users_by_user_id",
            "user_id",
            "customer_id",
        )

        self.assertEqual(count, 0)
        self.assertEqual(proposed, "select user_id_hash from users_by_user_id")

    def test_rejects_unterminated_sql_string(self):
        with self.assertRaisesRegex(ValueError, "Unterminated"):
            replace_sql_identifier("select 'user_id", "user_id", "customer_id")


class ModelPatchPlanningTests(unittest.TestCase):
    def _project(self, root: Path, sql: str) -> Path:
        models = root / "models"
        models.mkdir(parents=True)
        model = models / "orders_daily.sql"
        model.write_text(sql, encoding="utf-8")
        return model

    def test_plans_patch_for_confirmed_dbt_model_and_flags_dashboard(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            model = self._project(
                root,
                "select\n    user_id,\n    sum(order_total) as total\n"
                "from analytics.orders\ngroup by user_id\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets(),
                "user_id",
                "customer_id",
            )

            self.assertEqual(len(patches), 1)
            self.assertEqual(patches[0].source_path, model)
            self.assertEqual(patches[0].replacement_count, 2)
            self.assertEqual(patches[0].preserved_output_aliases, 1)
            self.assertIn(
                "+    customer_id as user_id,",
                patches[0].unified_diff,
            )
            self.assertIn("+group by customer_id", patches[0].unified_diff)
            self.assertEqual(len(unresolved), 1)
            self.assertIn("asset-level reachability", unresolved[0].reason)

    def test_propagate_mode_renames_downstream_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n    user_id\nfrom analytics.orders\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="propagate",
            )

            self.assertEqual(unresolved, ())
            self.assertEqual(patches[0].preserved_output_aliases, 0)
            self.assertIn("customer_id", patches[0].proposed_sql)
            self.assertNotIn("as user_id", patches[0].proposed_sql)

    def test_preserve_mode_handles_qualified_quoted_projection(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                'select\n    "orders"."user_id",\n    count(*) as total\n'
                'from analytics.orders\ngroup by "orders"."user_id"\n',
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
            )

            self.assertEqual(unresolved, ())
            self.assertIn(
                '"orders"."customer_id" as "user_id",',
                patches[0].proposed_sql,
            )
            self.assertIn(
                'group by "orders"."customer_id"',
                patches[0].proposed_sql,
            )

    def test_preserve_mode_rejects_complex_output_expression(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n    coalesce(user_id, 'unknown') as user_id\n"
                "from analytics.orders\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
            )

            self.assertEqual(patches, ())
            self.assertIn("not a single unambiguous identifier", unresolved[0].reason)

    def test_routes_relation_ambiguous_join_to_manual_review(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n"
                "    orders.user_id,\n"
                "    profiles.user_id as profile_user_id\n"
                "from analytics.orders as orders\n"
                "join analytics.profiles as profiles\n"
                "    on orders.user_id = profiles.user_id\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="propagate",
            )

            self.assertEqual(patches, ())
            self.assertEqual(len(unresolved), 1)
            self.assertIn("cannot prove column ownership", unresolved[0].reason)

    def test_patches_a_single_relation_model_with_a_group_by_list(self):
        # GROUP BY / ORDER BY commas follow the FROM clause, so the
        # multi-relation scan must stop at a real clause boundary.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n"
                "    user_id,\n"
                "    date(created_at) as order_date,\n"
                "    sum(order_total) as total_revenue\n"
                "from analytics.orders\n"
                "where user_id is not null\n"
                "group by user_id, date(created_at)\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="propagate",
            )

            self.assertEqual(unresolved, ())
            self.assertEqual(len(patches), 1)
            self.assertIn("group by customer_id", patches[0].proposed_sql)

    def test_refuses_a_comma_join_whose_alias_is_a_clause_keyword(self):
        # `qualify` is not a PostgreSQL keyword, so it is a legal bare alias.
        # Treating it as a clause terminator ended the multi-relation scan
        # early and let an unrelated relation's column be rewritten.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n"
                "    p.user_id,\n"
                "    qualify.order_total\n"
                "from analytics.orders qualify, analytics.profiles p\n"
                "where qualify.profile_id = p.id\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="propagate",
            )

            self.assertEqual(patches, ())
            self.assertEqual(len(unresolved), 1)
            self.assertIn("cannot prove column ownership", unresolved[0].reason)

    def test_preserve_mode_ignores_a_column_inside_a_function_argument(self):
        # A bare `user_id` line nested inside a multi-line function call is an
        # argument, not an output column. Treating it as one produced
        # `coalesce(customer_id as user_id, ...)`, which is not valid SQL, and
        # renamed the real output column, inverting the preserved contract.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n"
                "    coalesce(\n"
                "        user_id,\n"
                "        legacy_user_id\n"
                "    ) as user_id,\n"
                "    order_total\n"
                "from analytics.orders\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="preserve",
            )

            for patch in patches:
                self.assertNotIn("as user_id,", patch.proposed_sql.replace(" ", " "))
                self.assertNotIn("customer_id as user_id", patch.proposed_sql)
            if patches:
                self.assertEqual(patches[0].preserved_output_aliases, 0)

    def test_refuses_a_star_projection_beside_the_renamed_column(self):
        """`*` passes the renamed column through, so patching the named use alone
        would silently drop the model's old output column."""
        asset = {
            "urn": "urn:orders_daily",
            "name": "orders_daily",
            "type": "DATASET",
            "platform": "dbt",
            "evidence": "column",
            "columns": ["buyer"],
        }
        refused = (
            "select *, user_id as buyer from orders",
            "select distinct *, user_id as buyer from orders",
            "select user_id as buyer, o.* from orders o",
            "select distinct on (user_id) *, user_id as buyer from orders",
            "select distinct on (user_id) * from orders order by user_id",
            "select user_id as buyer, * from orders",
            "select to_jsonb(o.*) as j, user_id as buyer from orders o",
            "select object_construct(*) as j, user_id as buyer from orders",
            "select {{ dbt_utils.star(from=ref('orders')) }}, user_id as buyer from orders",
            "{% set cols = dbt_utils.star(from=ref('orders')) %}"
            "select {{ cols }}, user_id as buyer from orders",
            "select {% for c in adapter.get_columns_in_relation(ref('orders')) %}"
            "{{ c.name }}, {% endfor %} user_id as buyer from orders",
        )
        allowed = (
            "select count(*) as n, user_id as buyer from orders group by user_id",
            "select user_id * 2 as buyer from orders",
            "select user_id as buyer, total * 100 from orders",
            "select 100 * total as cents, user_id as buyer from orders",
            "select user_id as buyer, 1.5 * total as t, -1 * total as u from orders",
            "select user_id as buyer, {{ var('rate') }} * total as t from orders",
            "select user_id as buyer, greatest(0, 2 * total) as t from orders",
            "select user_id as buyer, array[1, 2 * n] as a from orders",
            "select user_id as buyer, interval '1 day' * n as d from orders",
            "select user_id as buyer, '*' as s from orders -- , * from",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "models" / "orders_daily.sql"
            model.parent.mkdir()
            for sql, expected in [(s, 0) for s in refused] + [(s, 1) for s in allowed]:
                with self.subTest(sql=sql):
                    model.write_text(sql, encoding="utf-8")
                    patches, unresolved = plan_model_patches(
                        root, [asset], "user_id", "customer_id"
                    )
                    self.assertEqual(len(patches), expected)
                    if not expected:
                        self.assertIn("`*`", unresolved[0].reason)

    def _plan_one(self, sql, old, new, columns, mode="preserve"):
        asset = {
            "urn": "urn:orders_daily",
            "name": "orders_daily",
            "type": "DATASET",
            "platform": "dbt",
            "evidence": "column",
            "columns": columns,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._project(root, sql)
            return plan_model_patches(root, [asset], old, new, downstream_mode=mode)

    def test_refuses_a_name_that_is_also_something_other_than_a_column(self):
        """Found on public dbt projects: `date::date` became
        `order_date::order_date`, and `cast(x as date) as shipped_on` lost the
        output name that preserve mode promises to keep."""
        refused = (
            ("date", "select date::date as day from orders"),
            ("date", "select cast(date as date) as day from orders"),
            ("date", "select date as day, date '2026-01-01' as start from orders"),
            ("date", "select date as day, date(created_at) as made from orders"),
            ("month", "select month as m, extract(month from created_at) as n from orders"),
            ("day", "select day as d, created_at + interval '1' day as n from orders"),
            ("day", "select day as d, date_diff(day, a, b) as n from orders"),
            ("amount", "select struct(amount as amount) as pair from orders"),
            ("amount", "select struct(amount, tax) as pair from orders"),
            ("days", "select days as d, make_interval(days := 3) as n from orders"),
            ("date", "select date::date, total from orders"),
            ("date", "select convert(date, created_at) as d, date as e from orders"),
            ("date", "select cast(days as array<date>) as d, date as e from orders"),
            ("date", "select cast(days as map<string, date>) as d, date as e from orders"),
            ("user_id", "select {user_id: id} as pair, user_id as uid from orders"),
            ("status", "select status as s from raw.status"),
            ("status", "select status as s from orders status"),
            ("status", "select status as s from orders as status"),
            ("status", "select status.code as s, status as t from orders"),
            ("days", "select days as d, make_interval(days => 3) as n from orders"),
            ("shipped_on", "select cast(loaded_at as date) as shipped_on, "
                           "loaded_at - shipped_on as wait from orders"),
            ("shipped_on", "select max(loaded_at) shipped_on, "
                           "min(shipped_on) as first from orders"),
            ("shipped_on", "select case when a then b end shipped_on, "
                           "min(shipped_on) as first from orders"),
        )
        for old, sql in refused:
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, old, "renamed", ["d"])
                self.assertEqual(patches, ())
                self.assertIn("something other than a column", unresolved[0].reason)

    def test_still_patches_a_column_in_every_position_a_column_can_take(self):
        allowed = (
            "select user_id::text as buyer from orders",
            "select cast(user_id as text) as buyer from orders",
            "select o.user_id buyer from orders o where o.user_id is not null",
            "select case user_id when 1 then user_id else -user_id end as buyer from orders",
            "select substring(user_id from 2) as buyer from orders",
            "select extract(year from user_id) as buyer from orders",
            "select a || user_id as buyer from orders where user_id in (1, 2) and user_id > 0",
            "select sum(n) over (partition by user_id order by user_id desc) as t from orders",
            "select array[user_id, 2] as pair from orders group by user_id having user_id > 1",
            "select count(distinct user_id) as buyers from orders order by user_id limit 5",
            "select count(*) filter (where user_id like 'a%') as n from orders",
            "select distinct on (user_id) id, total from orders",
            "select user_id notnull as known from orders",
            "select make_interval(days => user_id) as wait from orders",
        )
        for sql in allowed:
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, "user_id", "customer_id", ["x"])
                self.assertEqual(unresolved, ())
                self.assertNotIn("user_id", patches[0].proposed_sql)

    def test_refuses_a_rename_to_a_name_the_model_already_uses(self):
        for mode in ("preserve", "propagate"):
            patches, unresolved = self._plan_one(
                "select user_id as buyer, payer as customer_id from orders",
                "user_id",
                "customer_id",
                ["buyer"],
                mode=mode,
            )
            self.assertEqual(patches, ())
            self.assertIn("already in use", unresolved[0].reason)

    def test_a_column_named_like_a_date_part_is_still_a_column(self):
        for old, sql in (
            ("date", "select date_trunc('month', date) as m from orders"),
            ("time", "select date_trunc('hour', time) as h from orders"),
            ("hour", "select date_trunc('day', hour) as d from orders"),
            ("date", "select date_diff('day', date, now()) as age from orders"),
        ):
            for mode in ("preserve", "propagate"):
                with self.subTest(sql=sql, mode=mode):
                    patches, unresolved = self._plan_one(sql, old, "renamed", ["x"], mode)
                    self.assertEqual(unresolved, ())
                    self.assertIn("renamed)", patches[0].proposed_sql.replace(",", ")"))

    def test_refuses_a_cast_type_in_propagate_mode_too(self):
        for sql in (
            "select\n    date::date,\n    total\nfrom orders\n",
            "select date::date as date from orders",
        ):
            for mode in ("preserve", "propagate"):
                with self.subTest(sql=sql, mode=mode):
                    patches, _unresolved = self._plan_one(sql, "date", "day", ["date"], mode)
                    self.assertEqual(patches, ())

    def test_refuses_a_qualifier_that_is_not_the_relation(self):
        for sql in (
            "select payload.user_id as uid from orders where user_id is not null",
            "select to_jsonb(o) as body, o.user_id as uid from orders o",
            "select o as body, o.user_id as uid from orders o",
            "select o::text as body, o.user_id as uid from orders o",
            "select json_agg(o order by o.total) as body, max(o.user_id) as uid from orders o",
        ):
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, "user_id", "customer_id", ["uid"])
                self.assertEqual(patches, ())
                self.assertIn("relation", unresolved[0].reason)
        for sql in (
            "select o.user_id as uid from orders o",
            "select orders.user_id as uid from analytics.orders",
            "select orders.user_id as uid from {{ ref('orders') }}",
            "select o.user_id as uid from {{ source('raw', 'orders') }} as o",
            "select 'web' as channel, 1 as one, o.user_id as uid from orders as o",
            "select count(*) as orders, max(user_id) as uid from orders",
        ):
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, "user_id", "customer_id", ["uid"])
                self.assertEqual(unresolved, ())

    def test_refuses_text_that_dialects_read_differently(self):
        for sql in (
            "select replace(a, '\\'', '') as a, user_id as uid from orders",
            "select replace(a, '\\'', '\\'') as a, user_id as uid from orders",
            "select user_id as uid from orders where key = \"user_id\"",
            "select \"USER_ID\" as uid from orders",
            "select user_id as uid from orders // the customer's rows",
            "# the customer's rows\nselect user_id as uid from orders",
            "# the customer's rows, by the shop's day\nselect user_id as uid from orders",
            "select\n    id, # the customer's key\n    user_id as uid,\n"
            "    total # the buyer's total\nfrom orders where user_id > 0",
        ):
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, "user_id", "customer_id", ["uid"])
                self.assertEqual(patches, ())
                self.assertEqual(len(unresolved), 1)

    def test_a_hash_inside_a_comment_or_an_operator_is_no_comment(self):
        for sql in (
            "{#\n    Orders, one row each.\n#}\nselect user_id as uid from orders",
            "/*\n# Orders\n*/\nselect user_id as uid from orders",
            "select payload #>> '{a}' as a, user_id as uid from orders",
        ):
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, "user_id", "customer_id", ["uid"])
                self.assertEqual(unresolved, ())
                self.assertIn("customer_id as uid", patches[0].proposed_sql)

    def test_propagate_mode_never_writes_the_same_output_twice(self):
        for first in ("user_id", "lower(user_id) as user_id", "user_id::text"):
            sql = f"select\n    {first},\n    user_id as customer_id,\n    total\nfrom orders\n"
            with self.subTest(first=first):
                patches, unresolved = self._plan_one(
                    sql, "user_id", "customer_id", ["user_id", "customer_id"], "propagate"
                )
                self.assertEqual(patches, ())
                self.assertIn("already in use", unresolved[0].reason)
        patches, _unresolved = self._plan_one(
            "select\n    user_id,\n    user_id as customer_id\nfrom orders\n",
            "user_id", "customer_id", ["user_id", "customer_id"],
        )
        self.assertIn(
            "customer_id as user_id,\n    customer_id as customer_id", patches[0].proposed_sql
        )

    def test_a_patch_that_fails_its_own_check_is_refused(self):
        with mock.patch(
            "lineage_agent.bundling._preserve_simple_output_alias",
            side_effect=lambda original, proposed, *_rest: (proposed, 1),
        ):
            patches, unresolved = self._plan_one(
                "select\n    user_id\nfrom orders\n", "user_id", "customer_id", ["user_id"]
            )
        self.assertEqual(patches, ())
        self.assertIn("its own check", unresolved[0].reason)

    def test_an_accented_name_is_one_name(self):
        patches, _unresolved = self._plan_one(
            "select pr\u00e9nom as first, nom as last from orders", "nom", "label", ["last"]
        )
        self.assertIn("pr\u00e9nom as first, label as last", patches[0].proposed_sql)

    def test_one_unreadable_model_does_not_stop_the_plan(self):
        assets = [
            {"urn": f"urn:{name}", "name": name, "type": "DATASET", "platform": "dbt",
             "evidence": "column", "columns": ["uid"]}
            for name in ("bad", "good")
        ]
        with tempfile.TemporaryDirectory() as directory:
            models = Path(directory) / "models"
            models.mkdir()
            (models / "bad.sql").write_text("select user_id, 'open from orders")
            (models / "good.sql").write_text("select user_id as uid from orders")
            patches, unresolved = plan_model_patches(
                directory, assets, "user_id", "customer_id"
            )
        self.assertEqual([patch.asset_name for patch in patches], ["good"])
        self.assertEqual([item.asset_name for item in unresolved], ["bad"])
        self.assertIn("Unterminated", unresolved[0].reason)

    def test_refuses_a_column_named_inside_jinja(self):
        """Jinja is copied, never rewritten, so a macro argument would keep the
        old name while the SQL around it changed."""
        refused = (
            "select {{ json_get('user_id', 'plan') }} as plan, user_id as buyer from orders",
            'select {{ truncate("user_id", 50) }} as short, user_id as buyer from orders',
            "select {{ dbt_utils.generate_surrogate_key(['user_id', 'day']) }} as k, "
            "user_id as buyer from orders",
            "{% set keys = ['user_id'] %}select user_id as buyer from orders",
            "{{ config(pre_hook=\"delete from log where user_id is null\") }}"
            "select user_id as buyer from orders",
        )
        for sql in refused:
            with self.subTest(sql=sql):
                patches, unresolved = self._plan_one(sql, "user_id", "customer_id", ["buyer"])
                self.assertEqual(patches, ())
                self.assertIn("inside a Jinja expression", unresolved[0].reason)

    def test_jinja_that_only_names_the_model_or_its_output_does_not_block(self):
        config = "{{ config(materialized='incremental', unique_key=['user_id']) }}\n"
        body = "select\n    user_id\nfrom {{ ref('user_id') }} {# user_id #}\n"
        patches, unresolved = self._plan_one(
            config + body, "user_id", "customer_id", ["user_id"]
        )
        self.assertEqual(unresolved, ())
        self.assertIn("customer_id as user_id", patches[0].proposed_sql)
        # The output keeps its name in preserve mode, so the key stays right. In
        # propagate mode the output is renamed and the key would be stale.
        patches, unresolved = self._plan_one(
            config + body, "user_id", "customer_id", ["user_id"], mode="propagate"
        )
        self.assertEqual(patches, ())
        self.assertIn("inside a Jinja expression", unresolved[0].reason)

    def test_accepts_a_model_that_already_exposes_the_new_name(self):
        for mode in ("preserve", "propagate"):
            patches, unresolved = self._plan_one(
                "select user_id as customer_id, total from orders order by customer_id",
                "user_id",
                "customer_id",
                ["customer_id"],
                mode=mode,
            )
            self.assertEqual(unresolved, ())
            self.assertIn("select customer_id as customer_id,", patches[0].proposed_sql)

    def test_preserve_mode_only_aliases_a_select_item(self):
        """A line that holds only the column can also sit in a CASE or a GROUP BY."""
        for sql in (
            "select\n    id\n    , user_id\n    , case\n        when guest then 0\n"
            "        else\n            user_id\n      end as buyer_id\nfrom orders\n",
            "select\n    count(*) as n, user_id from orders\ngroup by\n    user_id\n",
            "select\n    user_id,\n    user_id\nfrom orders\n",
        ):
            for columns in (["user_id", "buyer_id"], ["n"]):
                with self.subTest(sql=sql, columns=columns):
                    patches, unresolved = self._plan_one(
                        sql, "user_id", "customer_id", columns
                    )
                    self.assertEqual(patches, ())
                    self.assertIn("aliased safely", unresolved[0].reason)

    def test_preserve_mode_refuses_an_output_that_takes_the_column_s_name(self):
        """PostgreSQL names an unaliased cast, subscript or CASE after its column."""
        for item in (
            "user_id::text",
            "user_id[1]",
            "(user_id)",
            "case when guest then 0 else user_id end",
            "user_id::double precision",
            "cast(user_id as text)",
            'user_id collate "C"',
        ):
            with self.subTest(item=item):
                patches, unresolved = self._plan_one(
                    f"select {item}, total from orders", "user_id", "customer_id", ["total"]
                )
                self.assertEqual(patches, ())
                self.assertIn("aliased safely", unresolved[0].reason)
        for item in ("max(user_id)", "count(distinct user_id)",
                     "row_number() over (order by user_id)", "user_id buyer"):
            with self.subTest(item=item):
                patches, unresolved = self._plan_one(
                    f"select {item}, total from orders", "user_id", "customer_id", ["total"]
                )
                self.assertEqual(unresolved, ())

    def test_preserves_an_output_that_the_lineage_does_not_list(self):
        patches, unresolved = self._plan_one(
            "{{ config(materialized='table') }}\nselect\n    user_id,\n    total\n"
            "from orders\n",
            "user_id",
            "customer_id",
            ["total"],
        )
        self.assertEqual(unresolved, ())
        self.assertIn("customer_id as user_id,", patches[0].proposed_sql)
        patches, unresolved = self._plan_one(
            "{{ config(materialized='table') }}\nselect\n    user_id\n    , total\n"
            "from orders\n",
            "user_id",
            "customer_id",
            ["total"],
        )
        self.assertEqual(unresolved, ())
        self.assertIn("customer_id as user_id\n", patches[0].proposed_sql)

    def test_propagate_mode_renames_an_alias_only_when_it_carries_the_column(self):
        patches, unresolved = self._plan_one(
            "select coalesce(user_id, 0) as user_id from orders",
            "user_id",
            "customer_id",
            ["user_id"],
            mode="propagate",
        )
        self.assertEqual(unresolved, ())
        self.assertIn(
            "coalesce(customer_id, 0) as customer_id", patches[0].proposed_sql
        )
        patches, unresolved = self._plan_one(
            "select cast(loaded_at as date) as user_id, max(user_id) as m from orders",
            "user_id",
            "customer_id",
            ["m"],
            mode="propagate",
        )
        self.assertEqual(patches, ())
        self.assertIn("something other than a column", unresolved[0].reason)

    def test_refuses_sql_that_is_not_a_single_select(self):
        # A dbt model should be a SELECT. UPDATE/INSERT/DELETE/MERGE bodies
        # carry their own relation scoping that lexical rewriting cannot prove.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "update analytics.orders\n"
                "set user_id = o.user_id\n"
                "from legacy_accounts o\n"
                "where analytics.orders.id = o.order_id\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="propagate",
            )

            self.assertEqual(patches, ())
            self.assertEqual(len(unresolved), 1)
            self.assertIn("cannot prove column ownership", unresolved[0].reason)

    def test_patches_a_single_relation_model_that_uses_extract_from(self):
        # `extract(... from ...)` is a function argument, not a second FROM
        # relation. Counting it refused ordinary analytics models.
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "select\n"
                "    user_id,\n"
                "    extract(year from created_at) as order_year\n"
                "from analytics.orders\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
                downstream_mode="propagate",
            )

            self.assertEqual(unresolved, ())
            self.assertEqual(len(patches), 1)
            self.assertIn("customer_id", patches[0].proposed_sql)
            self.assertIn("extract(year from created_at)", patches[0].proposed_sql)

    def test_routes_cte_projection_to_manual_review_in_preserve_mode(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(
                root,
                "with base as (\n"
                "    select user_id from analytics.orders\n"
                ")\n"
                "select user_id from base\n",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
            )

            self.assertEqual(patches, ())
            self.assertEqual(len(unresolved), 1)
            self.assertIn("CTEs", unresolved[0].reason)

    def test_flags_ambiguous_model_paths_instead_of_guessing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(root, "select user_id\n")
            duplicate = root / "models" / "finance"
            duplicate.mkdir()
            (duplicate / "orders_daily.sql").write_text(
                "select user_id\n",
                encoding="utf-8",
            )

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
            )

            self.assertEqual(patches, ())
            self.assertIn("Multiple dbt model files", unresolved[0].reason)

    def test_flags_model_without_executable_reference(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self._project(root, "select 'user_id' as label\n")

            patches, unresolved = plan_model_patches(
                root,
                downstream_assets()[:1],
                "user_id",
                "customer_id",
            )

            self.assertEqual(patches, ())
            self.assertIn("no executable", unresolved[0].reason)


class ChangeBundleTests(unittest.TestCase):
    def test_writes_reviewable_bundle_without_modifying_target(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target-repo"
            model = target / "models" / "orders_daily.sql"
            model.parent.mkdir(parents=True)
            original = (
                "{{ config(materialized='table') }}\n\n"
                "-- Keep the user_id output documented.\n"
                "select\n"
                "    user_id,\n"
                "    sum(order_total) as total_revenue\n"
                "from {{ source('analytics', 'orders') }}\n"
                "where user_id is not null\n"
                "group by user_id\n"
            )
            model.write_text(original, encoding="utf-8")
            output = root / "bundle"

            bundle = build_change_bundle(
                result=generated_change(),
                source_urn=SOURCE_URN,
                instruction="rename user_id to customer_id",
                target_repos=target,
                output_dir=output,
            )

            self.assertEqual(model.read_text(encoding="utf-8"), original)
            self.assertEqual(len(bundle.patches), 1)
            self.assertEqual(len(bundle.unresolved), 1)
            self.assertTrue((output / "migration.sql").is_file())
            self.assertTrue((output / "impact-report.md").is_file())
            self.assertTrue((output / "campaign.html").is_file())
            self.assertTrue((output / "patches/models/orders_daily.sql.patch").is_file())
            proposed = (output / "proposed/models/orders_daily.sql").read_text(
                encoding="utf-8"
            )
            self.assertEqual(proposed.count("customer_id"), 3)
            self.assertIn("customer_id as user_id", proposed)
            self.assertIn("-- Keep the user_id output documented.", proposed)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schemaVersion"], 8)
            self.assertEqual(
                manifest["source"]["rename"],
                {"oldColumn": "user_id", "newColumn": "customer_id"},
            )
            self.assertEqual(len(manifest["lineageAssets"]), 2)
            self.assertEqual(manifest["dbtValidation"]["status"], "not-requested")
            self.assertFalse(manifest["safety"]["dbtValidationExecuted"])
            self.assertEqual(
                manifest["postgresValidation"]["status"], "not-requested"
            )
            self.assertFalse(
                manifest["safety"]["postgresMigrationValidationExecuted"]
            )
            self.assertFalse(
                manifest["safety"]["postgresMigrationValidationRequested"]
            )
            self.assertEqual(
                [read["tool"] for read in manifest["dataHubContext"]["reads"]],
                [
                    "list_schema_fields",
                    "get_lineage(column)",
                    "get_lineage(asset)",
                    "get_entities(ownership)",
                ],
            )
            self.assertEqual(
                len(manifest["dataHubContext"]["fingerprint"]["sha256"]),
                64,
            )
            self.assertEqual(len(manifest["reviewAssignments"]), 3)
            self.assertTrue(
                all(
                    route["routingStatus"] == "assigned"
                    for route in manifest["reviewAssignments"]
                )
            )
            self.assertEqual(
                next(
                    check
                    for check in manifest["validations"]
                    if check["id"] == "review-routing"
                )["status"],
                "passed",
            )
            self.assertEqual(manifest["downstreamPatches"][0]["replacementCount"], 3)
            self.assertEqual(
                manifest["downstreamPatches"][0]["preservedOutputAliases"],
                1,
            )
            self.assertEqual(
                manifest["downstreamPatches"][0][
                    "remainingExecutableOldIdentifiers"
                ],
                1,
            )
            self.assertEqual(manifest["downstreamColumnMode"], "preserve")
            self.assertFalse(manifest["safety"]["sqlExecuted"])
            self.assertFalse(manifest["safety"]["targetRepositoriesModified"])
            self.assertTrue(manifest["safety"]["humanReviewRequired"])
            self.assertFalse(
                manifest["safety"]["downstreamOutputContractMayChange"]
            )
            self.assertTrue(manifest["readyForReview"])
            self.assertTrue(
                all(
                    check["status"] != "failed"
                    for check in manifest["validations"]
                )
            )
            report = (output / "impact-report.md").read_text(encoding="utf-8")
            self.assertIn("## Generated downstream artifacts", report)
            self.assertIn("Revenue Dashboard", report)
            self.assertIn("preserve the one-hop dbt output contract", report)
            replay = (output / "campaign.html").read_text(encoding="utf-8")
            self.assertIn("RippleProof campaign review", replay)
            self.assertIn("orders_daily", replay)
            self.assertIn("Revenue Dashboard", replay)
            self.assertNotIn("https://fonts.googleapis.com", replay)

    def test_refuses_to_overwrite_existing_bundle(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target-repo"
            model = target / "models" / "orders_daily.sql"
            model.parent.mkdir(parents=True)
            model.write_text("select user_id\n", encoding="utf-8")
            output = root / "bundle"
            output.mkdir()

            with self.assertRaisesRegex(FileExistsError, "already exists"):
                build_change_bundle(
                    result=generated_change(),
                    source_urn=SOURCE_URN,
                    instruction="rename user_id to customer_id",
                    target_repos=target,
                    output_dir=output,
                )

    def test_requested_postgres_validation_failure_blocks_review(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            target = root / "target-repo"
            model = target / "models" / "orders_daily.sql"
            model.parent.mkdir(parents=True)
            model.write_text(
                "select user_id from {{ source('analytics', 'orders') }}\n",
                encoding="utf-8",
            )
            output = root / "bundle"

            bundle = build_change_bundle(
                result=generated_change(),
                source_urn=SOURCE_URN,
                instruction="rename user_id to customer_id",
                target_repos=target,
                output_dir=output,
                validate_postgres=True,
                docker_executable=root / "missing-docker",
            )
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))

            self.assertEqual(bundle.postgres_validation.status, "failed")
            self.assertFalse(bundle.ready_for_review)
            self.assertEqual(manifest["postgresValidation"]["status"], "failed")
            self.assertTrue(
                manifest["safety"]["postgresMigrationValidationRequested"]
            )
            self.assertFalse(
                manifest["safety"]["postgresMigrationValidationExecuted"]
            )
            self.assertEqual(
                next(
                    check
                    for check in manifest["validations"]
                    if check["id"] == "postgres-migration"
                )["status"],
                "failed",
            )

    def test_refuses_to_write_bundle_inside_target_repository(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "target-repo"
            model = target / "models" / "orders_daily.sql"
            model.parent.mkdir(parents=True)
            model.write_text("select user_id\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "outside the target repository"):
                build_change_bundle(
                    result=generated_change(),
                    source_urn=SOURCE_URN,
                    instruction="rename user_id to customer_id",
                    target_repos=target,
                    output_dir=target / "generated",
                )


class RepairCampaignPlanningTests(unittest.TestCase):
    def _project(
        self,
        root: Path,
        name: str,
        model_path: str,
        sql: str,
        *,
        model_name: str,
        alias: str,
    ) -> Path:
        project = root / name
        model = project / model_path
        model.parent.mkdir(parents=True)
        model.write_text(sql, encoding="utf-8")
        manifest = {
            "nodes": {
                f"model.{name}.{model_name}": {
                    "resource_type": "model",
                    "name": model_name,
                    "alias": alias,
                    "original_file_path": model_path,
                    "relation_name": f'"analytics"."{alias}"',
                }
            }
        }
        target = project / "target"
        target.mkdir()
        (target / "manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        schema = model.parent / "schema.yml"
        schema.write_text(
            "version: 2\n\n"
            "models:\n"
            f"  - name: {model_name}\n"
            "    columns:\n"
            "      - name: user_id\n"
            "        description: Stable identifier.\n",
            encoding="utf-8",
        )
        return project

    def _multi_hop_assets(self):
        return [
            {
                "urn": DBT_URN,
                "type": "DATASET",
                "name": "orders_daily_alias",
                "platform": "dbt",
                "degree": 1,
                "columns": ("user_id",),
                "evidence": "column",
            },
            {
                "urn": "urn:li:dataset:(urn:li:dataPlatform:dbt,board_revenue,PROD)",
                "type": "DATASET",
                "name": "board_revenue_alias",
                "platform": "dbt",
                "degree": 2,
                "columns": ("user_id",),
                "evidence": "column",
            },
        ]

    def test_preserve_mode_patches_only_the_boundary_and_protects_transitive_models(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            warehouse = self._project(
                root,
                "warehouse",
                "models/core/orders_rollup.sql",
                "select\n    user_id,\n    sum(total) as total\nfrom source\ngroup by user_id\n",
                model_name="orders_rollup",
                alias="orders_daily_alias",
            )
            finance = self._project(
                root,
                "finance-metrics",
                "models/revenue/board_revenue.sql",
                "select\n    user_id,\n    sum(total) as total\n"
                "from {{ ref('orders_rollup') }}\ngroup by user_id\n",
                model_name="board_revenue",
                alias="board_revenue_alias",
            )

            _projects, patches, protected, unresolved = plan_repair_campaign(
                (warehouse, finance),
                self._multi_hop_assets(),
                "user_id",
                "customer_id",
                "preserve",
            )

            self.assertEqual(len(patches), 1)
            self.assertEqual(patches[0].repository, "warehouse")
            self.assertEqual(patches[0].discovery, "dbt-manifest")
            self.assertIn("customer_id as user_id", patches[0].proposed_sql)
            self.assertEqual(len(protected), 1)
            self.assertEqual(protected[0].asset_name, "board_revenue_alias")
            self.assertEqual(unresolved, ())

    def test_propagate_mode_patches_confirmed_models_across_repositories(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            warehouse = self._project(
                root,
                "warehouse",
                "models/core/orders_rollup.sql",
                "select\n    user_id\nfrom source\n",
                model_name="orders_rollup",
                alias="orders_daily_alias",
            )
            finance = self._project(
                root,
                "finance-metrics",
                "models/revenue/board_revenue.sql",
                "select\n    user_id\nfrom upstream\n",
                model_name="board_revenue",
                alias="board_revenue_alias",
            )
            output = root / "bundle"
            result = generated_change()
            result.impact.downstream = self._multi_hop_assets()

            bundle = build_change_bundle(
                result=result,
                source_urn=SOURCE_URN,
                instruction="rename user_id to customer_id",
                target_repos=(warehouse, finance),
                output_dir=output,
                downstream_mode="propagate",
            )

            self.assertEqual(len(bundle.patches), 2)
            self.assertEqual(len(bundle.contract_patches), 2)
            self.assertEqual(bundle.protected, ())
            self.assertEqual(bundle.unresolved, ())
            self.assertTrue(bundle.ready_for_review)
            self.assertTrue(
                (output / "patches/warehouse/models/core/orders_rollup.sql.patch").is_file()
            )
            self.assertTrue(
                (
                    output
                    / "patches/finance-metrics/models/revenue/board_revenue.sql.patch"
                ).is_file()
            )
            self.assertTrue(
                (output / "patches/warehouse/models/core/schema.yml.patch").is_file()
            )
            self.assertTrue(
                (
                    output
                    / "patches/finance-metrics/models/revenue/schema.yml.patch"
                ).is_file()
            )
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                manifest["targetRepositories"], ["warehouse", "finance-metrics"]
            )
            self.assertEqual(len(manifest["contractPatches"]), 2)
            self.assertTrue(manifest["safety"]["transitiveConsumersModified"])

    def test_bundle_emits_one_complete_patch_for_a_shared_schema_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            warehouse = root / "warehouse"
            models = warehouse / "models"
            models.mkdir(parents=True)
            (models / "orders_daily.sql").write_text(
                "select user_id from upstream\n", encoding="utf-8"
            )
            (models / "customer_revenue.sql").write_text(
                "select user_id from upstream\n", encoding="utf-8"
            )
            schema = models / "schema.yml"
            schema.write_text(
                "version: 2\n"
                "models:\n"
                "  - name: orders_daily\n"
                "    columns:\n"
                "      - name: user_id\n"
                "  - name: customer_revenue\n"
                "    columns:\n"
                "      - name: user_id\n",
                encoding="utf-8",
            )
            target = warehouse / "target"
            target.mkdir()
            (target / "manifest.json").write_text(
                json.dumps(
                    {
                        "nodes": {
                            "model.warehouse.orders_daily": {
                                "resource_type": "model",
                                "name": "orders_daily",
                                "alias": "orders_daily",
                                "original_file_path": "models/orders_daily.sql",
                            },
                            "model.warehouse.customer_revenue": {
                                "resource_type": "model",
                                "name": "customer_revenue",
                                "alias": "customer_revenue",
                                "original_file_path": "models/customer_revenue.sql",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            first_urn = DBT_URN
            second_urn = (
                "urn:li:dataset:(urn:li:dataPlatform:dbt,customer_revenue,PROD)"
            )
            assets = [
                {
                    "urn": first_urn,
                    "type": "DATASET",
                    "name": "orders_daily",
                    "platform": "dbt",
                    "degree": 1,
                    "columns": ("user_id",),
                    "evidence": "column",
                },
                {
                    "urn": second_urn,
                    "type": "DATASET",
                    "name": "customer_revenue",
                    "platform": "dbt",
                    "degree": 1,
                    "columns": ("user_id",),
                    "evidence": "column",
                },
            ]
            result = generated_change()
            result.impact.downstream = assets
            output = root / "bundle"

            bundle = build_change_bundle(
                result=result,
                source_urn=SOURCE_URN,
                instruction="rename user_id to customer_id",
                target_repos=warehouse,
                output_dir=output,
                downstream_mode="propagate",
            )

            self.assertTrue(bundle.ready_for_review)
            self.assertEqual(len(bundle.contract_patches), 1)
            self.assertEqual(
                bundle.contract_patches[0].asset_urns,
                (first_urn, second_urn),
            )
            proposed = output / "proposed/models/schema.yml"
            diff = output / "patches/models/schema.yml.patch"
            self.assertEqual(proposed.read_text(encoding="utf-8").count("customer_id"), 2)
            self.assertEqual(diff.read_text(encoding="utf-8").count("+      - name: customer_id"), 2)
            manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["contractPatches"]), 1)
            self.assertEqual(
                manifest["contractPatches"][0]["assetUrns"],
                [first_urn, second_urn],
            )
            self.assertEqual(schema.read_text(encoding="utf-8").count("user_id"), 2)

    def test_explicit_model_map_resolves_and_hashes_an_ambiguous_asset(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary = self._project(
                root,
                "primary",
                "models/identity_primary.sql",
                "select user_id from upstream\n",
                model_name="identity_primary",
                alias="orders_daily_alias",
            )
            shadow = self._project(
                root,
                "shadow",
                "models/identity_shadow.sql",
                "select 'shadow-only' as user_id\n",
                model_name="identity_shadow",
                alias="orders_daily_alias",
            )
            result = generated_change()
            result.impact.downstream = [self._multi_hop_assets()[0]]

            blocked = build_change_bundle(
                result=result,
                source_urn=SOURCE_URN,
                instruction="rename user_id to customer_id",
                target_repos=(primary, shadow),
                output_dir=root / "blocked",
                downstream_mode="propagate",
            )
            self.assertFalse(blocked.ready_for_review)
            self.assertEqual(blocked.patches, ())
            self.assertEqual(
                next(
                    check
                    for check in blocked.validations
                    if check.check_id == "model-mapping"
                ).status,
                "failed",
            )

            resolved = build_change_bundle(
                result=result,
                source_urn=SOURCE_URN,
                instruction="rename user_id to customer_id",
                target_repos=(primary, shadow),
                output_dir=root / "resolved",
                downstream_mode="propagate",
                model_maps={
                    DBT_URN: "primary/models/identity_primary.sql",
                },
            )
            self.assertTrue(resolved.ready_for_review)
            self.assertEqual(len(resolved.patches), 1)
            self.assertEqual(len(resolved.model_mapping_resolutions), 1)
            manifest = json.loads(
                (root / "resolved/manifest.json").read_text(encoding="utf-8")
            )
            decision = manifest["modelMappingResolutions"][0]
            self.assertEqual(
                decision["selectedCandidate"],
                "primary/models/identity_primary.sql",
            )
            self.assertEqual(
                decision["unselectedCandidates"],
                ["shadow/models/identity_shadow.sql"],
            )
            self.assertEqual(len(decision["resolutionSha256"]), 64)

    def test_manifest_candidate_does_not_hide_filename_candidate_in_another_repo(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manifest_repo = self._project(
                root,
                "manifest-repo",
                "models/manifest_model.sql",
                "select user_id from upstream\n",
                model_name="manifest_model",
                alias="orders_daily_alias",
            )
            filename_repo = self._project(
                root,
                "filename-repo",
                "models/unrelated.sql",
                "select 1 as unrelated\n",
                model_name="unrelated",
                alias="unrelated",
            )
            hidden = filename_repo / "models" / "orders_daily_alias.sql"
            hidden.write_text("select user_id from upstream\n", encoding="utf-8")

            _projects, patches, protected, unresolved = plan_repair_campaign(
                (manifest_repo, filename_repo),
                [self._multi_hop_assets()[0]],
                "user_id",
                "customer_id",
                "propagate",
            )

            self.assertEqual(patches, ())
            self.assertEqual(protected, ())
            self.assertEqual(len(unresolved), 1)
            self.assertTrue(unresolved[0].reason.startswith(AMBIGUOUS_MODEL_PREFIX))
            self.assertIn("manifest-repo/models/manifest_model.sql", unresolved[0].reason)
            self.assertIn("filename-repo/models/orders_daily_alias.sql", unresolved[0].reason)

    def test_model_map_must_select_an_exact_discovered_candidate(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            first = self._project(
                root,
                "first",
                "models/identity_first.sql",
                "select user_id from upstream\n",
                model_name="identity_first",
                alias="orders_daily_alias",
            )
            second = self._project(
                root,
                "second",
                "models/identity_second.sql",
                "select user_id from upstream\n",
                model_name="identity_second",
                alias="orders_daily_alias",
            )

            with self.assertRaisesRegex(ValueError, "exactly one discovered candidate"):
                plan_repair_campaign(
                    (first, second),
                    [self._multi_hop_assets()[0]],
                    "user_id",
                    "customer_id",
                    "propagate",
                    {DBT_URN: "second/models/not-the-model.sql"},
                )

    def test_model_map_parser_is_strict(self):
        self.assertEqual(
            parse_model_maps((f"{DBT_URN}=warehouse/models/orders_daily.sql",)),
            {DBT_URN: "warehouse/models/orders_daily.sql"},
        )
        with self.assertRaisesRegex(ValueError, "Duplicate model mapping"):
            parse_model_maps(
                (
                    f"{DBT_URN}=warehouse/models/orders_daily.sql",
                    f"{DBT_URN}=shadow/models/orders_daily.sql",
                )
            )

    def test_preserve_mode_does_not_claim_protection_without_a_hop_distance(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            warehouse = self._project(
                root,
                "warehouse",
                "models/core/orders_rollup.sql",
                "select\n    user_id\nfrom source\n",
                model_name="orders_rollup",
                alias="orders_daily_alias",
            )
            asset = self._multi_hop_assets()[0]
            asset["degree"] = None

            _projects, patches, protected, unresolved = plan_repair_campaign(
                warehouse,
                [asset],
                "user_id",
                "customer_id",
                "preserve",
            )

            self.assertEqual(patches, ())
            self.assertEqual(protected, ())
            self.assertIn("hop distance", unresolved[0].reason)

    def test_preserve_mode_does_not_use_an_unrelated_same_degree_boundary(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            warehouse = self._project(
                root,
                "warehouse",
                "models/orders_rollup.sql",
                "select\n    user_id\nfrom source\n",
                model_name="orders_rollup",
                alias="orders_daily_alias",
            )
            finance = self._project(
                root,
                "finance",
                "models/board_revenue.sql",
                "select\n    user_id\nfrom {{ ref('unrelated_boundary') }}\n",
                model_name="board_revenue",
                alias="board_revenue_alias",
            )
            assets = self._multi_hop_assets()
            assets.insert(
                1,
                {
                    "urn": "urn:li:dataset:(urn:li:dataPlatform:snowflake,unrelated_boundary,PROD)",
                    "type": "DATASET",
                    "name": "unrelated_boundary",
                    "platform": "snowflake",
                    "degree": 1,
                    "columns": ("user_id",),
                    "evidence": "column",
                },
            )

            _projects, patches, protected, unresolved = plan_repair_campaign(
                (warehouse, finance),
                assets,
                "user_id",
                "customer_id",
                "preserve",
            )

            self.assertEqual(len(patches), 1)
            self.assertEqual(protected, ())
            reasons = {asset.asset_name: asset.reason for asset in unresolved}
            self.assertIn("confirmed dbt datasets only", reasons["unrelated_boundary"])
            self.assertIn("exact local dbt ref path", reasons["board_revenue_alias"])


if __name__ == "__main__":
    unittest.main()
