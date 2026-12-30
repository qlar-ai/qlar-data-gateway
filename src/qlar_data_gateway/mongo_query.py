"""Running a checked pipeline, including the join MongoDB cannot do.

`$lookup` never crosses a database, yet services that each own a database are common, and the
names a question asks for (the bank, the product) then live next door. So a `$lookup` to another
permitted database is answered here: run the pipeline up to that stage, fetch only the matching
documents of the other side, join by key in memory, and hand the result back to MongoDB as
`$documents` for the remaining stages.

Two things about that hand-back are deliberate:

* The documents are wrapped in `$literal`. `$documents` takes an *expression*, so a stored string
  such as `$$NOW` or an object such as `{"$add": [1, 2]}` would otherwise be evaluated - data
  becoming code.
* Joining inside MongoDB with `$documents` on the other side was measured and rejected: without
  an index it is a nested loop, nine seconds for a thousand documents.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterable
from typing import Any

from .config import DatabaseSettings
from .mongo_guard import (
    PER_DOCUMENT_STAGES,
    AccessPolicy,
    Rewriter,
    Statement,
    StatementInvalid,
    walk,
)

MAX_JOIN_DOCUMENTS = 20_000
# MongoDB refuses a stage over 16 MB; stop well before, with a message that says what to do.
MAX_JOIN_BYTES = 12 * 1024 * 1024
JOIN_KEY = "__qlar_key"

_FIELD_NAME = re.compile(r"^[^\W\d]\w*$")

_clients: dict[tuple[Any, ...], Any] = {}
_clients_lock = threading.Lock()


class DeadlineExceeded(Exception):
    """The time budget ran out between two steps, where MongoDB itself could not say so."""


def policy_of(settings: DatabaseSettings) -> AccessPolicy:
    return AccessPolicy(
        databases=frozenset(database_names(settings)),
        allowlist=settings.table_allowlist,
        denied_fields=settings.denied_fields,
    )


def database_names(settings: DatabaseSettings) -> list[str]:
    return [name.strip() for name in settings.database.split(",") if name.strip()]


def client_for(settings: DatabaseSettings) -> Any:
    """One pooled client per configuration: it is thread-safe and expensive to open."""
    from .providers.mongodb import open_client

    key = (
        settings.host,
        settings.port,
        settings.user,
        settings.password,
        tuple(sorted(settings.options.items())),
    )
    with _clients_lock:
        if key not in _clients:
            _clients[key] = open_client(settings)
        return _clients[key]


class Runner:
    def __init__(
        self, client: Any, policy: AccessPolicy, statement: Statement, timeout_seconds: float
    ) -> None:
        self.client = client
        self.rewriter = Rewriter(policy, statement.filters)
        self.statement = statement
        self.deadline = time.monotonic() + timeout_seconds
        self.kept_roots = _root_fields(statement.pipeline)

    def run(self, max_rows: int, max_bytes: int) -> list[dict[str, Any]]:
        """At most `max_rows` documents. Raises StatementRejected / StatementInvalid before any read."""
        full_name = self.rewriter.resolve("", self.statement.collection)
        database, _, collection = full_name.partition(".")
        self._validate(database, self.statement.pipeline)
        return self._step(
            database,
            collection,
            self.rewriter.prefix(full_name),
            self.statement.pipeline,
            max_rows,
            max_bytes,
        )

    def _validate(self, database: str, pipeline: list[Any]) -> None:
        """Checks every stage up front, so a later one cannot fail after an earlier one has run."""
        for stage in pipeline:
            target = self.rewriter.cross_database_target(database, stage)
            if target is None:
                self.rewriter.rewrite(database, [stage])
            else:
                self._cross_parts(target, stage["$lookup"])

    def _step(
        self,
        database: str,
        collection: str | None,
        head: list[Any],
        pipeline: list[Any],
        max_rows: int,
        max_bytes: int,
    ) -> list[dict[str, Any]]:
        index = next(
            (i for i, stage in enumerate(pipeline) if self.rewriter.cross_database_target(database, stage)),
            None,
        )
        if index is None:
            stages = head + self.rewriter.rewrite(database, pipeline) + [{"$limit": max_rows}]
            return self._read(database, collection, stages, max_bytes)

        target = self.rewriter.cross_database_target(database, pipeline[index])
        if target is None:  # pragma: no cover - the index was found with the same call
            raise StatementInvalid("the $lookup target could not be resolved")
        local, foreign, output, inner = self._cross_parts(target, pipeline[index]["$lookup"])

        # Only what the rest of the pipeline names has to cross the wire - unless the rest never
        # reshapes the documents, in which case the caller expects them whole.
        narrow = [{"$project": {name: 1 for name in self.kept_roots | {"_id"}}}]
        left = self._read(
            database,
            collection,
            head
            + self.rewriter.rewrite(database, pipeline[:index])
            + (narrow if _reshapes(pipeline[index + 1 :]) else [])
            + [{"$limit": MAX_JOIN_DOCUMENTS + 1}],
            MAX_JOIN_BYTES,
            too_large=f"too much data before the $lookup to {target}; filter or group first",
        )
        if len(left) > MAX_JOIN_DOCUMENTS:
            raise StatementInvalid(
                f"more than {MAX_JOIN_DOCUMENTS} documents before the $lookup to {target}; "
                "filter or group first"
            )

        matches = self._fetch_side(
            target, foreign, {_hashable(k) for d in left for k in values_at(d, local)}, inner
        )
        for document in left:
            found: list[Any] = []
            for key in values_at(document, local):
                found.extend(matches.get(_hashable(key), []))
            _assign(document, output, found)

        # $documents evaluates expressions, hence $literal - see the module notes.
        return self._step(
            database, None, [{"$documents": {"$literal": left}}], pipeline[index + 1 :], max_rows, max_bytes
        )

    def _cross_parts(self, target: str, lookup: dict[str, Any]) -> tuple[str, str, str, list[Any]]:
        local, foreign, output = lookup.get("localField"), lookup.get("foreignField"), lookup.get("as")
        if not (
            isinstance(local, str) and isinstance(foreign, str) and isinstance(output, str)
        ) or lookup.get("let"):
            raise StatementInvalid(
                f"$lookup to another database ({target}) must use localField, foreignField and as, "
                "without let"
            )
        inner = lookup.get("pipeline", [])
        for stage in inner if isinstance(inner, list) else []:
            operator = next(iter(stage), "") if isinstance(stage, dict) else ""
            if operator not in PER_DOCUMENT_STAGES:
                raise StatementInvalid(
                    f"inside a $lookup to another database only $match, $project and $addFields work, "
                    f"not {operator or 'an empty stage'}; do the rest after the $lookup"
                )
        checked = self.rewriter.rewrite(target.partition(".")[0], inner)
        self.rewriter.prefix(target)  # refuses a collection outside the access filter
        # Carry the join key through an inclusion $project, which would otherwise drop it.
        carried = [
            {"$project": {**stage["$project"], JOIN_KEY: 1}}
            if "$project" in stage and any(value not in (0, False) for value in stage["$project"].values())
            else stage
            for stage in checked
        ]
        return local, foreign, output, carried

    def _fetch_side(
        self, target: str, foreign: str, keys: Iterable[Any], inner: list[Any]
    ) -> dict[Any, list[Any]]:
        wanted = [_unhash(key) for key in keys]
        if not wanted:
            return {}
        database, _, collection = target.partition(".")
        documents = self._read(
            database,
            collection,
            self.rewriter.prefix(target)
            + [{"$match": {foreign: {"$in": wanted}}}, {"$addFields": {JOIN_KEY: f"${foreign}"}}]
            + inner
            + [{"$limit": MAX_JOIN_DOCUMENTS + 1}],
            MAX_JOIN_BYTES,
            too_large=f"the $lookup to {target} matches too much data; filter or group first",
        )
        if len(documents) > MAX_JOIN_DOCUMENTS:
            raise StatementInvalid(
                f"the $lookup to {target} matches more than {MAX_JOIN_DOCUMENTS} documents"
            )
        side: dict[Any, list[Any]] = {}
        for document in documents:
            key = document.pop(JOIN_KEY, None)
            for item in key if isinstance(key, list) else [key]:
                side.setdefault(_hashable(item), []).append(document)
        return side

    def _read(
        self,
        database: str,
        collection: str | None,
        stages: list[Any],
        max_bytes: int,
        too_large: str | None = None,
    ) -> list[dict[str, Any]]:
        from bson import encode

        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise DeadlineExceeded("the query ran out of time")
        source = self.client[database][collection] if collection else self.client[database]
        documents: list[dict[str, Any]] = []
        size = 0
        with source.aggregate(stages, maxTimeMS=max(1, int(remaining * 1000)), allowDiskUse=True) as cursor:
            for document in cursor:
                documents.append(document)
                size += len(encode(document))
                if size > max_bytes:
                    if too_large:
                        raise StatementInvalid(too_large)
                    break  # encode_rows applies the same ceiling and reports the truncation
        return documents


def _reshapes(pipeline: list[Any]) -> bool:
    """True when a stage builds its output from named fields only."""
    if "$$ROOT" in str(pipeline) or "$$CURRENT" in str(pipeline):
        return False
    return any(
        stage.keys() & {"$group", "$count", "$sortByCount", "$bucket", "$bucketAuto"}
        or any(value not in (0, False) for name, value in stage.get("$project", {}).items() if name != "_id")
        for stage in pipeline
    )


def _root_fields(pipeline: list[Any]) -> set[str]:
    """Every top-level name the pipeline mentions: what must survive until after a join."""
    names = {key.split(".")[0] for key, _ in walk(pipeline) if not key.startswith("$")}

    def strings(node: Any) -> Iterable[str]:
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for value in node.values():
                yield from strings(value)
        elif isinstance(node, list):
            for value in node:
                yield from strings(value)

    names |= {text.lstrip("$").split(".")[0] for text in strings(pipeline)}
    return {name for name in names if _FIELD_NAME.match(name)}


def values_at(document: Any, path: str) -> list[Any]:
    """The values a dotted path reaches, looking inside arrays as MongoDB does. No nulls."""
    current = [document]
    for part in path.split("."):
        following = []
        for item in current:
            for candidate in item if isinstance(item, list) else [item]:
                if isinstance(candidate, dict) and part in candidate:
                    following.append(candidate[part])
        current = following
    flat: list[Any] = []
    for item in current:
        flat.extend(item if isinstance(item, list) else [item])
    return [item for item in flat if item is not None]


def _assign(document: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        nested = document.get(part)
        if not isinstance(nested, dict):
            nested = document[part] = {}
        document = nested
    document[parts[-1]] = value


def _hashable(value: Any) -> Any:
    """Join keys are ids; a key that is a document or an array is matched on its BSON bytes."""
    if isinstance(value, (dict, list)):
        from bson import encode

        return ("bson", encode({"v": value}))
    return value


def _unhash(key: Any) -> Any:
    if isinstance(key, tuple) and len(key) == 2 and key[0] == "bson":
        from bson import decode

        return decode(key[1])["v"]
    return key


class DocumentCursor:
    """Presents documents as the DB-API cursor the shared encoder reads.

    Documents of one result need not have the same fields, so the columns are the union, in the
    order they first appear. Taking them from the first document would silently drop a field that
    happens to be missing there.
    """

    def __init__(self, documents: list[dict[str, Any]]) -> None:
        names: dict[str, Any] = {}
        for document in documents:
            for name, value in document.items():
                if names.get(name) is None:
                    names[name] = value
        self.description = [(name, bson_type(value)) for name, value in names.items()]
        self._rows = iter([[plain(document.get(name)) for name in names] for document in documents])

    def fetchone(self) -> list[Any] | None:
        return next(self._rows, None)


def plain(value: Any) -> Any:
    """BSON-only types to what the shared encoder knows, without losing decimal digits."""
    from bson import Decimal128

    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


def bson_type(value: Any) -> str:
    """MongoDB's own name for a value's type, as `$type` would report it."""
    from bson import Decimal128, Int64, ObjectId, Regex, Timestamp

    names: tuple[tuple[Any, str], ...] = (
        (bool, "bool"),
        (Int64, "long"),
        (int, "int"),
        (float, "double"),
        (str, "string"),
        (Decimal128, "decimal"),
        (ObjectId, "objectId"),
        (dict, "object"),
        (list, "array"),
        (bytes, "binData"),
        (Regex, "regex"),
        (Timestamp, "timestamp"),
    )
    if value is None:
        return "null"
    for kind, name in names:
        if isinstance(value, kind):
            return name
    return "date" if type(value).__name__ == "datetime" else type(value).__name__
