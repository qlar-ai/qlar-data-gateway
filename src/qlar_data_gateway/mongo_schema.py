"""Working out a schema for a database that does not keep one.

Three questions, each an `introspect` job, all answered from a sample taken here:

* `collections` - what is there, and how large.
* `fields` - which fields occur, their types, how often they are filled, and hints a query writer
  needs: numbers or dates stored as text, and the values of a short list.
* `relations` - which field probably points at which collection. MongoDB has no foreign keys, so
  this is a guess from names, checked against the data.

**What leaves the building.** Names, types, percentages - and, for a field with a handful of
distinct short values, those values, because "status is OPEN or CLOSED" is what makes a filter
right. Never a document, and nothing at all about a field on the operator's denied list.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from .mongo_guard import AccessPolicy, StatementInvalid
from .mongo_query import bson_type, values_at

DEFAULT_SAMPLE = 1000
MAX_SAMPLE = 5000
MAX_DEPTH = 4
MAX_LIST_VALUES = 12
MAX_VALUE_LENGTH = 32
# A list of values is only a list when the values repeat; otherwise it is a small table's content.
MIN_REPEAT = 3
RELATION_KEYS = 200

_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
_ID_SUFFIX = re.compile(r"^(?P<stem>.+?)_?(?P<suffix>[Ii]ds?|IDs?)$")
# A short list of values is useful for a status, never for an identity.
_NO_VALUES = re.compile(
    r"(^|_|\.)(_?id|ids|name|nama|email|phone|telepon|telp|nik|ktp|npwp|address|alamat|password|token|secret|hash|sha256)$"
    r"|Ids?$|Name$|Nama$|Email$|Phone$|Address$|Hash$|Token$",
)


def read_schema(
    client: Any, policy: AccessPolicy, request: dict[str, Any], timeout_ms: int
) -> list[dict[str, Any]]:
    operation = request.get("op")
    if operation == "collections":
        return list(_collections(client, policy))
    names = [entry["table_schema"] + "." + entry["table_name"] for entry in _collections(client, policy)]
    wanted = request.get("collections")
    if wanted is not None:
        if not isinstance(wanted, list):
            raise StatementInvalid('"collections" must be an array')
        names = [name for name in names if name in set(map(str, wanted))]
    size = min(max(int(request.get("sample") or DEFAULT_SAMPLE), 1), MAX_SAMPLE)
    if operation == "fields":
        return [row for name in names for row in _fields(client, policy, name, size, timeout_ms)]
    if operation == "relations":
        return list(_relations(client, policy, names, size, timeout_ms))
    raise StatementInvalid(f"unknown schema request {operation!r}")


def _collections(client: Any, policy: AccessPolicy) -> Iterator[dict[str, Any]]:
    for database in sorted(policy.databases):
        entries = sorted(client[database].list_collections(), key=lambda entry: entry["name"])
        for entry in entries:
            if not policy.permits(f"{database}.{entry['name']}"):
                continue
            is_view = entry.get("type") == "view"
            yield {
                "table_schema": database,
                "table_name": entry["name"],
                "table_type": "VIEW" if is_view else "COLLECTION",
                "row_estimate": None
                if is_view
                else client[database][entry["name"]].estimated_document_count(),
            }


def _sample(
    client: Any, policy: AccessPolicy, full_name: str, size: int, timeout_ms: int
) -> list[dict[str, Any]]:
    database, _, collection = full_name.partition(".")
    stages: list[dict[str, Any]] = [{"$sample": {"size": size}}]
    denied = policy.denied_fields.get(full_name)
    if denied:
        stages.append({"$unset": list(denied)})
    return list(client[database][collection].aggregate(stages, maxTimeMS=timeout_ms, allowDiskUse=True))


def _fields(
    client: Any, policy: AccessPolicy, full_name: str, size: int, timeout_ms: int
) -> list[dict[str, Any]]:
    documents = _sample(client, policy, full_name, size, timeout_ms)
    found: dict[str, dict[str, Any]] = {}
    for document in documents:
        seen: set[str] = set()
        for path, value in _paths(document):
            entry = found.setdefault(path, {"types": {}, "values": [], "filled": 0, "empty": True})
            kind = bson_type(value)
            entry["types"][kind] = entry["types"].get(kind, 0) + 1
            entry["values"].append(value)
            if value is not None and path not in seen:
                entry["filled"] += 1
                seen.add(path)

    schema, _, name = full_name.partition(".")
    rows = []
    for path, entry in found.items():
        types = [kind for kind in entry["types"] if kind != "null"]
        # A container is described by its parts, unless it had none in the sample.
        if (
            types
            and set(types) <= {"object", "array"}
            and any(other.startswith((path + ".", path + "[]")) for other in found if other != path)
        ):
            continue
        rows.append(
            {
                "table_schema": schema,
                "table_name": name,
                "column_name": path,
                "data_type": "/".join(sorted(types, key=lambda kind: -entry["types"][kind])) or "null",
                "filled_percent": round(100 * entry["filled"] / len(documents)) if documents else 0,
                "note": _note(path, entry, types, len(documents)),
            }
        )
    return rows


def _note(path: str, entry: dict[str, Any], types: list[str], documents: int) -> str:
    notes = []
    texts = [value for value in entry["values"] if isinstance(value, str) and value != ""]
    if texts and set(types) == {"string"}:
        if all(_NUMBER.match(text) for text in texts) and not path.endswith(("_id", "Id")):
            notes.append("number stored as text")
        elif all(_DATE.match(text) for text in texts):
            notes.append("date stored as text YYYY-MM-DD")
        elif all(_DATETIME.match(text) for text in texts):
            notes.append("date and time stored as ISO text")
        elif not _NO_VALUES.search(path.replace("[]", "")):
            distinct = sorted(set(texts))
            if (
                len(distinct) <= MAX_LIST_VALUES
                and max(map(len, distinct)) <= MAX_VALUE_LENGTH
                and len(texts) >= MIN_REPEAT * len(distinct)
            ):
                notes.append("values: " + "|".join(distinct))
    elif len(types) > 1:
        notes.append("mixed types: " + ", ".join(f"{kind} {entry['types'][kind]}" for kind in types))
    filled = round(100 * entry["filled"] / documents) if documents else 0
    if filled < 100:
        notes.append(f"filled {filled}%" if filled else "filled under 1%")
    return "; ".join(notes)


def _paths(document: dict[str, Any], prefix: str = "", depth: int = 1) -> Iterator[tuple[str, Any]]:
    """Every field with its value; `[]` marks an array whose items are looked into."""
    for name, value in document.items():
        path = f"{prefix}{name}"
        yield path, value
        if depth >= MAX_DEPTH:
            continue
        if isinstance(value, dict):
            yield from _paths(value, path + ".", depth + 1)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    yield from _paths(item, path + "[].", depth + 1)
                elif not isinstance(item, list):
                    yield path + "[]", item


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _candidates(stem: str, own: str, names: list[str]) -> list[str]:
    """Collections a field called `<stem>Id` may point at, the same database first."""
    wanted = _snake(stem)
    options = {wanted, wanted + "s", wanted + "es", re.sub(r"y$", "ies", wanted)}
    database = own.partition(".")[0]
    hits = [name for name in names if name != own and _snake(name.partition(".")[2]) in options]
    return sorted(hits, key=lambda name: name.partition(".")[0] != database)


def _relations(
    client: Any, policy: AccessPolicy, names: list[str], size: int, timeout_ms: int
) -> Iterator[dict[str, Any]]:
    """Guesses by name, measured by value: how many sampled keys exist in the target's `_id`.

    A field whose name matches nothing (`parentId`, `vaId`) is tried against every collection and
    reported only when the data agrees almost completely.
    """
    for own in names:
        documents = _sample(client, policy, own, size, timeout_ms)
        paths = {path for document in documents for path, _ in _paths(document)}
        for path in sorted(paths):
            match = _ID_SUFFIX.match(path.replace("[]", "").split(".")[-1])
            if not match or path == "_id":
                continue
            keys = list(
                {
                    value
                    for document in documents
                    for value in values_at(document, path.replace("[]", ""))
                    if isinstance(value, (str, int)) or type(value).__name__ == "ObjectId"
                }
            )[:RELATION_KEYS]
            if not keys:
                continue
            named = _candidates(match["stem"], own, names)
            best = max(
                ((_overlap(client, name, keys, timeout_ms), name) for name in named), default=(0.0, "")
            )
            by = "name"
            if best[0] < 0.5:
                others = [name for name in names if name not in named]
                best = max(
                    ((_overlap(client, name, keys, timeout_ms), name) for name in others), default=(0.0, "")
                )
                by = "values"
                if best[0] < 0.9 or len(keys) < 3:
                    continue
            schema, _, name = own.partition(".")
            yield {
                "table_schema": schema,
                "table_name": name,
                "column_name": path,
                "referenced_table": best[1],
                "referenced_column": "_id",
                "match_percent": round(best[0] * 100),
                "found_by": by,
            }


def _overlap(client: Any, target: str, keys: list[Any], timeout_ms: int) -> float:
    database, _, collection = target.partition(".")
    hits = client[database][collection].count_documents({"_id": {"$in": keys}}, maxTimeMS=timeout_ms)
    return float(hits / len(keys))


def server_supported(version: str) -> bool:
    """`$documents` with a pipeline needs 5.1; 6.0 is the oldest release that has it."""
    major = version.partition(".")[0]
    return major.isdigit() and int(major) >= 6


__all__ = ["read_schema", "server_supported"]
