"""Read-only system-catalog metadata export SQL generators and CSV re-importer."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

from app.collectors.base import (
    AssetKind,
    CollectedField,
    CollectedTable,
    CollectionResult,
    DbDialect,
    DbEngine,
    ParseIssue,
    decode_text_bytes,
    normalize_identifier,
    sanitize_filename_target,
)


EXPECTED_COLUMNS: tuple[str, ...] = (
    "schema_name",
    "table_name",
    "asset_kind",
    "table_comment",
    "row_count_est",
    "column_name",
    "data_type",
    "column_comment",
    "is_pk",
    "nullable",
)

_SAFE_SCHEMA_RE = re.compile(r"^[\w$\u4e00-\u9fff-]{1,128}$")
_NULL_SENTINELS = {"", "\\n", "(null)", "null", "none", "<null>"}


@dataclass(frozen=True)
class SqlScriptBundle:
    dialect: DbDialect
    db_type: DbEngine
    title: str
    filename: str
    sql: str
    instructions: str
    expected_columns: tuple[str, ...] = EXPECTED_COLUMNS


_DIALECT_META: dict[DbDialect, tuple[DbEngine, str, str]] = {
    "mysql": (
        "mysql",
        "MySQL / MariaDB 只读元数据导出脚本",
        "示例执行：mysql -h <主机> -P 3306 -u <只读账号> -p --default-character-set=utf8mb4 < export_mysql.sql > metadata.tsv（也可在 Navicat/DBeaver 中执行并导出为 UTF-8 CSV，含表头）。",
    ),
    "postgres": (
        "postgres",
        "PostgreSQL 只读元数据导出脚本",
        "示例执行：psql -h <主机> -p 5432 -U <只读账号> -d <库名> -c \"\\copy (<本SQL去掉末尾分号>) TO 'metadata.csv' WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')\"。",
    ),
    "oracle": (
        "oracle",
        "Oracle（11g / 12c+）只读元数据导出脚本",
        "示例执行：在 SQL*Plus（12.2+ 可设 SET MARKUP CSV ON）或 PL/SQL Developer / DBeaver 中以只读账号执行并导出 UTF-8 CSV（保留首行列名）。",
    ),
    "sqlserver": (
        "sqlserver",
        "SQL Server 只读元数据导出脚本",
        "示例执行：在 SSMS 中连接到目标库后执行本脚本，右键结果集“将结果另存为 CSV（UTF-8）”；或使用 sqlcmd -s\",\" 导出。",
    ),
    "dm": (
        "dm",
        "达梦 DM8 只读元数据导出脚本",
        "示例执行：在达梦管理工具（DM Manager）或 disql 中以只读账号执行本脚本并导出 UTF-8 CSV（含表头）。",
    ),
    "kingbase_pg": (
        "kingbase",
        "人大金仓 KingbaseES（PostgreSQL 兼容模式）只读元数据导出脚本",
        "示例执行：在 KStudio 或 ksql 中使用 \\copy (...) TO 'metadata.csv' WITH (FORMAT csv, HEADER true) 导出 UTF-8 CSV。",
    ),
    "kingbase_oracle": (
        "kingbase",
        "人大金仓 KingbaseES（Oracle 兼容模式）只读元数据导出脚本",
        "示例执行：在 KStudio 或 ksql（Oracle 兼容模式）中以只读账号执行本脚本并导出 UTF-8 CSV（含表头）。",
    ),
}


def _validate_schemas(schemas: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for item in schemas or []:
        name = item.strip()
        if not name:
            continue
        if not _SAFE_SCHEMA_RE.fullmatch(name):
            raise ValueError(f"非法的 Schema 名称：{name}")
        cleaned.append(name)
    return cleaned


def _sql_in_list(values: list[str], *, uppercase: bool = False) -> str:
    items = [v.upper() if uppercase else v for v in values]
    return ", ".join(f"'{v}'" for v in items)


def generate_readonly_sql(
    dialect: DbDialect,
    *,
    schemas: list[str] | None = None,
) -> SqlScriptBundle:
    """Generate a strictly read-only system-catalog metadata query for DBA execution."""
    if dialect not in _DIALECT_META:
        raise ValueError(f"不支持的数据库方言：{dialect}")

    db_type, title, instructions = _DIALECT_META[dialect]
    schema_list = _validate_schemas(schemas)

    header = (
        f"-- {title}\n"
        "-- 说明：严格只读系统目录视图查询，不读取任何业务行数据，不执行全表 COUNT(*)。\n"
        "-- 输出列：schema_name, table_name, asset_kind, table_comment, row_count_est, "
        "column_name, data_type, column_comment, is_pk, nullable\n"
    )

    if dialect == "mysql":
        where_schema = (
            f"t.TABLE_SCHEMA IN ({_sql_in_list(schema_list)})"
            if schema_list
            else "t.TABLE_SCHEMA NOT IN ('information_schema', 'mysql', 'performance_schema', 'sys')"
        )
        body = f"""SELECT
    t.TABLE_SCHEMA AS schema_name,
    t.TABLE_NAME AS table_name,
    CASE WHEN t.TABLE_TYPE = 'VIEW' THEN 'view' ELSE 'table' END AS asset_kind,
    COALESCE(t.TABLE_COMMENT, '') AS table_comment,
    COALESCE(t.TABLE_ROWS, 0) AS row_count_est,
    c.COLUMN_NAME AS column_name,
    c.COLUMN_TYPE AS data_type,
    COALESCE(c.COLUMN_COMMENT, '') AS column_comment,
    CASE WHEN c.COLUMN_KEY = 'PRI' THEN 1 ELSE 0 END AS is_pk,
    CASE WHEN c.IS_NULLABLE = 'YES' THEN 1 ELSE 0 END AS nullable
