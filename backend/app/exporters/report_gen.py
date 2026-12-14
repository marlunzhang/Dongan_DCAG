"""Draft Data Classification Report generator: Jinja2 Markdown + python-docx replaceable style master."""

from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app.exporters.context import BUILTIN_TEMPLATES_DIR, DeliveryContext, build_delivery_context
from app.rules.schema import RulePack
from app.store.project_manager import ProjectWorkspace


def _report_title(ctx: DeliveryContext) -> str:
    if ctx.system_id and ctx.systems:
        return f"{ctx.systems[0]['name']} 数据分类分级报告（初稿）"
    return f"{ctx.project.name} 数据分类分级报告（初稿）"


def export_report_markdown(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
    archive: bool = True,
) -> tuple[str, str]:
    """Render single-system or project-wide draft report in Markdown via Jinja2."""
    ctx = build_delivery_context(project, rule_pack, system_id=system_id)
    custom_tpl = project.path / "templates" / "report.md.j2"
    if custom_tpl.is_file() and not custom_tpl.is_symlink():
        loader_dir = custom_tpl.parent
        tpl_name = custom_tpl.name
    else:
        loader_dir = BUILTIN_TEMPLATES_DIR
        tpl_name = "report_default.md.j2"

    env = Environment(
        loader=FileSystemLoader(str(loader_dir)),
        autoescape=select_autoescape(enabled_extensions=()),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template(tpl_name)
    rendered = template.render(
        report_title=_report_title(ctx),
        project=project.metadata,
        rule_pack=rule_pack,
        scope_label=ctx.scope_label,
        generated_date=ctx.generated_date,
        systems=ctx.systems,
        stats=ctx.stats,
        category_dist=ctx.category_dist,
        gb_dist=ctx.gb_dist,
        industry_dist=ctx.industry_dist,
        confirmed_candidates=ctx.confirmed_candidates,
        consistency=ctx.consistency,
        protection_groups=ctx.protection_groups,
    )

    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    prefix = ctx.systems[0]["name"] if system_id and ctx.systems else project.project_id
    filename = f"数据分类分级报告初稿_{prefix}_{ts}.md"
    if archive:
        (project.path / "exports").mkdir(parents=True, exist_ok=True)
        (project.path / "exports" / filename).write_text(rendered, encoding="utf-8")
    return filename, rendered


def _set_run_font(run: Any, *, east_asia: str, size_pt: float, bold: bool = False, color: RGBColor | None = None) -> None:
    run.font.name = "Times New Roman"
    run.font.size = Pt(size_pt)
    run.font.bold = bold
    if color is not None:
        run.font.color.rgb = color
    rpr = run._r.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    rfonts.set(qn("w:ascii"), "Times New Roman")
    rfonts.set(qn("w:hAnsi"), "Times New Roman")
    rfonts.set(qn("w:eastAsia"), east_asia)


def _set_cell_shading(cell: Any, fill_hex: str) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex)
    tcPr.append(shd)


def _set_table_borders(table: Any, color: str = "000000", sz: str = "4") -> None:
    tblPr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), sz)
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), color)
        borders.append(el)
    tblPr.append(borders)


def _add_body_para(doc: Document, text: str, *, indent: bool = True, highlight_placeholder: bool = False) -> None:
    p = doc.add_paragraph(style="Normal")
    p.paragraph_format.line_spacing = 1.5
    p.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    if indent:
        p.paragraph_format.first_line_indent = Cm(0.84)  # ~2 chars at 12pt
    run = p.add_run(text)
    color = RGBColor(0x8C, 0x4D, 0x10) if highlight_placeholder else RGBColor(0x00, 0x00, 0x00)
    _set_run_font(run, east_asia="华文仿宋", size_pt=12.0, bold=False, color=color)


