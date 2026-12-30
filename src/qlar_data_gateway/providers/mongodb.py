"""MongoDB provider (PyMongo).

Not a DB-API driver, so it does not fill in the shared `Provider` protocol's cursor half:
`mongo_executor.py` runs MongoDB jobs. What stays here is what every provider answers - how to
connect, and what a driver error means.
"""

from __future__ import annotations

from typing import Any

from ..config import DatabaseSettings
from .base import CATEGORY_CONNECTION, CATEGORY_SQL_ERROR, CATEGORY_TIMEOUT, DriverError

DEFAULT_PORT = 27017

# Unauthorized, AuthenticationFailed, and the "this node cannot serve you" family.
_CONNECTION_CODES = {13, 18, 6, 7, 89, 91, 189, 10107, 11600, 11602, 13435, 13436}
_TIMEOUT_CODES = {50}
_WRITE_ACTIONS = {
    "insert",
    "update",
    "remove",
    "createCollection",
    "dropCollection",
    "dropDatabase",
    "createIndex",
}

# DB_OPT_<NAME> arrives lower-cased; PyMongo's keyword arguments are case-insensitive, except
# that these two are ours.
_OWN_OPTIONS = {"srv"}


class MongoDbProvider:
    name = "mongodb"

    def connect(self, settings: DatabaseSettings) -> Any:
        return open_client(settings)

    def classify_error(self, error: BaseException) -> DriverError | None:
        try:
            from pymongo import errors
        except ImportError:  # pragma: no cover - only when the extra is not installed
            return None
        if not isinstance(error, errors.PyMongoError):
            return None

        code = getattr(error, "code", None)
        details = getattr(error, "details", None) or {}
        message = str(details.get("errmsg") or error).strip()
        if isinstance(error, (errors.ExecutionTimeout, errors.NetworkTimeout)) or code in _TIMEOUT_CODES:
            category = CATEGORY_TIMEOUT
        elif isinstance(error, errors.OperationFailure) and code not in _CONNECTION_CODES:
            category = CATEGORY_SQL_ERROR
        else:
            category = CATEGORY_CONNECTION
        return DriverError(
            category=category, driver_code=str(code) if code is not None else None, message=message
        )

    def type_name(self, description_entry: Any) -> str:
        return str(description_entry[1])

    def privilege_check_sql(self) -> str | None:
        return None


def open_client(settings: DatabaseSettings) -> Any:
    from pymongo import MongoClient

    options: dict[str, Any] = {
        "authsource": "admin",
        # Bounded for the same reason as the SQL drivers: a clear failure inside the job's lifetime.
        "serverselectiontimeoutms": 10_000,
        "connecttimeoutms": 10_000,
        "appname": "qlar-data-gateway",
    }
    options.update({key: _typed(value) for key, value in settings.options.items() if key not in _OWN_OPTIONS})
    host = settings.host
    if settings.options.get("srv", "").lower() in {"1", "true", "yes"}:
        host, port = f"mongodb+srv://{settings.host}", None
    else:
        # Several `host:port` separated by commas are the members of a replica set.
        port = None if "," in host or ":" in host else (settings.port or DEFAULT_PORT)
        if port is None:
            host = f"mongodb://{host}"
    return MongoClient(host, port, username=settings.user, password=settings.password, **options)


def can_write(client: Any) -> bool:
    status = client.admin.command("connectionStatus", showPrivileges=True)
    privileges = status.get("authInfo", {}).get("authenticatedUserPrivileges", [])
    return any(_WRITE_ACTIONS.intersection(entry.get("actions", [])) for entry in privileges)


def _typed(value: str) -> Any:
    lowered = value.strip().lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    return int(lowered) if lowered.isdigit() else value
