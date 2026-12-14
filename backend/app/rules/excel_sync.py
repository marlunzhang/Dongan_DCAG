"""Five fully editable sheets. No hidden JSON snapshot is trusted on import."""

from __future__ import annotations

from collections import defaultdict
from io import BytesIO
from math import ceil
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.properties import PageSetupProperties
from pydantic import ValidationError

from app.rules.office import checked_office
from app.rules.schema import RulePack, STAGES

SHEETS = ("01_分类树", "02_分级与映射", "03_识别线索", "04_升级与重要数据规则", "05_分级保护措施")
# Lists have one entry per line, so commas, regex alternation and backslashes survive.
_LIST = {"base_standards", "source_packs", "field_name_keywords", "field_name_regex",
         "exclude_keywords", "keywords", "cat_codes", "level_codes", "review_options", "open_attrs"}
_BOOL = {"is_pi", "is_sensitive_pi", "is_public_data"}
_INT = {"rank", "gb_sub_level", "minimum", "divisions"}
_ENUM = {
    "gb_level": ("general", "important", "core"), "source": ("appendix_g", "industry_rule"),
    "share_attr": ("无条件共享", "受限共享", "不共享"), "open_attr": ("无条件开放", "受限开放", "禁止开放"),
    "stage": STAGES, "unit": ("rows", "people"), "checksum": ("cn_id_card", "luhn", "uscc"),
    "table_aggregation": ("max_of_fields",), "derived": ("masked", "tagged", "stat", "fused"),
    **{k: ("是", "否") for k in _BOOL},
}
# Each section starts with a colored title and a checked header. Empty optional
# sections still have headings, so an expert can add rows to them.
_SECTIONS = (
    {
        "分类节点": (
            ("code", "分类编码"), ("l1", "一级分类"), ("l2", "二级分类"), ("l3", "三级分类"),
            ("l4", "四级分类"), ("description", "分类说明"), ("default_industry_level", "默认级别代码"),
            ("is_pi", "个人信息"), ("is_sensitive_pi", "敏感个人信息"), ("is_public_data", "公共数据"),
            ("share_attr", "共享属性"), ("open_attr", "开放属性"), ("basis", "依据"),
        ),
        "规则包信息": (
            ("pack_id", "规则包标识"), ("name", "名称"), ("version", "版本"),
            ("base_standards", "依据标准 · 每行一项"), ("encoding_pattern", "编码格式"),
            ("notes", "口径说明"), ("source_packs", "派生底板 · 每行一项"),
        ),
    }, {
        "行业级别与国标映射": (
            ("code", "级别代码"), ("rank", "从低到高序号"), ("name", "级别名称"),
            ("impact", "危害说明"), ("access", "访问边界"), ("gb_level", "国标级别"),
            ("gb_sub_level", "一般细分级"), ("review_options", "待核选项 · 每行一项"), ("basis", "映射依据"),
        ),
        "分级底线": (("condition", "触发条件"), ("min_level", "最低级别代码"), ("basis", "依据")),
        "公共数据属性": (
            ("tier", "公共数据级别"), ("criteria", "判断条件"), ("share_attr", "共享属性"),
            ("open_attrs", "开放选项 · 每行一项"), ("conditions", "审批及其他条件"), ("basis", "依据"),
        ),
        "一般数据细分模板": (
            ("divisions", "细分级数"), ("code", "级别代码"), ("rank", "从低到高序号"),
            ("name", "级别名称"), ("impact", "危害说明"), ("access", "访问边界"), ("basis", "模板依据"),
        ),
        "细分模板底线": (
            ("divisions", "细分级数"), ("condition", "触发条件"),
            ("min_level", "最低级别代码"), ("basis", "依据"),
        ),
    }, {
        "字段识别": (
            ("cat_code", "分类编码"), ("field_name_keywords", "关键词 · 每行一项"),
            ("field_name_regex", "字段正则 · 每行一项"), ("exclude_keywords", "排除词 · 每行一项"),
            ("semantic_guide", "语义指南和反例"),
        ),
        "内存特征": (
            ("cat_code", "分类编码"), ("tag", "特征名称"), ("pattern", "取值正则"),
            ("threshold", "命中率下限（0~1）"), ("checksum", "校验算法"),
        ),
    }, {
        "重要数据线索": (
            ("clause", "条款标识"), ("source", "线索类型"), ("description", "触发说明"),
            ("keywords", "关键词 · 每行一项"), ("cat_codes", "分类组合 · 每行一项"),
            ("level_codes", "级别代码 · 每行一项"), ("basis", "依据"),
        ),
        "规模预警": (
            ("condition", "触发条件"), ("unit", "计量单位"), ("minimum", "触发下限"),
            ("description", "触发说明"), ("basis", "依据"),
        ),
        "衍生数据": (("derived", "衍生类型"), ("rule", "调整建议")),
        "表级汇总": (("table_aggregation", "汇总方式"),),
    }, {
        "分级保护措施": (("level", "级别代码"), ("stage", "处理环节"), ("summary", "措施摘要"), ("basis", "依据及适用说明")),
    },
)
_WIDTHS = (
    (25, 20, 22, 26, 20, 46, 24, 15, 17, 15, 20, 20, 40),
    (26, 30, 32, 41, 44, 34, 30, 22, 40),
    (23, 30, 55, 28, 48),
    (23, 35, 52, 30, 32, 26, 42),
    (23, 20, 65, 53),
)