FROM information_schema.TABLES t
JOIN information_schema.COLUMNS c
  ON c.TABLE_SCHEMA = t.TABLE_SCHEMA
 AND c.TABLE_NAME = t.TABLE_NAME
WHERE {where_schema}
ORDER BY t.TABLE_SCHEMA, t.TABLE_NAME, c.ORDINAL_POSITION;"""

    elif dialect in ("postgres", "kingbase_pg"):
        excluded = (
            "'pg_catalog', 'information_schema', 'pg_toast'"
            if dialect == "postgres"
            else "'pg_catalog', 'sys_catalog', 'information_schema', 'pg_toast', 'anon', 'src_restrict'"
        )
        where_schema = (
            f"n.nspname IN ({_sql_in_list(schema_list)})"
            if schema_list
            else f"n.nspname NOT IN ({excluded}) AND n.nspname NOT LIKE 'pg_temp_%'"
        )
        body = f"""SELECT
    n.nspname AS schema_name,
    c.relname AS table_name,
    CASE WHEN c.relkind IN ('v', 'm') THEN 'view' ELSE 'table' END AS asset_kind,
    COALESCE(pg_catalog.obj_description(c.oid, 'pg_class'), '') AS table_comment,
    CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint ELSE 0 END AS row_count_est,
    a.attname AS column_name,
    pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
    COALESCE(pg_catalog.col_description(c.oid, a.attnum), '') AS column_comment,
    CASE WHEN EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint con
        WHERE con.conrelid = c.oid
          AND con.contype = 'p'
          AND a.attnum = ANY(con.conkey)
    ) THEN 1 ELSE 0 END AS is_pk,
    CASE WHEN a.attnotnull THEN 0 ELSE 1 END AS nullable
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
WHERE c.relkind IN ('r', 'p', 'v', 'm')
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND {where_schema}
ORDER BY n.nspname, c.relname, a.attnum;"""

    elif dialect in ("oracle", "dm", "kingbase_oracle"):
        if dialect == "oracle":
            excluded = (
                "'SYS', 'SYSTEM', 'OUTLN', 'XDB', 'MDSYS', 'CTXSYS', 'ORDDATA', "
                "'ORDSYS', 'DBSNMP', 'WMSYS', 'EXFSYS', 'APEX_PUBLIC_USER', "
                "'AUDSYS', 'GSMADMIN_INTERNAL', 'LBACSYS', 'OJVMSYS', 'OLAPSYS', 'DVSYS'"
            )
        elif dialect == "dm":
            excluded = "'SYS', 'SYSAUDITOR', 'SYSSSO', 'CTISYS', 'SYSGEO', 'SYSGEO2'"
        else:
            excluded = "'SYS', 'SYSTEM', 'PG_CATALOG', 'SYS_CATALOG', 'INFORMATION_SCHEMA'"

        where_owner = (
            f"o.OWNER IN ({_sql_in_list(schema_list, uppercase=True)})"
            if schema_list
            else f"o.OWNER NOT IN ({excluded})"
        )
        body = f"""SELECT
    o.OWNER AS schema_name,
    o.TABLE_NAME AS table_name,
    o.ASSET_KIND AS asset_kind,
    COALESCE(tc.COMMENTS, '') AS table_comment,
    o.ROW_COUNT_EST AS row_count_est,
    c.COLUMN_NAME AS column_name,
    CASE
        WHEN c.DATA_PRECISION IS NOT NULL AND c.DATA_SCALE IS NOT NULL THEN
            c.DATA_TYPE || '(' || c.DATA_PRECISION || ',' || c.DATA_SCALE || ')'
        WHEN c.DATA_PRECISION IS NOT NULL THEN
            c.DATA_TYPE || '(' || c.DATA_PRECISION || ')'
        WHEN c.DATA_TYPE LIKE '%CHAR%' AND c.CHAR_LENGTH > 0 THEN
            c.DATA_TYPE || '(' || c.CHAR_LENGTH || ')'
        ELSE c.DATA_TYPE
    END AS data_type,
    COALESCE(cc.COMMENTS, '') AS column_comment,
    CASE WHEN pk.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS is_pk,
    CASE WHEN c.NULLABLE = 'Y' THEN 1 ELSE 0 END AS nullable
