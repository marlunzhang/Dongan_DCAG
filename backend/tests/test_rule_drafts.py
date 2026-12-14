import json
import os
from collections import Counter
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from docx import Document
from pydantic import SecretStr
from pypdf import PdfWriter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Table, TableStyle

from app.rules.doc_drafter import draft_document
from app.rules.draft_model import prepare_draft
from app.rules.excel_sync import export_excel, import_excel
from app.rules.loader import dump_yaml, parse_yaml


SOURCE = """# 行业数据分类分级办法
仅处理规则制度。重要数据须专项复核。

| 一级分类 | 二级分类 | 分类编码 | 默认级别 | 说明 | 关键词 |
|---|---|---|---|---|---|
| 服务 | 订座 | CA01 | L2 | 旅客订座 | pnr、订单号 |
| 服务 | 时刻 | CA02 | L1 | 已公布时刻 | timetable |

| 级别 | 国标映射 | 危害说明 |
|---|---|---|
| L2 | 重要数据 | 严重 |
| L1 | 一般数据1级 | 无 |

| 级别 | 环节 | 措施 | 条款 |
|---|---|---|---|
| L2 | 存储 | 受控保存 | 3.1 |
""".encode()


def test_markdown_is_deterministic_and_table_cells_take_priority():
    draft = draft_document(SOURCE, "md")
    assert draft == draft_document(SOURCE, "md")
    assert draft.counts["categories"] == 2
    assert draft.counts["controls"] == 1
    assert draft.pack.taxonomy[0].code == "CA01"
    assert draft.pack.detection_clues[0].field_name_keywords == ["pnr", "订单号"]
    assert draft.pack.grading_framework.gb_mapping["L2"].gb_level == "important"
    assert any(c.summary == "受控保存" and c.basis == "3.1" for c in draft.pack.protection_controls)
    assert not draft.model_applied
    assert parse_yaml(dump_yaml(draft.pack)) == draft.pack


def test_merged_html_rows_and_gap_report():
    source = """# 地方数据分类
    <table><tr><th>一级类别</th><th>二级类别</th></tr>
    <tr><td rowspan="2">交通</td><td>站场</td></tr>
    <tr><td>道路</td></tr><tr><td colspan="2">表注</td></tr></table>
    """
    draft = draft_document(source.encode(), "md")
    assert [n.path for n in draft.pack.taxonomy] == [("交通", "站场"), ("交通", "道路")]
    for word in ("编码", "国标映射", "识别线索", "保护措施"):
        assert any(word in issue for issue in draft.issues)


def test_explicit_prose_can_supply_paths_but_grade_names_are_not_categories():
    text = """# 数据分类管理制度
一级分类：业务数据
二级分类：订座、退票
一级分类：运行数据
二级分类包括航班计划、机场调度。
数据分为一般数据、重要数据和核心数据。
"""
    result = draft_document(text.encode(), "md")
    assert result.counts["tables"] == 0
    assert [n.path for n in result.pack.taxonomy] == [
        ("业务数据", "订座"), ("业务数据", "退票"), ("运行数据", "航班计划"), ("运行数据", "机场调度"),
    ]
    assert len(result.gaps["code"]) == len(result.gaps["default_industry_level"]) == 4
    assert any("正文" in issue for issue in result.issues)
    with pytest.raises(ValueError, match="分类主干"):
        draft_document("数据分为一般数据、重要数据和核心数据。".encode(), "md")


def test_level_codes_from_taxonomy_survive_without_a_separate_crosswalk():
    source = """| 一级分类 | 默认级别 |
|---|---|
| 调度 | L2 |
| 行程 | L1 |

| 处理环节 | L1 | L2 |
| --- | --- | --- |
| 存储 | 定期备份 | 异地备份 |
"""
    result = draft_document(source.encode(), "md")
    assert [n.default_industry_level for n in result.pack.taxonomy] == ["L2", "L1"]
    assert result.gaps["gb_mapping"] == ["L1", "L2"]
    assert result.counts["controls"] == 2
    assert {c.level: c.summary for c in result.pack.protection_controls if c.stage == "存储"} == {
        "L1": "定期备份", "L2": "异地备份",
    }