def _sections(pack: RulePack) -> dict[str, list[dict]]:
    data = pack.model_dump()
    gf = data["grading_framework"]
    esc = data["escalation_and_important_rules"]
    rows: dict[str, list[dict]] = defaultdict(list)
    rows["规则包信息"] = [data["meta"]]
    for item in data["taxonomy"]:
        item.update(item.pop("default_flags"))
        rows["分类节点"].append(item)
    for item in gf["industry_levels"]:
        rows["行业级别与国标映射"].append({**item, **gf["gb_mapping"][item["code"]]})
    rows["分级底线"] = gf["floor_rules"]
    rows["公共数据属性"] = gf["public_attributes"]
    for template in gf["general_templates"]:
        for level in template["levels"]:
            rows["一般数据细分模板"].append({
                **level, "divisions": template["divisions"], "basis": template["basis"]
            })
        for floor in template["floor_rules"]:
            rows["细分模板底线"].append({**floor, "divisions": template["divisions"]})
    for clue in data["detection_clues"]:
        for pattern in clue.pop("sample_value_regex"):
            rows["内存特征"].append({"cat_code": clue["cat_code"], **pattern})
        rows["字段识别"].append(clue)
    rows["重要数据线索"] = esc["important_data_clues"]
    rows["规模预警"] = esc["scale_triggers"]
    rows["衍生数据"] = [{"derived": k, "rule": v} for k, v in esc["derived_rules"].items()]
    rows["表级汇总"] = [{"table_aggregation": esc["table_aggregation"]}]
    rows["分级保护措施"] = data["protection_controls"]
    return rows


def _write_row(sheet, values: list, widths, color: str, *, heading: bool = False) -> None:
    index = sheet.max_row + 1 if sheet["A1"].value is not None else 1
    lines = 1
    for i, value in enumerate(values, 1):
        if isinstance(value, list):
            value = "\n".join(value)
        elif isinstance(value, bool):
            value = "是" if value else "否"
        elif isinstance(value, float):
            value = repr(value)
        cell = sheet.cell(index, i)
        if isinstance(value, str):
            if len(value) > 32767:
                raise ValueError(f"{sheet.title} 第 {index} 行内容超过 Excel 单元格上限")
            cell.value = value
            cell.data_type = "s"  # Literal text even when a description starts with '='.
            cell.number_format = "@"
            lines = max(lines, sum(max(1, ceil(sum(2 if ord(c) > 127 else 1 for c in part)
                                                / (widths[i - 1] - 3))) for part in value.split("\n")))
        else:
            cell.value = value
        cell.font = Font(name="Calibri", size=11, bold=heading, color="FFFFFF" if heading else "183A40")
        cell.fill = PatternFill("solid", fgColor=color)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[index].height = min(409, 10 + lines * 17)


def export_excel(pack: RulePack) -> bytes:
    rows = _sections(RulePack.model_validate(pack.model_dump()))
    book = Workbook()
    book.remove(book.active)
    for name, sections, widths in zip(SHEETS, _SECTIONS, _WIDTHS, strict=True):
        sheet = book.create_sheet(name)
        sheet.freeze_panes = "B3"
        sheet.sheet_view.showGridLines = False
        sheet.sheet_properties.tabColor = "117666"
        sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        for col, width in enumerate(widths, 1):
            sheet.column_dimensions[get_column_letter(col)].width = width
        for title, columns in sections.items():
            _write_row(sheet, [f"【{title}】"] + [None] * (len(columns) - 1), widths, "104941", heading=True)
            _write_row(sheet, [label for _, label in columns], widths, "186D63", heading=True)
            start = sheet.max_row + 1
            for index, record in enumerate(rows[title]):
                _write_row(sheet, [record[key] for key, _ in columns], widths,
                           "F1F7F6" if index % 2 else "FFFFFF")
            for i, (key, _) in enumerate(columns, 1):
                if key in _ENUM and sheet.max_row >= start:
                    options = ",".join(_ENUM[key])
                    validation = DataValidation(type="list", formula1=f'"{options}"', allow_blank=True,
                                                showErrorMessage=True, error="请选择列表中的值")
                    sheet.add_data_validation(validation)
                    letter = get_column_letter(i)
                    validation.add(f"{letter}{start}:{letter}{sheet.max_row}")
    result = BytesIO()
    book.save(result)
    book.close()
    return result.getvalue()


