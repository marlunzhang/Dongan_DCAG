"""M4 tests for multi-system .dcpack.zip merge, 4 reconciled deliverables, custom templates & 10,000-field stress gate."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile

import openpyxl
import pytest
import yaml
from docx import Document
from fastapi.testclient import TestClient

from app import main
from app.collectors.ddl_parser import parse_ddl
from app.collectors.reconciler import reconcile_collection
from app.config import AppConfig
from app.engine.llm_adapter import LLMConfig
from app.engine.pipeline import PipelineConfig, run_pipeline
from app.exporters.context import build_delivery_context
from app.exporters.important_catalog import export_important_catalog_excel
from app.exporters.inventory_excel import export_inventory_excel, list_inventory_templates
from app.exporters.protection_list import export_protection_list_excel, export_protection_list_markdown
from app.exporters.report_gen import export_report_docx, export_report_markdown
from app.review.service import batch_update_fields, query_fields, update_table_review
from app.rules.loader import load_builtin, load_project, save_project
from app.store.pack_merge import apply_dcpack_merge, export_system_dcpack, preview_dcpack_merge
from app.store.project_manager import ProjectManager


DDL_SYS_A = """
CREATE TABLE crm.cust_base (
    cust_id BIGINT PRIMARY KEY COMMENT '客户编号',
    cust_name VARCHAR(64) COMMENT '客户姓名',
    id_card_no VARCHAR(32) COMMENT '身份证号',
    mobile VARCHAR(20) COMMENT '手机号',
    email VARCHAR(64) COMMENT '电子邮箱'
) COMMENT '客户主表';
"""

DDL_SYS_B = """
CREATE TABLE bill.payment_record (
    pay_id BIGINT PRIMARY KEY COMMENT '支付流水号',
    cust_id BIGINT COMMENT '客户编号',
    bank_card_no VARCHAR(32) COMMENT '银行卡号',
    pay_amount DECIMAL(12,2) COMMENT '支付金额',
    pay_time DATETIME COMMENT '支付时间'
) COMMENT '账务支付流水表';
"""


def _init_project(pm: ProjectManager, project_id: str, name: str, pack_id: str = "gb_43697_general"):
    proj = pm.create_project(project_id, name, customer_name="省交通运输厅", industry=pack_id)
    pack = load_builtin(pack_id)
    save_project(proj, pack, actor="architect", revision=None, reason="init")
    rule_pack, _ = load_project(proj)
    assert rule_pack is not None
    return proj, rule_pack


def test_dcpack_multi_system_merge_conflict_protection_and_rule_mismatch(tmp_path: Path) -> None:
    pm = ProjectManager(tmp_path / "projects")
    sub_a, pack_a = _init_project(pm, "sub-a", "分采项目A")
    sub_b, pack_b = _init_project(pm, "sub-b", "分采项目B")
    main_proj, main_pack = _init_project(pm, "main-proj", "主汇总项目")

    # Populate Sub-project A (CRM)
    sys_a = sub_a.repositories.create(
        "systems",
        {"name": "客户关系系统", "business_line": "客运服务", "mlps_level": "三级", "owner_dept": "信息中心"},
    )
    reconcile_collection(sub_a, sys_a["id"], parse_ddl(DDL_SYS_A, dialect="mysql", filename="crm.sql"), actor="tester")
    run_pipeline(sub_a, pack_a, PipelineConfig(llm=LLMConfig(mode="rules_only")))
    id_f = query_fields(sub_a, search="id_card_no")["items"][0]
    batch_update_fields(
        sub_a,
        field_uids=[id_f["field_uid"]],
        action="update",
        actor="顾问A",
        reason="身份证字段核定重要数据",
        changes={"gb_level": "important", "is_sensitive_pi": True},
        rule_pack=pack_a,
    )

    # Populate Sub-project B (Billing) + unstructured file asset
    sys_b = sub_b.repositories.create(
        "systems",
        {"name": "计费结算系统", "business_line": "财务结算", "mlps_level": "三级", "owner_dept": "财务处"},
    )
    reconcile_collection(sub_b, sys_b["id"], parse_ddl(DDL_SYS_B, dialect="mysql", filename="bill.sql"), actor="tester")
    sub_b.repositories.create(
        "assets_tables",
        {
            "system_id": sys_b["id"],
            "asset_kind": "file",
            "table_name": "/nas/settlement/monthly_archive.zip",
            "asset_desc": "月度结算归档压缩包",
        },
    )
    run_pipeline(sub_b, pack_b, PipelineConfig(llm=LLMConfig(mode="rules_only")))
    bank_f = query_fields(sub_b, search="bank_card_no")["items"][0]
    batch_update_fields(
        sub_b,
        field_uids=[bank_f["field_uid"]],
        action="confirm",
        actor="顾问B",
        reason="账务卡号确认",
        rule_pack=pack_b,
    )

    # Export both .dcpack.zip packages
    fname_a, zip_a = export_system_dcpack(sub_a, sys_a["id"], actor="顾问A")
    fname_b, zip_b = export_system_dcpack(sub_b, sys_b["id"], actor="顾问B")
    assert fname_a.endswith(".dcpack.zip") and fname_b.endswith(".dcpack.zip")
    with ZipFile(io.BytesIO(zip_a)) as zf:
        names = set(zf.namelist())
        assert {"manifest.json", "system.json", "assets_tables.json", "assets_fields.json", "rule_pack.yaml", "journal.jsonl"} <= names
        manifest_a = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest_a["counts"]["fields"] == 5

    # Preview & merge both into main_proj
    prev_a = preview_dcpack_merge(main_proj, zip_a, filename=fname_a)
    assert prev_a["rule_pack_match"] is True
    assert prev_a["summary"]["fields_add"] == 5
    assert prev_a["summary"]["conflicts"] == 0

    res_a = apply_dcpack_merge(main_proj, zip_a, actor="总控专家", filename=fname_a)
    res_b = apply_dcpack_merge(main_proj, zip_b, actor="总控专家", filename=fname_b)
    assert res_a["conflict_count"] == 0 and res_b["conflict_count"] == 0

    # Zero-loss verification in main_proj
    assert len(main_proj.repositories.list("systems")) == 2
    assert len(main_proj.repositories.list("assets_tables")) == 3  # 2 relational + 1 file
    assert len(main_proj.repositories.list("assets_fields")) == 10
    assert len(main_proj.repositories.list("important_data_candidates")) >= 1

    # --- Conflict protection on human-locked local field ---
    # Local expert locks & edits cust_name in main_proj
    local_name_f = query_fields(main_proj, search="cust_name")["items"][0]
    valid_codes = [n.code for n in main_pack.taxonomy]
    batch_update_fields(
        main_proj,
        field_uids=[local_name_f["field_uid"]],
        action="update",
        actor="总控专家",
        reason="主项目人工锁定结论",
        changes={"cat_code": valid_codes[0], "gb_level": "important"},
        rule_pack=main_pack,
    )
    # Sub-project A changes cust_name differently and re-exports
    sub_name_f = query_fields(sub_a, search="cust_name")["items"][0]
    batch_update_fields(
        sub_a,
        field_uids=[sub_name_f["field_uid"]],
        action="update",
        actor="顾问A",
        reason="分包不同结论",
        changes={"cat_code": valid_codes[-1], "gb_level": "general"},
        rule_pack=pack_a,
    )
    _, zip_a2 = export_system_dcpack(sub_a, sys_a["id"], actor="顾问A")

    prev_conflict = preview_dcpack_merge(main_proj, zip_a2, filename="crm_v2.dcpack.zip")
    assert prev_conflict["summary"]["conflicts"] >= 1
    assert any(c["uid"] == local_name_f["field_uid"] for c in prev_conflict["conflicts"])

    # Default merge keeps locked local record intact!
    apply_dcpack_merge(main_proj, zip_a2, actor="总控专家", filename="crm_v2.dcpack.zip")
    after_keep = main_proj.repositories.get("assets_fields", local_name_f["field_uid"])
    assert after_keep["cat_code"] == valid_codes[0]
    assert after_keep["gb_level"] == "important"

    # Explicit take_incoming applies incoming change
    apply_dcpack_merge(
        main_proj,
        zip_a2,
        actor="总控专家",
        filename="crm_v2_override.dcpack.zip",
        conflict_resolutions={local_name_f["field_uid"]: "take_incoming"},
    )
    after_take = main_proj.repositories.get("assets_fields", local_name_f["field_uid"])
    assert after_take["cat_code"] == valid_codes[-1]
    assert after_take["gb_level"] == "general"

    # --- Rule-pack SHA-256 mismatch handling ---
    # Switch main_proj to telecom rule pack so SHA-256 and taxonomy codes differ
    _, current_rev = load_project(main_proj)
    telecom_pack = load_builtin("telecom_ydt3813")
    save_project(main_proj, telecom_pack, actor="总控专家", revision=current_rev, reason="switch")

    prev_mismatch = preview_dcpack_merge(main_proj, zip_b, filename="bill_mismatch.dcpack.zip")
    assert prev_mismatch["rule_pack_match"] is False
    assert "only_in_incoming_cats" in prev_mismatch["rule_pack_diff"]

    with pytest.raises(ValueError, match="规则包哈希与主项目不一致"):
        apply_dcpack_merge(main_proj, zip_b, actor="总控专家", rule_strategy="exact")

    res_keep = apply_dcpack_merge(main_proj, zip_b, actor="总控专家", rule_strategy="keep_pending")
    assert res_keep["rule_strategy"] == "keep_pending"

    res_remap = apply_dcpack_merge(main_proj, zip_b, actor="总控专家", rule_strategy="remap")
    assert res_remap["rule_strategy"] == "remap"


def test_four_deliverables_custom_template_and_100pct_reconciliation(tmp_path: Path) -> None:
    pm = ProjectManager(tmp_path / "projects")
    proj, rule_pack = _init_project(pm, "deliv-reconcile", "交付物勾稽验证项目", pack_id="telecom_ydt3813")

    sys1 = proj.repositories.create(
        "systems",
        {
            "name": "BOSS核心账务系统",
            "business_line": "核心计费",
            "mlps_level": "三级",
            "owner_dept": "IT运营中心",
            "default_mgmt_attrs_json": {
                "storage_mode": "分布式数据库",
                "data_source_desc": "业务受理实时写入",
                "access_policy": "RBAC最小权限",
                "backup_policy": "两地三中心每日全备",
                "data_owner": "政企客户部",
                "data_user": "计费中心",
                "data_manager": "IT运营中心",
            },
        },
    )
    sys2 = proj.repositories.create(
        "systems",
        {"name": "客户门户系统", "business_line": "客户服务", "mlps_level": "二级", "owner_dept": "数字渠道部"},
    )
    reconcile_collection(proj, sys1["id"], parse_ddl(DDL_SYS_A, dialect="mysql", filename="boss.sql"), actor="tester")
    reconcile_collection(proj, sys2["id"], parse_ddl(DDL_SYS_B, dialect="mysql", filename="portal.sql"), actor="tester")
    unstruct = proj.repositories.create(
        "assets_tables",
        {
            "system_id": sys1["id"],
            "asset_kind": "derived",
            "table_name": "boss_monthly_portrait",
            "asset_desc": "月度客户画像衍生集",
        },
    )
    run_pipeline(proj, rule_pack, PipelineConfig(llm=LLMConfig(mode="rules_only")))

    # Confirm one field as important and derived asset as core
    id_field = query_fields(proj, search="id_card_no")["items"][0]
    batch_update_fields(
        proj,
        field_uids=[id_field["field_uid"]],
        action="update",
        actor="复核专家",
        reason="百万级客户证件汇聚",
        changes={"gb_level": "important", "is_sensitive_pi": True},
        rule_pack=rule_pack,
    )
    update_table_review(
        proj,
        unstruct["table_uid"],
        actor="复核专家",
        reason="全量用户画像衍生集",
        changes={
            "cat_code": rule_pack.taxonomy[0].code,
            "is_derived": True,
            "derived_type": "tagged",
            "override_gb_level": "core",
        },
        rule_pack=rule_pack,
    )

    ctx = build_delivery_context(proj, rule_pack)
    assert ctx.stats["system_count"] == 2
    assert ctx.stats["active_tables_total"] == 3
    assert ctx.stats["active_fields"] == 10
    assert ctx.stats["confirmed_core"] == 1
    assert ctx.stats["confirmed_important"] >= 1

    # 1a. Inventory Excel — telecom_18 (verify 3 sheets & auto-prefilled security_measures)
    fn_tel, bytes_tel = export_inventory_excel(proj, rule_pack, template_id="telecom_18")
    wb_tel = openpyxl.load_workbook(io.BytesIO(bytes_tel))
    assert wb_tel.sheetnames == ["汇总统计", "表与数据集级清单", "字段级明细清单"]
    ws_tel_sum = wb_tel["汇总统计"]
    ws_tel_tbl = wb_tel["表与数据集级清单"]
    ws_tel_fld = wb_tel["字段级明细清单"]
    assert ws_tel_tbl.max_row - 1 == ctx.stats["active_tables_total"]
    assert ws_tel_fld.max_row - 1 == ctx.stats["active_fields"]
    # Verify security measures auto-prefilled from rule pack protection_controls
    fld_headers = [ws_tel_fld.cell(1, c).value for c in range(1, ws_tel_fld.max_column + 1)]
    sec_col = fld_headers.index("数据安全措施") + 1
    assert any(ws_tel_fld.cell(r, sec_col).value for r in range(2, ws_tel_fld.max_row + 1))

    # 1b. Inventory Excel — general_gov_23
    fn_gov, bytes_gov = export_inventory_excel(proj, rule_pack, template_id="general_gov_23")
    wb_gov = openpyxl.load_workbook(io.BytesIO(bytes_gov))
    assert wb_gov.sheetnames == ["汇总统计", "表与数据集级清单", "字段级明细清单"]
    assert wb_gov["字段级明细清单"].max_column == 24  # 23 cols + 国标映射级别
    assert wb_gov["字段级明细清单"].max_row - 1 == ctx.stats["active_fields"]

    # 1c. Project-local custom YAML + custom XLSX master (one-way delivery template)
    tpl_dir = proj.path / "templates"
    tpl_dir.mkdir(exist_ok=True)
    custom_spec = {
        "template_id": "custom_client_lite",
        "name": "客户定制简版清单",
        "description": "项目专属单向交付模板",
        "start_row": 3,
        "table_columns": [
            {"header": "系统", "expr": "system_name"},
            {"header": "资产表", "expr": "table_name"},
            {"header": "级别", "expr": "effective_gb_level_label"},
        ],
        "field_columns": [
            {"header": "系统", "expr": "system_name"},
            {"header": "位置", "expr": "field_storage_location"},
            {"header": "分类编码", "expr": "cat_code"},
            {"header": "级别", "expr": "gb_level_label"},
        ],
    }
    (tpl_dir / "custom_client_lite.yaml").write_text(
        yaml.safe_dump(custom_spec, allow_unicode=True), encoding="utf-8"
    )
    master_wb = openpyxl.Workbook()
    master_wb.active.title = "汇总统计"
    t_sh = master_wb.create_sheet("表与数据集级清单")
    t_sh.append(["客户表头说明行（自定义母版保留）"])
    t_sh.append(["系统", "资产表", "级别"])
    f_sh = master_wb.create_sheet("字段级明细清单")
    f_sh.append(["客户表头说明行（自定义母版保留）"])
    f_sh.append(["系统", "位置", "分类编码", "级别"])
    master_wb.save(tpl_dir / "custom_client_lite.xlsx")

    tpl_ids = [t["template_id"] for t in list_inventory_templates(proj)]
    assert {"telecom_18", "general_gov_23", "custom_client_lite"} <= set(tpl_ids)
    _, bytes_custom = export_inventory_excel(proj, rule_pack, template_id="custom_client_lite")
    wb_custom = openpyxl.load_workbook(io.BytesIO(bytes_custom))
    assert wb_custom["字段级明细清单"].cell(1, 1).value == "客户表头说明行（自定义母版保留）"
    assert wb_custom["字段级明细清单"].max_row - 2 == ctx.stats["active_fields"]

    # 2. Important Data Catalog Excel
    _, bytes_imp = export_important_catalog_excel(proj, rule_pack)
    wb_imp = openpyxl.load_workbook(io.BytesIO(bytes_imp))
    assert wb_imp.sheetnames == ["重要和核心数据目录", "目录汇总统计"]
    ws_imp_sum = wb_imp["目录汇总统计"]
    imp_metrics = {ws_imp_sum.cell(r, 1).value: ws_imp_sum.cell(r, 2).value for r in range(2, ws_imp_sum.max_row + 1)}
    assert imp_metrics["已确认核心数据"] == ctx.stats["confirmed_core"]
    assert imp_metrics["已确认重要数据"] == ctx.stats["confirmed_important"]
    assert wb_imp["重要和核心数据目录"].max_row - 1 == ctx.stats["confirmed_core"] + ctx.stats["confirmed_important"]

    # 3. Protection List (Excel + Markdown)
    _, bytes_prot = export_protection_list_excel(proj, rule_pack)
    wb_prot = openpyxl.load_workbook(io.BytesIO(bytes_prot))
    ws_prot = wb_prot["分级保护措施建议清单"]
    assert ws_prot.max_row >= 2
    _, md_prot = export_protection_list_markdown(proj, rule_pack)
    assert "分级保护措施建议清单" in md_prot

    # 4. Draft Report (Markdown & Word .docx — full project + single system)
    _, md_full = export_report_markdown(proj, rule_pack)
    assert "[待人工补充：" in md_full
    assert f"共 {ctx.stats['system_count']} 个系统" in md_full
    assert f"有效字段 **{ctx.stats['active_fields']}** 个" in md_full
    assert "10. 附件索引" in md_full

    _, md_single = export_report_markdown(proj, rule_pack, system_id=sys1["id"])
    assert sys1["name"] in md_single
    assert "共 1 个系统" in md_single

    _, docx_bytes = export_report_docx(proj, rule_pack)
    doc = Document(io.BytesIO(docx_bytes))
    all_para_text = "\n".join(p.text for p in doc.paragraphs)
    assert "[待人工补充：" in all_para_text
    assert "10 附件索引" in all_para_text

    # --- 100% Numeric Reconciliation Across ALL 4 Deliverables ---
    inv_sum_map = {ws_tel_sum.cell(r, 1).value: ws_tel_sum.cell(r, 2).value for r in range(5, 13)}
    assert inv_sum_map["纳入业务系统数"] == ctx.stats["system_count"]
    assert inv_sum_map["有效字段总数"] == ctx.stats["active_fields"]
    assert inv_sum_map["已确认核心/重要数据条目"] == imp_metrics["本次目录导出条目数"]

    # Check GB distribution table inside .docx matches Inventory Excel Sheet 1 identically
    gb_excel = {}
    for r in range(1, ws_tel_sum.max_row + 1):
        label = ws_tel_sum.cell(r, 1).value
        if label in ("核心数据", "重要数据", "一般数据", "未定级/待复核"):
            gb_excel[label] = (int(ws_tel_sum.cell(r, 2).value), int(ws_tel_sum.cell(r, 3).value))
    gb_docx = {}
    for tbl in doc.tables:
        if tbl.rows and tbl.rows[0].cells[0].text.strip() == "国标级别":
            for row in tbl.rows[1:]:
                gb_docx[row.cells[0].text.strip()] = (int(row.cells[1].text.strip()), int(row.cells[2].text.strip()))
    assert gb_docx == gb_excel
    assert sum(v[0] for v in gb_docx.values()) == ctx.stats["active_tables_total"]
    assert sum(v[1] for v in gb_docx.values()) == ctx.stats["active_fields"]


def test_10000_field_8_system_stress_latency_and_http_apis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """M4 Gate: 8 systems x 1,250 fields = 10,000 fields -> filter & batch confirm must stay <300ms."""
    pm = ProjectManager(tmp_path / "projects")
    proj, rule_pack = _init_project(pm, "stress-10k", "万级字段压测项目", pack_id="gb_43697_general")
    cats = rule_pack.taxonomy
    levels = rule_pack.grading_framework.industry_levels
    gb_map = rule_pack.grading_framework.gb_mapping

    sys_ids: list[str] = []
    first_500_uids: list[str] = []

    with proj.database.connection() as conn:
        for s_i in range(8):
            sid = str(uuid4())
            sys_ids.append(sid)
            conn.execute(
                "INSERT INTO systems (id, name, business_line, mlps_level, owner_dept) VALUES (?, ?, ?, ?, ?)",
                (sid, f"业务系统_{s_i + 1:02d}", "核心业务线", "三级", "信息中心"),
            )
            tbl_rows = []
            fld_rows = []
            for t_i in range(10):  # 10 tables x 125 fields = 1,250 fields/system -> 10,000 total
                t_uid = str(uuid4())
                tbl_rows.append((t_uid, sid, "table", "biz", f"t_sys{s_i}_entity_{t_i:02d}", f"实体表{t_i}", 50000))
                for f_i in range(125):
                    f_uid = str(uuid4())
                    if len(first_500_uids) < 500:
                        first_500_uids.append(f_uid)
                    cat = cats[(s_i * 7 + t_i * 3 + f_i) % len(cats)]
                    lvl = levels[(t_i + f_i) % len(levels)]
                    gbl = gb_map[lvl.code].gb_level
                    is_pi = 1 if f_i % 5 == 0 else 0
                    is_sens = 1 if f_i % 25 == 0 else 0
                    fld_rows.append((
                        f_uid, t_uid, sid, f"col_{f_i:03d}", f"字段注释_{s_i}_{t_i}_{f_i}", "VARCHAR(64)",
                        cat.l1, cat.l2, cat.l3, cat.l4, cat.code,
                        is_pi, is_sens, 0, lvl.code, gbl, "rule", 0.65 if f_i % 4 == 0 else 0.92, "pending", 0,
                    ))
            conn.executemany(
                "INSERT INTO assets_tables (table_uid, system_id, asset_kind, schema_name, table_name, table_comment, row_count_est) VALUES (?, ?, ?, ?, ?, ?, ?)",
                tbl_rows,
            )
            conn.executemany(
                """
                INSERT INTO assets_fields (
                    field_uid, table_uid, system_id, column_name, column_comment, data_type,
                    cat_l1, cat_l2, cat_l3, cat_l4, cat_code,
                    is_pi, is_sensitive_pi, is_public_data, industry_level, gb_level,
                    judge_source, confidence, review_status, locked_by_human
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                fld_rows,
            )

    # 1. Filtered query across 10,000 fields must complete in < 300ms
    t0 = time.perf_counter()
    q_filtered = query_fields(
        proj,
        system_id=sys_ids[3],
        is_pi=1,
        confidence_max=0.70,
        search="col_0",
        limit=2000,
    )
    filter_ms = (time.perf_counter() - t0) * 1000
    assert q_filtered["facets"]["active_total"] == 10000
    assert q_filtered["total"] > 0
    assert filter_ms < 300.0, f"Filtered query took {filter_ms:.1f}ms (budget <300ms)"

    # 2. Batch confirm 500 fields across multiple tables must complete in < 300ms
    t1 = time.perf_counter()
    batch_res = batch_update_fields(
        proj,
        field_uids=first_500_uids,
        action="confirm",
        actor="压测复核员",
        reason="批量抽检确认",
        rule_pack=rule_pack,
    )
    batch_ms = (time.perf_counter() - t1) * 1000
    assert batch_res["updated_count"] == 500
    assert batch_ms < 300.0, f"Batch confirm 500 fields took {batch_ms:.1f}ms (budget <300ms)"

    # 3. Verify M4 HTTP merge & export routes work cleanly on FastAPI app
    monkeypatch.setattr(
        main,
        "config",
        AppConfig(
            projects_dir=tmp_path / "projects",
            static_dir=main.config.static_dir,
            drivers_dir=main.config.drivers_dir,
        ),
    )
    with TestClient(main.app) as client:
        r_tpl = client.get(f"/api/projects/{proj.project_id}/exports/templates")
        assert r_tpl.status_code == 200 and len(r_tpl.json()) >= 2

        r_prev = client.get(f"/api/projects/{proj.project_id}/exports/report-preview?system_id={sys_ids[0]}")
        assert r_prev.status_code == 200
        assert r_prev.json()["stats"]["active_fields"] == 1250

        r_prot = client.get(f"/api/projects/{proj.project_id}/exports/protection-list?fmt=md&system_id={sys_ids[0]}")
        assert r_prot.status_code == 200 and "分级保护措施建议清单" in r_prot.text

        r_pack = client.get(f"/api/projects/{proj.project_id}/merge/export/{sys_ids[0]}")
        assert r_pack.status_code == 200 and r_pack.headers["content-type"] == "application/zip"

        r_mprev = client.post(
            f"/api/projects/{proj.project_id}/merge/preview?filename=sys0.dcpack.zip",
            content=r_pack.content,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_mprev.status_code == 200 and r_mprev.json()["rule_pack_match"] is True

        opts = quote(json.dumps({"actor": "API汇总员", "rule_strategy": "exact"}, ensure_ascii=False))
        r_mapp = client.post(
            f"/api/projects/{proj.project_id}/merge/apply?filename=sys0.dcpack.zip",
            content=r_pack.content,
            headers={"Content-Type": "application/octet-stream", "X-Merge-Options": opts},
        )
        assert r_mapp.status_code == 200

        r_logs = client.get(f"/api/projects/{proj.project_id}/merge/logs")
        assert r_logs.status_code == 200 and len(r_logs.json()) == 1

        r_hist = client.get(f"/api/projects/{proj.project_id}/exports/history")
        assert r_hist.status_code == 200 and len(r_hist.json()) >= 1
