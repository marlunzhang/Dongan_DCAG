"""Important & Core Data Catalog Excel exporter."""

from __future__ import annotations

import io
from datetime import datetime, timezone

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.exporters.context import build_delivery_context
from app.rules.schema import RulePack
from app.store.project_manager import ProjectWorkspace


def export_important_catalog_excel(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
    include_pending: bool = False,
    archive: bool = True,
) -> tuple[str, bytes]:
    """Export《重要数据和核心数据目录》Excel synchronized with the inventory & candidate ledger."""
    ctx = build_delivery_context(project, rule_pack, system_id=system_id)
    rows = [
        c for c in ctx.candidates
        if c["conclusion"] in ("confirmed_core", "confirmed_important")
        or (include_pending and c["conclusion"] == "pending")
    ]

    tables_by_uid = {str(t["table_uid"]): t for t in ctx.active_tables}
    fields_by_uid = {str(f["field_uid"]): f for f in ctx.active_fields}

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "重要和核心数据目录"
    headers = [
        "序号", "数据名称", "所属系统", "业务领域", "分类编码", "数据级别",
        "范围类型", "涉及表/字段清单", "数据规模", "精度/深度说明",
        "触发条款与依据", "影响分析", "责任部门", "复核结论", "复核理由", "复核人", "复核日期",
    ]
    ws.append(headers)

    for idx, c in enumerate(rows, start=1):
        refs_desc: list[str] = []
        cat_codes: list[str] = []
        for uid in c["ref_uids"]:
            if uid in tables_by_uid:
                t = tables_by_uid[uid]
                refs_desc.append(f"{t['schema_name'] + '.' if t.get('schema_name') else ''}{t['table_name']}")
                if t.get("cat_code"):
                    cat_codes.append(str(t["cat_code"]))
            elif uid in fields_by_uid:
                f = fields_by_uid[uid]
                refs_desc.append(f"{f['table_name']}.{f['column_name']}")
                if f.get("cat_code"):
                    cat_codes.append(str(f["cat_code"]))
            else:
                refs_desc.append(uid)

        lvl_label = (
            "核心数据"
            if c["conclusion"] == "confirmed_core"
            else "重要数据"
            if c["conclusion"] == "confirmed_important"
            else f"待核（建议{'核心' if c.get('suggested_level') == 'core' else '重要'}数据）"
        )
        prec_depth = " / ".join(x for x in (c.get("precision_desc"), c.get("depth_desc")) if x)
        ws.append([
            idx,
            c.get("data_name") or "",
            c.get("system_name") or "",
            c.get("business_line") or "",
            ", ".join(dict.fromkeys(cat_codes)),
            lvl_label,
            c["scope_label"],
            "；".join(refs_desc),
            c.get("scale_desc") or "",
            prec_depth,
            "；".join(c.get("matched_clauses") or []),
            c.get("impact_analysis") or "",
            c.get("owner_dept") or "",
            c["conclusion_label"],
            c.get("conclusion_reason") or "",
            c.get("reviewer") or "",
            (c.get("reviewed_at") or "")[:10],
        ])

    thin = Side(style="thin", color="D0DCDB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="E4F3EE")
    hdr_font = Font(bold=True, color="096855")
    for c_i in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c_i)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
        ws.column_dimensions[get_column_letter(c_i)].width = 18
    for r_i in range(2, len(rows) + 2):
        for c_i in range(1, len(headers) + 1):
            cell = ws.cell(row=r_i, column=c_i)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = border
    ws.freeze_panes = "A2"

    # Sheet 2: Summary
    ws_sum = wb.create_sheet("目录汇总统计")
    ws_sum.append(["指标", "数量"])
    ws_sum.append(["已确认核心数据", ctx.stats["confirmed_core"]])
    ws_sum.append(["已确认重要数据", ctx.stats["confirmed_important"]])
    ws_sum.append(["待人工核定候选", ctx.stats["pending_candidates"]])
    ws_sum.append(["已排除候选", ctx.stats["excluded_candidates"]])
    ws_sum.append(["本次目录导出条目数", len(rows)])
    ws_sum.column_dimensions["A"].width = 24
    ws_sum.column_dimensions["B"].width = 14

    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()

    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    filename = f"重要数据和核心数据目录_{ts}.xlsx"
    if archive:
        (project.path / "exports").mkdir(parents=True, exist_ok=True)
        (project.path / "exports" / filename).write_bytes(data)
    return filename, data
