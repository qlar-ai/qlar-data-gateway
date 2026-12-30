"""One MongoDB job, in the result shape every other source uses.

The counterpart of `executor.execute` for a source that has no cursor, no SQL and no
transaction. Same promises: never raises for an expected failure, passes the server's own error
code back untouched, and stops at the row and byte ceilings.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .config import DatabaseSettings
from .encoding import TruncationReason, column_descriptors, encode_rows
from .mongo_guard import StatementInvalid, StatementRejected, parse_statement
from .mongo_query import DeadlineExceeded, DocumentCursor, Runner, client_for, database_names, policy_of
from .mongo_schema import read_schema, server_supported
from .providers import CATEGORY_CONNECTION, CATEGORY_SQL_ERROR, CATEGORY_TIMEOUT, DriverError, get_provider


def execute(settings: DatabaseSettings, text: str, *, max_rows: int, catalog_only: bool) -> dict[str, Any]:
    """Returns the keyword arguments of an `ExecutionResult`."""
    started = time.monotonic()
    try:
        policy = policy_of(settings)
        if catalog_only:
            request = _schema_request(text)
            documents = read_schema(
                client_for(settings), policy, request, settings.statement_timeout_seconds * 1000
            )
        else:
            statement = parse_statement(text)
            runner = Runner(client_for(settings), policy, statement, settings.statement_timeout_seconds)
            documents = runner.run(max_rows + 1, settings.max_result_bytes)
        cursor = DocumentCursor(documents)
        columns = column_descriptors(cursor, lambda entry: str(entry[1]))
        rows, reason = encode_rows(cursor, max_rows + 1, settings.max_result_bytes)
    except BaseException as error:  # noqa: BLE001 - every failure must become a payload
        return _failure(_describe(error), started)

    exceeded = len(rows) > max_rows
    if exceeded:
        rows = rows[:max_rows]
    by_bytes = reason == TruncationReason.BYTE_LIMIT
    return {
        "status": "ok",
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": exceeded or by_bytes,
        "truncation_reason": TruncationReason.BYTE_LIMIT
        if by_bytes
        else (TruncationReason.ROW_LIMIT if exceeded else None),
        "duration_ms": _elapsed(started),
    }


def test_connection(settings: DatabaseSettings) -> dict[str, Any]:
    """Logs in, checks the server is new enough and that every configured database is readable."""
    started = time.monotonic()
    try:
        client = client_for(settings)
        version = str(client.admin.command("buildInfo")["version"])
        if not server_supported(version):
            return _failure(
                DriverError(
                    CATEGORY_CONNECTION, None, f"MongoDB {version} is too old; 6.0 or later is needed"
                ),
                started,
            )
        policy = policy_of(settings)
        counts = {
            name: sum(policy.permits(f"{name}.{entry}") for entry in client[name].list_collection_names())
            for name in database_names(settings)
        }
    except BaseException as error:  # noqa: BLE001
        return _failure(_describe(error), started)
    missing = [name for name, count in counts.items() if count == 0]
    if missing:
        return _failure(
            DriverError(
                CATEGORY_CONNECTION,
                None,
                f"no readable collections in: {', '.join(missing)}",
                hint="check DB_NAME, TABLE_ALLOWLIST and the account's read role",
            ),
            started,
        )
    text = f"MongoDB {version} - " + ", ".join(f"{name} ({count})" for name, count in counts.items())
    return {
        "status": "ok",
        "columns": [{"name": "version", "type": "text"}],
        "rows": [[text]],
        "row_count": 1,
        "duration_ms": _elapsed(started),
    }


def _schema_request(text: str) -> dict[str, Any]:
    try:
        request = json.loads(text)
    except ValueError as error:
        raise StatementRejected("a schema request must be JSON") from error
    if not isinstance(request, dict):
        raise StatementRejected("a schema request must be a JSON object")
    return request


def _describe(error: BaseException) -> DriverError:
    if isinstance(error, StatementRejected):
        return DriverError("rejected", None, str(error))
    if isinstance(error, StatementInvalid):
        # The code tells Qlar that no database was involved; the category lets it correct the pipeline.
        return DriverError(CATEGORY_SQL_ERROR, "INVALID_PIPELINE", str(error))
    if isinstance(error, DeadlineExceeded):
        return DriverError(CATEGORY_TIMEOUT, None, str(error))
    try:
        described = get_provider("mongodb").classify_error(error)
    except ImportError as missing:
        return DriverError(CATEGORY_CONNECTION, None, str(missing))
    return described or DriverError(CATEGORY_SQL_ERROR, None, f"{type(error).__name__}: {error}".strip())


def _failure(described: DriverError, started: float) -> dict[str, Any]:
    return {
        "status": "error",
        "duration_ms": _elapsed(started),
        "error": {
            "category": described.category,
            "driverCode": described.driver_code,
            "messageText": described.message,
            "hint": described.hint,
            "position": described.position,
        },
    }


def _elapsed(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
