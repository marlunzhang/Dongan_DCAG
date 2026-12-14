"""Fixed 2-sheet Business Confirmation Excel export and Diff-preview round-trip import."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from app.collectors.base import normalize_identifier
from app.engine.stage3_aggregate import _recompute_table_aggregation, _upsert_candidate
from app.rules.office import checked_office
from app.rules.schema import RulePack
from app.store.privacy import check_metadata
from app.store.project_manager import ProjectWorkspace


SHEET_TABLES = "01_表与非结构化资产确认"
SHEET_FIELDS = "02_字段级明细确认"
SHEET_ENUMS = "_枚举选项"

_GB_TO_LABEL = {"general": "一般数据", "important": "重要数据", "core": "核心数据"}
_LABEL_TO_GB = {
    "general": "general", "一般数据": "general", "一般": "general",
    "important": "important", "重要数据": "important", "重要": "important",
    "core": "core", "核心数据": "core", "核心": "core",
}
_SHARE_VALUES = {"无条件共享", "受限共享", "不共享"}
_OPEN_VALUES = {"无条件开放", "受限开放", "禁止开放"}
_DERIVED_VALUES = {"raw", "masked", "tagged", "stat", "fused"}
_ASSET_KINDS = {"table", "view", "file", "api", "derived"}

TABLE_HEADERS: tuple[str, ...] = (
    "table_uid", "所属系统", "库名/Schema", "表名/资产名称", "资产类型",
    "表注释/业务描述", "估计行数", "自动最高级别", "表级分类编码",
    "表级人工覆写级别", "国标覆写级别", "覆写理由", "是否衍生数据", "衍生类型",
    "更新频率", "保存期限", "存储位置", "存储方式", "数据来源", "访问权限",
    "安全措施", "备份策略", "数据所有方", "数据使用方", "数据管理方",
    "是否排除/剔除", "排除原因", "复核状态",
)

FIELD_HEADERS: tuple[str, ...] = (
    "field_uid", "table_uid", "所属系统", "库名/Schema", "表名", "字段名",
    "字段类型", "字段注释", "抽样特征标签", "分类编码", "分类路径(参考)",
    "是否个人信息", "是否敏感个信", "是否公共数据", "共享属性", "开放属性",
    "行业级别", "国标级别", "判定来源", "置信度", "判定依据",
    "复核状态", "是否排除/剔除", "排除原因", "备注",
)


def _yn(val: Any) -> str:
    return "是" if val in (1, True, "1", "是", "Y", "y", "true", "TRUE") else "否"


def _parse_yn(raw: Any) -> bool | None:
    if raw is None or str(raw).strip() == "":
        return None
    text = str(raw).strip().casefold()
    if text in {"是", "y", "yes", "1", "true"}:
        return True
    if text in {"否", "n", "no", "0", "false"}:
        return False
    return None


def _cell_str(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    text = str(raw).strip()
    return text or None


def export_confirmation_excel(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
) -> bytes:
    """Export the fixed 2-sheet Business Confirmation Excel with hidden UIDs & DataValidation."""
    wb = openpyxl.Workbook()
    ws_tbl = wb.active
    ws_tbl.title = SHEET_TABLES
    ws_fld = wb.create_sheet(SHEET_FIELDS)
    ws_enum = wb.create_sheet(SHEET_ENUMS)
    ws_enum.sheet_state = "hidden"

    # Populate enum sheet for long Excel DataValidation dropdowns
    cat_codes = [n.code for n in rule_pack.taxonomy]
    level_codes = [l.code for l in rule_pack.grading_framework.industry_levels]
    gb_labels = ["一般数据", "重要数据", "核心数据"]
    share_opts = ["无条件共享", "受限共享", "不共享"]
    open_opts = ["无条件开放", "受限开放", "禁止开放"]
    yn_opts = ["是", "否"]
    derived_opts = ["raw", "masked", "tagged", "stat", "fused"]
    kind_opts = ["table", "view", "file", "api", "derived"]

    enum_cols = [
        ("分类编码", cat_codes),
        ("行业级别", level_codes),
        ("国标级别", gb_labels),
        ("共享属性", share_opts),
        ("开放属性", open_opts),
        ("是否", yn_opts),
        ("衍生类型", derived_opts),
        ("资产类型", kind_opts),
    ]
    enum_refs: dict[str, str] = {}
    for col_i, (title, vals) in enumerate(enum_cols, start=1):
        col_letter = get_column_letter(col_i)
        ws_enum.cell(row=1, column=col_i, value=title)
        for row_i, v in enumerate(vals, start=2):
            ws_enum.cell(row=row_i, column=col_i, value=v)
        end_row = max(2, len(vals) + 1)
        enum_refs[title] = f"='{SHEET_ENUMS}'!${col_letter}$2:${col_letter}${end_row}"

    header_fill = PatternFill("solid", fgColor="E4F3EE")
    header_font = Font(bold=True, color="096855")
    warn_fill = PatternFill("solid", fgColor="FFF8E7")
    cat_path_map = {n.code: " / ".join(n.path) for n in rule_pack.taxonomy}

    sys_clause = "WHERE t.system_id = ?" if system_id else ""
    f_clause = "WHERE f.system_id = ?" if system_id else ""
    params = (system_id,) if system_id else ()

    with project.database.connection() as conn:
        tables = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT t.*, s.name AS system_name, s.default_mgmt_attrs_json
                FROM assets_tables t
                JOIN systems s ON s.id = t.system_id
                {sys_clause}
                ORDER BY s.name, COALESCE(t.schema_name, ''), t.table_name
                """,
                params,
            ).fetchall()
        ]
        fields = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT f.*, s.name AS system_name, t.schema_name, t.table_name
                FROM assets_fields f
                JOIN assets_tables t ON t.table_uid = f.table_uid
                JOIN systems s ON s.id = f.system_id
                {f_clause}
                ORDER BY s.name, COALESCE(t.schema_name, ''), t.table_name, f.column_name
                """,
                params,
            ).fetchall()
        ]

    # --- Sheet 1: Tables & Unstructured Assets ---
    ws_tbl.append(list(TABLE_HEADERS))
    for c_idx in range(1, len(TABLE_HEADERS) + 1):
        cell = ws_tbl.cell(row=1, column=c_idx)
        cell.fill = header_fill
        cell.font = header_font
        ws_tbl.column_dimensions[get_column_letter(c_idx)].width = 16
    ws_tbl.column_dimensions["A"].hidden = True
    ws_tbl.freeze_panes = "E2"

    for row_idx, t in enumerate(tables, start=2):
        sys_mgmt = json.loads(t.get("default_mgmt_attrs_json") or "{}")
        tbl_mgmt = json.loads(t.get("mgmt_attrs_json") or "{}")
        mgmt = {**sys_mgmt, **tbl_mgmt}
        ws_tbl.append([
            t["table_uid"],
            t["system_name"],
            t.get("schema_name") or "",
            t["table_name"],
            t["asset_kind"],
            t.get("table_comment") or t.get("asset_desc") or "",
            t.get("row_count_est") if t.get("row_count_est") is not None else "",
            t.get("auto_industry_level") or "",
            t.get("cat_code") or "",
            t.get("override_industry_level") or "",
            _GB_TO_LABEL.get(t.get("override_gb_level") or "", ""),
            t.get("override_reason") or "",
            _yn(t.get("is_derived")),
            t.get("derived_type") or "",
            t.get("update_freq") or "",
            t.get("retention_period") or "",
            t.get("storage_location") or "",
            mgmt.get("storage_mode", ""),
            mgmt.get("data_source_desc", ""),
            mgmt.get("access_policy", ""),
            mgmt.get("security_measures", ""),
            mgmt.get("backup_policy", ""),
            mgmt.get("data_owner", ""),
            mgmt.get("data_user", ""),
            mgmt.get("data_manager", ""),
            _yn(t.get("excluded")),
            t.get("exclude_reason") or "",
            t.get("review_status") or "pending",
        ])
        if t.get("review_status") == "pending":
            for c_idx in range(2, len(TABLE_HEADERS) + 1):
                ws_tbl.cell(row=row_idx, column=c_idx).fill = warn_fill

    max_t_row = max(len(tables) + 50, 200)
    for col_letter, enum_key in (
        ("E", "资产类型"), ("I", "分类编码"), ("J", "行业级别"), ("K", "国标级别"),
        ("M", "是否"), ("N", "衍生类型"), ("Z", "是否"),
    ):
        dv = DataValidation(type="list", formula1=enum_refs[enum_key], allow_blank=True)
        ws_tbl.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}{max_t_row}")

    # --- Sheet 2: Field-Level Details ---
    ws_fld.append(list(FIELD_HEADERS))
    for c_idx in range(1, len(FIELD_HEADERS) + 1):
        cell = ws_fld.cell(row=1, column=c_idx)
        cell.fill = header_fill
        cell.font = header_font
        ws_fld.column_dimensions[get_column_letter(c_idx)].width = 16
    ws_fld.column_dimensions["A"].hidden = True
    ws_fld.column_dimensions["B"].hidden = True
    ws_fld.freeze_panes = "G2"

    for row_idx, f in enumerate(fields, start=2):
        tags = json.loads(f.get("sample_pattern_tags") or "[]")
        code = f.get("cat_code") or ""
        ws_fld.append([
            f["field_uid"],
            f["table_uid"],
            f["system_name"],
            f.get("schema_name") or "",
            f["table_name"],
            f["column_name"],
            f.get("data_type") or "",
            f.get("column_comment") or "",
            ", ".join(tags),
            code,
            cat_path_map.get(code, ""),
            _yn(f.get("is_pi")),
            _yn(f.get("is_sensitive_pi")),
            _yn(f.get("is_public_data")),
            f.get("share_attr") or "",
            f.get("open_attr") or "",
            f.get("industry_level") or "",
            _GB_TO_LABEL.get(f.get("gb_level") or "", ""),
            f.get("judge_source") or "",
            round(float(f["confidence"]), 3) if f.get("confidence") is not None else "",
            f.get("rationale") or "",
            f.get("review_status") or "pending",
            _yn(f.get("excluded")),
            f.get("exclude_reason") or "",
            f.get("remarks") or "",
        ])
        low_conf = f.get("confidence") is not None and float(f["confidence"]) < 0.7
        if f.get("review_status") == "pending" or low_conf:
            for c_idx in range(3, len(FIELD_HEADERS) + 1):
                ws_fld.cell(row=row_idx, column=c_idx).fill = warn_fill

    max_f_row = max(len(fields) + 100, 500)
    for col_letter, enum_key in (
        ("J", "分类编码"), ("L", "是否"), ("M", "是否"), ("N", "是否"),
        ("O", "共享属性"), ("P", "开放属性"), ("Q", "行业级别"), ("R", "国标级别"), ("W", "是否"),
    ):
        dv = DataValidation(type="list", formula1=enum_refs[enum_key], allow_blank=True)
        ws_fld.add_data_validation(dv)
        dv.add(f"{col_letter}2:{col_letter}{max_f_row}")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _load_sheet_dicts(wb: openpyxl.Workbook, sheet_name: str) -> list[tuple[int, dict[str, Any]]]:
    if sheet_name not in wb.sheetnames:
        return []
    ws = wb[sheet_name]
    rows_iter = ws.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        return []
    headers = [str(h).strip() if h is not None else "" for h in header_row]
    result: list[tuple[int, dict[str, Any]]] = []
    for line_no, raw in enumerate(rows_iter, start=2):
        if not any(v is not None and str(v).strip() != "" for v in raw):
            continue
        item = {headers[i]: (raw[i] if i < len(raw) else None) for i in range(len(headers)) if headers[i]}
        result.append((line_no, item))
    return result


def preview_confirmation_diff(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    excel_bytes: bytes,
    *,
    filename: str = "confirmation.xlsx",
) -> dict[str, Any]:
    """Compare a returned Business Confirmation Excel against project.db without mutating DB."""
    stream = checked_office(excel_bytes, "xl/workbook.xml")
    wb = openpyxl.load_workbook(stream, read_only=True, data_only=True)
    try:
        if SHEET_TABLES not in wb.sheetnames and SHEET_FIELDS not in wb.sheetnames:
            raise ValueError(
                f"未检测到业务确认版固定工作表（需包含「{SHEET_TABLES}」或「{SHEET_FIELDS}」），"
                "自定义交付模板仅支持单向导出，不支持差异回导。"
            )
        tbl_rows = _load_sheet_dicts(wb, SHEET_TABLES)
        fld_rows = _load_sheet_dicts(wb, SHEET_FIELDS)
    finally:
        wb.close()

    valid_cats = {n.code for n in rule_pack.taxonomy}
    valid_levels = set(rule_pack.grading_framework.gb_mapping)

    with project.database.connection() as conn:
        systems = {str(r["id"]): dict(r) for r in conn.execute("SELECT * FROM systems").fetchall()}
        sys_by_name = {normalize_identifier(s["name"]): s for s in systems.values()}
        tables = {str(r["table_uid"]): dict(r) for r in conn.execute("SELECT * FROM assets_tables").fetchall()}
        fields = {str(r["field_uid"]): dict(r) for r in conn.execute("SELECT * FROM assets_fields").fetchall()}

    tbl_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for t in tables.values():
        sname = systems.get(str(t["system_id"]), {}).get("name", "")
        tbl_by_key[(normalize_identifier(sname), normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"]))] = t

    fld_by_key: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for f in fields.values():
        t = tables.get(str(f["table_uid"]))
        if not t:
            continue
        sname = systems.get(str(f["system_id"]), {}).get("name", "")
        fld_by_key[(
            normalize_identifier(sname),
            normalize_identifier(t.get("schema_name")),
            normalize_identifier(t["table_name"]),
            normalize_identifier(f["column_name"]),
        )] = f

    changes: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    def add_conflict(sheet: str, line_no: int, display_key: str, error: str) -> None:
        conflicts.append({"sheet": sheet, "row": line_no, "display_key": display_key, "error": error})

    # --- 1) Diff Tables Sheet ---
    for line_no, row in tbl_rows:
        t_uid = _cell_str(row.get("table_uid"))
        sys_name = _cell_str(row.get("所属系统"))
        schema_name = _cell_str(row.get("库名/Schema"))
        table_name = _cell_str(row.get("表名/资产名称"))
        display_key = f"{sys_name or '?'} / {schema_name + '.' if schema_name else ''}{table_name or '?'}"

        if not table_name:
            add_conflict(SHEET_TABLES, line_no, display_key, "缺少表名/资产名称")
            continue

        matched_by = "uid"
        existing = tables.get(t_uid) if t_uid else None
        if existing is None and sys_name:
            existing = tbl_by_key.get(
                (normalize_identifier(sys_name), normalize_identifier(schema_name), normalize_identifier(table_name))
            )
            if existing is not None:
                matched_by = "composite_key"

        # Validate enumerations
        cat_code = _cell_str(row.get("表级分类编码"))
        ov_ind = _cell_str(row.get("表级人工覆写级别"))
        ov_gb_raw = _cell_str(row.get("国标覆写级别"))
        ov_gb = _LABEL_TO_GB.get(ov_gb_raw) if ov_gb_raw else None
        derived_type = _cell_str(row.get("衍生类型"))
        asset_kind = _cell_str(row.get("资产类型")) or "table"
        excl_bool = _parse_yn(row.get("是否排除/剔除"))
        is_derived = _parse_yn(row.get("是否衍生数据"))

        row_errs: list[str] = []
        if cat_code and cat_code not in valid_cats:
            row_errs.append(f"分类编码 {cat_code} 不在规则包中")
        if ov_ind and ov_ind not in valid_levels:
            row_errs.append(f"覆写行业级别 {ov_ind} 不在规则包中")
        if ov_gb_raw and ov_gb is None:
            row_errs.append(f"国标覆写级别「{ov_gb_raw}」无效")
        if derived_type and derived_type not in _DERIVED_VALUES:
            row_errs.append(f"衍生类型「{derived_type}」无效")
        if asset_kind not in _ASSET_KINDS:
            row_errs.append(f"资产类型「{asset_kind}」无效")
        if row_errs:
            add_conflict(SHEET_TABLES, line_no, display_key, "；".join(row_errs))
            continue

        mgmt_new = {
            k: v
            for k, col in (
                ("storage_mode", "存储方式"), ("data_source_desc", "数据来源"),
                ("access_policy", "访问权限"), ("security_measures", "安全措施"),
                ("backup_policy", "备份策略"), ("data_owner", "数据所有方"),
                ("data_user", "数据使用方"), ("data_manager", "数据管理方"),
            )
            if (v := _cell_str(row.get(col))) is not None
        }

        if existing is None:
            if not sys_name or normalize_identifier(sys_name) not in sys_by_name:
                add_conflict(SHEET_TABLES, line_no, display_key, f"补录新表对应的所属系统「{sys_name or ''}」不存在")
                continue
            target_sys = sys_by_name[normalize_identifier(sys_name)]
            changes.append({
                "change_id": f"tbl-add-{line_no}",
                "sheet": SHEET_TABLES,
                "row": line_no,
                "op_type": "added",
                "matched_by": "new_row",
                "uid": None,
                "display_key": display_key,
                "before": {},
                "after": {
                    "system_id": target_sys["id"],
                    "schema_name": schema_name,
                    "table_name": table_name,
                    "asset_kind": asset_kind,
                    "table_comment": _cell_str(row.get("表注释/业务描述")),
                    "cat_code": cat_code,
                    "override_industry_level": ov_ind,
                    "override_gb_level": ov_gb,
                    "override_reason": _cell_str(row.get("覆写理由")),
                    "is_derived": 1 if is_derived else 0,
                    "derived_type": derived_type,
                    "update_freq": _cell_str(row.get("更新频率")),
                    "retention_period": _cell_str(row.get("保存期限")),
                    "storage_location": _cell_str(row.get("存储位置")),
                    "mgmt_attrs_json": mgmt_new,
                    "excluded": 1 if excl_bool else 0,
                    "exclude_reason": _cell_str(row.get("排除原因")) if excl_bool else None,
                },
            })
            continue

        # Compare editable fields on existing table
        after_patch: dict[str, Any] = {}
        before_snap: dict[str, Any] = {}
        comparisons = [
            ("table_comment", _cell_str(row.get("表注释/业务描述"))),
            ("cat_code", cat_code),
            ("override_industry_level", ov_ind),
            ("override_gb_level", ov_gb),
            ("override_reason", _cell_str(row.get("覆写理由"))),
            ("is_derived", 1 if is_derived else 0 if is_derived is False else existing["is_derived"]),
            ("derived_type", derived_type),
            ("update_freq", _cell_str(row.get("更新频率"))),
            ("retention_period", _cell_str(row.get("保存期限"))),
            ("storage_location", _cell_str(row.get("存储位置"))),
            ("excluded", 1 if excl_bool else 0 if excl_bool is False else existing["excluded"]),
            ("exclude_reason", _cell_str(row.get("排除原因")) if excl_bool else None),
        ]
        for key, new_val in comparisons:
            old_val = existing.get(key)
            if key == "table_comment" and existing["asset_kind"] in ("file", "api", "derived"):
                old_val = existing.get("asset_desc") or existing.get("table_comment")
            if new_val != old_val:
                before_snap[key] = old_val
                after_patch[key] = new_val

        old_mgmt = json.loads(existing.get("mgmt_attrs_json") or "{}")
        sys_mgmt = json.loads(systems[str(existing["system_id"])].get("default_mgmt_attrs_json") or "{}")
        effective_old_mgmt = {**sys_mgmt, **old_mgmt}
        if {k: v for k, v in mgmt_new.items() if effective_old_mgmt.get(k) != v}:
            before_snap["mgmt_attrs_json"] = old_mgmt
            after_patch["mgmt_attrs_json"] = {**old_mgmt, **mgmt_new}

        if after_patch:
            op = "excluded" if after_patch.get("excluded") == 1 and existing.get("excluded") == 0 else "modified"
            changes.append({
                "change_id": f"tbl-mod-{line_no}",
                "sheet": SHEET_TABLES,
                "row": line_no,
                "op_type": op,
                "matched_by": matched_by,
                "uid": existing["table_uid"],
                "display_key": display_key,
                "before": before_snap,
                "after": after_patch,
            })

    # --- 2) Diff Fields Sheet ---
    for line_no, row in fld_rows:
        f_uid = _cell_str(row.get("field_uid"))
        t_uid = _cell_str(row.get("table_uid"))
        sys_name = _cell_str(row.get("所属系统"))
        schema_name = _cell_str(row.get("库名/Schema"))
        table_name = _cell_str(row.get("表名"))
        col_name = _cell_str(row.get("字段名"))
        display_key = f"{sys_name or '?'} / {table_name or '?'}.{col_name or '?'}"

        if not table_name or not col_name:
            add_conflict(SHEET_FIELDS, line_no, display_key, "缺少表名或字段名")
            continue

        matched_by = "uid"
        existing = fields.get(f_uid) if f_uid else None
        if existing is None and sys_name:
            existing = fld_by_key.get((
                normalize_identifier(sys_name),
                normalize_identifier(schema_name),
                normalize_identifier(table_name),
                normalize_identifier(col_name),
            ))
            if existing is not None:
                matched_by = "composite_key"

        cat_code = _cell_str(row.get("分类编码"))
        ind_lvl = _cell_str(row.get("行业级别"))
        gb_raw = _cell_str(row.get("国标级别"))
        gb_lvl = _LABEL_TO_GB.get(gb_raw) if gb_raw else None
        share_attr = _cell_str(row.get("共享属性"))
        open_attr = _cell_str(row.get("开放属性"))
        is_pi = _parse_yn(row.get("是否个人信息"))
        is_sens = _parse_yn(row.get("是否敏感个信"))
        is_pub = _parse_yn(row.get("是否公共数据"))
        excl_bool = _parse_yn(row.get("是否排除/剔除"))
        excl_reason = _cell_str(row.get("排除原因"))
        remarks = _cell_str(row.get("备注"))
        col_comment = _cell_str(row.get("字段注释"))
        data_type = _cell_str(row.get("字段类型"))

        row_errs = []
        if cat_code and cat_code not in valid_cats:
            row_errs.append(f"分类编码「{cat_code}」不存在于当前规则包")
        if ind_lvl and ind_lvl not in valid_levels:
            row_errs.append(f"行业级别「{ind_lvl}」不存在于当前规则包")
        if gb_raw and gb_lvl is None:
            row_errs.append(f"国标级别「{gb_raw}」无效（须为一般数据/重要数据/核心数据）")
        if share_attr and share_attr not in _SHARE_VALUES:
            row_errs.append(f"共享属性「{share_attr}」无效")
        if open_attr and open_attr not in _OPEN_VALUES:
            row_errs.append(f"开放属性「{open_attr}」无效")
        if row_errs:
            add_conflict(SHEET_FIELDS, line_no, display_key, "；".join(row_errs))
            continue

        if existing is None:
            parent_tbl = tables.get(t_uid) if t_uid else None
            if parent_tbl is None and sys_name:
                parent_tbl = tbl_by_key.get(
                    (normalize_identifier(sys_name), normalize_identifier(schema_name), normalize_identifier(table_name))
                )
            target_sys = sys_by_name.get(normalize_identifier(sys_name)) if sys_name else None
            if parent_tbl is None and target_sys is None:
                add_conflict(SHEET_FIELDS, line_no, display_key, f"补录新字段对应的系统「{sys_name or ''}」不存在")
                continue
            changes.append({
                "change_id": f"fld-add-{line_no}",
                "sheet": SHEET_FIELDS,
                "row": line_no,
                "op_type": "added",
                "matched_by": "new_row",
                "uid": None,
                "display_key": display_key,
                "before": {},
                "after": {
                    "system_id": str(parent_tbl["system_id"]) if parent_tbl else str(target_sys["id"]),
                    "table_uid": str(parent_tbl["table_uid"]) if parent_tbl else None,
                    "schema_name": schema_name,
                    "table_name": table_name,
                    "column_name": col_name,
                    "data_type": data_type,
                    "column_comment": col_comment,
                    "cat_code": cat_code,
                    "industry_level": ind_lvl,
                    "gb_level": gb_lvl,
                    "is_pi": 1 if (is_pi or is_sens) else 0,
                    "is_sensitive_pi": 1 if is_sens else 0,
                    "is_public_data": 1 if is_pub else 0,
                    "share_attr": share_attr,
                    "open_attr": open_attr,
                    "excluded": 1 if excl_bool else 0,
                    "exclude_reason": excl_reason if excl_bool else None,
                    "remarks": remarks,
                },
            })
            continue

        before_snap = {}
        after_patch = {}
        eff_pi = 1 if (is_pi or is_sens) else (0 if is_pi is False else existing["is_pi"])
        eff_sens = 1 if is_sens else (0 if is_sens is False else existing["is_sensitive_pi"])
        eff_pub = 1 if is_pub else (0 if is_pub is False else existing["is_public_data"])
        eff_excl = 1 if excl_bool else (0 if excl_bool is False else existing["excluded"])

        field_comparisons = [
            ("column_comment", col_comment),
            ("cat_code", cat_code),
            ("industry_level", ind_lvl),
            ("gb_level", gb_lvl),
            ("is_pi", eff_pi),
            ("is_sensitive_pi", eff_sens),
            ("is_public_data", eff_pub),
            ("share_attr", share_attr),
            ("open_attr", open_attr),
            ("excluded", eff_excl),
            ("exclude_reason", excl_reason if eff_excl == 1 else None),
            ("remarks", remarks),
        ]
        for key, new_val in field_comparisons:
            old_val = existing.get(key)
            if new_val != old_val:
                before_snap[key] = old_val
                after_patch[key] = new_val

        if after_patch:
            op = "excluded" if after_patch.get("excluded") == 1 and existing.get("excluded") == 0 else "modified"
            changes.append({
                "change_id": f"fld-mod-{line_no}",
                "sheet": SHEET_FIELDS,
                "row": line_no,
                "op_type": op,
                "matched_by": matched_by,
                "uid": existing["field_uid"],
                "display_key": display_key,
                "before": before_snap,
                "after": after_patch,
            })

    summary = {
        "modified": sum(1 for c in changes if c["op_type"] == "modified"),
        "added": sum(1 for c in changes if c["op_type"] == "added"),
        "excluded": sum(1 for c in changes if c["op_type"] == "excluded"),
        "conflicts": len(conflicts),
        "fallback_composite_matches": sum(1 for c in changes if c["matched_by"] == "composite_key"),
    }
    digest = hashlib.sha256(excel_bytes).hexdigest()
    return {
        "filename": filename,
        "file_sha256": digest,
        "summary": summary,
        "changes": changes,
        "conflicts": conflicts,
    }


def apply_confirmation_diff(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    excel_bytes: bytes,
    *,
    actor: str,
    filename: str = "confirmation.xlsx",
    selected_change_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Apply validated changes from a returned Business Confirmation Excel with full audit & sync."""
    if not actor or not actor.strip():
        raise ValueError("请提供操作人")
    clean_actor = actor.strip()
    preview = preview_confirmation_diff(project, rule_pack, excel_bytes, filename=filename)
    selected_set = set(selected_change_ids) if selected_change_ids is not None else None
    to_apply = [
        c for c in preview["changes"]
        if selected_set is None or c["change_id"] in selected_set
    ]

    cats = {n.code: n for n in rule_pack.taxonomy}
    gb_map = rule_pack.grading_framework.gb_mapping
    now_iso = datetime.now(timezone.utc).isoformat()
    added_count = 0
    updated_count = 0
    touched_tables: set[str] = set()

    with project.database.connection() as conn:
        # Track newly created tables by (system_id, norm(schema), norm(table)) so appended fields can attach!
        created_tables: dict[tuple[str, str, str], str] = {}

        for change in to_apply:
            sheet = change["sheet"]
            op = change["op_type"]
            after = dict(change["after"])
            check_metadata(after)

            if sheet == SHEET_TABLES:
                if op == "added":
                    new_uid = str(uuid4())
                    cat_node = cats.get(after.get("cat_code") or "")
                    conn.execute(
                        """
                        INSERT INTO assets_tables (
                            table_uid, system_id, asset_kind, schema_name, table_name,
                            table_comment, asset_desc, cat_l1, cat_l2, cat_l3, cat_l4, cat_code,
                            override_industry_level, override_gb_level, override_reason,
                            is_derived, derived_type, update_freq, retention_period,
                            storage_location, mgmt_attrs_json, excluded, exclude_reason,
                            judge_source, locked_by_human, review_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', 1, 'confirmed')
                        """,
                        (
                            new_uid, after["system_id"], after["asset_kind"], after["schema_name"], after["table_name"],
                            after["table_comment"] if after["asset_kind"] in ("table", "view") else None,
                            after["table_comment"] if after["asset_kind"] not in ("table", "view") else None,
                            cat_node.l1 if cat_node else None, cat_node.l2 if cat_node else None,
                            cat_node.l3 if cat_node else None, cat_node.l4 if cat_node else None,
                            after.get("cat_code"),
                            after.get("override_industry_level"), after.get("override_gb_level"),
                            after.get("override_reason"),
                            after.get("is_derived", 0), after.get("derived_type"),
                            after.get("update_freq"), after.get("retention_period"),
                            after.get("storage_location"),
                            json.dumps(after.get("mgmt_attrs_json") or {}, ensure_ascii=False, sort_keys=True),
                            after.get("excluded", 0), after.get("exclude_reason"),
                        ),
                    )
                    created_tables[(after["system_id"], normalize_identifier(after["schema_name"]), normalize_identifier(after["table_name"]))] = new_uid
                    added_count += 1
                    if after.get("override_gb_level") in ("important", "core"):
                        _upsert_candidate(
                            conn,
                            system_id=after["system_id"],
                            scope_type="table",
                            ref_uids=[new_uid],
                            data_name=after["table_name"],
                            trigger_source="manual",
                            matched_clauses=[f"确认版Excel补录({after['override_gb_level']})"],
                            impact_analysis=after.get("override_reason") or "业务确认版 Excel 补录定级",
                            suggested_level=after["override_gb_level"],
                            force_conclusion="confirmed_core" if after["override_gb_level"] == "core" else "confirmed_important",
                            conclusion_reason=after.get("override_reason") or "业务确认版 Excel 回导",
                            reviewer=clean_actor,
                        )
                else:
                    t_uid = str(change["uid"])
                    existing_t = dict(conn.execute("SELECT * FROM assets_tables WHERE table_uid = ?", (t_uid,)).fetchone())
                    patch: dict[str, Any] = {"locked_by_human": 1, "review_status": "overridden"}
                    for k, v in after.items():
                        if k == "table_comment" and existing_t["asset_kind"] not in ("table", "view"):
                            patch["asset_desc"] = v
                        elif k == "mgmt_attrs_json":
                            patch["mgmt_attrs_json"] = json.dumps(v, ensure_ascii=False, sort_keys=True)
                        elif k == "cat_code":
                            patch["cat_code"] = v
                            if v and v in cats:
                                node = cats[v]
                                patch.update(cat_l1=node.l1, cat_l2=node.l2, cat_l3=node.l3, cat_l4=node.l4)
                        else:
                            patch[k] = v
                    if patch.get("excluded") == 1 and not patch.get("exclude_reason"):
                        patch["exclude_reason"] = "业务确认版 Excel 标记排除"
                    assigns = ", ".join(f"{k} = ?" for k in patch)
                    conn.execute(f"UPDATE assets_tables SET {assigns} WHERE table_uid = ?", (*patch.values(), t_uid))
                    updated_count += 1
                    touched_tables.add(t_uid)
                    if patch.get("override_gb_level") in ("important", "core"):
                        _upsert_candidate(
                            conn,
                            system_id=str(existing_t["system_id"]),
                            scope_type="table",
                            ref_uids=[t_uid],
                            data_name=str(existing_t["table_name"]),
                            trigger_source="manual",
                            matched_clauses=[f"确认版Excel回导({patch['override_gb_level']})"],
                            impact_analysis=patch.get("override_reason") or "业务确认版 Excel 覆写定级",
                            suggested_level=patch["override_gb_level"],
                            force_conclusion="confirmed_core" if patch["override_gb_level"] == "core" else "confirmed_important",
                            conclusion_reason=patch.get("override_reason") or "业务确认版 Excel 回导",
                            reviewer=clean_actor,
                        )
            else:
                # SHEET_FIELDS
                if op == "added":
                    t_uid = after.get("table_uid")
                    if not t_uid:
                        key = (after["system_id"], normalize_identifier(after["schema_name"]), normalize_identifier(after["table_name"]))
                        t_uid = created_tables.get(key)
                        if not t_uid:
                            # Auto-create parent table for newly appended field
                            t_uid = str(uuid4())
                            conn.execute(
                                """
                                INSERT INTO assets_tables (table_uid, system_id, asset_kind, schema_name, table_name, judge_source, locked_by_human)
                                VALUES (?, ?, 'table', ?, ?, 'manual', 0)
                                """,
                                (t_uid, after["system_id"], after["schema_name"], after["table_name"]),
                            )
                            created_tables[key] = t_uid
                    cat_node = cats.get(after.get("cat_code") or "")
                    ind_lvl = after.get("industry_level") or (cat_node.default_industry_level if cat_node else None)
                    gb_lvl = after.get("gb_level")
                    gb_sub = None
                    if not gb_lvl and ind_lvl and ind_lvl in gb_map:
                        gb_lvl = gb_map[ind_lvl].gb_level
                        gb_sub = str(gb_map[ind_lvl].gb_sub_level) if gb_map[ind_lvl].gb_sub_level else None
                    new_f_uid = str(uuid4())
                    conn.execute(
                        """
                        INSERT INTO assets_fields (
                            field_uid, table_uid, system_id, column_name, data_type, column_comment,
                            cat_l1, cat_l2, cat_l3, cat_l4, cat_code,
                            is_pi, is_sensitive_pi, is_public_data, share_attr, open_attr,
                            industry_level, gb_level, gb_sub_level,
                            judge_source, locked_by_human, review_status, reviewer, reviewed_at,
                            excluded, exclude_reason, remarks
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', 1, 'confirmed', ?, ?, ?, ?, ?)
                        """,
                        (
                            new_f_uid, t_uid, after["system_id"], after["column_name"], after.get("data_type"),
                            after.get("column_comment"),
                            cat_node.l1 if cat_node else None, cat_node.l2 if cat_node else None,
                            cat_node.l3 if cat_node else None, cat_node.l4 if cat_node else None,
                            after.get("cat_code"),
                            after.get("is_pi", 0), after.get("is_sensitive_pi", 0), after.get("is_public_data", 0),
                            after.get("share_attr"), after.get("open_attr"),
                            ind_lvl, gb_lvl, gb_sub,
                            clean_actor, now_iso,
                            after.get("excluded", 0),
                            after.get("exclude_reason") or ("业务确认版 Excel 标记排除" if after.get("excluded") == 1 else None),
                            after.get("remarks"),
                        ),
                    )
                    added_count += 1
                    touched_tables.add(t_uid)
                    if gb_lvl in ("important", "core"):
                        _upsert_candidate(
                            conn,
                            system_id=after["system_id"],
                            scope_type="field_group",
                            ref_uids=[new_f_uid],
                            data_name=f"{after['table_name']}.{after['column_name']}",
                            trigger_source="manual",
                            matched_clauses=[f"确认版Excel补录({gb_lvl})"],
                            impact_analysis=after.get("remarks") or "业务确认版 Excel 补录定级",
                            suggested_level=gb_lvl,
                            force_conclusion="confirmed_core" if gb_lvl == "core" else "confirmed_important",
                            conclusion_reason=after.get("remarks") or "业务确认版 Excel 回导",
                            reviewer=clean_actor,
                        )
                else:
                    f_uid = str(change["uid"])
                    existing_f = dict(conn.execute("SELECT f.*, t.table_name FROM assets_fields f JOIN assets_tables t ON t.table_uid = f.table_uid WHERE f.field_uid = ?", (f_uid,)).fetchone())
                    patch = {
                        "judge_source": "excel_import",
                        "locked_by_human": 1,
                        "review_status": "overridden",
                        "reviewer": clean_actor,
                        "reviewed_at": now_iso,
                    }
                    for k, v in after.items():
                        if k == "cat_code":
                            patch["cat_code"] = v
                            if v and v in cats:
                                node = cats[v]
                                patch.update(cat_l1=node.l1, cat_l2=node.l2, cat_l3=node.l3, cat_l4=node.l4)
                        elif k == "industry_level":
                            patch["industry_level"] = v
                            if v and v in gb_map and "gb_level" not in after:
                                patch["gb_level"] = gb_map[v].gb_level
                                patch["gb_sub_level"] = str(gb_map[v].gb_sub_level) if gb_map[v].gb_sub_level else None
                        else:
                            patch[k] = v
                    if patch.get("excluded") == 1 and not patch.get("exclude_reason"):
                        patch["exclude_reason"] = "业务确认版 Excel 标记排除"
                    assigns = ", ".join(f"{k} = ?" for k in patch)
                    conn.execute(f"UPDATE assets_fields SET {assigns} WHERE field_uid = ?", (*patch.values(), f_uid))
                    updated_count += 1
                    touched_tables.add(str(existing_f["table_uid"]))

                    eff_gb = patch.get("gb_level", existing_f.get("gb_level"))
                    if eff_gb in ("important", "core"):
                        _upsert_candidate(
                            conn,
                            system_id=str(existing_f["system_id"]),
                            scope_type="field_group",
                            ref_uids=[f_uid],
                            data_name=f"{existing_f['table_name']}.{existing_f['column_name']}",
                            trigger_source="manual",
                            matched_clauses=[f"确认版Excel回导({eff_gb})"],
                            impact_analysis=patch.get("remarks") or "业务确认版 Excel 回导定级",
                            suggested_level=eff_gb,
                            force_conclusion="confirmed_core" if eff_gb == "core" else "confirmed_important",
                            conclusion_reason=patch.get("remarks") or "业务确认版 Excel 回导",
                            reviewer=clean_actor,
                        )

        for t_uid in touched_tables:
            t_row = conn.execute("SELECT * FROM assets_tables WHERE table_uid = ?", (t_uid,)).fetchone()
            if t_row is not None and t_row["asset_kind"] in ("table", "view"):
                _recompute_table_aggregation(conn, dict(t_row), rule_pack=rule_pack)

        rule_sha = hashlib.sha256((project.path / "rule_pack.yaml").read_bytes()).hexdigest()
        log_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO import_merge_logs (id, op_type, source_file, rule_pack_hash, added_count, updated_count, conflict_count, applied_at, operator)
            VALUES (?, 'excel_roundtrip', ?, ?, ?, ?, ?, ?, ?)
            """,
            (log_id, filename, rule_sha, added_count, updated_count, len(preview["conflicts"]), now_iso, clean_actor),
        )

    project.journal.append(
        {
            "actor": clean_actor,
            "action": "excel_roundtrip_apply",
            "target_uid": project.project_id,
            "after": {
                "source_file": filename,
                "added_count": added_count,
                "updated_count": updated_count,
                "conflict_count": len(preview["conflicts"]),
                "touched_tables": len(touched_tables),
            },
            "reason": f"回导业务确认版 Excel：{filename}",
        }
    )

    return {
        "log_id": log_id,
        "added_count": added_count,
        "updated_count": updated_count,
        "conflict_count": len(preview["conflicts"]),
        "conflicts": preview["conflicts"],
        "touched_tables": len(touched_tables),
    }
