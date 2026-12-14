"""Field-level dictionary vs. live-DB reconciliation and dict_only soft exclusion."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from app.collectors.base import (
    CollectedField,
    CollectedTable,
    CollectionResult,
    normalize_identifier,
)
from app.store.privacy import check_metadata
from app.store.project_manager import ProjectWorkspace


DICT_ONLY_EXCLUDE_REASON = "仅存在于数据字典，实库未检出（对账自动软排除）"

_TYPE_SYNONYMS = {
    "integer": "int",
    "int4": "int",
    "int8": "bigint",
    "int2": "smallint",
    "character varying": "varchar",
    "varchar2": "varchar",
    "nvarchar2": "nvarchar",
    "character": "char",
    "bool": "boolean",
    "numeric": "decimal",
    "number": "decimal",
    "float8": "double",
    "double precision": "double",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamptz",
}
_INT_DISPLAY_WIDTH_RE = re.compile(r"^(tinyint|smallint|mediumint|int|bigint)\(\d+\)$")


@dataclass(frozen=True)
class ReconcileSummary:
    source_id: str
    origin: str
    reconciled: bool
    tables_total: int
    fields_total: int
    tables_created: int
    tables_updated: int
    fields_created: int
    fields_updated: int
    table_diffs: dict[str, int]
    field_diffs: dict[str, int]
    soft_excluded_tables: int
    soft_excluded_fields: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "origin": self.origin,
            "reconciled": self.reconciled,
            "tables_total": self.tables_total,
            "fields_total": self.fields_total,
            "tables_created": self.tables_created,
            "tables_updated": self.tables_updated,
            "fields_created": self.fields_created,
            "fields_updated": self.fields_updated,
            "table_diffs": self.table_diffs,
            "field_diffs": self.field_diffs,
            "soft_excluded_tables": self.soft_excluded_tables,
            "soft_excluded_fields": self.soft_excluded_fields,
        }


def normalize_sql_type(data_type: str | None) -> str:
    """Normalize trivial SQL dialect aliases while keeping genuine width/precision/type mismatches."""
    if not data_type:
        return ""
    text = re.sub(r"\s+", " ", data_type.strip().casefold())
    text = re.sub(r"\s*\(\s*", "(", text)
    text = re.sub(r"\s*,\s*", ",", text)
    text = re.sub(r"\s*\)", ")", text)
    text = re.sub(r"\s+unsigned$", "", text)
    text = re.sub(r"\s+char\)", ")", text)
    text = re.sub(r"\s+byte\)", ")", text)
    if "(" in text:
        base, rest = text.split("(", 1)
        base = _TYPE_SYNONYMS.get(base.strip(), base.strip())
        normalized = f"{base}({rest}"
    else:
        normalized = _TYPE_SYNONYMS.get(text, text)
    m = _INT_DISPLAY_WIDTH_RE.match(normalized)
    if m:
        return m.group(1)
    return normalized


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _compute_field_diff(
    dict_type: str | None,
    db_type: str | None,
    dict_comment: str | None,
    db_comment: str | None,
) -> Literal["matched", "mismatch"]:
    dt = normalize_sql_type(dict_type)
    bt = normalize_sql_type(db_type)
    if dt and bt and dt != bt:
        return "mismatch"
    dc = _clean_text(dict_comment)
    bc = _clean_text(db_comment)
    if dc and bc and dc != bc:
        return "mismatch"
    return "matched"


def _effective_comment(db_comment: str | None, dict_comment: str | None) -> str | None:
    """DB non-empty comment wins; preserve non-empty dictionary Chinese comment when DB comment is empty."""
    return _clean_text(db_comment) or _clean_text(dict_comment)


def _effective_type(db_type: str | None, dict_type: str | None) -> str | None:
    """Live DB data type is authoritative when present."""
    return _clean_text(db_type) or _clean_text(dict_type)


def _is_relational(asset_kind: str) -> bool:
    return asset_kind in ("table", "view")


def _can_auto_exclude(row: dict[str, Any]) -> bool:
    """Respect explicit human lock if an engineer previously manually un-excluded a dict_only item."""
    return not (row.get("locked_by_human") == 1 and row.get("excluded") == 0)


def _should_auto_restore(row: dict[str, Any]) -> bool:
    """Restore items that were previously auto-excluded solely due to dict_only reconciliation."""
    return (
        row.get("excluded") == 1
        and row.get("dict_diff_status") == "dict_only"
        and row.get("exclude_reason") == DICT_ONLY_EXCLUDE_REASON
    )


def reconcile_collection(
    project: ProjectWorkspace,
    system_id: str,
    result: CollectionResult,
    *,
    actor: str = "本机操作员",
    scope_schemas: list[str] | None = None,
) -> ReconcileSummary:
    """Persist collected assets into SQLite and perform field-level dictionary vs. DB reconciliation."""
    repo = project.repositories
    system = repo.get("systems", system_id)
    if system is None:
        raise FileNotFoundError("指定的业务系统不存在")
    if not actor or not actor.strip():
        raise ValueError("请提供操作人名称")

    check_metadata({"actor": actor, "display_target": result.display_target, "summary": result.summary})

    # Inspect existing sources & relational assets for this system before inserting new source
    existing_sources = repo.list("data_sources", filters={"system_id": system_id}, limit=5000)
    existing_tables = repo.list("assets_tables", filters={"system_id": system_id}, limit=5000)
    existing_fields = repo.list("assets_fields", filters={"system_id": system_id}, limit=5000)
    # Handle systems with >5000 fields by paginating
    offset = len(existing_fields)
    while len(existing_fields) == offset and offset > 0 and offset % 5000 == 0:
        batch = repo.list("assets_fields", filters={"system_id": system_id}, limit=5000, offset=offset)
        if not batch:
            break
        existing_fields.extend(batch)
        offset += len(batch)

    has_existing_dict = any(
        (s.get("summary_json") or {}).get("origin") == "dict" for s in existing_sources
    ) or any(
        f.get("dict_data_type") is not None
        or f.get("dict_comment") is not None
        or f.get("dict_diff_status") in ("matched", "mismatch", "dict_only")
        for f in existing_fields
    )
    has_existing_db = any(
        (s.get("summary_json") or {}).get("origin") == "db" for s in existing_sources
    ) or any(
        f.get("db_data_type") is not None
        or f.get("db_comment") is not None
        or f.get("dict_diff_status") in ("matched", "mismatch", "db_only")
        for f in existing_fields
    )

    source_id = str(uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()
    initial_summary = {
        **result.summary,
        "origin": result.origin,
        "issue_count": len(result.issues),
    }

    tables_created = 0
    tables_updated = 0
    fields_created = 0
    fields_updated = 0
    soft_excluded_tables = 0
    soft_excluded_fields = 0

    fields_by_table: dict[str, list[dict[str, Any]]] = {}
    for f in existing_fields:
        fields_by_table.setdefault(f["table_uid"], []).append(f)

    rel_tables = [t for t in existing_tables if _is_relational(t["asset_kind"])]
    unstruct_tables = [t for t in existing_tables if not _is_relational(t["asset_kind"])]

    exact_rel: dict[tuple[str, str], dict[str, Any]] = {}
    by_name_rel: dict[str, list[dict[str, Any]]] = {}
    for t in rel_tables:
        key = (normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"]))
        exact_rel[key] = t
        by_name_rel.setdefault(key[1], []).append(t)

    unstruct_index: dict[tuple[str, str], dict[str, Any]] = {
        (t["asset_kind"], normalize_identifier(t["table_name"])): t for t in unstruct_tables
    }

    def _match_rel_table(incoming: CollectedTable) -> dict[str, Any] | None:
        sc = normalize_identifier(incoming.schema_name)
        tb = normalize_identifier(incoming.table_name)
        if (sc, tb) in exact_rel:
            return exact_rel[(sc, tb)]
        if sc:
            schemaless = exact_rel.get(("", tb))
            if schemaless is not None:
                return schemaless
        else:
            candidates = by_name_rel.get(tb, [])
            if len(candidates) == 1:
                return candidates[0]
        return None

    reconciled = (
        (result.origin == "db" and has_existing_dict)
        or (result.origin == "dict" and has_existing_db)
    )
    normalized_scope = {normalize_identifier(s) for s in (scope_schemas or []) if s and s.strip()}

    # Execute the entire batch in a single SQLite transaction for atomicity and speed.
    with project.database.connection() as conn:
        conn.execute(
            """
            INSERT INTO data_sources (id, system_id, source_type, display_target, sampling_enabled, scanned_at, summary_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source_id,
                system_id,
                result.source_type,
                result.display_target,
                1 if result.sampling_enabled else 0,
                now_iso,
                json.dumps(initial_summary, ensure_ascii=False, sort_keys=True),
            ),
        )

        if result.origin == "unstructured":
            for tbl in result.tables:
                ukey = (tbl.asset_kind, normalize_identifier(tbl.table_name))
                existing = unstruct_index.get(ukey)
                if existing is None:
                    uid = str(uuid4())
                    conn.execute(
                        """
                        INSERT INTO assets_tables (
                            table_uid, system_id, source_id, asset_kind, table_name,
                            asset_desc, row_count_est, update_freq, retention_period,
                            storage_location, mgmt_attrs_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            uid,
                            system_id,
                            source_id,
                            tbl.asset_kind,
                            tbl.table_name,
                            tbl.asset_desc,
                            tbl.row_count_est,
                            tbl.update_freq,
                            tbl.retention_period,
                            tbl.storage_location,
                            json.dumps(tbl.mgmt_attrs, ensure_ascii=False, sort_keys=True),
                        ),
                    )
                    tables_created += 1
                else:
                    merged_mgmt = dict(existing.get("mgmt_attrs_json") or {})
                    merged_mgmt.update(tbl.mgmt_attrs)
                    conn.execute(
                        """
                        UPDATE assets_tables
                        SET source_id = ?,
                            asset_desc = COALESCE(?, asset_desc),
                            row_count_est = COALESCE(?, row_count_est),
                            update_freq = COALESCE(?, update_freq),
                            retention_period = COALESCE(?, retention_period),
                            storage_location = COALESCE(?, storage_location),
                            mgmt_attrs_json = ?
                        WHERE table_uid = ?
                        """,
                        (
                            source_id,
                            tbl.asset_desc,
                            tbl.row_count_est,
                            tbl.update_freq,
                            tbl.retention_period,
                            tbl.storage_location,
                            json.dumps(merged_mgmt, ensure_ascii=False, sort_keys=True),
                            existing["table_uid"],
                        ),
                    )
                    tables_updated += 1

        elif result.origin == "db":
            matched_table_uids: set[str] = set()
            for tbl in result.tables:
                existing = _match_rel_table(tbl)
                if existing is None:
                    t_uid = str(uuid4())
                    status = "db_only" if reconciled else None
                    conn.execute(
                        """
                        INSERT INTO assets_tables (
                            table_uid, system_id, source_id, asset_kind, schema_name,
                            table_name, table_comment, row_count_est, update_freq,
                            retention_period, storage_location, dict_diff_status, excluded
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            t_uid,
                            system_id,
                            source_id,
                            tbl.asset_kind,
                            tbl.schema_name,
                            tbl.table_name,
                            tbl.table_comment,
                            tbl.row_count_est,
                            tbl.update_freq,
                            tbl.retention_period,
                            tbl.storage_location,
                            status,
                        ),
                    )
                    tables_created += 1
                    for fld in tbl.fields:
                        _insert_field(
                            conn,
                            table_uid=t_uid,
                            system_id=system_id,
                            fld=fld,
                            dict_comment=None,
                            db_comment=fld.column_comment,
                            dict_data_type=None,
                            db_data_type=fld.data_type,
                            diff_status=status,
                            excluded=0,
                            exclude_reason=None,
                        )
                        fields_created += 1
                    continue

                t_uid = existing["table_uid"]
                matched_table_uids.add(t_uid)
                table_from_dict = reconciled and existing.get("dict_diff_status") != "db_only"

                # Preserve non-empty dictionary table comment if DB comment is empty
                existing_comment = _clean_text(existing.get("table_comment"))
                db_t_comment = _clean_text(tbl.table_comment)
                effective_t_comment = db_t_comment or existing_comment
                t_comment_mismatch = bool(
                    table_from_dict and existing_comment and db_t_comment and existing_comment != db_t_comment
                )

                existing_f_map = {
                    normalize_identifier(f["column_name"]): f
                    for f in fields_by_table.get(t_uid, [])
                }
                seen_f_keys: set[str] = set()
                field_statuses: list[str | None] = []

                for fld in tbl.fields:
                    fkey = normalize_identifier(fld.column_name)
                    seen_f_keys.add(fkey)
                    ef = existing_f_map.get(fkey)
                    if ef is None:
                        f_status = "db_only" if reconciled else None
                        _insert_field(
                            conn,
                            table_uid=t_uid,
                            system_id=system_id,
                            fld=fld,
                            dict_comment=None,
                            db_comment=fld.column_comment,
                            dict_data_type=None,
                            db_data_type=fld.data_type,
                            diff_status=f_status,
                            excluded=0,
                            exclude_reason=None,
                        )
                        fields_created += 1
                        field_statuses.append(f_status)
                        continue

                    field_from_dict = reconciled and (
                        ef.get("dict_diff_status") != "db_only"
                        or ef.get("dict_data_type") is not None
                        or ef.get("dict_comment") is not None
                    )
                    dict_comment = ef.get("dict_comment")
                    if dict_comment is None and field_from_dict and ef.get("db_comment") is None:
                        dict_comment = ef.get("column_comment")
                    dict_data_type = ef.get("dict_data_type")
                    if dict_data_type is None and field_from_dict and ef.get("db_data_type") is None:
                        dict_data_type = ef.get("data_type")

                    db_comment = _clean_text(fld.column_comment)
                    db_data_type = _clean_text(fld.data_type)
                    eff_comment = _effective_comment(db_comment, dict_comment)
                    eff_type = _effective_type(db_data_type, dict_data_type)
                    if field_from_dict:
                        f_status = _compute_field_diff(dict_data_type, db_data_type, dict_comment, db_comment)
                    elif reconciled:
                        f_status = "db_only"
                    else:
                        f_status = None

                    tags = (
                        fld.sample_pattern_tags
                        if result.sampling_enabled
                        else list(ef.get("sample_pattern_tags") or [])
                    )
                    excluded = 0 if _should_auto_restore(ef) else ef["excluded"]
                    exclude_reason = None if _should_auto_restore(ef) else ef.get("exclude_reason")

                    conn.execute(
                        """
                        UPDATE assets_fields
                        SET column_name = ?,
                            column_comment = ?,
                            data_type = ?,
                            is_pk = ?,
                            nullable = ?,
                            sample_pattern_tags = ?,
                            dict_diff_status = ?,
                            dict_comment = ?,
                            db_comment = ?,
                            dict_data_type = ?,
                            db_data_type = ?,
                            excluded = ?,
                            exclude_reason = ?
                        WHERE field_uid = ?
                        """,
                        (
                            fld.column_name,
                            eff_comment,
                            eff_type,
                            1 if fld.is_pk else 0,
                            None if fld.nullable is None else (1 if fld.nullable else 0),
                            json.dumps(tags, ensure_ascii=False),
                            f_status,
                            dict_comment,
                            db_comment,
                            dict_data_type,
                            db_data_type,
                            excluded,
                            exclude_reason,
                            ef["field_uid"],
                        ),
                    )
                    fields_updated += 1
                    field_statuses.append(f_status)

                # Fields present in dict for this table but absent in live DB -> dict_only + soft exclude
                for fkey, ef in existing_f_map.items():
                    if fkey in seen_f_keys:
                        continue
                    if reconciled and ef.get("dict_diff_status") != "db_only":
                        dict_comment = ef.get("dict_comment")
                        if dict_comment is None and ef.get("db_comment") is None:
                            dict_comment = ef.get("column_comment")
                        dict_data_type = ef.get("dict_data_type")
                        if dict_data_type is None and ef.get("db_data_type") is None:
                            dict_data_type = ef.get("data_type")
                        will_exclude = _can_auto_exclude(ef)
                        new_excluded = 1 if will_exclude else ef["excluded"]
                        new_reason = DICT_ONLY_EXCLUDE_REASON if will_exclude else ef.get("exclude_reason")
                        conn.execute(
                            """
                            UPDATE assets_fields
                            SET dict_diff_status = 'dict_only',
                                dict_comment = ?,
                                dict_data_type = ?,
                                excluded = ?,
                                exclude_reason = ?
                            WHERE field_uid = ?
                            """,
                            (dict_comment, dict_data_type, new_excluded, new_reason, ef["field_uid"]),
                        )
                        fields_updated += 1
                        if will_exclude:
                            soft_excluded_fields += 1
                        field_statuses.append("dict_only")

                if table_from_dict:
                    has_field_diff = any(s in ("mismatch", "dict_only", "db_only") for s in field_statuses)
                    t_status = "mismatch" if (has_field_diff or t_comment_mismatch) else "matched"
                elif reconciled:
                    t_status = "db_only"
                else:
                    t_status = None

                t_excluded = 0 if _should_auto_restore(existing) else existing["excluded"]
                t_exclude_reason = None if _should_auto_restore(existing) else existing.get("exclude_reason")
                conn.execute(
                    """
                    UPDATE assets_tables
                    SET source_id = ?,
                        asset_kind = ?,
                        schema_name = COALESCE(?, schema_name),
                        table_name = ?,
                        table_comment = ?,
                        row_count_est = COALESCE(?, row_count_est),
                        dict_diff_status = ?,
                        excluded = ?,
                        exclude_reason = ?
                    WHERE table_uid = ?
                    """,
                    (
                        source_id,
                        tbl.asset_kind,
                        tbl.schema_name,
                        tbl.table_name,
                        effective_t_comment,
                        tbl.row_count_est,
                        t_status,
                        t_excluded,
                        t_exclude_reason,
                        t_uid,
                    ),
                )
                tables_updated += 1

            # Dict tables absent from live DB -> dict_only + default soft exclusion
            if reconciled:
                for t in rel_tables:
                    t_uid = t["table_uid"]
                    if t_uid in matched_table_uids:
                        continue
                    if t.get("dict_diff_status") == "db_only":
                        continue
                    t_schema_norm = normalize_identifier(t.get("schema_name"))
                    if normalized_scope and t_schema_norm and t_schema_norm not in normalized_scope:
                        continue
                    will_exclude_t = _can_auto_exclude(t)
                    conn.execute(
                        """
                        UPDATE assets_tables
                        SET dict_diff_status = 'dict_only',
                            excluded = ?,
                            exclude_reason = ?
                        WHERE table_uid = ?
                        """,
                        (
                            1 if will_exclude_t else t["excluded"],
                            DICT_ONLY_EXCLUDE_REASON if will_exclude_t else t.get("exclude_reason"),
                            t_uid,
                        ),
                    )
                    tables_updated += 1
                    if will_exclude_t:
                        soft_excluded_tables += 1
                    for ef in fields_by_table.get(t_uid, []):
                        will_exclude_f = _can_auto_exclude(ef)
                        dict_c = ef.get("dict_comment") if ef.get("dict_comment") is not None else ef.get("column_comment")
                        dict_t = ef.get("dict_data_type") if ef.get("dict_data_type") is not None else ef.get("data_type")
                        conn.execute(
                            """
                            UPDATE assets_fields
                            SET dict_diff_status = 'dict_only',
                                dict_comment = ?,
                                dict_data_type = ?,
                                excluded = ?,
                                exclude_reason = ?
                            WHERE field_uid = ?
                            """,
                            (
                                dict_c,
                                dict_t,
                                1 if will_exclude_f else ef["excluded"],
                                DICT_ONLY_EXCLUDE_REASON if will_exclude_f else ef.get("exclude_reason"),
                                ef["field_uid"],
                            ),
                        )
                        fields_updated += 1
                        if will_exclude_f:
                            soft_excluded_fields += 1

        else:
            # result.origin == "dict"
            matched_table_uids = set()
            for tbl in result.tables:
                existing = _match_rel_table(tbl)
                if existing is None:
                    t_uid = str(uuid4())
                    t_status = "dict_only" if reconciled else None
                    t_excl = 1 if reconciled else 0
                    t_reason = DICT_ONLY_EXCLUDE_REASON if reconciled else None
                    conn.execute(
                        """
                        INSERT INTO assets_tables (
                            table_uid, system_id, source_id, asset_kind, schema_name,
                            table_name, table_comment, row_count_est, update_freq,
                            retention_period, storage_location, dict_diff_status,
                            excluded, exclude_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            t_uid,
                            system_id,
                            source_id,
                            tbl.asset_kind,
                            tbl.schema_name,
                            tbl.table_name,
                            tbl.table_comment,
                            tbl.row_count_est,
                            tbl.update_freq,
                            tbl.retention_period,
                            tbl.storage_location,
                            t_status,
                            t_excl,
                            t_reason,
                        ),
                    )
                    tables_created += 1
                    if t_excl:
                        soft_excluded_tables += 1
                    for fld in tbl.fields:
                        _insert_field(
                            conn,
                            table_uid=t_uid,
                            system_id=system_id,
                            fld=fld,
                            dict_comment=fld.column_comment,
                            db_comment=None,
                            dict_data_type=fld.data_type,
                            db_data_type=None,
                            diff_status=t_status,
                            excluded=t_excl,
                            exclude_reason=t_reason,
                        )
                        fields_created += 1
                        if t_excl:
                            soft_excluded_fields += 1
                    continue

                t_uid = existing["table_uid"]
                matched_table_uids.add(t_uid)
                table_has_db = reconciled and existing.get("dict_diff_status") != "dict_only"
                existing_f_map = {
                    normalize_identifier(f["column_name"]): f
                    for f in fields_by_table.get(t_uid, [])
                }
                seen_f_keys = set()
                field_statuses = []

                for fld in tbl.fields:
                    fkey = normalize_identifier(fld.column_name)
                    seen_f_keys.add(fkey)
                    ef = existing_f_map.get(fkey)
                    if ef is None:
                        f_status = "dict_only" if table_has_db else None
                        f_excl = 1 if table_has_db else 0
                        f_reason = DICT_ONLY_EXCLUDE_REASON if table_has_db else None
                        _insert_field(
                            conn,
                            table_uid=t_uid,
                            system_id=system_id,
                            fld=fld,
                            dict_comment=fld.column_comment,
                            db_comment=None,
                            dict_data_type=fld.data_type,
                            db_data_type=None,
                            diff_status=f_status,
                            excluded=f_excl,
                            exclude_reason=f_reason,
                        )
                        fields_created += 1
                        if f_excl:
                            soft_excluded_fields += 1
                        field_statuses.append(f_status)
                        continue

                    field_has_db = table_has_db and (
                        ef.get("dict_diff_status") != "dict_only"
                        or ef.get("db_data_type") is not None
                        or ef.get("db_comment") is not None
                    )
                    db_comment = ef.get("db_comment")
                    if db_comment is None and field_has_db and ef.get("dict_comment") is None:
                        db_comment = ef.get("column_comment")
                    db_data_type = ef.get("db_data_type")
                    if db_data_type is None and field_has_db and ef.get("dict_data_type") is None:
                        db_data_type = ef.get("data_type")

                    dict_comment = _clean_text(fld.column_comment)
                    dict_data_type = _clean_text(fld.data_type)
                    eff_comment = _effective_comment(db_comment, dict_comment)
                    eff_type = _effective_type(db_data_type, dict_data_type)
                    f_status = (
                        _compute_field_diff(dict_data_type, db_data_type, dict_comment, db_comment)
                        if field_has_db
                        else None
                    )
                    conn.execute(
                        """
                        UPDATE assets_fields
                        SET column_comment = ?,
                            data_type = ?,
                            is_pk = CASE WHEN ? THEN is_pk ELSE ? END,
                            nullable = CASE WHEN ? THEN nullable ELSE ? END,
                            dict_diff_status = ?,
                            dict_comment = ?,
                            db_comment = ?,
                            dict_data_type = ?,
                            db_data_type = ?
                        WHERE field_uid = ?
                        """,
                        (
                            eff_comment,
                            eff_type,
                            1 if field_has_db else 0,
                            1 if fld.is_pk else 0,
                            1 if field_has_db else 0,
                            None if fld.nullable is None else (1 if fld.nullable else 0),
                            f_status,
                            dict_comment,
                            db_comment,
                            dict_data_type,
                            db_data_type,
                            ef["field_uid"],
                        ),
                    )
                    fields_updated += 1
                    field_statuses.append(f_status)

                if table_has_db:
                    for fkey, ef in existing_f_map.items():
                        if fkey in seen_f_keys:
                            continue
                        if ef.get("dict_diff_status") != "dict_only":
                            conn.execute(
                                "UPDATE assets_fields SET dict_diff_status = 'db_only' WHERE field_uid = ?",
                                (ef["field_uid"],),
                            )
                            fields_updated += 1
                            field_statuses.append("db_only")

                existing_t_comment = _clean_text(existing.get("table_comment"))
                dict_t_comment = _clean_text(tbl.table_comment)
                eff_t_comment = (existing_t_comment or dict_t_comment) if table_has_db else (dict_t_comment or existing_t_comment)
                t_comment_mismatch = bool(
                    table_has_db and existing_t_comment and dict_t_comment and existing_t_comment != dict_t_comment
                )
                if table_has_db:
                    has_field_diff = any(s in ("mismatch", "dict_only", "db_only") for s in field_statuses)
                    t_status = "mismatch" if (has_field_diff or t_comment_mismatch) else "matched"
                else:
                    t_status = None
                conn.execute(
                    """
                    UPDATE assets_tables
                    SET table_comment = ?,
                        row_count_est = CASE WHEN ? AND row_count_est IS NOT NULL THEN row_count_est ELSE COALESCE(?, row_count_est) END,
                        update_freq = COALESCE(?, update_freq),
                        retention_period = COALESCE(?, retention_period),
                        storage_location = COALESCE(?, storage_location),
                        dict_diff_status = ?
                    WHERE table_uid = ?
                    """,
                    (
                        eff_t_comment,
                        1 if table_has_db else 0,
                        tbl.row_count_est,
                        tbl.update_freq,
                        tbl.retention_period,
                        tbl.storage_location,
                        t_status,
                        t_uid,
                    ),
                )
                tables_updated += 1

            # Existing DB tables not mentioned in incoming dictionary -> db_only
            if reconciled:
                for t in rel_tables:
                    t_uid = t["table_uid"]
                    if t_uid in matched_table_uids or t.get("dict_diff_status") == "dict_only":
                        continue
                    conn.execute(
                        "UPDATE assets_tables SET dict_diff_status = 'db_only' WHERE table_uid = ?",
                        (t_uid,),
                    )
                    conn.execute(
                        "UPDATE assets_fields SET dict_diff_status = 'db_only' WHERE table_uid = ? AND (dict_diff_status IS NULL OR dict_diff_status != 'dict_only')",
                        (t_uid,),
                    )
                    tables_updated += 1

        # Compute final counts inside the same transaction
        table_diff_rows = conn.execute(
            """
            SELECT COALESCE(dict_diff_status, 'unreconciled') AS status, COUNT(*) AS cnt
            FROM assets_tables
            WHERE system_id = ? AND asset_kind IN ('table', 'view')
            GROUP BY COALESCE(dict_diff_status, 'unreconciled')
            """,
            (system_id,),
        ).fetchall()
        field_diff_rows = conn.execute(
            """
            SELECT COALESCE(dict_diff_status, 'unreconciled') AS status, COUNT(*) AS cnt
            FROM assets_fields
            WHERE system_id = ?
            GROUP BY COALESCE(dict_diff_status, 'unreconciled')
            """,
            (system_id,),
        ).fetchall()
        totals = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM assets_tables WHERE system_id = ?) AS t_cnt,
                (SELECT COUNT(*) FROM assets_fields WHERE system_id = ?) AS f_cnt
            """,
            (system_id, system_id),
        ).fetchone()

        table_diffs = {r["status"]: int(r["cnt"]) for r in table_diff_rows}
        field_diffs = {r["status"]: int(r["cnt"]) for r in field_diff_rows}
        final_summary = {
            **initial_summary,
            "reconciled": reconciled,
            "tables_created": tables_created,
            "tables_updated": tables_updated,
            "fields_created": fields_created,
            "fields_updated": fields_updated,
            "table_diffs": table_diffs,
            "field_diffs": field_diffs,
            "soft_excluded_tables": soft_excluded_tables,
            "soft_excluded_fields": soft_excluded_fields,
        }
        check_metadata(final_summary)
        conn.execute(
            "UPDATE data_sources SET summary_json = ? WHERE id = ?",
            (json.dumps(final_summary, ensure_ascii=False, sort_keys=True), source_id),
        )

    summary = ReconcileSummary(
        source_id=source_id,
        origin=result.origin,
        reconciled=reconciled,
        tables_total=int(totals["t_cnt"]),
        fields_total=int(totals["f_cnt"]),
        tables_created=tables_created,
        tables_updated=tables_updated,
        fields_created=fields_created,
        fields_updated=fields_updated,
        table_diffs=table_diffs,
        field_diffs=field_diffs,
        soft_excluded_tables=soft_excluded_tables,
        soft_excluded_fields=soft_excluded_fields,
    )

    project.journal.append(
        {
            "actor": actor.strip(),
            "action": "asset_reconcile" if reconciled else "asset_collect",
            "target_uid": system_id,
            "after": {
                "source_id": source_id,
                "source_type": result.source_type,
                "origin": result.origin,
                "display_target": result.display_target,
                "sampling_enabled": result.sampling_enabled,
                "tables_total": summary.tables_total,
                "fields_total": summary.fields_total,
                "field_diffs": field_diffs,
            },
            "reason": f"导入/采集来源 {result.display_target}",
        }
    )

    return summary


