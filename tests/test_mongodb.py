"""MongoDB: every read is filtered, every write is refused, and stored data never becomes code.

Two halves. The rewriter is a pure function and is tested without a database. What only a server
can prove - that the denied field is really gone, that the row filter holds through a `$facet`, that
a cross-database join returns the right documents - runs when `MONGODB_TEST_URI` names a throwaway
server, and is skipped otherwise.
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

pytest.importorskip("pymongo")

from qlar_data_gateway.config import ConfigError, DatabaseSettings, load_settings  # noqa: E402
from qlar_data_gateway.executor import execute  # noqa: E402
from qlar_data_gateway.mongo_guard import (  # noqa: E402
    AccessPolicy,
    Rewriter,
    StatementInvalid,
    StatementRejected,
    parse_statement,
)
from qlar_data_gateway.mongo_query import DocumentCursor, values_at  # noqa: E402

POLICY = AccessPolicy(
    databases=frozenset({"shop", "crm"}), denied_fields={"crm.people": ("nik", "contact.phone")}
)
FILTERS: dict[str, Any] = {
    "shop.orders": {"match": {"tenant": "t1"}},
    "shop.lines": {
        "via": {
            "collection": "shop.orders",
            "localField": "orderId",
            "foreignField": "_id",
            "match": {"tenant": "t1"},
        }
    },
    "crm.people": {"match": {"tenant": "t1"}},
    "shop.products": None,
}


def rewrite(pipeline: list[Any], database: str = "shop", filters: dict[str, Any] | None = None) -> list[Any]:
    return Rewriter(POLICY, filters).rewrite(database, pipeline)


class TestStages:
    @pytest.mark.parametrize(
        "stage",
        [
            {"$out": "x"},
            {"$merge": "x"},
            {"$currentOp": {}},
            {"$collStats": {}},
            {"$listSessions": {}},
            {"$graphLookup": {}},
            {"$documents": []},
            {"$changeStream": {}},
            {"$somethingNew": {}},
        ],
    )
    def test_a_stage_that_is_not_listed_is_refused(self, stage):
        with pytest.raises(StatementRejected):
            rewrite([stage])

    @pytest.mark.parametrize(
        "pipeline",
        [
            [{"$project": {"x": {"$function": {"body": "", "args": [], "lang": "js"}}}}],
            [{"$match": {"$where": "true"}}],
            [{"$group": {"_id": None, "x": {"$accumulator": {}}}}],
            [{"$facet": {"a": [{"$project": {"x": {"$cond": [1, {"$function": {}}, 0]}}}]}}],
            [{"$unionWith": {"coll": "orders", "pipeline": [{"$merge": "x"}]}}],
            [{"$lookup": {"from": "orders", "pipeline": [{"$out": "x"}], "as": "y"}}],
        ],
    )
    def test_javascript_and_writes_are_refused_at_any_depth(self, pipeline):
        with pytest.raises(StatementRejected):
            rewrite(pipeline)

    def test_an_honest_pipeline_is_left_alone(self):
        pipeline = [{"$match": {"a": 1}}, {"$group": {"_id": "$b", "n": {"$sum": 1}}}, {"$sort": {"n": -1}}]
        assert rewrite(pipeline) == pipeline

    def test_a_stage_with_two_operators_is_a_correctable_mistake(self):
        with pytest.raises(StatementInvalid):
            rewrite([{"$match": {}, "$limit": 1}])

    def test_nesting_is_bounded(self):
        inner: list[Any] = []
        for _ in range(8):
            inner = [{"$unionWith": {"coll": "orders", "pipeline": inner}}]
        with pytest.raises(StatementRejected, match="nested"):
            rewrite(inner)


class TestCollections:
    @pytest.mark.parametrize("name", ["admin.system.users", "local.oplog.rs", "shop.system.views", "other.x"])
    def test_only_configured_databases_and_never_system_collections(self, name):
        assert not POLICY.permits(name)

    def test_the_allowlist_reaches_into_lookups(self):
        policy = AccessPolicy(databases=frozenset({"shop"}), allowlist=frozenset({"shop.orders"}))
        with pytest.raises(StatementRejected, match="shop.secrets"):
            Rewriter(policy, None).rewrite(
                "shop", [{"$lookup": {"from": "secrets", "pipeline": [], "as": "x"}}]
            )


class TestPrefix:
    def test_denied_fields_go_before_the_row_filter(self):
        assert Rewriter(POLICY, FILTERS).prefix("crm.people") == [
            {"$unset": ["nik", "contact.phone"]},
            {"$match": {"tenant": "t1"}},
        ]

    @pytest.mark.parametrize(
        "pipeline",
        [
            [{"$unionWith": "orders"}],
            [{"$unionWith": {"coll": "orders", "pipeline": []}}],
            [{"$lookup": {"from": "orders", "localField": "a", "foreignField": "_id", "as": "x"}}],
            [{"$lookup": {"from": "shop.orders", "pipeline": [], "as": "x"}}],
            [{"$facet": {"a": [{"$unionWith": "orders"}]}}],
            [{"$lookup": {"from": "products", "pipeline": [{"$unionWith": "orders"}], "as": "x"}}],
        ],
    )
    def test_every_other_way_to_open_a_collection_is_filtered_too(self, pipeline):
        assert '{"$match": {"tenant": "t1"}}' in json.dumps(rewrite(pipeline, filters=FILTERS))

    def test_a_collection_without_a_rule_is_refused_once_there_are_rules(self):
        with pytest.raises(StatementRejected, match="no access"):
            rewrite([{"$unionWith": "invoices"}], filters=FILTERS)

    def test_a_child_is_filtered_through_its_parent(self):
        lookup, match, unset = Rewriter(POLICY, FILTERS).prefix("shop.lines")
        assert lookup["$lookup"]["pipeline"][0] == {"$match": {"tenant": "t1"}}
        assert match == {"$match": {"__qlar_access": {"$ne": []}}} and unset == {"$unset": "__qlar_access"}

    def test_a_list_of_rules_must_all_hold(self):
        rule = [{"match": {"tenant": "t1"}}, {"match": {"region": "x"}}]
        assert Rewriter(POLICY, {"shop.orders": rule}).prefix("shop.orders") == [
            {"$match": {"tenant": "t1"}},
            {"$match": {"region": "x"}},
        ]

    @pytest.mark.parametrize(
        "rule", [{"stages": []}, {"match": {"a": 1}, "via": {}}, [], {"match": {"$where": "1"}}]
    )
    def test_a_rule_that_is_not_understood_fails_closed(self, rule):
        with pytest.raises(StatementRejected):
            Rewriter(POLICY, {"shop.orders": rule}).prefix("shop.orders")


def test_dates_arrive_as_dates():
    match = '{"$match":{"at":{"$gte":{"$date":"2026-01-01T00:00:00Z"}}}}'
    text = f'{{"collection":"shop.orders","pipeline":[{match}]}}'
    assert parse_statement(text).pipeline[0]["$match"]["at"]["$gte"].year == 2026


@pytest.mark.parametrize(
    "text", ["SELECT 1", "[]", '{"collection":"shop.orders","pipeline":[],"filters":[]}']
)
def test_anything_but_a_statement_is_refused(text):
    with pytest.raises(StatementRejected):
        parse_statement(text)


def test_columns_are_the_union_of_all_documents():
    cursor = DocumentCursor([{"a": 1}, {"a": 2, "b": "x"}])
    assert [name for name, _ in cursor.description] == ["a", "b"]
    assert [cursor.fetchone(), cursor.fetchone(), cursor.fetchone()] == [[1, None], [2, "x"], None]


def test_values_are_found_inside_arrays():
    assert values_at({"items": [{"sku": "a"}, {"sku": "b"}, {}]}, "items.sku") == ["a", "b"]


class TestDeniedFieldsFile:
    def _env(self, monkeypatch, path):
        for name, value in {
            "QLAR_BASE_URL": "https://q.test/api/data-gateway",
            "DB_PROVIDER": "mongodb",
            "DB_HOST": "h",
            "DB_NAME": "crm",
            "DB_USER": "u",
            "DB_PASSWORD": "p",
            "MONGODB_DENIED_FIELDS_FILE": str(path),
        }.items():
            monkeypatch.setenv(name, value)

    def test_it_is_read(self, tmp_path, monkeypatch):
        (tmp_path / "d.json").write_text('{"crm.people": ["nik"]}')
        self._env(monkeypatch, tmp_path / "d.json")
        assert load_settings(None).database.denied_fields == {"crm.people": ("nik",)}

    @pytest.mark.parametrize(
        "content", [None, "nonsense", '["nik"]', '{"people": ["nik"]}', '{"crm.people": "nik"}']
    )
    def test_a_missing_or_malformed_file_stops_the_gateway(self, tmp_path, monkeypatch, content):
        if content is not None:
            (tmp_path / "d.json").write_text(content)
        self._env(monkeypatch, tmp_path / "d.json")
        with pytest.raises(ConfigError):
            load_settings(None)


URI = os.environ.get("MONGODB_TEST_URI", "")


@pytest.fixture(scope="module")
def settings():
    from pymongo import MongoClient
    from pymongo.uri_parser import parse_uri

    client: Any = MongoClient(URI)
    shop, crm = client["qlar_gw_test_shop"], client["qlar_gw_test_crm"]
    for database in (shop, crm):
        client.drop_database(database.name)
    shop.orders.insert_many(
        [
            {
                "_id": i,
                "tenant": f"t{i % 2}",
                "personId": f"p{i % 3}",
                "total": str(i * 10),
                "tags": ["$$NOW", {"$add": [1, 2]}],
            }
            for i in range(12)
        ]
    )
    shop.lines.insert_many([{"_id": i, "orderId": i % 12, "qty": 1} for i in range(24)])
    crm.people.insert_many(
        [{"_id": f"p{i}", "name": f"Person {i}", "nik": "SECRET", "tenant": f"t{i % 2}"} for i in range(3)]
    )
    parsed = parse_uri(URI)
    host, port = parsed["nodelist"][0]
    yield DatabaseSettings(
        provider="mongodb",
        host=host,
        port=port,
        database=f"{shop.name},{crm.name}",
        user=parsed["username"],
        password=parsed["password"],
        options={"directconnection": "true"},
        denied_fields={f"{crm.name}.people": ("nik",)},
    )
    for database in (shop, crm):
        client.drop_database(database.name)


@pytest.mark.skipif(not URI, reason="MONGODB_TEST_URI is not set")
class TestAgainstAServer:
    def run(self, settings, collection, pipeline, filters=None, max_rows=100):
        body = {"collection": f"qlar_gw_test_{collection}", "pipeline": pipeline}
        if filters is not None:
            body["filters"] = {f"qlar_gw_test_{name}": rule for name, rule in filters.items()}
        return execute(json.dumps(body), settings, max_rows=max_rows)

    def names(self, result):
        return [column["name"] for column in result.columns]

    def test_join_across_databases_keeps_whole_documents(self, settings):
        result = self.run(
            settings,
            "shop.orders",
            [
                {"$match": {"_id": 1}},
                {
                    "$lookup": {
                        "from": "qlar_gw_test_crm.people",
                        "localField": "personId",
                        "foreignField": "_id",
                        "pipeline": [{"$project": {"_id": 0, "name": 1}}],
                        "as": "person",
                    }
                },
                {"$unwind": "$person"},
            ],
        )
        row = dict(zip(self.names(result), result.rows[0], strict=True))
        assert row["person"] == {"name": "Person 1"} and row["total"] == "10"
        # Stored text that looks like an expression came back as the text it is.
        assert row["tags"] == ["$$NOW", {"$add": [1, 2]}]

    @pytest.mark.parametrize(
        "expression",
        [
            "$$ROOT",
            {"$objectToArray": "$$ROOT"},
            {"$getField": "nik"},
            {"$getField": {"$concat": ["n", "ik"]}},
            "$nik",
        ],
    )
    def test_a_denied_field_cannot_be_reached(self, settings, expression):
        result = self.run(settings, "crm.people", [{"$project": {"x": expression}}])
        assert result.status == "ok" and "SECRET" not in json.dumps(result.rows)

    def test_a_denied_field_is_gone_from_a_joined_document(self, settings):
        result = self.run(
            settings,
            "shop.orders",
            [
                {
                    "$lookup": {
                        "from": "qlar_gw_test_crm.people",
                        "localField": "personId",
                        "foreignField": "_id",
                        "as": "p",
                    }
                }
            ],
        )
        assert "Person" in json.dumps(result.rows) and "SECRET" not in json.dumps(result.rows)

    @pytest.mark.parametrize(
        "pipeline",
        [
            [{"$group": {"_id": "$tenant"}}],
            [{"$unionWith": "orders"}, {"$group": {"_id": "$tenant"}}],
            [{"$facet": {"a": [{"$unionWith": "orders"}, {"$group": {"_id": "$tenant"}}]}}],
            [{"$match": {"$or": [{"tenant": "t0"}, {"tenant": "t1"}]}}, {"$group": {"_id": "$tenant"}}],
        ],
    )
    def test_the_row_filter_holds(self, settings, pipeline):
        text = json.dumps(
            self.run(settings, "shop.orders", pipeline, {"shop.orders": {"match": {"tenant": "t1"}}}).rows
        )
        assert "t1" in text and "t0" not in text

    def test_a_child_collection_is_filtered_through_its_parent(self, settings):
        rule = {
            "via": {
                "collection": "orders",
                "localField": "orderId",
                "foreignField": "_id",
                "match": {"tenant": "t1"},
            }
        }
        result = self.run(settings, "shop.lines", [{"$count": "n"}], {"shop.lines": rule})
        assert result.rows == [[12]]

    def test_the_schema_reports_hints_but_no_denied_field(self, settings):
        result = execute('{"op":"fields"}', settings, max_rows=1000, catalog_only=True)
        notes = {(row[1], row[2]): row[5] for row in result.rows}
        assert notes[("orders", "total")] == "number stored as text"
        assert ("people", "name") in notes and ("people", "nik") not in notes

    def test_a_relation_is_confirmed_by_the_data(self, settings):
        result = execute('{"op":"relations"}', settings, max_rows=1000, catalog_only=True)
        assert [
            "qlar_gw_test_shop",
            "lines",
            "orderId",
            "qlar_gw_test_shop.orders",
            "_id",
            100,
            "name",
        ] in result.rows

    def test_failures_keep_their_category(self, settings):
        assert (
            self.run(settings, "shop.orders", [{"$project": {"x": {"$nope": 1}}}]).error["category"]
            == "sql_error"
        )
        assert self.run(settings, "shop.orders", [{"$out": "x"}]).error["category"] == "rejected"
        assert self.run(settings, "shop.orders", [{}]).error["driverCode"] == "INVALID_PIPELINE"

    def test_the_row_ceiling_is_reported(self, settings):
        result = self.run(settings, "shop.orders", [], max_rows=5)
        assert result.row_count == 5 and result.truncated
