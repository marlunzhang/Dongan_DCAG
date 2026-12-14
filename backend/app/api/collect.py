"""FastAPI routes for systems, offline imports, read-only SQL scripts, direct scans, and dict-DB diffs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import unquote

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from pydantic import Field, SecretStr
from starlette.concurrency import run_in_threadpool

from app.api.rules import Project, _upload, same_origin
from app.collectors.base import CollectorContract, DbDialect, DbEngine, OriginKind
from app.collectors.cli import run_scan_subprocess
from app.collectors.db_scanner import DbScanConfig, DriverUnavailableError, probe_drivers
from app.collectors.ddl_parser import DdlDialect, parse_ddl
from app.collectors.dict_importer import (
    ImportMode,
    TabularFormat,
    export_unstructured_template,
    import_dictionary,
    import_unstructured,
    inspect_tabular,
)
from app.collectors.reconciler import reconcile_collection, set_asset_exclusion
from app.collectors.sampler import (
    DEFAULT_SAMPLE_ROWS,
    DEFAULT_TABLE_TIMEOUT_SECONDS,
    HARD_MAX_SAMPLE_ROWS,
    HARD_MAX_TABLE_TIMEOUT_SECONDS,
    SamplingConfig,
    patterns_from_rule_pack,
)
from app.collectors.sql_scripts import generate_readonly_sql, list_sql_dialects
from app.rules.loader import load_project
from app.rules.schema import Word


router = APIRouter(prefix="/api", dependencies=[Depends(same_origin)])


class SystemInput(CollectorContract):
    name: Word
    business_line: Word | None = None
    mlps_level: Word | None = None
    deploy_mode: Word | None = None
    network_zone: Word | None = None
    vendor: Word | None = None
    owner_dept: Word | None = None
    owner_person: Word | None = None
    notes: str | None = Field(default=None, max_length=2000)
    default_mgmt_attrs_json: dict[str, Any] = Field(default_factory=dict)


class SqlScriptRequest(CollectorContract):
    dialect: DbDialect
    schemas: list[str] = Field(default_factory=list, max_length=64)


class DirectScanRequest(CollectorContract):
    db_type: DbEngine
    host: str = Field(min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    database: str = Field(min_length=1, max_length=255)
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr
    schemas: list[str] = Field(default_factory=list, max_length=64)
    compat_mode: Literal["pg", "oracle"] = "pg"
    oracle_thick: bool = False
    sampling_enabled: bool = False
    sampling_confirmed: bool = False
    sample_rows: int = Field(default=DEFAULT_SAMPLE_ROWS, ge=1, le=HARD_MAX_SAMPLE_ROWS)
    sample_timeout: float = Field(
        default=DEFAULT_TABLE_TIMEOUT_SECONDS, gt=0.0, le=HARD_MAX_TABLE_TIMEOUT_SECONDS
    )
    actor: Word = "本机操作员"


class ExclusionInput(CollectorContract):
    entity: Literal["assets_tables", "assets_fields"]
    uid: Word
    excluded: bool
    reason: Word | None = None
    actor: Word = "本机操作员"


def _drivers_dir(request: Request) -> Path | None:
    return getattr(request.app.state, "drivers_dir", None)


def _decode_options_header(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(unquote(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "导入选项头 X-Collect-Options 格式无效") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(422, "导入选项必须为 JSON 对象")
    return parsed


@router.get("/collect/drivers")
def get_drivers(request: Request) -> list[dict[str, Any]]:
    return [item.to_dict() for item in probe_drivers(_drivers_dir(request))]


@router.get("/collect/sql-dialects")
def get_sql_dialects() -> list[dict[str, str]]:
    return list_sql_dialects()


@router.post("/collect/sql-script")
def build_sql_script(body: SqlScriptRequest) -> dict[str, Any]:
    bundle = generate_readonly_sql(body.dialect, schemas=body.schemas or None)
    return {
        "dialect": bundle.dialect,
        "db_type": bundle.db_type,
        "title": bundle.title,
        "filename": bundle.filename,
        "sql": bundle.sql,
        "instructions": bundle.instructions,
        "expected_columns": list(bundle.expected_columns),
    }


@router.get("/collect/unstructured-template")
def download_unstructured_template() -> Response:
    return Response(
        content=export_unstructured_template(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="unstructured_assets_template.xlsx"'},
    )


@router.get("/projects/{project_id}/systems")
def list_systems(project: Project) -> list[dict[str, Any]]:
    systems = project.repositories.list("systems", limit=1000)
    with project.database.connection() as conn:
        t_stats = {
            row["system_id"]: dict(row)
            for row in conn.execute(
                """
                SELECT system_id,
                       COUNT(*) AS table_count,
                       SUM(CASE WHEN excluded = 0 THEN 1 ELSE 0 END) AS active_table_count
                FROM assets_tables
                GROUP BY system_id
                """
            )
        }
        f_stats = {
            row["system_id"]: dict(row)
            for row in conn.execute(
                """
                SELECT system_id,
                       COUNT(*) AS field_count,
                       SUM(CASE WHEN excluded = 0 THEN 1 ELSE 0 END) AS active_field_count,
                       SUM(CASE WHEN dict_diff_status = 'matched' THEN 1 ELSE 0 END) AS diff_matched,
                       SUM(CASE WHEN dict_diff_status = 'mismatch' THEN 1 ELSE 0 END) AS diff_mismatch,
                       SUM(CASE WHEN dict_diff_status = 'db_only' THEN 1 ELSE 0 END) AS diff_db_only,
                       SUM(CASE WHEN dict_diff_status = 'dict_only' THEN 1 ELSE 0 END) AS diff_dict_only
                FROM assets_fields
                GROUP BY system_id
                """
            )
        }
        s_counts = {
            row["system_id"]: int(row["cnt"])
            for row in conn.execute("SELECT system_id, COUNT(*) AS cnt FROM data_sources GROUP BY system_id")
        }

    enriched: list[dict[str, Any]] = []
    for sys_row in systems:
        sid = sys_row["id"]
        ts = t_stats.get(sid, {})
        fs = f_stats.get(sid, {})
        enriched.append(
            {
                **sys_row,
                "source_count": s_counts.get(sid, 0),
                "table_count": int(ts.get("table_count") or 0),
                "active_table_count": int(ts.get("active_table_count") or 0),
                "field_count": int(fs.get("field_count") or 0),
                "active_field_count": int(fs.get("active_field_count") or 0),
                "diff_counts": {
                    "matched": int(fs.get("diff_matched") or 0),
                    "mismatch": int(fs.get("diff_mismatch") or 0),
                    "db_only": int(fs.get("diff_db_only") or 0),
                    "dict_only": int(fs.get("diff_dict_only") or 0),
                },
            }
        )
    return enriched


@router.post("/projects/{project_id}/systems", status_code=201)
def create_system(project: Project, body: SystemInput) -> dict[str, Any]:
    created = project.repositories.create("systems", body.model_dump())
    return {
        **created,
        "source_count": 0,
        "table_count": 0,
        "active_table_count": 0,
        "field_count": 0,
        "active_field_count": 0,
        "diff_counts": {"matched": 0, "mismatch": 0, "db_only": 0, "dict_only": 0},
    }


@router.put("/projects/{project_id}/systems/{system_id}")
def update_system(project: Project, system_id: str, body: SystemInput) -> dict[str, Any]:
    if project.repositories.get("systems", system_id) is None:
        raise HTTPException(404, "指定的业务系统不存在")
    return project.repositories.update("systems", system_id, body.model_dump())


@router.post("/projects/{project_id}/systems/{system_id}/collect/ddl")
async def collect_ddl(
    request: Request,
    project: Project,
    system_id: str,
    dialect: DdlDialect = "auto",
    origin: Literal["dict", "db"] = "dict",
    filename: str | None = None,
    actor: str = "本机操作员",
) -> dict[str, Any]:
    raw = await _upload(request)

    def _run() -> dict[str, Any]:
        result = parse_ddl(raw, dialect=dialect, origin=origin, filename=filename)
        reconcile = reconcile_collection(project, system_id, result, actor=actor)
        return {
            "status": "ok",
            "result": {
                "source_type": result.source_type,
                "origin": result.origin,
                "display_target": result.display_target,
                "summary": result.summary,
                "warnings": result.warnings,
                "issues": [i.model_dump() for i in result.issues],
            },
            "reconcile": reconcile.to_dict(),
        }

    return await run_in_threadpool(_run)


@router.post("/projects/{project_id}/systems/{system_id}/collect/tabular/inspect")
async def inspect_tabular_upload(
    request: Request,
    project: Project,
    system_id: str,
    fmt: TabularFormat,
    mode: ImportMode = "dict",
    sheet: str | None = None,
) -> dict[str, Any]:
    if project.repositories.get("systems", system_id) is None:
        raise HTTPException(404, "指定的业务系统不存在")
    raw = await _upload(request)
    return await run_in_threadpool(
        inspect_tabular, raw, fmt, sheet=sheet, mode=mode, project_path=project.path
    )


@router.post("/projects/{project_id}/systems/{system_id}/collect/dict")
async def collect_dictionary(
    request: Request,
    project: Project,
    system_id: str,
    fmt: TabularFormat,
    origin: Literal["dict", "db"] = "dict",
    filename: str | None = None,
    actor: str = "本机操作员",
    options_header: Annotated[str | None, Header(alias="X-Collect-Options")] = None,
) -> dict[str, Any]:
    raw = await _upload(request)
    opts = _decode_options_header(options_header)
    mapping = opts.get("mapping")
    if not isinstance(mapping, dict):
        raise HTTPException(422, "请通过列映射向导指定表名与字段名列")

    def _run() -> dict[str, Any]:
        result = import_dictionary(
            raw,
            fmt,
            mapping=mapping,
            sheet=opts.get("sheet"),
            header_row=opts.get("header_row"),
            fill_down_table=bool(opts.get("fill_down_table", True)),
            origin=origin,
            filename=filename,
            project_path=project.path,
        )
        reconcile = reconcile_collection(project, system_id, result, actor=actor)
        return {
            "status": "ok",
            "result": {
                "source_type": result.source_type,
                "origin": result.origin,
                "display_target": result.display_target,
                "summary": result.summary,
                "warnings": result.warnings,
                "issues": [i.model_dump() for i in result.issues],
            },
            "reconcile": reconcile.to_dict(),
        }

    return await run_in_threadpool(_run)


@router.post("/projects/{project_id}/systems/{system_id}/collect/readonly-csv")
async def collect_readonly_csv(
    request: Request,
    project: Project,
    system_id: str,
    db_type: DbEngine,
    filename: str | None = None,
    actor: str = "本机操作员",
) -> dict[str, Any]:
    raw = await _upload(request)

    def _run() -> dict[str, Any]:
        from app.collectors.sql_scripts import parse_readonly_sql_csv

        result = parse_readonly_sql_csv(raw, db_type=db_type, filename=filename)
        reconcile = reconcile_collection(project, system_id, result, actor=actor)
        return {
            "status": "ok",
            "result": {
                "source_type": result.source_type,
                "origin": result.origin,
                "display_target": result.display_target,
                "summary": result.summary,
                "warnings": result.warnings,
                "issues": [i.model_dump() for i in result.issues],
            },
            "reconcile": reconcile.to_dict(),
        }

    return await run_in_threadpool(_run)


@router.post("/projects/{project_id}/systems/{system_id}/collect/unstructured")
async def collect_unstructured(
    request: Request,
    project: Project,
    system_id: str,
    fmt: TabularFormat,
    filename: str | None = None,
    actor: str = "本机操作员",
    options_header: Annotated[str | None, Header(alias="X-Collect-Options")] = None,
) -> dict[str, Any]:
    raw = await _upload(request)
    opts = _decode_options_header(options_header)

    def _run() -> dict[str, Any]:
        result = import_unstructured(
            raw,
            fmt,
            mapping=opts.get("mapping"),
            sheet=opts.get("sheet"),
            header_row=opts.get("header_row"),
            filename=filename,
            project_path=project.path,
        )
        reconcile = reconcile_collection(project, system_id, result, actor=actor)
        return {
            "status": "ok",
            "result": {
                "source_type": result.source_type,
                "origin": result.origin,
                "display_target": result.display_target,
                "summary": result.summary,
                "warnings": result.warnings,
                "issues": [i.model_dump() for i in result.issues],
            },
            "reconcile": reconcile.to_dict(),
        }

    return await run_in_threadpool(_run)


@router.post("/projects/{project_id}/systems/{system_id}/collect/scan")
async def collect_direct_scan(
    request: Request,
    project: Project,
    system_id: str,
    body: DirectScanRequest,
) -> dict[str, Any]:
    if project.repositories.get("systems", system_id) is None:
        raise HTTPException(404, "指定的业务系统不存在")
    if body.sampling_enabled and not body.sampling_confirmed:
        raise HTTPException(422, "开启内存小样本抽样前须先确认红线说明（不落盘、不打日志、不进 LLM）")

    drivers_dir = _drivers_dir(request)
    scan_runner = getattr(request.app.state, "scan_runner", None) or run_scan_subprocess

    def _run() -> dict[str, Any]:
        rule_pack, _ = load_project(project)
        patterns = patterns_from_rule_pack(rule_pack)
        scan_cfg = DbScanConfig(
            db_type=body.db_type,
            host=body.host,
            port=body.port,
            database=body.database,
            username=body.username,
            password=body.password,
            schemas=body.schemas,
            compat_mode=body.compat_mode,
            oracle_thick=body.oracle_thick,
            sampling=SamplingConfig(
                enabled=body.sampling_enabled,
                max_rows=body.sample_rows,
                timeout_seconds=body.sample_timeout,
            ),
        )
        try:
            result = scan_runner(scan_cfg, drivers_dir=drivers_dir, patterns=patterns)
        except DriverUnavailableError as exc:
            return exc.to_dict()

        reconcile = reconcile_collection(
            project,
            system_id,
            result,
            actor=body.actor,
            scope_schemas=body.schemas or None,
        )
        return {
            "status": "ok",
            "result": {
                "source_type": result.source_type,
                "origin": result.origin,
                "display_target": result.display_target,
                "sampling_enabled": result.sampling_enabled,
                "summary": result.summary,
                "warnings": result.warnings,
                "issues": [i.model_dump() for i in result.issues],
            },
            "reconcile": reconcile.to_dict(),
        }

    return await run_in_threadpool(_run)


@router.get("/projects/{project_id}/sources")
def list_sources(project: Project, system_id: str | None = None) -> list[dict[str, Any]]:
    filters = {"system_id": system_id} if system_id else None
    rows = project.repositories.list("data_sources", filters=filters, limit=1000)
    rows.sort(key=lambda r: r.get("scanned_at") or "", reverse=True)
    return rows


@router.get("/projects/{project_id}/assets/tables")
def list_asset_tables(
    project: Project,
    system_id: str | None = None,
    asset_kind: str | None = None,
    diff_status: str | None = None,
    excluded: int | None = Query(default=None, ge=0, le=1),
    search: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if system_id:
        clauses.append("t.system_id = ?")
        params.append(system_id)
    if asset_kind:
        clauses.append("t.asset_kind = ?")
        params.append(asset_kind)
    if diff_status:
        if diff_status == "unreconciled":
            clauses.append("t.dict_diff_status IS NULL")
        else:
            clauses.append("t.dict_diff_status = ?")
            params.append(diff_status)
    if excluded is not None:
        clauses.append("t.excluded = ?")
        params.append(excluded)
    if search and search.strip():
        like = f"%{search.strip()}%"
        clauses.append("(t.table_name LIKE ? OR COALESCE(t.table_comment, '') LIKE ? OR COALESCE(t.asset_desc, '') LIKE ?)")
        params.extend([like, like, like])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with project.database.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT t.*,
                   COUNT(f.field_uid) AS field_count,
                   SUM(CASE WHEN f.excluded = 0 THEN 1 ELSE 0 END) AS active_field_count,
                   SUM(CASE WHEN f.sample_pattern_tags != '[]' THEN 1 ELSE 0 END) AS tagged_field_count
            FROM assets_tables t
            LEFT JOIN assets_fields f ON f.table_uid = t.table_uid
            {where}
            GROUP BY t.table_uid
            ORDER BY t.excluded ASC, COALESCE(t.schema_name, ''), t.table_name
            LIMIT 2000
            """,
            tuple(params),
        ).fetchall()

    output: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["involved_cat_codes"] = json.loads(item["involved_cat_codes"])
        item["mgmt_attrs_json"] = json.loads(item["mgmt_attrs_json"])
        item["field_count"] = int(item["field_count"] or 0)
        item["active_field_count"] = int(item["active_field_count"] or 0)
        item["tagged_field_count"] = int(item["tagged_field_count"] or 0)
        output.append(item)
    return output