FROM (
    SELECT OWNER, TABLE_NAME, 'table' AS ASSET_KIND, NUM_ROWS AS ROW_COUNT_EST FROM ALL_TABLES
    UNION ALL
    SELECT OWNER, VIEW_NAME AS TABLE_NAME, 'view' AS ASSET_KIND, NULL AS ROW_COUNT_EST FROM ALL_VIEWS
) o
JOIN ALL_TAB_COLUMNS c
  ON c.OWNER = o.OWNER AND c.TABLE_NAME = o.TABLE_NAME
LEFT JOIN ALL_TAB_COMMENTS tc
  ON tc.OWNER = o.OWNER AND tc.TABLE_NAME = o.TABLE_NAME
LEFT JOIN ALL_COL_COMMENTS cc
  ON cc.OWNER = c.OWNER AND cc.TABLE_NAME = c.TABLE_NAME AND cc.COLUMN_NAME = c.COLUMN_NAME
LEFT JOIN (
    SELECT cons.OWNER, cols.TABLE_NAME, cols.COLUMN_NAME
    FROM ALL_CONSTRAINTS cons
    JOIN ALL_CONS_COLUMNS cols
      ON cons.OWNER = cols.OWNER AND cons.CONSTRAINT_NAME = cols.CONSTRAINT_NAME
    WHERE cons.CONSTRAINT_TYPE = 'P'
) pk
  ON pk.OWNER = c.OWNER AND pk.TABLE_NAME = c.TABLE_NAME AND pk.COLUMN_NAME = c.COLUMN_NAME