def _insert_field(
    conn: Any,
    *,
    table_uid: str,
    system_id: str,
    fld: CollectedField,
    dict_comment: str | None,
    db_comment: str | None,
    dict_data_type: str | None,
    db_data_type: str | None,
    diff_status: str | None,
    excluded: int,
    exclude_reason: str | None,
) -> str:
    field_uid = str(uuid4())
    eff_comment = _effective_comment(db_comment, dict_comment)
    eff_type = _effective_type(db_data_type, dict_data_type)
    conn.execute(
        """
        INSERT INTO assets_fields (
            field_uid, table_uid, system_id, column_name, column_comment, data_type,
            is_pk, nullable, sample_pattern_tags, dict_diff_status,
            dict_comment, db_comment, dict_data_type, db_data_type,
            excluded, exclude_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            field_uid,
            table_uid,
            system_id,
            fld.column_name,
            eff_comment,
            eff_type,
            1 if fld.is_pk else 0,
            None if fld.nullable is None else (1 if fld.nullable else 0),
            json.dumps(fld.sample_pattern_tags, ensure_ascii=False),
            diff_status,
            dict_comment,
            db_comment,
            dict_data_type,
            db_data_type,
            excluded,
            exclude_reason,
        ),
    )
    return field_uid


def set_asset_exclusion(
    project: ProjectWorkspace,
    *,
    entity: Literal["assets_tables", "assets_fields"],
    uid: str,
    excluded: bool,
    reason: str | None,
    actor: str,
) -> dict[str, Any]:
    """Soft-exclude or manually restore an asset table or field with append-only journal logging."""
    repo = project.repositories
    existing = repo.get(entity, uid)
    if existing is None:
        raise FileNotFoundError("资产记录不存在")
    if excluded and (not reason or not reason.strip()):
        raise ValueError("软排除资产必须填写排除原因")

    changes: dict[str, Any] = {
        "excluded": 1 if excluded else 0,
        "exclude_reason": reason.strip() if excluded and reason else None,
        "locked_by_human": 1,
    }
    updated = repo.update(entity, uid, changes)
    project.journal.append(
        {
            "actor": actor.strip(),
            "action": "asset_exclude" if excluded else "asset_restore",
            "target_uid": uid,
            "before": {
                "excluded": existing["excluded"],
                "exclude_reason": existing.get("exclude_reason"),
            },
            "after": {
                "excluded": updated["excluded"],
                "exclude_reason": updated.get("exclude_reason"),
            },
            "reason": (reason or "人工取消软排除").strip(),
        }
    )
    return updated
