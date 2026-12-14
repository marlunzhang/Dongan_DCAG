"""Excel/CSV data dictionary importer (with column mapping memory) and unstructured/API importer."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from app.collectors.base import (
    AssetKind,
    CollectedField,
    CollectedTable,
    CollectionResult,
    OriginKind,
    ParseIssue,
    decode_text_bytes,
    normalize_identifier,
    sanitize_filename_target,
)
from app.rules.office import checked_office
from app.store.privacy import check_metadata


TabularFormat = Literal["xlsx", "csv"]
ImportMode = Literal["dict", "unstructured"]

DICT_TARGET_FIELDS: tuple[str, ...] = (
    "system_name",
    "schema_name",
    "table_name",
    "table_comment",
    "column_name",
    "data_type",
    "column_comment",
    "is_pk",
    "nullable",
    "row_count_est",
    "storage_location",
    "update_freq",
    "retention_period",
    "asset_kind",
)

UNSTRUCTURED_TARGET_FIELDS: tuple[str, ...] = (
    "table_name",
    "asset_kind",
    "asset_desc",
    "storage_location",
    "row_count_est",
    "update_freq",
    "retention_period",
    "storage_mode",
    "data_source_desc",
    "access_policy",
    "data_owner",
    "data_user",
    "data_manager",
)

_MGMT_ATTR_KEYS = (
    "storage_mode",
    "data_source_desc",
    "access_policy",
    "data_owner",
    "data_user",
    "data_manager",
)

_DICT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "system_name": ("所属系统", "系统名称", "应用系统", "业务系统", "system", "system_name"),
    "schema_name": ("库名", "数据库名", "模式名", "schema", "schema_name", "owner", "table_schema", "库/模式"),
    "table_name": ("表名", "表英文名", "数据表名", "英文表名", "表名称", "table_name", "table", "tbl_name"),
    "table_comment": ("表注释", "表中文名", "中文表名", "表说明", "表含义", "table_comment", "table_desc"),
    "column_name": ("字段名", "字段英文名", "列名", "列英文名", "英文名称", "column_name", "field_name", "col_name", "column"),
    "data_type": ("字段类型", "数据类型", "列类型", "类型", "长度及类型", "data_type", "column_type", "field_type", "type"),
    "column_comment": ("字段注释", "字段中文名", "中文名称", "列注释", "字段说明", "字段描述", "含义", "备注", "column_comment", "field_comment", "comment"),
    "is_pk": ("是否主键", "主键", "pk", "is_pk", "primary_key", "column_key"),
    "nullable": ("是否可空", "可空", "允许为空", "可否为空", "是否必填", "nullable", "is_nullable"),
    "row_count_est": ("数据量", "行数", "记录数", "估计行数", "数据规模", "row_count", "row_count_est", "table_rows", "num_rows"),
    "storage_location": ("存储位置", "存储路径", "库表位置", "storage_location"),
    "update_freq": ("更新频率", "更新周期", "update_freq"),
    "retention_period": ("保存期限", "留存期限", "retention_period"),
    "asset_kind": ("资产类型", "对象类型", "表类型", "asset_kind", "table_type"),
}

_UNSTRUCTURED_SYNONYMS: dict[str, tuple[str, ...]] = {
    "table_name": ("资产名称", "数据对象名称", "文件/接口名称", "名称", "table_name", "asset_name", "name"),
    "asset_kind": ("资产类型", "类型", "对象类型", "asset_kind", "kind"),
    "asset_desc": ("业务描述", "数据资产描述", "资产描述", "内容说明", "说明", "asset_desc", "description"),
    "storage_location": ("存储位置或接口路径", "存储位置", "接口路径", "文件路径", "访问地址", "storage_location", "path", "endpoint"),
    "row_count_est": ("数据规模(估计条数)", "数据规模", "文件数/条数", "估计条数", "row_count_est", "scale"),
    "update_freq": ("更新频率", "更新周期", "update_freq"),
    "retention_period": ("保存期限", "留存期限", "retention_period"),
    "storage_mode": ("存储方式", "storage_mode"),
    "data_source_desc": ("数据来源", "data_source_desc"),
    "access_policy": ("访问权限", "access_policy"),
    "data_owner": ("数据所有方", "所有方", "data_owner"),
    "data_user": ("数据使用方", "使用方", "data_user"),
    "data_manager": ("数据管理方", "管理方", "data_manager"),
}

_MAPPING_MEMORY_FILE = "dict_column_mappings.json"
_MAX_ROWS = 200_000


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _normalize_header(text: str) -> str:
    return re.sub(r"[\s_\-()（）:：/]+", "", text.strip().casefold())


def _header_signature(headers: list[str]) -> str:
    joined = "|".join(_normalize_header(h) for h in headers if h.strip())
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def _read_tabular_rows(
    data: bytes,
    fmt: TabularFormat,
    *,
    sheet: str | None = None,
) -> tuple[list[str], str, list[list[str]]]:
    if fmt == "xlsx":
        stream = checked_office(data, "xl/workbook.xml")
        wb = openpyxl.load_workbook(stream, read_only=True, data_only=True)
        try:
            sheets = list(wb.sheetnames)
            if not sheets:
                raise ValueError("Excel 工作簿不包含任何工作表")
            active = sheet if sheet and sheet in sheets else sheets[0]
            ws = wb[active]
            rows: list[list[str]] = []
            for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                if idx > _MAX_ROWS:
                    raise ValueError(f"表格行数超过上限（{_MAX_ROWS} 行）")
                converted = [_cell_text(cell) for cell in row]
                if any(converted):
                    rows.append(converted)
            return sheets, active, rows
        finally:
            wb.close()

    if fmt == "csv":
        text = decode_text_bytes(data)
        sample = text[:8192]
        delimiter = ","
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
            delimiter = dialect.delimiter
        except csv.Error:
            first_line = sample.splitlines()[0] if sample.splitlines() else ""
            if "\t" in first_line and "," not in first_line:
                delimiter = "\t"
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = []
        for idx, row in enumerate(reader, start=1):
            if idx > _MAX_ROWS:
                raise ValueError(f"CSV 行数超过上限（{_MAX_ROWS} 行）")
            converted = [cell.strip() for cell in row]
            if any(converted):
                rows.append(converted)
        return ["CSV"], "CSV", rows

    raise ValueError("仅支持 xlsx 或 csv 格式")


def _suggest_mapping(headers: list[str], mode: ImportMode) -> dict[str, str | None]:
    synonyms = _DICT_SYNONYMS if mode == "dict" else _UNSTRUCTURED_SYNONYMS
    targets = DICT_TARGET_FIELDS if mode == "dict" else UNSTRUCTURED_TARGET_FIELDS
    normalized_headers = [(h, _normalize_header(h)) for h in headers if h.strip()]
    result: dict[str, str | None] = {field: None for field in targets}
    used: set[str] = set()

    # Pass 1: exact normalized match
    for field in targets:
        syns = {_normalize_header(s) for s in synonyms.get(field, ())}
        for raw, norm in normalized_headers:
            if raw not in used and norm in syns:
                result[field] = raw
                used.add(raw)
                break

    # Pass 2: substring fallback for remaining unmapped fields
    for field in targets:
        if result[field] is not None:
            continue
        syns = [_normalize_header(s) for s in synonyms.get(field, ())]
        for raw, norm in normalized_headers:
            if raw in used or not norm:
                continue
            if any(s and (s in norm or norm in s) for s in syns if len(s) >= 2):
                result[field] = raw
                used.add(raw)
                break

    return result


def _detect_header_row(rows: list[list[str]], mode: ImportMode) -> int:
    """Return 0-based index of the most likely header row within the first 10 non-empty rows."""
    if not rows:
        return 0
    best_idx = 0
    best_score = -1
    for idx, row in enumerate(rows[:10]):
        non_empty = [c for c in row if c.strip()]
        if len(non_empty) < 2:
            continue
        suggested = _suggest_mapping(row, mode)
        hits = sum(1 for v in suggested.values() if v is not None)
        if hits > best_score:
            best_score = hits
            best_idx = idx
    return best_idx


def _memory_file(project_path: Path) -> Path:
    return project_path / "imports" / _MAPPING_MEMORY_FILE


def load_mapping_memory(project_path: Path | None) -> dict[str, Any]:
    if project_path is None:
        return {"by_signature": {}, "last": {}}
    path = _memory_file(project_path)
    if not path.is_file() or path.is_symlink():
        return {"by_signature": {}, "last": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "by_signature": dict(data.get("by_signature") or {}),
                "last": dict(data.get("last") or {}),
            }
    except (OSError, ValueError):
        pass
    return {"by_signature": {}, "last": {}}


def save_mapping_memory(
    project_path: Path,
    *,
    mode: ImportMode,
    headers: list[str],
    mapping: dict[str, str | None],
) -> None:
    clean_mapping = {k: v for k, v in mapping.items() if v}
    check_metadata({"mode": mode, "headers": headers, "mapping": clean_mapping})
    state = load_mapping_memory(project_path)
    sig = f"{mode}:{_header_signature(headers)}"
    state["by_signature"][sig] = clean_mapping
    state["last"][mode] = clean_mapping
    path = _memory_file(project_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(staged, path)
        finally:
            tmp.close()
            staged.unlink(missing_ok=True)


def _recall_mapping(
    project_path: Path | None,
    mode: ImportMode,
    headers: list[str],
) -> dict[str, str | None] | None:
    state = load_mapping_memory(project_path)
    sig = f"{mode}:{_header_signature(headers)}"
    header_set = set(headers)
    saved = state["by_signature"].get(sig) or state["last"].get(mode)
    if not isinstance(saved, dict):
        return None
    targets = DICT_TARGET_FIELDS if mode == "dict" else UNSTRUCTURED_TARGET_FIELDS
    recalled: dict[str, str | None] = {f: None for f in targets}
    matched_any = False
    for field in targets:
        col = saved.get(field)
        if isinstance(col, str) and col in header_set:
            recalled[field] = col
            matched_any = True
    return recalled if matched_any else None


def inspect_tabular(
    data: bytes,
    fmt: TabularFormat,
    *,
    sheet: str | None = None,
    mode: ImportMode = "dict",
    project_path: Path | None = None,
) -> dict[str, Any]:
    """Inspect sheet names, headers, sample preview rows, and auto/remembered column mapping."""
    sheets, active, rows = _read_tabular_rows(data, fmt, sheet=sheet)
    if not rows:
        raise ValueError("导入表格中未检测到有效数据行")

    header_idx = _detect_header_row(rows, mode)
    raw_headers = rows[header_idx]
    # Deduplicate empty/repeated header names predictably
    headers: list[str] = []
    seen: dict[str, int] = {}
    for col_i, cell in enumerate(raw_headers, start=1):
        name = cell.strip() or f"列{col_i}"
        count = seen.get(name, 0) + 1
        seen[name] = count
        headers.append(name if count == 1 else f"{name}({count})")

    data_rows = rows[header_idx + 1 :]
    preview_rows = [
        [r[i] if i < len(r) else "" for i in range(len(headers))]
        for r in data_rows[:5]
    ]
    suggested = _suggest_mapping(headers, mode)
    remembered = _recall_mapping(project_path, mode, headers)
    effective = dict(suggested)
    if remembered:
        for key, val in remembered.items():
            if val is not None:
                effective[key] = val

    return {
        "sheets": sheets,
        "active_sheet": active,
        "header_row": header_idx + 1,
        "headers": headers,
        "preview_rows": preview_rows,
        "total_rows": len(data_rows),
        "suggested_mapping": suggested,
        "remembered_mapping": remembered,
        "effective_mapping": effective,
    }


def _parse_bool(value: str | None, *, default: bool | None = None, invert_hint: str = "") -> bool | None:
    if value is None or not value.strip():
        return default
    norm = value.strip().casefold()
    truthy = {"1", "true", "t", "y", "yes", "是", "pri", "pk", "primary", "primary key", "主键", "允许", "可空", "null"}
    falsy = {"0", "false", "f", "n", "no", "否", "非", "不", "not null", "不允许", "不可空", "必填"}
    if norm in truthy:
        return not True if invert_hint == "必填" else True
    if norm in falsy:
        return not False if invert_hint == "必填" else False
    return default


def _parse_row_count(value: str | None) -> tuple[int | None, str | None]:
    if value is None or not value.strip():
        return None, None
    cleaned = value.strip().replace(",", "").replace(" ", "").replace("条", "").replace("行", "")
    if cleaned in {"-", "--", "无", "未知", "N/A", "n/a", "NULL", "null"}:
        return None, None
    unit_mult = 1
    if cleaned.endswith("万"):
        unit_mult = 10_000
        cleaned = cleaned[:-1]
    elif cleaned.endswith("亿"):
        unit_mult = 100_000_000
        cleaned = cleaned[:-1]
    try:
        num = float(cleaned) * unit_mult
        if num < 0 or num != num:
            return None, f"数据量不能为负数：{value}"
        return int(round(num)), None
    except ValueError:
        return None, f"数据量格式无法解析：{value}"


def _parse_asset_kind(value: str | None, *, default: AssetKind = "table") -> AssetKind:
    if not value or not value.strip():
        return default
    norm = value.strip().casefold()
    if norm in {"table", "base table", "表", "数据表", "关系表"}:
        return "table"
    if norm in {"view", "视图"}:
        return "view"
    if norm in {"file", "文件", "非结构化", "非结构化文件", "文档", "目录", "文件目录"}:
        return "file"
    if norm in {"api", "接口", "数据接口", "共享接口", "服务接口"}:
        return "api"
    if norm in {"derived", "衍生", "衍生数据", "衍生数据集", "统计数据集"}:
        return "derived"
    return default


def import_dictionary(
    data: bytes,
    fmt: TabularFormat,
    *,
    mapping: dict[str, str | None],
    sheet: str | None = None,
    header_row: int | None = None,
    fill_down_table: bool = True,
    origin: OriginKind = "dict",
    filename: str | None = None,
    project_path: Path | None = None,
) -> CollectionResult:
    """Import a customer Excel/CSV data dictionary using explicit or suggested column mapping."""
    if not mapping.get("table_name") or not mapping.get("column_name"):
        raise ValueError("数据字典映射必须指定“表名”和“字段名”所在列")

    _, active, rows = _read_tabular_rows(data, fmt, sheet=sheet)
    if not rows:
        raise ValueError("导入表格中未检测到有效数据行")

    h_idx = (header_row - 1) if header_row is not None else _detect_header_row(rows, "dict")
    if not (0 <= h_idx < len(rows)):
        raise ValueError("表头行号超出表格范围")

    headers: list[str] = []
    seen_h: dict[str, int] = {}
    for col_i, cell in enumerate(rows[h_idx], start=1):
        name = cell.strip() or f"列{col_i}"
        count = seen_h.get(name, 0) + 1
        seen_h[name] = count
        headers.append(name if count == 1 else f"{name}({count})")

    col_index = {name: i for i, name in enumerate(headers)}
    for target, header_name in mapping.items():
        if header_name and header_name not in col_index:
            raise ValueError(f"映射列“{header_name}”（对应 {target}）在当前工作表中不存在")

    def get_val(row: list[str], field: str) -> str | None:
        col = mapping.get(field)
        if not col:
            return None
        idx = col_index[col]
        val = row[idx].strip() if idx < len(row) else ""
        return val or None

    nullable_header = mapping.get("nullable") or ""
    nullable_invert = "必填" if "必填" in nullable_header else ""

    tables_by_key: dict[tuple[str, str], CollectedTable] = {}
    table_order: list[tuple[str, str]] = []
    seen_fields: dict[tuple[str, str], dict[str, int]] = {}
    issues: list[ParseIssue] = []

    last_schema: str | None = None
    last_table: str | None = None
    last_table_comment: str | None = None

    for offset, row in enumerate(rows[h_idx + 1 :], start=h_idx + 2):
        schema_name = get_val(row, "schema_name")
        table_name = get_val(row, "table_name")
        table_comment = get_val(row, "table_comment")
        column_name = get_val(row, "column_name")

        if not table_name and fill_down_table and column_name and last_table:
            table_name = last_table
            schema_name = schema_name or last_schema
            table_comment = table_comment or last_table_comment
        elif table_name:
            last_schema = schema_name
            last_table = table_name
            last_table_comment = table_comment

        if not table_name or not column_name:
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=offset,
                    line_end=offset,
                    statement_preview=" | ".join(c for c in row[:6] if c)[:200] or "(空行)",
                    error="缺少表名或字段名，已跳过该行",
                )
            )
            continue

        row_count, rc_err = _parse_row_count(get_val(row, "row_count_est"))
        if rc_err:
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=offset,
                    line_end=offset,
                    statement_preview=f"{table_name}.{column_name}",
                    error=rc_err,
                )
            )

        tkey = (normalize_identifier(schema_name), normalize_identifier(table_name))
        if tkey not in tables_by_key:
            table_order.append(tkey)
            tables_by_key[tkey] = CollectedTable(
                schema_name=schema_name,
                table_name=table_name,
                asset_kind=_parse_asset_kind(get_val(row, "asset_kind"), default="table"),
                table_comment=table_comment,
                row_count_est=row_count,
                storage_location=get_val(row, "storage_location"),
                update_freq=get_val(row, "update_freq"),
                retention_period=get_val(row, "retention_period"),
            )
            seen_fields[tkey] = {}
        else:
            tbl = tables_by_key[tkey]
            if not tbl.table_comment and table_comment:
                tbl.table_comment = table_comment
            if tbl.row_count_est is None and row_count is not None:
                tbl.row_count_est = row_count

        is_pk = bool(_parse_bool(get_val(row, "is_pk"), default=False))
        nullable = _parse_bool(get_val(row, "nullable"), default=None, invert_hint=nullable_invert)
        if is_pk:
            nullable = False

        field = CollectedField(
            column_name=column_name,
            data_type=get_val(row, "data_type"),
            column_comment=get_val(row, "column_comment"),
            is_pk=is_pk,
            nullable=nullable,
        )
        fkey = normalize_identifier(column_name)
        if fkey in seen_fields[tkey]:
            # Update duplicate column in place so later richer row wins without duplicating field
            existing_idx = seen_fields[tkey][fkey]
            tables_by_key[tkey].fields[existing_idx] = field
        else:
            seen_fields[tkey][fkey] = len(tables_by_key[tkey].fields)
            tables_by_key[tkey].fields.append(field)

    if project_path is not None:
        save_mapping_memory(project_path, mode="dict", headers=headers, mapping=mapping)

    tables = [tables_by_key[k] for k in table_order]
    return CollectionResult(
        source_type="excel" if fmt == "xlsx" else "csv",
        origin=origin,
        display_target=sanitize_filename_target(filename, f"dictionary.{fmt}"),
        sampling_enabled=False,
        tables=tables,
        issues=issues,
        warnings=[f"共跳过 {len(issues)} 条格式异常记录"] if issues else [],
        summary={
            "sheet": active,
            "table_count": len(tables),
            "field_count": sum(len(t.fields) for t in tables),
            "issue_count": len(issues),
        },
    )


def export_unstructured_template() -> bytes:
    """Generate a standard Excel template for unstructured files, APIs, and derived datasets."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "非结构化与接口资产导入"
    headers = [
        "资产名称",
        "资产类型",
        "业务描述",
        "存储位置或接口路径",
        "数据规模(估计条数)",
        "更新频率",
        "保存期限",
        "存储方式",
        "数据来源",
        "访问权限",
        "数据所有方",
        "数据使用方",
        "数据管理方",
    ]
    header_fill = PatternFill("solid", fgColor="E4F3EE")
    header_font = Font(bold=True, color="096855")
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = 20

    ws.append([
        "客户合同扫描件归档目录",
        "file",
        "存放客户签署的电子合同与身份核验附件",
        "\\\\nas-archive\\contracts",
        12500,
        "每日",
        "5年",
        "对象存储/文件共享",
        "业务系统归档",
        "法务与业务主管授权访问",
        "业务部门",
        "法务部",
        "信息中心",
    ])
    ws.append([
        "用户信息核验接口",
        "api",
        "对外提供实名核验与状态查询的 REST 接口",
        "/api/v1/identity/verify",
        50000,
        "实时",
        "日志留存180天",
        "网关转发",
        "核心用户库",
        "鉴权令牌+白名单",
        "客服中心",
        "合作渠道",
        "信息中心",
    ])

    dv = DataValidation(type="list", formula1='"file,api,derived"', allow_blank=False)
    ws.add_data_validation(dv)
    dv.add("B2:B5000")
    ws.freeze_panes = "A2"

    guide = wb.create_sheet("填写说明")
    guide.append(["字段", "说明"])
    guide.append(["资产名称（必填）", "文件目录名、文档集合名、接口名称或衍生数据集名称"])
    guide.append(["资产类型（必填）", "支持 file（非结构化文件）、api（接口）、derived（衍生数据集）"])
    guide.append(["业务描述", "简要描述资产包含的数据内容与业务用途，供后续分类定级使用"])
    guide.append(["示例行处理", "导入前请删除或替换为真实资产清单，请勿填入真实客户敏感样本值"])
    guide.column_dimensions["A"].width = 24
    guide.column_dimensions["B"].width = 64

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def import_unstructured(
    data: bytes,
    fmt: TabularFormat,
    *,
    mapping: dict[str, str | None] | None = None,
    sheet: str | None = None,
    header_row: int | None = None,
    filename: str | None = None,
    project_path: Path | None = None,
) -> CollectionResult:
    """Import unstructured files, APIs, and derived datasets as first-class fieldless assets."""
    _, active, rows = _read_tabular_rows(data, fmt, sheet=sheet)
    if not rows:
        raise ValueError("导入表格中未检测到有效数据行")

    h_idx = (header_row - 1) if header_row is not None else _detect_header_row(rows, "unstructured")
    if not (0 <= h_idx < len(rows)):
        raise ValueError("表头行号超出表格范围")

    headers = [c.strip() or f"列{i}" for i, c in enumerate(rows[h_idx], start=1)]
    resolved = dict(_suggest_mapping(headers, "unstructured"))
    if mapping:
        for k, v in mapping.items():
            if v is not None:
                resolved[k] = v

    if not resolved.get("table_name"):
        raise ValueError("非结构化/接口导入必须指定“资产名称”所在列")

    col_index = {name: i for i, name in enumerate(headers)}
    for target, header_name in resolved.items():
        if header_name and header_name not in col_index:
            raise ValueError(f"映射列“{header_name}”（对应 {target}）不存在")

    def get_val(row: list[str], field: str) -> str | None:
        col = resolved.get(field)
        if not col:
            return None
        idx = col_index[col]
        val = row[idx].strip() if idx < len(row) else ""
        return val or None

    tables: list[CollectedTable] = []
    issues: list[ParseIssue] = []
    seen: set[tuple[str, str]] = set()

    for offset, row in enumerate(rows[h_idx + 1 :], start=h_idx + 2):
        name = get_val(row, "table_name")
        if not name:
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=offset,
                    line_end=offset,
                    statement_preview=" | ".join(c for c in row[:4] if c)[:200] or "(空行)",
                    error="缺少资产名称，已跳过该行",
                )
            )
            continue

        kind = _parse_asset_kind(get_val(row, "asset_kind"), default="file")
        if kind not in ("file", "api", "derived"):
            kind = "file"
        row_count, rc_err = _parse_row_count(get_val(row, "row_count_est"))
        if rc_err:
            issues.append(
                ParseIssue(
                    index=len(issues) + 1,
                    line_start=offset,
                    line_end=offset,
                    statement_preview=name,
                    error=rc_err,
                )
            )

        mgmt: dict[str, str] = {}
        for attr in _MGMT_ATTR_KEYS:
            val = get_val(row, attr)
            if val:
                mgmt[attr] = val

        key = (kind, normalize_identifier(name))
        if key in seen:
            continue
        seen.add(key)
        tables.append(
            CollectedTable(
                table_name=name,
                asset_kind=kind,
                asset_desc=get_val(row, "asset_desc"),
                storage_location=get_val(row, "storage_location"),
                row_count_est=row_count,
                update_freq=get_val(row, "update_freq"),
                retention_period=get_val(row, "retention_period"),
                mgmt_attrs=mgmt,
                fields=[],
            )
        )

    if project_path is not None:
        save_mapping_memory(project_path, mode="unstructured", headers=headers, mapping=resolved)

    return CollectionResult(
        source_type="excel" if fmt == "xlsx" else "csv",
        origin="unstructured",
        display_target=sanitize_filename_target(filename, f"unstructured.{fmt}"),
        sampling_enabled=False,
        tables=tables,
        issues=issues,
        warnings=[f"共跳过 {len(issues)} 条格式异常记录"] if issues else [],
        summary={
            "sheet": active,
            "asset_count": len(tables),
            "issue_count": len(issues),
        },
    )
