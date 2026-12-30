"""What a MongoDB statement may do, and what is added to it before it runs.

MongoDB has no SQL and no read-only transaction, so the SQL guard's layers do not apply. The
statement Qlar sends is JSON - a collection and an aggregation pipeline - and this module is
the equivalent safety net, under the same assumption: **Qlar may be hostile**.

1. **An allowlist of stages.** `$out`, `$merge`, `$currentOp` and anything MongoDB adds later
   are refused because they are not on the list, not because someone remembered to ban them.
2. **No server-side JavaScript.** `$function`, `$accumulator` and `$where` were measured to run
   for an account holding nothing but the `read` role, so the account does not stop them.
3. **Every read of a collection gets the same prefix** - the operator's denied fields are
   removed, then Qlar's row filter is applied. "Every" is the whole point: `$lookup`,
   `$unionWith` and `$facet` each open another read, and a filter placed only at the top of a
   pipeline is bypassed by all three.

Removing denied fields *before* anything else sees the document is what makes `$$ROOT`,
`$objectToArray` and `$getField` harmless: by then the field no longer exists.

The strongest layer is outside this module: a database account with the `read` role only.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

ALLOWED_STAGES = frozenset(
    {
        "$match",
        "$project",
        "$addFields",
        "$set",
        "$unset",
        "$group",
        "$sort",
        "$limit",
        "$skip",
        "$unwind",
        "$lookup",
        "$unionWith",
        "$count",
        "$facet",
        "$bucket",
        "$bucketAuto",
        "$sortByCount",
        "$replaceRoot",
        "$replaceWith",
        "$setWindowFields",
    }
)

# Stages that are safe inside a cross-database $lookup, which the gateway answers itself for all
# keys at once: anything that groups, sorts or limits would act on the whole set, not per document.
PER_DOCUMENT_STAGES = frozenset({"$match", "$project", "$addFields", "$set", "$unset"})

FORBIDDEN_OPERATORS = frozenset({"$function", "$accumulator", "$where", "$out", "$merge"})

MAX_NESTING = 4
MAX_STAGES = 100


class StatementRejected(Exception):
    """Policy: the statement must not run, and rewriting it is not going to help."""


class StatementInvalid(Exception):
    """A mistake in the pipeline. Reported as a query error, so Qlar may correct it once."""


@dataclass(frozen=True)
class AccessPolicy:
    """What this gateway lets anyone read, whatever Qlar asks. Comes from the operator."""

    databases: frozenset[str]
    allowlist: frozenset[str] = frozenset()  # lower-cased `database.collection`; empty = all
    denied_fields: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def permits(self, full_name: str) -> bool:
        database, _, collection = full_name.partition(".")
        if database not in self.databases or not collection or collection.startswith("system."):
            return False
        return not self.allowlist or full_name.lower() in self.allowlist


@dataclass(frozen=True)
class Statement:
    collection: str
    pipeline: list[dict[str, Any]]
    # None = no row-level security. A dict = every collection read must be listed in it.
    filters: dict[str, Any] | None


def parse_statement(text: str) -> Statement:
    """Reads the JSON Qlar sent. Extended JSON (`{"$date": ...}`) becomes real BSON values."""
    from bson import json_util

    try:
        data = json.loads(text)
    except ValueError as error:
        raise StatementRejected(f"the statement is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise StatementRejected("the statement must be a JSON object with a collection and a pipeline")

    collection, pipeline = data.get("collection"), data.get("pipeline")
    if not isinstance(collection, str) or "." not in collection:
        raise StatementInvalid('"collection" must be written as database.collection')
    if not isinstance(pipeline, list):
        raise StatementInvalid('"pipeline" must be an array of stages')

    filters = data.get("filters")
    if filters is not None and not isinstance(filters, dict):
        raise StatementRejected('"filters" must be an object')

    try:
        pipeline = json_util.loads(json.dumps(pipeline))
        filters = json_util.loads(json.dumps(filters)) if filters is not None else None
    except Exception as error:  # bson raises several unrelated types for a malformed $date, $oid, ...
        raise StatementInvalid(f"a literal in the pipeline is not valid Extended JSON: {error}") from error
    return Statement(collection=collection, pipeline=pipeline, filters=filters)


def walk(node: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from walk(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from walk(value)


def refuse_forbidden_operators(node: Any) -> None:
    for key, _ in walk(node):
        if key in FORBIDDEN_OPERATORS:
            raise StatementRejected(f"{key} is not allowed; only read pipelines are")


class Rewriter:
    """Checks a pipeline and returns the one that may run, for a single database."""

    def __init__(self, policy: AccessPolicy, filters: dict[str, Any] | None) -> None:
        self.policy = policy
        self.filters = filters

    def resolve(self, database: str, name: Any) -> str:
        """`orders`, `shop.orders` or `{db, coll}` to a full name this gateway permits."""
        if isinstance(name, dict):
            name = f"{name.get('db')}.{name.get('coll')}"
        if not isinstance(name, str) or not name:
            raise StatementInvalid("a collection name is missing")
        first = name.partition(".")[0]
        full = name if first in self.policy.databases and "." in name else f"{database}.{name}"
        if not self.policy.permits(full):
            raise StatementRejected(f"collection {full} is not available through this gateway")
        return full

    def prefix(self, full_name: str) -> list[dict[str, Any]]:
        """The stages every read of this collection starts with. Order matters - see the module notes."""
        stages: list[dict[str, Any]] = []
        denied = self.policy.denied_fields.get(full_name)
        if denied:
            stages.append({"$unset": list(denied)})
        if self.filters is None:
            return stages
        if full_name not in self.filters:
            raise StatementRejected(f"no access to {full_name}")
        rule = self.filters[full_name]
        # Only an explicit null means "everyone may read this". An empty rule is a mistake, and
        # reading a mistake as "no filter" would fail open.
        if rule is None:
            return stages
        rules = rule if isinstance(rule, list) and rule else [rule]
        return stages + [stage for part in rules for stage in self._filter_stages(full_name, part)]

    def _filter_stages(self, full_name: str, rule: Any) -> list[dict[str, Any]]:
        """`{"match": {...}}`, or `{"via": {...}}` for a collection whose parent holds the column.

        A list of them holds when each one does.
        """
        if not isinstance(rule, dict) or len(rule) != 1:
            raise StatementRejected(f"the access filter of {full_name} is not understood")
        refuse_forbidden_operators(rule)
        if isinstance(rule.get("match"), dict):
            return [{"$match": rule["match"]}]

        via = rule.get("via")
        if not isinstance(via, dict) or not isinstance(via.get("match"), dict):
            raise StatementRejected(f"the access filter of {full_name} is not understood")
        database = full_name.partition(".")[0]
        parent = self.resolve(database, via.get("collection"))
        parent_database, _, parent_collection = parent.partition(".")
        if parent_database != database:
            raise StatementRejected(
                f"the access filter of {full_name} must use a parent in the same database"
            )
        denied = self.policy.denied_fields.get(parent)
        return [
            {
                "$lookup": {
                    "from": parent_collection,
                    "localField": str(via["localField"]),
                    "foreignField": str(via["foreignField"]),
                    "pipeline": ([{"$unset": list(denied)}] if denied else [])
                    + [{"$match": via["match"]}, {"$limit": 1}, {"$project": {"_id": 1}}],
                    "as": "__qlar_access",
                }
            },
            {"$match": {"__qlar_access": {"$ne": []}}},
            {"$unset": "__qlar_access"},
        ]

    def cross_database_target(self, database: str, stage: Any) -> str | None:
        if not isinstance(stage, dict) or not isinstance(stage.get("$lookup"), dict):
            return None
        full = self.resolve(database, stage["$lookup"].get("from"))
        return full if full.partition(".")[0] != database else None

    def rewrite(self, database: str, pipeline: Any, depth: int = 0) -> list[dict[str, Any]]:
        if depth > MAX_NESTING:
            raise StatementRejected("the pipeline is nested too deeply")
        if not isinstance(pipeline, list) or len(pipeline) > MAX_STAGES:
            raise StatementInvalid(f"a pipeline must be an array of at most {MAX_STAGES} stages")

        out: list[dict[str, Any]] = []
        for stage in pipeline:
            if not isinstance(stage, dict) or len(stage) != 1:
                raise StatementInvalid("each stage must be an object with exactly one operator")
            refuse_forbidden_operators(stage)
            ((operator, value),) = stage.items()
            if operator not in ALLOWED_STAGES:
                raise StatementRejected(f"stage {operator} is not allowed")

            if operator == "$lookup":
                value = self._rewrite_lookup(database, value, depth)
            elif operator == "$unionWith":
                value = self._rewrite_union(database, value, depth)
            elif operator == "$facet":
                if not isinstance(value, dict):
                    raise StatementInvalid("$facet must be an object of pipelines")
                # The input of a facet was already filtered; its $lookup and $unionWith were not,
                # and the recursion adds their prefix.
                value = {name: self.rewrite(database, inner, depth + 1) for name, inner in value.items()}
            out.append({operator: value})
        return out

    def _rewrite_lookup(self, database: str, value: Any, depth: int) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise StatementInvalid("$lookup must be an object")
        target = self.resolve(database, value.get("from"))
        target_database, _, target_collection = target.partition(".")
        if target_database != database:
            raise StatementInvalid(
                f"$lookup to another database ({target}) is only possible at the top level of the pipeline"
            )
        inner = self.prefix(target) + self.rewrite(database, value.get("pipeline", []), depth + 1)
        return {**value, "from": target_collection, "pipeline": inner}

    def _rewrite_union(self, database: str, value: Any, depth: int) -> dict[str, Any]:
        value = {"coll": value} if isinstance(value, str) else value
        if not isinstance(value, dict):
            raise StatementInvalid("$unionWith must be a collection name or an object")
        target = self.resolve(database, value.get("coll"))
        target_database, _, target_collection = target.partition(".")
        if target_database != database:
            raise StatementInvalid(f"$unionWith to another database ({target}) is not supported")
        inner = self.prefix(target) + self.rewrite(database, value.get("pipeline", []), depth + 1)
        return {"coll": target_collection, "pipeline": inner}