def _add_formal_table(doc: Document, caption: str, headers: list[str], rows: list[list[Any]]) -> None:
    # Caption per 报告格式设计规范.md: 黑体 10pt centered single-spaced above table
    cap = doc.add_paragraph()
    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    cap.paragraph_format.line_spacing = 1.0
    cap.paragraph_format.space_before = Pt(6)
    cap.paragraph_format.space_after = Pt(3)
    cap_run = cap.add_run(caption)
    _set_run_font(cap_run, east_asia="黑体", size_pt=10.0, bold=False)

    table = doc.add_table(rows=1 + len(rows), cols=len(headers))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    _set_table_borders(table)

    # Mark header row for cross-page repetition (w:tblHeader)
    hdr_row = table.rows[0]
    trPr = hdr_row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:tblHeader"))

    for c_i, title in enumerate(headers):
        cell = hdr_row.cells[c_i]
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        _set_cell_shading(cell, "A6A6A6")
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.line_spacing = 1.0
        p.paragraph_format.first_line_indent = Pt(0)
        r = p.add_run(str(title))
        _set_run_font(r, east_asia="华文仿宋", size_pt=10.5, bold=True)

    for r_i, row_vals in enumerate(rows, start=1):
        row = table.rows[r_i]
        for c_i, val in enumerate(row_vals):
            cell = row.cells[c_i]
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            p = cell.paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.line_spacing = 1.0
            p.paragraph_format.first_line_indent = Pt(0)
            r = p.add_run(str(val if val is not None else "-"))
            _set_run_font(r, east_asia="华文仿宋", size_pt=10.5, bold=False)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_before = Pt(0)
    spacer.paragraph_format.space_after = Pt(4)