def test_explicit_cells_survive_model_and_document_changes_invalidate_preview():
    text = """# 规则草拟
|大类|小类|分类编码|语义指南|关键词|
|---|---|---|---|---|
|运行|调度||调度业务定义|班次|
|运行|计划|DOC-0001|||

|级别|危害说明|国标映射|
|---|---|---|
|L1|低|一般|
|L2|高||
"""
    def reply(request):
        payload = json.loads(json.loads(request.content)["messages"][1]["content"])
        assert [item["needs_mapping"] for item in payload["levels"]] == [False, True]
        assert [item["needs_guide"] for item in payload["categories"]] == [False, True]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "clues": [{"cat_code": payload["categories"][0]["code"], "keywords": ["增加"],
                       "semantic_guide": "试图覆盖明示值"}],
            "mappings": [{"level_code": "L2", "gb_level": "important", "gb_sub_level": None,
                          "basis": "建议依据"}], "triggers": [],
        })}}]})
    args = {"mode": "local_ollama", "transport": httpx.MockTransport(reply)}
    preview = prepare_draft(text.encode(), "md", **args)
    assert preview["gaps"]["gb_mapping"] == ["L2"]
    assert preview["gaps"]["semantic_guide"] == ["DOC-0001"]
    checksum = preview["preview"]["checksum"]
    with pytest.raises(ValueError, match="重新预览"):
        prepare_draft(text.replace("班次", "时刻").encode(), "md", confirmation=checksum, **args)
    draft = prepare_draft(text.encode(), "md", confirmation=checksum, **args)
    assert draft["model_applied"]
    p = draft["pack"]
    assert p["taxonomy"][1]["code"] == "DOC-0001"
    assert p["detection_clues"][0]["semantic_guide"] == "调度业务定义"
    assert p["detection_clues"][0]["field_name_keywords"] == ["班次", "增加"]
    assert p["grading_framework"]["gb_mapping"]["L2"]["gb_level"] == "important"


def test_docx_extracts_tables_and_does_not_follow_links():
    doc = Document()
    doc.add_heading("城市数据规则", level=1)
    table = doc.add_table(rows=3, cols=3)
    for row, values in zip(table.rows, [
        ("一级分类", "二级分类", "分类编码"), ("设施", "车站", "001"), ("设施", "码头", "002")
    ]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    table.cell(1, 0).merge(table.cell(2, 0)).text = "设施"
    out = BytesIO()
    doc.save(out)
    draft = draft_document(out.getvalue(), "docx")
    assert [n.code for n in draft.pack.taxonomy] == ["001", "002"]
    assert draft.pack.taxonomy[1].path == ("设施", "码头")


def test_text_pdf_uses_grid_and_scan_does_not_trigger_external_ocr():
    raw = BytesIO()
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    canvas = Canvas(raw)
    canvas.setFont("STSong-Light", 11)
    canvas.drawString(36, 730, "城市数据分类规则")
    table = Table([["一级分类", "二级分类", "分类编码"], ["设施", "站场", "A01"]],
                  colWidths=[120] * 3, rowHeights=[32, 32])
    table.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), "STSong-Light"),
                               ("GRID", (0, 0), (-1, -1), 1, "black")]))
    table.wrapOn(canvas, 360, 64)
    table.drawOn(canvas, 36, 620)
    inventory = Table([["一级分类", "数据载体", "来源"], ["内部演示占位", "表", "示例库"]],
                      colWidths=[120] * 3, rowHeights=[32, 32])
    inventory.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, -1), "STSong-Light"),
                                   ("GRID", (0, 0), (-1, -1), 1, "black")]))
    inventory.wrapOn(canvas, 360, 64)
    inventory.drawOn(canvas, 36, 500)
    canvas.save()
    draft = draft_document(raw.getvalue(), "pdf")
    assert draft.pack.taxonomy[0].code == "A01"
    assert len(draft.pack.taxonomy) == 1
    preview = prepare_draft(raw.getvalue(), "pdf", mode="local_ollama")["preview"]
    assert "内部演示占位" not in str(preview)
    assert "城市数据分类规则" in preview["example"]["section"]
    writer = PdfWriter()
    writer.add_blank_page(width=144, height=144)
    blank = BytesIO()
    writer.write(blank)
    with pytest.raises(ValueError, match="文字层"):
        draft_document(blank.getvalue(), "pdf")
    with pytest.raises(ValueError, match="分类"):
        draft_document(b"# only prose", "md")


