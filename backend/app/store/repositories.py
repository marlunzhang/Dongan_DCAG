from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from app.store.db import Database
from app.store.privacy import check_metadata


_PRIMARY_KEYS = {
    "systems": "id",
    "data_sources": "id",
    "assets_tables": "table_uid",
    "assets_fields": "field_uid",
    "important_data_candidates": "id",
    "import_merge_logs": "id",
}
_JSON_TYPES = {
    "default_mgmt_attrs_json": dict,
    "summary_json": dict,
    "mgmt_attrs_json": dict,
    "involved_cat_codes": list,
    "sample_pattern_tags": list,
    "ref_uids": list,
    "matched_clauses": list,
}
_ASSETS = {"assets_tables", "assets_fields"}
Record = dict[str, Any]


def _record(row: sqlite3.Row) -> Record:
    values = dict(row)
    for key in _JSON_TYPES.keys() & values.keys():
        values[key] = json.loads(values[key])
    return values


class Repositories:
    """CRUD for the six project tables. Exclusion never removes an asset."""

    def __init__(self, database: Database) -> None:
        self.database = database
        # Read column names once from the migrated schema. Only known tables and
        # simple identifiers from these sets may appear in the SQL below.
        self._columns: dict[str, set[str]] = {}
        with database.connection() as connection:
            for name, key in _PRIMARY_KEYS.items():
                columns = {
                    row["name"] for row in connection.execute(f"PRAGMA table_info({name})")
                    if row["name"].isascii() and row["name"].isidentifier()
                }
                if key not in columns:
                    raise ValueError(f"Invalid project schema for {name}")
                self._columns[name] = columns

    @staticmethod
    def _key(entity: str) -> str:
        if entity not in _PRIMARY_KEYS:
            raise ValueError("Unknown project table")
        return _PRIMARY_KEYS[entity]

    def _prepare(self, entity: str, values: Mapping[str, Any]) -> Record:
        data = dict(values)
        if data.keys() - self._columns[entity]:
            raise ValueError(f"Unknown column in {entity}")
        json_keys = _JSON_TYPES.keys() & data.keys()
        for key in json_keys:
            if isinstance(data[key], str):
                data[key] = json.loads(data[key])
            if not isinstance(data[key], _JSON_TYPES[key]):
                raise ValueError(f"Invalid JSON container for {key}")
            if isinstance(data[key], list) and not all(isinstance(x, str) for x in data[key]):
                raise ValueError(f"Expected strings in {key}")
        check_metadata(data)
        for key in json_keys:
            data[key] = json.dumps(data[key], ensure_ascii=False, allow_nan=False, sort_keys=True)
        return data

    def create(self, entity: str, values: Mapping[str, Any]) -> Record:
        key = self._key(entity)
        data = self._prepare(entity, values)
        identifier = data.setdefault(key, str(uuid4()))
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("Invalid record ID")
        columns = ", ".join(data)
        placeholders = ", ".join("?" for _ in data)
        with self.database.connection() as connection:
            connection.execute(
                f"INSERT INTO {entity} ({columns}) VALUES ({placeholders})", tuple(data.values())
            )
            return self._read(connection, entity, identifier)

    def _read(self, connection: sqlite3.Connection, entity: str, identifier: str) -> Record:
        key = self._key(entity)
        row = connection.execute(
            f"SELECT * FROM {entity} WHERE {key} = ?", (identifier,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Record not found in {entity}")
        return _record(row)

    def get(self, entity: str, identifier: str) -> Record | None:
        with self.database.connection() as connection:
            try:
                return self._read(connection, entity, identifier)
            except KeyError:
                return None

    def list(
        self,
        entity: str,
        *,
        filters: Mapping[str, Any] | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[Record]:
        key = self._key(entity)
        if not 1 <= limit <= 5000 or offset < 0:
            raise ValueError("Invalid page size or offset")
        params = self._prepare(entity, filters or {})
        where = " WHERE " + " AND ".join(f"{column} IS ?" for column in params) if params else ""
        with self.database.connection() as connection:
            rows = connection.execute(
                f"SELECT * FROM {entity}{where} ORDER BY {key} LIMIT ? OFFSET ?",
                (*params.values(), limit, offset),
            )
            return [_record(row) for row in rows]

    def update(self, entity: str, identifier: str, changes: Mapping[str, Any]) -> Record:
        key = self._key(entity)
        if not changes or key in changes:
            raise ValueError("Provide changes without the primary key")
        data = self._prepare(entity, changes)
        assignments = ", ".join(f"{column} = ?" for column in data)
        with self.database.connection() as connection:
            connection.execute(
                f"UPDATE {entity} SET {assignments} WHERE {key} = ?", (*data.values(), identifier)
            )
            return self._read(connection, entity, identifier)

    def soft_exclude(self, entity: str, identifier: str, reason: str) -> Record:
        if entity not in _ASSETS or not reason.strip():
            raise ValueError("A table or field and an exclusion reason are required")
        return self.update(entity, identifier, {"excluded": 1, "exclude_reason": reason.strip()})

    def delete(self, entity: str, identifier: str) -> None:
        key = self._key(entity)
        if entity in _ASSETS:
            raise ValueError("Use soft_exclude with a reason for table and field assets")
        with self.database.connection() as connection:
            cursor = connection.execute(f"DELETE FROM {entity} WHERE {key} = ?", (identifier,))
            if not cursor.rowcount:
                raise KeyError(f"Record not found in {entity}")