WHERE {where_owner}
ORDER BY o.OWNER, o.TABLE_NAME, c.COLUMN_ID;"""

    elif dialect == "sqlserver":
        where_schema = (
            f"s.name IN ({_sql_in_list(schema_list)})"
            if schema_list
            else "s.name NOT IN ('sys', 'INFORMATION_SCHEMA')"
        )
        body = f"""SELECT
    s.name AS schema_name,
    o.name AS table_name,
    CASE WHEN o.type = 'V' THEN 'view' ELSE 'table' END AS asset_kind,
    COALESCE(CAST(ep_t.value AS NVARCHAR(2000)), N'') AS table_comment,
    COALESCE(ps.row_count_est, 0) AS row_count_est,
    c.name AS column_name,
    CASE
        WHEN t.name IN ('nvarchar', 'nchar') AND c.max_length > 0 THEN
            t.name + '(' + CAST(c.max_length / 2 AS VARCHAR(16)) + ')'
        WHEN t.name IN ('varchar', 'char', 'varbinary', 'binary') AND c.max_length > 0 THEN
            t.name + '(' + CAST(c.max_length AS VARCHAR(16)) + ')'
        WHEN t.name IN ('decimal', 'numeric') THEN
            t.name + '(' + CAST(c.precision AS VARCHAR(16)) + ',' + CAST(c.scale AS VARCHAR(16)) + ')'
        ELSE t.name
    END AS data_type,
    COALESCE(CAST(ep_c.value AS NVARCHAR(2000)), N'') AS column_comment,
    CASE WHEN pk.column_id IS NOT NULL THEN 1 ELSE 0 END AS is_pk,
    CASE WHEN c.is_nullable = 1 THEN 1 ELSE 0 END AS nullable
FROM sys.objects o
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.columns c ON c.object_id = o.object_id
JOIN sys.types t ON t.user_type_id = c.user_type_id
LEFT JOIN (
    SELECT object_id, SUM(row_count) AS row_count_est
    FROM sys.dm_db_partition_stats
    WHERE index_id IN (0, 1)
    GROUP BY object_id
) ps ON ps.object_id = o.object_id
LEFT JOIN sys.extended_properties ep_t
  ON ep_t.major_id = o.object_id AND ep_t.minor_id = 0 AND ep_t.name = 'MS_Description'
LEFT JOIN sys.extended_properties ep_c
  ON ep_c.major_id = o.object_id AND ep_c.minor_id = c.column_id AND ep_c.name = 'MS_Description'
LEFT JOIN (
    SELECT i.object_id, ic.column_id
    FROM sys.indexes i
    JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
    WHERE i.is_primary_key = 1
) pk ON pk.object_id = c.object_id AND pk.column_id = c.column_id
WHERE o.type IN ('U', 'V')
  AND o.is_ms_shipped = 0
  AND {where_schema}
