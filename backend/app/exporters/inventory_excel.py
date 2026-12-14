"""One-way Data Classification Inventory Excel exporter (Telecom 18-col, General/Gov 23-col & custom YAML/XLSX)."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl
import yaml
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.exporters.context import BUILTIN_TEMPLATES_DIR, DeliveryContext, GB_LABELS, build_delivery_context
from app.rules.schema import RulePack
from app.store.project_manager import ProjectWorkspace


def list_inventory_templates(project: ProjectWorkspace | None = None) -> list[dict[str, str]]:
    """List built-in and project-local custom YAML Excel templates."""
    items: list[dict[str, str]] = []
    for path in sorted(BUILTIN_TEMPLATES_DIR.glob("*.yaml")):
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
        items.append({
            "template_id": str(spec["template_id"]),
            "name": str(spec["name"]),
            "description": str(spec.get("description") or ""),
            "source": "builtin",
        })
    if project is not None:
        tpl_dir = project.path / "templates"
        if tpl_dir.is_dir():
            for path in sorted(tpl_dir.glob("*.yaml")):
                try:
                    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
                    if isinstance(spec, dict) and spec.get("template_id") and spec.get("field_columns"):
                        items.append({
                            "template_id": str(spec["template_id"]),
                            "name": str(spec.get("name") or path.stem),
                            "description": str(spec.get("description") or "项目自定义模板"),
                            "source": "project",
                        })
                except (OSError, yaml.YAMLError):
                    continue
    return items


def _load_template_spec(template_id: str, project: ProjectWorkspace | None) -> tuple[dict[str, Any], Path | None]:
    if project is not None:
        custom_dir = project.path / "templates"
        if custom_dir.is_dir():
            for path in custom_dir.glob("*.yaml"):
                spec = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(spec, dict) and spec.get("template_id") == template_id:
                    xlsx_master = custom_dir / f"{template_id}.xlsx"
                    return spec, (xlsx_master if xlsx_master.is_file() else None)
    builtin_path = BUILTIN_TEMPLATES_DIR / f"{template_id}.yaml"
    if not builtin_path.is_file():
        raise FileNotFoundError(f"未找到导出模板：{template_id}")
    spec = yaml.safe_load(builtin_path.read_text(encoding="utf-8"))
    return spec, None


def _auto_security_measures(ctx: DeliveryContext, level_code: str | None) -> str:
    if not level_code:
        return ""
    ctrls = ctx.controls_by_level.get(level_code, [])
    if not ctrls:
        return ""
    parts = [f"【{c['stage']}】{c['summary']}" for c in ctrls[:4]]
    return "；".join(parts)


def _eval_expr(row: dict[str, Any], expr: str, value_map: dict[str, str] | None = None) -> Any:
    val: Any = row
    for part in expr.split("."):
        if isinstance(val, dict):
            val = val.get(part)
        else:
            val = None
            break
    if val is None:
        val = ""
    if value_map and str(val) in value_map:
        return value_map[str(val)]
    return val


def _table_row_dict(ctx: DeliveryContext, t: dict[str, Any], seq: int) -> dict[str, Any]:
    sys_row = ctx.systems_by_id.get(str(t["system_id"]), {})
    eff_ind = t.get("override_industry_level") or t.get("auto_industry_level")
    eff_gb = t.get("override_gb_level") or t.get("auto_gb_level")
    mgmt = {**(sys_row.get("default_mgmt_attrs_json") or {}), **(t.get("mgmt_attrs_json") or {})}
    if not mgmt.get("security_measures"):
        mgmt["security_measures_auto"] = _auto_security_measures(ctx, eff_ind)
    else:
        mgmt["security_measures_auto"] = mgmt["security_measures"]

    involved: list[str] = list(t.get("involved_cat_codes") or [])
    primary_code = t.get("cat_code") or ""
    extra_cats = max(0, len(involved) - 1) if primary_code in involved else len(involved)
    cat_with_more = f"{primary_code} (+{extra_cats}类)" if primary_code and extra_cats > 0 else primary_code
    path = " / ".join(x for x in (t.get("cat_l1"), t.get("cat_l2"), t.get("cat_l3"), t.get("cat_l4")) if x)
    loc = t.get("storage_location") or (
        f"{t['schema_name']}.{t['table_name']}" if t.get("schema_name") else t["table_name"]
    )
    scale = f"约 {t['row_count_est']:,} 行" if t.get("row_count_est") is not None else ""
    lvl_label = ctx.level_names.get(eff_ind or "", eff_ind or "")
    gb_label = GB_LABELS.get(eff_gb or "", "")
    level_obj = next((l for l in ctx.rule_pack.grading_framework.industry_levels if l.code == eff_ind), None)

    return {
        "seq": seq,
        "system_name": t["system_name"],
        "business_line": t.get("business_line") or "",
        "owner_dept": t.get("owner_dept") or "",
        "owner_person": t.get("owner_person") or "",
        "schema_name": t.get("schema_name") or "",
        "table_name": t["table_name"],
        "table_display_name": f"{t['table_name']}（{t['table_comment']}）" if t.get("table_comment") else t["table_name"],
        "table_desc": t.get("asset_desc") or t.get("table_comment") or "",
        "cat_l1": t.get("cat_l1") or "",
        "cat_l2": t.get("cat_l2") or "",
        "cat_l3": t.get("cat_l3") or "",
        "cat_l4": t.get("cat_l4") or "",
        "cat_path": path,
        "cat_code": primary_code,
        "cat_code_with_more": cat_with_more,
        "involved_cat_codes_str": ", ".join(involved),
        "storage_location_display": loc,
        "scale_display": scale,
        "update_freq": t.get("update_freq") or "",
        "retention_period": t.get("retention_period") or "",
        "is_pi_yn": "是" if t.get("is_pi") == 1 else "否",
        "is_sensitive_pi_yn": "是" if t.get("is_sensitive_pi") == 1 else "否",
        "is_public_data_yn": "是" if t.get("is_public_data") == 1 else "否",
        "grading_factors": f"估算规模：{scale}" if scale else "",
        "impact_objects": level_obj.impact if level_obj else "",
        "impact_degree": lvl_label,
        "impact_summary": level_obj.impact if level_obj else "",
        "effective_industry_level": eff_ind or "",
        "effective_industry_level_label": lvl_label,
        "effective_gb_level": eff_gb or "",
        "effective_gb_level_label": gb_label,
        "rationale": t.get("override_reason") or t.get("rationale") or "",
        "share_attr": t.get("share_attr") or "",
        "open_attr": t.get("open_attr") or "",
        "graded_date": ctx.generated_date,
        "remarks": t.get("override_reason") or "",
        "mgmt": mgmt,
    }


def _field_row_dict(ctx: DeliveryContext, f: dict[str, Any], seq: int) -> dict[str, Any]:
    sys_row = ctx.systems_by_id.get(str(f["system_id"]), {})
    ind = f.get("industry_level")
    gb = f.get("gb_level")
    mgmt = {**(sys_row.get("default_mgmt_attrs_json") or {}), **(f.get("mgmt_attrs_json") or {})}
    if not mgmt.get("security_measures"):
        mgmt["security_measures_auto"] = _auto_security_measures(ctx, ind)
    else:
        mgmt["security_measures_auto"] = mgmt["security_measures"]

    path = " / ".join(x for x in (f.get("cat_l1"), f.get("cat_l2"), f.get("cat_l3"), f.get("cat_l4")) if x)
    tbl_prefix = f"{f['schema_name']}." if f.get("schema_name") else ""
    field_loc = f"{tbl_prefix}{f['table_name']}.{f['column_name']}"
    scale = f"约 {f['row_count_est']:,} 行" if f.get("row_count_est") is not None else ""
    lvl_label = ctx.level_names.get(ind or "", ind or "")
    gb_label = GB_LABELS.get(gb or "", "")
    level_obj = next((l for l in ctx.rule_pack.grading_framework.industry_levels if l.code == ind), None)
    impact_summary = " / ".join(x for x in (f.get("impact_objects"), f.get("impact_degree")) if x) or (level_obj.impact if level_obj else "")

    return {
        "seq": seq,
        "system_name": f["system_name"],
        "business_line": f.get("business_line") or "",
        "owner_dept": f.get("owner_dept") or "",
        "owner_person": f.get("owner_person") or "",
        "field_display_name": f"{f['column_name']}（{f['column_comment']}）" if f.get("column_comment") else f["column_name"],
        "field_desc": f"{f['table_name']}.{f['column_name']} · {f.get('data_type') or ''} {f.get('column_comment') or ''}".strip(),
        "cat_l1": f.get("cat_l1") or "",
        "cat_l2": f.get("cat_l2") or "",
        "cat_l3": f.get("cat_l3") or "",
        "cat_l4": f.get("cat_l4") or "",
        "data_subject_or_l1": f.get("data_subject") or f.get("cat_l1") or "",
        "cat_path": path,
        "cat_code": f.get("cat_code") or "",
        "field_storage_location": field_loc,
        "scale_display": scale,
        "update_freq": f.get("update_freq") or "",
        "retention_period": f.get("retention_period") or "",
        "is_pi_yn": "是" if f.get("is_pi") == 1 else "否",
        "is_sensitive_pi_yn": "是" if f.get("is_sensitive_pi") == 1 else "否",
        "is_public_data_yn": "是" if f.get("is_public_data") == 1 else "否",
        "grading_factors": f.get("grading_factors") or "",
        "impact_objects": f.get("impact_objects") or (level_obj.impact if level_obj else ""),
        "impact_degree": f.get("impact_degree") or lvl_label,
        "impact_summary": impact_summary,
        "industry_level": ind or "",
        "industry_level_label": lvl_label,
        "gb_level": gb or "",
        "gb_level_label": gb_label,
        "rationale": f.get("rationale") or "",
        "share_attr": f.get("share_attr") or "",
        "open_attr": f.get("open_attr") or "",
        "graded_date": (f.get("reviewed_at") or ctx.generated_date)[:10],
        "remarks": f.get("remarks") or "",
        "mgmt": mgmt,
    }


def _style_table_range(ws: Any, start_row: int, end_row: int, col_count: int) -> None:
    thin = Side(style="thin", color="D0DCDB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="E4F3EE")
    hdr_font = Font(bold=True, color="096855")
    for c in range(1, col_count + 1):
        cell = ws.cell(row=start_row, column=c)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
        ws.column_dimensions[get_column_letter(c)].width = 18
    for r in range(start_row + 1, end_row + 1):
        for c in range(1, col_count + 1):
            cell = ws.cell(row=r, column=c)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = border


def export_inventory_excel(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    template_id: str = "general_gov_23",
    system_id: str | None = None,
    archive: bool = True,
) -> tuple[str, bytes]:
    """Render the 3-sheet Data Classification Inventory Excel (one-way delivery export)."""
    ctx = build_delivery_context(project, rule_pack, system_id=system_id)
    spec, xlsx_master = _load_template_spec(template_id, project)
    start_row = max(2, int(spec.get("start_row") or 2))

    if xlsx_master is not None:
        wb = openpyxl.load_workbook(xlsx_master)
        ws_sum = wb["汇总统计"] if "汇总统计" in wb.sheetnames else wb.create_sheet("汇总统计", 0)
        ws_tbl = wb["表与数据集级清单"] if "表与数据集级清单" in wb.sheetnames else wb.create_sheet("表与数据集级清单")
        ws_fld = wb["字段级明细清单"] if "字段级明细清单" in wb.sheetnames else wb.create_sheet("字段级明细清单")
    else:
        wb = openpyxl.Workbook()
        ws_sum = wb.active
        ws_sum.title = "汇总统计"
        ws_tbl = wb.create_sheet("表与数据集级清单")
        ws_fld = wb.create_sheet("字段级明细清单")

    # --- Sheet 1: 汇总统计 ---
    ws_sum.append(["项目数据分类分级汇总统计", "", "", "", ""])
    ws_sum["A1"].font = Font(bold=True, size=14, color="096855")
    ws_sum.append(["项目名称", project.name, "客户单位", project.metadata.customer_name or "-", f"生成日期：{ctx.generated_date}"])
    ws_sum.append(["统计范围", ctx.scope_label, "规则包", f"{rule_pack.meta.name} v{rule_pack.meta.version}", f"模板：{spec.get('name', template_id)}"])
    ws_sum.append([])
    ws_sum.append(["核心指标", "数值", "说明", "", ""])
    summary_metrics = [
        ("纳入业务系统数", ctx.stats["system_count"], ""),
        ("有效表/视图数", ctx.stats["active_rel_tables"], f"另软排除 {ctx.stats['excluded_tables']} 张"),
        ("非结构化文件与接口数", ctx.stats["active_fieldless"], "一等无字段资产"),
        ("有效字段总数", ctx.stats["active_fields"], f"已分类 {ctx.stats['classified_fields']}（{ctx.stats['classified_pct']}%）；另软排除 {ctx.stats['excluded_fields']} 个"),
        ("个人信息字段数", ctx.stats["pi_fields"], f"其中敏感个人信息 {ctx.stats['sensitive_pi_fields']} 个"),
        ("已确认核心/重要数据条目", ctx.stats["confirmed_core"] + ctx.stats["confirmed_important"], f"核心 {ctx.stats['confirmed_core']}、重要 {ctx.stats['confirmed_important']}、待核 {ctx.stats['pending_candidates']}"),
    ]
    m_start = ws_sum.max_row
    for row in summary_metrics:
        ws_sum.append(list(row))
    _style_table_range(ws_sum, m_start, ws_sum.max_row, 3)

    ws_sum.append([])
    gb_start = ws_sum.max_row + 1
    ws_sum.append(["国标级别", "表/数据集数量", "字段数量", "口径说明"])
    for r in ctx.gb_dist:
        ws_sum.append([r["label"], r["table_count"], r["field_count"], r["note"]])
    _style_table_range(ws_sum, gb_start, ws_sum.max_row, 4)

    ws_sum.append([])
    ind_start = ws_sum.max_row + 1
    ws_sum.append(["行业级别代码", "级别名称", "表/数据集数量", "字段数量", "国标映射"])
    for r in ctx.industry_dist:
        ws_sum.append([r["code"], r["name"], r["table_count"], r["field_count"], r["gb_label"]])
    _style_table_range(ws_sum, ind_start, ws_sum.max_row, 5)
    for col_i, w in enumerate((26, 22, 18, 22, 26), start=1):
        ws_sum.column_dimensions[get_column_letter(col_i)].width = w

    # --- Sheet 2: 表/数据集级清单 ---
    tbl_cols = list(spec.get("table_columns") or [])
    if xlsx_master is None:
        ws_tbl.append([c["header"] for c in tbl_cols])
    for idx, t in enumerate(ctx.active_tables, start=1):
        row_ctx = _table_row_dict(ctx, t, idx)
        values = [_eval_expr(row_ctx, c["expr"], c.get("value_map")) for c in tbl_cols]
        r_num = start_row + idx - 1
        for c_idx, val in enumerate(values, start=1):
            ws_tbl.cell(row=r_num, column=c_idx, value=val)
    if xlsx_master is None:
        _style_table_range(ws_tbl, 1, max(1, len(ctx.active_tables) + 1), len(tbl_cols))
        ws_tbl.freeze_panes = "A2"

    # --- Sheet 3: 字段级明细清单 ---
    fld_cols = list(spec.get("field_columns") or [])
    if xlsx_master is None:
        ws_fld.append([c["header"] for c in fld_cols])
    for idx, f in enumerate(ctx.active_fields, start=1):
        row_ctx = _field_row_dict(ctx, f, idx)
        values = [_eval_expr(row_ctx, c["expr"], c.get("value_map")) for c in fld_cols]
        r_num = start_row + idx - 1
        for c_idx, val in enumerate(values, start=1):
            ws_fld.cell(row=r_num, column=c_idx, value=val)
    if xlsx_master is None:
        _style_table_range(ws_fld, 1, max(1, len(ctx.active_fields) + 1), len(fld_cols))
        ws_fld.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()

    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    filename = f"数据分类分级清单_{template_id}_{ts}.xlsx"
    if archive:
        (project.path / "exports").mkdir(parents=True, exist_ok=True)
        (project.path / "exports" / filename).write_bytes(data)
    return filename, data