def _decode(key: str, value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
    if key in _LIST:
        return str(value).splitlines() if value is not None and value != "" else []
    if value is None or value == "":
        return None
    if key in _BOOL:
        if type(value) is bool:
            return value
        if value not in ("是", "否"):
            raise ValueError("请填写是或否")
        return value == "是"
    if isinstance(value, bool):
        raise ValueError("类型应为文本或数字")
    if key in _INT:
        if not str(value).isdigit():
            raise ValueError("需要填写整数")
        return int(value)
    if key == "threshold":
        try:
            return float(value)
        except ValueError as error:
            raise ValueError("需要填写小数") from error
    return str(value)


def _read_sections(book) -> dict[str, list[dict]]:
    if len(book.sheetnames) != 5 or set(book.sheetnames) != set(SHEETS):
        raise ValueError("请保留五张规则表及原始表名")
    rows = {}
    for name, sections in zip(SHEETS, _SECTIONS, strict=True):
        sheet = book[name]
        title = None
        expect_header = False
        if sheet.max_row > 30000 or sheet.max_column > 64:
            raise ValueError(f"{name} 超过规则表大小限制")
        for n, cells in enumerate(sheet.iter_rows(), 1):
            if any(c.data_type in ("f", "e") for c in cells):
                raise ValueError(f"{name} 第 {n} 行含有公式或错误值，请用纯文本")
            values = [cell.value for cell in cells]
            if not any(v is not None and v != "" for v in values):
                continue
            first = str(values[0])
            if first.startswith("【") and first.endswith("】") and all(v is None for v in values[1:]):
                title = first[1:-1]
                if title not in sections or title in rows or expect_header:
                    raise ValueError(f"{name} 第 {n} 行分区无效或重复")
                rows[title] = []
                expect_header = True
                continue
            if not title:
                raise ValueError(f"{name} 缺少分区标题")
            columns = sections[title]
            if any(v is not None for v in values[len(columns):]):
                raise ValueError(f"{name} 第 {n} 行有未知列")
            if expect_header:
                if values[:len(columns)] != [label for _, label in columns]:
                    raise ValueError(f"{name} 第 {n} 行列名或顺序已变动")
                expect_header = False
                continue
            record = {}
            for i, (key, label) in enumerate(columns):
                try:
                    record[key] = _decode(key, values[i] if i < len(values) else None)
                except (ValueError, TypeError) as error:
                    raise ValueError(f"{name} 第 {n} 行「{label}」填写错误") from error
            rows[title].append(record)
        if expect_header or not sections.keys() <= rows.keys():
            raise ValueError(f"{name} 分区不完整")
    return rows


def _assemble(rows: dict[str, list[dict]]) -> RulePack:
    if len(rows["规则包信息"]) != 1 or len(rows["表级汇总"]) != 1:
        raise ValueError("规则包信息与表级汇总须各保留一行")
    for item in rows["分类节点"]:
        item["default_flags"] = {k: item.pop(k) for k in (*_BOOL, "share_attr", "open_attr")}
    mappings = {}
    for level in rows["行业级别与国标映射"]:
        mappings[level["code"]] = {k: level.pop(k) for k in (
            "gb_level", "gb_sub_level", "review_options", "basis"
        )}
    templates = {}
    for item in rows["一般数据细分模板"]:
        n, basis = item.pop("divisions"), item.pop("basis")
        template = templates.setdefault(n, dict(divisions=n, basis=basis, levels=[], floor_rules=[]))
        if template["basis"] != basis:
            raise ValueError("同一细分模板的依据须一致")
        template["levels"].append(item)
    for item in rows["细分模板底线"]:
        n = item.pop("divisions")
        if n not in templates:
            raise ValueError("底线引用了不存在的细分模板")
        templates[n]["floor_rules"].append(item)
    by_code = {c["cat_code"]: c for c in rows["字段识别"]}
    for item in rows["内存特征"]:
        code = item.pop("cat_code")
        if code not in by_code:
            raise ValueError("内存特征引用了不存在的识别线索")
        by_code[code].setdefault("sample_value_regex", []).append(item)
    derived = {item["derived"]: item["rule"] for item in rows["衍生数据"]}
    if len(derived) != len(rows["衍生数据"]):
        raise ValueError("衍生类型重复")
    return RulePack.model_validate({
        "meta": rows["规则包信息"][0], "taxonomy": rows["分类节点"],
        "grading_framework": {
            "industry_levels": rows["行业级别与国标映射"], "gb_mapping": mappings,
            "floor_rules": rows["分级底线"], "general_templates": list(templates.values()),
            "public_attributes": rows["公共数据属性"],
        },
        "detection_clues": rows["字段识别"],
        "escalation_and_important_rules": {
            **rows["表级汇总"][0], "derived_rules": derived, "important_data_clues": rows["重要数据线索"],
            "scale_triggers": rows["规模预警"],
        },
        "protection_controls": rows["分级保护措施"],
    })


def import_excel(data: bytes) -> RulePack:
    stream = checked_office(data, "xl/workbook.xml")
    try:
        book = load_workbook(stream, data_only=False, keep_links=False, read_only=True)
        try:
            return _assemble(_read_sections(book))
        finally:
            book.close()
    except (ValidationError, ValueError):
        raise
    except Exception as exc:
        raise ValueError("规则工作簿解析失败，请核对文件格式及完整性") from exc