ORDER BY s.name, o.name, c.column_id;"""

    else:  # pragma: no cover
        raise ValueError(f"不支持的数据库方言：{dialect}")

    return SqlScriptBundle(
        dialect=dialect,
        db_type=db_type,
        title=title,
        filename=f"readonly_metadata_{dialect}.sql",
        sql=header + "\n" + body + "\n",
        instructions=instructions,
    )


def list_sql_dialects() -> list[dict[str, str]]:
    return [
        {"dialect": d, "db_type": meta[0], "title": meta[1]}
        for d, meta in _DIALECT_META.items()
    ]


def _clean_csv_cell(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if text.casefold() in _NULL_SENTINELS:
        return None
    return text


def _parse_flag(value: str | None, *, default: bool | None) -> bool | None:
    cleaned = _clean_csv_cell(value)
    if cleaned is None:
        return default
    low = cleaned.casefold()
    if low in {"1", "true", "t", "y", "yes", "pri", "p"}:
        return True
    if low in {"0", "false", "f", "n", "no"}:
        return False
    return default


def parse_readonly_sql_csv(
    data: bytes,
    *,
    db_type: DbEngine,
    filename: str | None = None,
) -> CollectionResult:
    """Parse CSV/TSV output produced by running a generated read-only SQL script as authoritative DB metadata."""
    text = decode_text_bytes(data)
    sample = text[:8192]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",\t;|").delimiter
    except csv.Error:
        first_line = sample.splitlines()[0] if sample.splitlines() else ""
        if "\t" in first_line and "," not in first_line:
            delimiter = "\t"

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    raw_rows = [[c.strip() for c in r] for r in reader if any(c.strip() for c in r)]
    if len(raw_rows) < 2:
        raise ValueError("只读 SQL 导出的 CSV 缺少表头或数据行")

    header_map = {h.strip().casefold(): idx for idx, h in enumerate(raw_rows[0])}
    if "table_name" not in header_map or "column_name" not in header_map:
        raise ValueError("CSV 表头须包含 table_name 和 column_name，请确认使用工作台生成的只读 SQL 导出")

    def cell(row: list[str], name: str) -> str | None:
        idx = header_map.get(name)
        if idx is None or idx >= len(row):
            return None
        return _clean_csv_cell(row[idx])

    tables_by_key: dict[tuple[str, str], CollectedTable] = {}
    table_order: list[tuple[str, str]] = []
    seen_cols: dict[tuple[str, str], set[str]] = {}
    issues: list[ParseIssue] = []

    for line_no, row in enumerate(raw_rows[1:], start=2):
        table_name = cell(row, "table_name")
        column_name = cell(row, "column_name")
        if not table_name or not column_name:
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=line_no,
                    line_end=line_no,
                    statement_preview=" | ".join(row[:5])[:200],
                    error="缺少 table_name 或 column_name，已跳过该行",
                )
            )
            continue

        schema_name = cell(row, "schema_name")
        raw_kind = (cell(row, "asset_kind") or "table").casefold()
        asset_kind: AssetKind = "view" if "view" in raw_kind else "table"
        raw_rows_est = cell(row, "row_count_est")
        row_count_est: int | None = None
        if raw_rows_est is not None:
            try:
                parsed = int(float(raw_rows_est.replace(",", "")))
                row_count_est = max(0, parsed)
            except ValueError:
                issues.append(
                    ParseIssue(
                        index=len(issues) + 1,
                        line_start=line_no,
                        line_end=line_no,
                        statement_preview=f"{table_name}.{column_name}",
                        error=f"row_count_est 无法解析为整数：{raw_rows_est}",
                    )
                )

        tkey = (normalize_identifier(schema_name), normalize_identifier(table_name))
        if tkey not in tables_by_key:
            table_order.append(tkey)
            tables_by_key[tkey] = CollectedTable(
                schema_name=schema_name,
                table_name=table_name,
                asset_kind=asset_kind,
                table_comment=cell(row, "table_comment"),
                row_count_est=row_count_est,
            )
            seen_cols[tkey] = set()
        else:
            tbl = tables_by_key[tkey]
            if not tbl.table_comment:
                tbl.table_comment = cell(row, "table_comment")
            if tbl.row_count_est is None and row_count_est is not None:
                tbl.row_count_est = row_count_est

        ckey = normalize_identifier(column_name)
        if ckey in seen_cols[tkey]:
            continue
        seen_cols[tkey].add(ckey)

        is_pk = bool(_parse_flag(cell(row, "is_pk"), default=False))
        nullable = _parse_flag(cell(row, "nullable"), default=None)
        if is_pk:
            nullable = False

        tables_by_key[tkey].fields.append(
            CollectedField(
                column_name=column_name,
                data_type=cell(row, "data_type"),
                column_comment=cell(row, "column_comment"),
                is_pk=is_pk,
                nullable=nullable,
            )
        )

    tables = [tables_by_key[k] for k in table_order]
    return CollectionResult(
        source_type=db_type,
        origin="db",
        display_target=sanitize_filename_target(filename, f"readonly_{db_type}.csv"),
        sampling_enabled=False,
        tables=tables,
        issues=issues,
        warnings=[f"共跳过 {len(issues)} 条格式异常记录"] if issues else [],
        summary={
            "mode": "readonly_sql_csv",
            "db_type": db_type,
            "table_count": len(tables),
            "field_count": sum(len(t.fields) for t in tables),
            "issue_count": len(issues),
        },
    )