def test_model_is_opt_in_and_can_only_enrich_existing_rules(monkeypatch):
    calls = []
    def reply(request):
        calls.append(request.url.host)
        payload = json.loads(request.content)
        assert payload["response_format"]["json_schema"]["strict"]
        assert request.url.host == "127.0.0.1"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "clues": [{"cat_code": "CA01", "keywords": ["booking"], "semantic_guide": "指旅客订座编号"}],
            "mappings": [{"level_code": "L2", "gb_level": "core", "gb_sub_level": None, "basis": "模型推测"}],
            "triggers": [{"description": "汇聚影响提示", "keywords": ["旅客汇聚"], "basis": "原文 2"}],
        })}}]})
    kwargs = dict(mode="local_ollama", transport=httpx.MockTransport(reply),
                  credential=SecretStr("in-memory-only"))
    preview = prepare_draft(SOURCE, "md", **kwargs)["preview"]
    assert not calls
    with pytest.raises(ValueError, match="重新预览"):
        prepare_draft(SOURCE, "md", confirmation="stale", **kwargs)
    result = prepare_draft(SOURCE, "md", confirmation=preview["checksum"], **kwargs)
    assert calls == ["127.0.0.1"] and result["model_applied"]
    assert result["pack"]["grading_framework"]["gb_mapping"]["L2"]["gb_level"] == "important"
    assert result["pack"]["detection_clues"][0]["field_name_keywords"] == ["pnr", "订单号", "booking"]
    assert "in-memory-only" not in str(result)
    monkeypatch.setenv("DCF_DRAFT_REMOTE_URL", "https://model.invalid/v1")
    monkeypatch.setenv("DCF_DRAFT_REMOTE_MODEL", "example")
    with pytest.raises(ValueError, match="本机"):
        prepare_draft(SOURCE, "md", mode="remote_api", material="sensitive")
    with pytest.raises(ValueError, match="重新预览"):
        prepare_draft(SOURCE, "md", mode="remote_api", material="public", confirmation=preview["checksum"])
    assert len(calls) == 1


@pytest.mark.parametrize("status", (200, 503))
def test_bad_model_falls_back_without_overwriting_or_logging_payload(status):
    def unavailable(request):
        return httpx.Response(status, json={"choices": [{"message": {"content": "untrusted-data"}}]})
    kwargs = dict(mode="local_ollama", transport=httpx.MockTransport(unavailable))
    preview = prepare_draft(SOURCE, "md", **kwargs)["preview"]
    result = prepare_draft(SOURCE, "md", confirmation=preview["checksum"], **kwargs)
    assert "untrusted-data" not in str(result)
    assert not result["model_applied"]
    assert "模型" in result["issues"][-1]
    assert draft_document(SOURCE, "md").pack.model_dump() == result["pack"]


def test_local_unbundled_aviation_standard():
    source = os.getenv("DCF_MHT_SOURCE")
    if not source:
        pytest.skip("Set DCF_MHT_SOURCE for the local MH/T 3039-2025 baseline")
    draft = draft_document(Path(source).read_bytes(), "md")
    assert Counter(x.l1 for x in draft.pack.taxonomy) == {
        "宏观调控域": 9, "安全监管域": 10, "市场管理域": 7, "航空安全保卫域": 7, "生产运行域": 10,
        "航空服务域": 4, "机场工程域": 4, "空中交通管理域": 8, "其他域": 1,
    }
    assert any("推定" in item and "安全监管域" in item for item in draft.issues)
    assert any("4 处空白" in item for item in draft.issues)
    assert draft.counts["impact_rows"] == 3
    assert parse_yaml(dump_yaml(draft.pack)) == draft.pack
    assert import_excel(export_excel(draft.pack)) == draft.pack