def export_report_docx(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
    archive: bool = True,
) -> tuple[str, bytes]:
    """Render single-system or project-wide Word .docx draft using replaceable master template."""
    ctx = build_delivery_context(project, rule_pack, system_id=system_id)
    custom_master = project.path / "templates" / "report_master.docx"
    master_path = custom_master if (custom_master.is_file() and not custom_master.is_symlink()) else (BUILTIN_TEMPLATES_DIR / "report_master.docx")

    doc = Document(str(master_path)) if master_path.is_file() else Document()

    # --- Cover Page (per 报告格式设计规范.md) ---
    for _ in range(5):
        doc.add_paragraph()
    title_p = doc.add_paragraph()
    title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_p.paragraph_format.line_spacing = 1.0
    title_run = title_p.add_run(_report_title(ctx))
    _set_run_font(title_run, east_asia="黑体", size_pt=22.0, bold=True)

    for _ in range(6):
        doc.add_paragraph()

    cover_rows = [
        ("项目名称：", project.name),
        ("客户单位：", project.metadata.customer_name or "【待人工补充：客户单位全称】"),
        ("统计范围：", ctx.scope_label),
        ("依据规则：", f"{rule_pack.meta.name}（v{rule_pack.meta.version}）"),
        ("报告日期：", ctx.generated_date),
    ]
    cover_tbl = doc.add_table(rows=len(cover_rows), cols=2)
    cover_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    for idx, (label, val) in enumerate(cover_rows):
        c0 = cover_tbl.rows[idx].cells[0]
        c1 = cover_tbl.rows[idx].cells[1]
        p0 = c0.paragraphs[0]
        p0.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        r0 = p0.add_run(label)
        _set_run_font(r0, east_asia="黑体", size_pt=14.0, bold=True)
        p1 = c1.paragraphs[0]
        p1.alignment = WD_ALIGN_PARAGRAPH.LEFT
        r1 = p1.add_run(val)
        _set_run_font(r1, east_asia="黑体", size_pt=14.0, bold=True)
        r1.underline = True

    doc.add_page_break()

    # --- Chapter 1 ---
    doc.add_heading("1 项目概况与工作范围", level=1)
    _add_body_para(
        doc,
        f"本次数据分类分级工作依据 {'、'.join(rule_pack.meta.base_standards)} 等国家与行业标准开展，"
        f"覆盖 {ctx.stats['system_count']} 个业务系统，共梳理纳入有效评估的结构化库表/视图 {ctx.stats['active_rel_tables']} 张、"
        f"非结构化文件与接口资产 {ctx.stats['active_fieldless']} 项、有效字段 {ctx.stats['active_fields']} 个"
        f"（另软排除旧字典失效或超出范围的表 {ctx.stats['excluded_tables']} 张、字段 {ctx.stats['excluded_fields']} 个）。"
    )
    _add_body_para(doc, "[待人工补充：项目背景、立项依据、数据分类分级组织架构及总体实施周期说明]", highlight_placeholder=True)

    # --- Chapter 2 ---
    doc.add_heading("2 系统及业务现状", level=1)
    _add_formal_table(
        doc,
        "表 2-1 纳入梳理的业务系统台账",
        ["序号", "系统名称", "业务条线", "等保定级", "责任部门", "有效表/资产", "有效字段"],
        [
            [i, s["name"], s.get("business_line") or "-", s.get("mlps_level") or "-", s.get("owner_dept") or "-", s["active_tables"], s["active_fields"]]
            for i, s in enumerate(ctx.systems, start=1)
        ] or [["-", "暂无业务系统", "-", "-", "-", 0, 0]],
    )
    _add_body_para(doc, "[待人工补充：结合现场访谈补充各系统核心业务流程、上下游数据流向与共享交换场景描述]", highlight_placeholder=True)

    # --- Chapter 3 ---
    doc.add_heading("3 数据资产梳理结果", level=1)
    _add_body_para(
        doc,
        f"共梳理有效关系表/视图 {ctx.stats['active_rel_tables']} 张、有效字段 {ctx.stats['active_fields']} 个"
        f"（已完成分类编码 {ctx.stats['classified_fields']} 个，占比 {ctx.stats['classified_pct']}%）；"
        f"非结构化文件 {ctx.stats['kind_counts']['file']} 项、数据接口 {ctx.stats['kind_counts']['api']} 项、衍生数据集 {ctx.stats['kind_counts']['derived']} 项。"
    )

    # --- Chapter 4 ---
    doc.add_heading("4 数据分类结果", level=1)
    _add_formal_table(
        doc,
        "表 4-1 有效字段一级分类与专项标识分布",
        ["一级分类", "有效字段数", "占比(%)", "个人信息字段", "敏感个信字段", "公共数据字段"],
        [
            [r["l1"], r["count"], r["pct"], r["pi_count"], r["sensitive_pi_count"], r["public_count"]]
            for r in ctx.category_dist
        ] or [["暂无分类记录", 0, 0, 0, 0, 0]],
    )

    # --- Chapter 5 ---
    doc.add_heading("5 数据分级结果", level=1)
    doc.add_heading("5.1 国标三级映射分布", level=2)
    _add_formal_table(
        doc,
        "表 5-1 国标三级映射分布统计",
        ["国标级别", "表/数据集数量", "字段数量", "说明"],
        [[r["label"], r["table_count"], r["field_count"], r["note"]] for r in ctx.gb_dist],
    )
    doc.add_heading("5.2 行业分级刻度分布", level=2)
    _add_formal_table(
        doc,
        "表 5-2 行业分级刻度分布统计",
        ["行业级别代码", "级别名称", "表/数据集数量", "字段数量", "国标映射"],
        [[r["code"], r["name"], r["table_count"], r["field_count"], r["gb_label"]] for r in ctx.industry_dist],
    )

    # --- Chapter 6 ---
    doc.add_heading("6 重要数据识别情况", level=1)
    _add_body_para(
        doc,
        f"对照 GB/T 43697-2024 附录 G 及行业规则，共形成重要/核心数据候选 {ctx.stats['candidates_total']} 项："
        f"已确认核心数据 {ctx.stats['confirmed_core']} 项、已确认重要数据 {ctx.stats['confirmed_important']} 项、"
        f"已排除 {ctx.stats['excluded_candidates']} 项、待人工核定 {ctx.stats['pending_candidates']} 项。"
    )
    if ctx.confirmed_candidates:
        _add_formal_table(
            doc,
            "表 6-1 已确认重要与核心数据摘要",
            ["序号", "数据名称", "所属系统", "范围类型", "核定级别", "触发条款", "复核人"],
            [
                [i, c.get("data_name") or "-", c["system_name"], c["scope_label"], c["conclusion_label"], "；".join(c["matched_clauses"]), c.get("reviewer") or "-"]
                for i, c in enumerate(ctx.confirmed_candidates, start=1)
            ],
        )
    _add_body_para(doc, "[待人工补充：重要数据专家评审意见、目录报送渠道与监管备案安排]", highlight_placeholder=True)

    # --- Chapter 7 ---
    doc.add_heading("7 存在的问题与风险", level=1)
    doc.add_heading("7.1 字典与实库差异情况", level=2)
    dd = ctx.stats["dict_diffs"]
    _add_formal_table(
        doc,
        "表 7-1 数据字典与实库字段级对账差异汇总",
        ["差异状态", "字段数量", "处理口径"],
        [
            ["一致 (matched)", dd["matched"], "结构与注释一致"],
            ["类型或注释差异 (mismatch)", dd["mismatch"], "以实库类型为准，双源注释快照留痕"],
            ["仅实库新增 (db_only)", dd["db_only"], "已纳入实库梳理，建议同步更新数据字典"],
            ["仅字典存在 (dict_only)", dd["dict_only"], "已默认软排除，不计入正式资产基数"],
        ],
    )
    doc.add_heading("7.2 质控自检提示", level=2)
    _add_formal_table(
        doc,
        "表 7-2 交付前一致性自检结果",
        ["核查项", "核查状态", "发现数量"],
        [
            [c["title"], "通过" if c["status"] == "pass" else ("提示" if c["status"] == "warn" else "待整改"), c["count"]]
            for c in ctx.consistency["checks"]
        ],
    )
    _add_body_para(doc, "[待人工补充：结合现场访谈补充访问控制、脱敏、审计日志与数据共享方面发现的现状差距]", highlight_placeholder=True)

    # --- Chapter 8 ---
    doc.add_heading("8 分级保护措施建议", level=1)
    for g_idx, grp in enumerate(ctx.protection_groups, start=1):
        doc.add_heading(f"8.{g_idx} {grp['level_name']}（{grp['level_code']} · 命中 {grp['table_count']} 表 / {grp['field_count']} 字段）", level=2)
        _add_formal_table(
            doc,
            f"表 8-{g_idx} {grp['level_name']}全生命周期保护措施建议",
            ["生命周期环节", "保护措施建议", "标准依据"],
            [[c["stage"], c["summary"], c["basis"]] for c in grp["controls"]],
        )

    # --- Chapter 9 ---
    doc.add_heading("9 后续动态维护建议", level=1)
    _add_body_para(doc, "a）变更触发复评：业务系统新建、改扩建、表结构重大变更或对外共享场景变化时，应同步更新资产清单并重新开展分类分级；涉及重要/核心数据变更的，须按主管部门时限要求更新并报送目录。")
    _add_body_para(doc, "b）定期年度复核：每年至少开展一次全量数据资产与分类分级清单复核，抽检比例不低于 10%，重要数据目录保持 100% 复核覆盖。")
    _add_body_para(doc, "c）规则包沉淀演进：本项目定稿规则包可经脱敏后沉淀至团队规则库，随最新标准持续迭代。")
    _add_body_para(doc, "[待人工补充：客户内部数据安全管理制度明确的年度审计周期与落地路线图]", highlight_placeholder=True)

    # --- Chapter 10 ---
    doc.add_heading("10 附件索引", level=1)
    _add_body_para(doc, "a）附件 1：《数据分类分级清单》（Excel，含汇总统计、表/数据集级清单、字段级明细清单）")
    _add_body_para(doc, "b）附件 2：《重要数据和核心数据目录》（Excel）")
    _add_body_para(doc, "c）附件 3：《分级保护措施建议清单》（Excel / Markdown）")
    _add_body_para(doc, "d）附件 4：人工复核与变更留痕记录（journal.jsonl）")

    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()

    ts = datetime.now(timezone.utc).astimezone().strftime("%Y%m%d_%H%M%S")
    prefix = ctx.systems[0]["name"] if system_id and ctx.systems else project.project_id
    filename = f"数据分类分级报告初稿_{prefix}_{ts}.docx"
    if archive:
        (project.path / "exports").mkdir(parents=True, exist_ok=True)
        (project.path / "exports" / filename).write_bytes(data)
    return filename, data