@router.get("/projects/{project_id}/assets/tables/{table_uid}/fields")
def list_table_fields(project: Project, table_uid: str) -> list[dict[str, Any]]:
    if project.repositories.get("assets_tables", table_uid) is None:
        raise HTTPException(404, "资产表不存在")
    with project.database.connection() as conn:
        rows = conn.execute(
            """
            SELECT * FROM assets_fields
            WHERE table_uid = ?
            ORDER BY excluded ASC, is_pk DESC, column_name ASC
            """,
            (table_uid,),
        ).fetchall()
    output: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["sample_pattern_tags"] = json.loads(item["sample_pattern_tags"])
        output.append(item)
    return output


@router.get("/projects/{project_id}/assets/diffs")
def list_asset_diffs(
    project: Project,
    system_id: str | None = None,
    status: Literal["all", "matched", "mismatch", "db_only", "dict_only"] = "all",
) -> dict[str, Any]:
    clauses = ["f.dict_diff_status IS NOT NULL"]
    params: list[Any] = []
    if system_id:
        clauses.append("f.system_id = ?")
        params.append(system_id)
    if status != "all":
        clauses.append("f.dict_diff_status = ?")
        params.append(status)

    where = " AND ".join(clauses)
    sys_filter = "WHERE system_id = ?" if system_id else ""
    sys_params = (system_id,) if system_id else ()

    with project.database.connection() as conn:
        summary_rows = conn.execute(
            f"""
            SELECT COALESCE(dict_diff_status, 'unreconciled') AS status, COUNT(*) AS cnt
            FROM assets_fields
            {sys_filter}
            GROUP BY COALESCE(dict_diff_status, 'unreconciled')
            """,
            sys_params,
        ).fetchall()
        field_rows = conn.execute(
            f"""
            SELECT f.field_uid, f.table_uid, f.system_id, t.schema_name, t.table_name,
                   f.column_name, f.column_comment, f.data_type,
                   f.dict_diff_status, f.dict_comment, f.db_comment,
                   f.dict_data_type, f.db_data_type, f.sample_pattern_tags,
                   f.excluded, f.exclude_reason
            FROM assets_fields f
            JOIN assets_tables t ON t.table_uid = f.table_uid
            WHERE {where}
            ORDER BY
                CASE f.dict_diff_status
                    WHEN 'mismatch' THEN 1
                    WHEN 'dict_only' THEN 2
                    WHEN 'db_only' THEN 3
                    ELSE 4
                END,
                COALESCE(t.schema_name, ''), t.table_name, f.column_name
            LIMIT 2000
            """,
            tuple(params),
        ).fetchall()

    counts = {r["status"]: int(r["cnt"]) for r in summary_rows}
    items = []
    for r in field_rows:
        item = dict(r)
        item["sample_pattern_tags"] = json.loads(item["sample_pattern_tags"])
        items.append(item)
    return {"counts": counts, "items": items}


@router.post("/projects/{project_id}/assets/exclude")
def toggle_exclusion(project: Project, body: ExclusionInput) -> dict[str, Any]:
    return set_asset_exclusion(
        project,
        entity=body.entity,
        uid=body.uid,
        excluded=body.excluded,
        reason=body.reason,
        actor=body.actor,
    )


def install_collect(app: FastAPI) -> None:
    app.include_router(router)
