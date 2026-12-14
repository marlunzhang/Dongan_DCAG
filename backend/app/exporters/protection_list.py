"""Graded Protection Controls Checklist exporter (Excel & Markdown)."""

from __future__ import annotations

import io
from datetime import datetime, timezone

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.exporters.context import build_delivery_context
from app.rules.schema import RulePack
from app.store.project_manager import ProjectWorkspace


def export_protection_list_excel(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
    archive: bool = True,
) -> tuple[str, bytes]:
    """Export《分级保护措施建议清单》Excel matched to the project's hit data levels."""
    ctx = build_delivery_context(project, rule_pack, system_id=system_id)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "分级保护措施建议清单"
    headers = [
        "行业级别代码", "级别名称", "对应国标级别", "命中系统数", "命中表/资产数",
        "命中字段数", "涉及系统", "生命周期环节", "保护措施建议", "标准出处条款",
    ]
    ws.append(headers)

    for grp in ctx.protection_groups:
        sys_str = "、".join(grp["systems"]) or "-"
        for ctrl in grp["controls"]:
            ws.append([
                grp["level_code"],
                grp["level_name"],
                grp["gb_label"],
                grp["system_count"],
                grp["table_count"],
                grp["field_count"],
                sys_str,
                ctrl["stage"],
                ctrl["summary"],
                ctrl["basis"],
            ])

    thin = Side(style="thin", color="D0DCDB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="E4F3EE")
    hdr_font = Font(bold=True, color="096855")
    widths = (14, 14, 14, 12, 14, 12, 24, 14, 52, 28)
    for c_i, w in enumerate(widths, start=1):
        cell = ws.cell(row=1, column=c_i)
        cell.fill = hdr_fill
        cell.font = hdr_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
        ws.column_dimensions[get_column_letter(c_i)].width = w
    for r_i in range(2, ws.max_row + 1):
        for c_i in range(1, len(headers) + 1):
            cell = ws.cell(row=r_i, column=c_i)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = border
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    filename = f"分级保护措施建议清单_{ts}.xlsx"
    if archive:
        (project.path / "exports").mkdir(parents=True, exist_ok=True)
        (project.path / "exports" / filename).write_bytes(data)
    return filename, data


def export_protection_list_markdown(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
    archive: bool = True,
) -> tuple[str, str]:
    """Export《分级保护措施建议清单》Markdown."""
    ctx = build_delivery_context(project, rule_pack, system_id=system_id)
    lines = [
        f"# {project.name} — 分级保护措施建议清单",
        "",
        f"- **统计范围**：{ctx.scope_label}",
        f"- **依据规则包**：{rule_pack.meta.name}（v{rule_pack.meta.version}；{'、'.join(rule_pack.meta.base_standards)}）",
        f"- **生成日期**：{ctx.generated_date}",
        "",
    ]
    for grp in ctx.protection_groups:
        lines.append(
            f"## {grp['level_name']}（{grp['level_code']} · {grp['gb_label']}）"
        )
        lines.append(
            f"- 命中范围：**{grp['system_count']}** 个系统（{'、'.join(grp['systems']) or '暂无命中'}）、"
            f"**{grp['table_count']}** 张表/资产、**{grp['field_count']}** 个字段"
        )
        lines.append("")
        lines.append("| 生命周期环节 | 保护措施建议 | 标准出处条款 |")
        lines.append("|---|---|---|")
        for ctrl in grp["controls"]:
            lines.append(f"| {ctrl['stage']} | {ctrl['summary']} | {ctrl['basis']} |")
        lines.append("")

    content = "\n".join(lines)
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    filename = f"分级保护措施建议清单_{ts}.md"
    if archive:
        (project.path / "exports").mkdir(parents=True, exist_ok=True)
        (project.path / "exports" / filename).write_text(content, encoding="utf-8")
    return filename, content
