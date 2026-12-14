"""M4 tests for review queries, batch ops, table overrides, 10% QA, consistency & Excel round-trip."""

from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import quote

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app import main
from app.collectors.ddl_parser import parse_ddl
from app.collectors.reconciler import reconcile_collection
from app.config import AppConfig
from app.engine.llm_adapter import LLMConfig
from app.engine.pipeline import PipelineConfig, run_pipeline
from app.review.excel_roundtrip import (
    SHEET_ENUMS,
    SHEET_FIELDS,
    SHEET_TABLES,
    apply_confirmation_diff,
    export_confirmation_excel,
    preview_confirmation_diff,
)
from app.review.service import (
    batch_update_fields,
    get_qa_sample_queue,
    query_fields,
    run_consistency_check,
    update_table_review,
)
from app.rules.loader import load_builtin, load_project, save_project
from app.store.project_manager import ProjectManager


SAMPLE_DDL = """
CREATE TABLE app.customer_profile (
    id BIGINT PRIMARY KEY COMMENT '主键ID',
    full_name VARCHAR(64) COMMENT '客户姓名',
    id_card_no VARCHAR(32) COMMENT '身份证号码',
    mobile_phone VARCHAR(20) COMMENT '手机号码',
    email VARCHAR(64) COMMENT '电子邮箱',
    home_address VARCHAR(255) COMMENT '家庭住址',
    bank_card_no VARCHAR(32) COMMENT '银行卡号',
    credit_score INT COMMENT '信用评分',
    vip_level VARCHAR(16) COMMENT '会员等级',
    created_at DATETIME COMMENT '创建时间'
) COMMENT '客户基础信息表';

CREATE TABLE app.order_ledger (
    order_id BIGINT PRIMARY KEY COMMENT '订单号',
    customer_id BIGINT COMMENT '客户编号',
    amount DECIMAL(12,2) COMMENT '订单交易金额',
    pay_channel VARCHAR(32) COMMENT '支付渠道',
    status VARCHAR(16) COMMENT '订单状态',
    remark VARCHAR(255) COMMENT '订单备注',
    updated_at DATETIME COMMENT '更新时间'
) COMMENT '交易订单流水表';
"""


def _seed_project(tmp_path: Path):
    pm = ProjectManager(tmp_path / "projects")
    proj = pm.create_project("m4-review", "M4 复核测试项目", customer_name="测试客户有限公司", industry="gb_43697_general")
    pack = load_builtin("gb_43697_general")
    save_project(proj, pack, actor="tester", revision=None, reason="init")
    sys_row = proj.repositories.create(
        "systems",
        {
            "name": "客户关系系统",
            "business_line": "核心业务",
            "mlps_level": "三级",
            "owner_dept": "信息科技部",
            "default_mgmt_attrs_json": {
                "storage_mode": "关系型数据库",
                "backup_policy": "每日增量每周全量",
                "data_owner": "客户运营部",
            },
        },
    )
    parsed = parse_ddl(SAMPLE_DDL, dialect="mysql", filename="crm.sql")
    reconcile_collection(proj, sys_row["id"], parsed, actor="tester")
    # Add one fieldless unstructured asset to verify table-sheet round-trip too
    proj.repositories.create(
        "assets_tables",
        {
            "system_id": sys_row["id"],
            "asset_kind": "api",
            "table_name": "POST /api/v1/customer/export",
            "asset_desc": "客户数据批量导出接口",
        },
    )
    rule_pack, _ = load_project(proj)
    assert rule_pack is not None
    run_pipeline(proj, rule_pack, PipelineConfig(llm=LLMConfig(mode="rules_only")))
    return pm, proj, sys_row, rule_pack


def test_review_query_batch_table_qa_and_consistency(tmp_path: Path) -> None:
    _, proj, sys_row, rule_pack = _seed_project(tmp_path)

    # 1. Multi-dimensional query
    all_res = query_fields(proj, system_id=sys_row["id"])
    assert all_res["total"] == 17
    assert all_res["facets"]["active_total"] == 17

    pi_res = query_fields(proj, is_pi=1)
    assert pi_res["total"] >= 4
    search_res = query_fields(proj, search="身份证")
    assert search_res["total"] == 1
    id_field = search_res["items"][0]
    assert id_field["column_name"] == "id_card_no"

    # 2. Batch confirm & flag
    other_uids = [it["field_uid"] for it in all_res["items"] if it["field_uid"] != id_field["field_uid"]][:4]
    confirm_out = batch_update_fields(
        proj, field_uids=other_uids[:2], action="confirm", actor="张工", reason="规则命中准确", rule_pack=rule_pack
    )
    assert confirm_out["updated_count"] == 2
    flag_out = batch_update_fields(
        proj, field_uids=other_uids[2:4], action="flag", actor="张工", reason="待业务核实", rule_pack=rule_pack
    )
    assert flag_out["updated_count"] == 2

    # 3. Batch update to important -> bidirectional sync to important_data_candidates + parent table aggregation
    valid_cat = rule_pack.taxonomy[0].code
    upd_out = batch_update_fields(
        proj,
        field_uids=[id_field["field_uid"]],
        action="update",
        actor="李专家",
        reason="大规模身份证归集升级为重要数据",
        changes={"cat_code": valid_cat, "gb_level": "important", "is_sensitive_pi": True},
        rule_pack=rule_pack,
    )
    assert upd_out["updated_count"] == 1
    assert upd_out["synced_candidates"] == 1

    refreshed = proj.repositories.get("assets_fields", id_field["field_uid"])
    assert refreshed is not None
    assert refreshed["locked_by_human"] == 1
    assert refreshed["gb_level"] == "important"
    assert refreshed["is_pi"] == 1 and refreshed["is_sensitive_pi"] == 1

    cands = proj.repositories.list("important_data_candidates")
    assert any(
        id_field["field_uid"] in c["ref_uids"] and c["conclusion"] == "confirmed_important"
        for c in cands
    )

    # Reject unknown cat_code
    with pytest.raises(ValueError, match="分类编码"):
        batch_update_fields(
            proj,
            field_uids=[id_field["field_uid"]],
            action="update",
            actor="李专家",
            changes={"cat_code": "NO_SUCH_CODE"},
            rule_pack=rule_pack,
        )

    # 4. Table & derived-data review override
    tables = proj.repositories.list("assets_tables", filters={"system_id": sys_row["id"]})
    api_tbl = next(t for t in tables if t["asset_kind"] == "api")
    tbl_res = update_table_review(
        proj,
        api_tbl["table_uid"],
        actor="李专家",
        reason="对外导出接口含核心汇聚视图",
        changes={
            "cat_code": valid_cat,
            "is_derived": True,
            "derived_type": "fused",
            "override_gb_level": "core",
            "mgmt_attrs_json": {"access_policy": "强双因素审批"},
        },
        rule_pack=rule_pack,
    )
    assert tbl_res["table"]["override_gb_level"] == "core"
    assert tbl_res["table"]["derived_type"] == "fused"
    assert tbl_res["table"]["mgmt_attrs_json"]["access_policy"] == "强双因素审批"
    assert tbl_res["candidate_id"] is not None

    # 5. Deterministic 10% QA sample queue
    qa1 = get_qa_sample_queue(proj, ratio=0.10, seed=42)
    qa2 = get_qa_sample_queue(proj, ratio=0.10, seed=42)
    assert qa1["total_active_fields"] == 17
    assert qa1["sample_size"] == 2  # round(17 * 0.10) == 2
    assert [i["field_uid"] for i in qa1["items"]] == [i["field_uid"] for i in qa2["items"]]

    # 6. Consistency check catches missing cat_code & catalog mismatch, then passes when clean
    # Intentionally break one field's cat_code & create a floor violation
    target_uid = other_uids[0]
    min_level_code = rule_pack.grading_framework.industry_levels[0].code
    proj.repositories.update(
        "assets_fields",
        target_uid,
        {"cat_code": None, "industry_level": min_level_code, "gb_level": "important", "is_sensitive_pi": 1},
    )
    check = run_consistency_check(proj, rule_pack)
    by_key = {c["key"]: c for c in check["checks"]}
    assert by_key["missing_cat_code"]["count"] >= 1
    assert by_key["catalog_consistency"]["status"] == "fail"
    assert by_key["floor_violations"]["status"] == "fail"
    assert check["overall"] == "fail"


def test_confirmation_excel_roundtrip_normal_deleted_uids_and_appended_rows(tmp_path: Path) -> None:
    _, proj, sys_row, rule_pack = _seed_project(tmp_path)
    valid_codes = [n.code for n in rule_pack.taxonomy]
    valid_levels = [l.code for l in rule_pack.grading_framework.industry_levels]

    # 1. Export fixed 2-sheet confirmation Excel
    raw_xlsx = export_confirmation_excel(proj, rule_pack, system_id=sys_row["id"])
    wb = openpyxl.load_workbook(io.BytesIO(raw_xlsx))
    assert SHEET_TABLES in wb.sheetnames
    assert SHEET_FIELDS in wb.sheetnames
    assert SHEET_ENUMS in wb.sheetnames
    assert wb[SHEET_ENUMS].sheet_state == "hidden"
    assert wb[SHEET_TABLES].column_dimensions["A"].hidden is True
    assert wb[SHEET_FIELDS].column_dimensions["A"].hidden is True
    assert wb[SHEET_FIELDS].column_dimensions["B"].hidden is True
    assert len(wb[SHEET_FIELDS].data_validations.dataValidation) >= 5

    # Unmodified workbook produces zero diffs
    clean_preview = preview_confirmation_diff(proj, rule_pack, raw_xlsx)
    assert clean_preview["summary"]["modified"] == 0
    assert clean_preview["summary"]["added"] == 0
    assert clean_preview["summary"]["excluded"] == 0
    assert clean_preview["summary"]["conflicts"] == 0

    # --- Case A: Normal edit + soft exclude + invalid enum conflict ---
    ws_fld = wb[SHEET_FIELDS]
    headers = [ws_fld.cell(1, c).value for c in range(1, ws_fld.max_column + 1)]
    col_idx = {h: i + 1 for i, h in enumerate(headers)}

    # Row 2: edit cat_code + remarks
    row2_uid = ws_fld.cell(2, col_idx["field_uid"]).value
    ws_fld.cell(2, col_idx["分类编码"]).value = valid_codes[0]
    ws_fld.cell(2, col_idx["备注"]).value = "业务方确认修改"
    # Row 3: soft exclude
    row3_uid = ws_fld.cell(3, col_idx["field_uid"]).value
    ws_fld.cell(3, col_idx["是否排除/剔除"]).value = "是"
    ws_fld.cell(3, col_idx["排除原因"]).value = "废弃冗余列"
    # Row 4: corrupt classification code -> must be caught as conflict, not applied
    ws_fld.cell(4, col_idx["分类编码"]).value = "BAD_CODE_999"

    buf_a = io.BytesIO()
    wb.save(buf_a)
    bytes_a = buf_a.getvalue()

    prev_a = preview_confirmation_diff(proj, rule_pack, bytes_a, filename="case_a.xlsx")
    assert prev_a["summary"]["modified"] == 1
    assert prev_a["summary"]["excluded"] == 1
    assert prev_a["summary"]["conflicts"] == 1
    assert "BAD_CODE_999" in prev_a["conflicts"][0]["error"]

    applied_a = apply_confirmation_diff(proj, rule_pack, bytes_a, actor="王业务", filename="case_a.xlsx")
    assert applied_a["updated_count"] == 2
    assert applied_a["conflict_count"] == 1

    f2 = proj.repositories.get("assets_fields", row2_uid)
    assert f2["cat_code"] == valid_codes[0]
    assert f2["remarks"] == "业务方确认修改"
    assert f2["locked_by_human"] == 1
    assert f2["judge_source"] == "excel_import"
    f3 = proj.repositories.get("assets_fields", row3_uid)
    assert f3["excluded"] == 1
    assert f3["exclude_reason"] == "废弃冗余列"

    # --- Case B: Business deletes hidden UID columns + edits row + appends new table & field rows ---
    fresh_xlsx = export_confirmation_excel(proj, rule_pack, system_id=sys_row["id"])
    wb_b = openpyxl.load_workbook(io.BytesIO(fresh_xlsx))
    ws_t = wb_b[SHEET_TABLES]
    ws_f = wb_b[SHEET_FIELDS]

    # Delete hidden UID columns!
    ws_t.delete_cols(1, 1)  # delete table_uid
    ws_f.delete_cols(1, 2)  # delete field_uid & table_uid

    t_headers = [ws_t.cell(1, c).value for c in range(1, ws_t.max_column + 1)]
    f_headers = [ws_f.cell(1, c).value for c in range(1, ws_f.max_column + 1)]
    assert "table_uid" not in t_headers
    assert "field_uid" not in f_headers and "table_uid" not in f_headers

    t_idx = {h: i + 1 for i, h in enumerate(t_headers)}
    f_idx = {h: i + 1 for i, h in enumerate(f_headers)}

    # Modify an existing field without UID (find mobile_phone)
    target_row = None
    for r in range(2, ws_f.max_row + 1):
        if ws_f.cell(r, f_idx["字段名"]).value == "mobile_phone":
            target_row = r
            break
    assert target_row is not None
    ws_f.cell(target_row, f_idx["行业级别"]).value = valid_levels[-1]
    ws_f.cell(target_row, f_idx["国标级别"]).value = "重要数据"
    ws_f.cell(target_row, f_idx["备注"]).value = "无UID复合键匹配成功"

    # Append a brand-new table row at bottom of Sheet 1
    new_t_row = [None] * len(t_headers)
    new_t_row[t_idx["所属系统"] - 1] = sys_row["name"]
    new_t_row[t_idx["库名/Schema"] - 1] = "app"
    new_t_row[t_idx["表名/资产名称"] - 1] = "manual_vip_report"
    new_t_row[t_idx["资产类型"] - 1] = "derived"
    new_t_row[t_idx["表注释/业务描述"] - 1] = "手工补录VIP月报"
    new_t_row[t_idx["表级分类编码"] - 1] = valid_codes[0]
    new_t_row[t_idx["是否衍生数据"] - 1] = "是"
    new_t_row[t_idx["衍生类型"] - 1] = "stat"
    ws_t.append(new_t_row)

    # Append a brand-new field row at bottom of Sheet 2 attached to existing table order_ledger
    new_f_row = [None] * len(f_headers)
    new_f_row[f_idx["所属系统"] - 1] = sys_row["name"]
    new_f_row[f_idx["库名/Schema"] - 1] = "app"
    new_f_row[f_idx["表名"] - 1] = "order_ledger"
    new_f_row[f_idx["字段名"] - 1] = "invoice_tax_no"
    new_f_row[f_idx["字段类型"] - 1] = "VARCHAR(32)"
    new_f_row[f_idx["字段注释"] - 1] = "开票税号（线下补录）"
    new_f_row[f_idx["分类编码"] - 1] = valid_codes[0]
    new_f_row[f_idx["行业级别"] - 1] = valid_levels[0]
    new_f_row[f_idx["国标级别"] - 1] = "一般数据"
    ws_f.append(new_f_row)

    buf_b = io.BytesIO()
    wb_b.save(buf_b)
    bytes_b = buf_b.getvalue()

    prev_b = preview_confirmation_diff(proj, rule_pack, bytes_b, filename="deleted_uid.xlsx")
    assert prev_b["summary"]["conflicts"] == 0
    assert prev_b["summary"]["fallback_composite_matches"] == 1
    assert prev_b["summary"]["modified"] == 1
    assert prev_b["summary"]["added"] == 2

    applied_b = apply_confirmation_diff(proj, rule_pack, bytes_b, actor="陈审核", filename="deleted_uid.xlsx")
    assert applied_b["updated_count"] == 1
    assert applied_b["added_count"] == 2

    # Verify fallback-matched field updated & locked + synced important candidate
    mp_res = query_fields(proj, search="mobile_phone")
    assert mp_res["items"][0]["gb_level"] == "important"
    assert mp_res["items"][0]["locked_by_human"] == 1
    assert mp_res["items"][0]["remarks"] == "无UID复合键匹配成功"

    # Verify appended manual table & field persisted
    inv_res = query_fields(proj, search="invoice_tax_no")
    assert inv_res["total"] == 1
    assert inv_res["items"][0]["judge_source"] == "manual"
    assert inv_res["items"][0]["locked_by_human"] == 1

    all_tbls = proj.repositories.list("assets_tables", filters={"system_id": sys_row["id"]})
    assert any(t["table_name"] == "manual_vip_report" and t["derived_type"] == "stat" for t in all_tbls)

    logs = proj.repositories.list("import_merge_logs")
    assert len(logs) == 2
    assert all(l["op_type"] == "excel_roundtrip" for l in logs)

    # --- Case C: Reject non-confirmation Excel ---
    bad_wb = openpyxl.Workbook()
    bad_wb.active.title = "自定义清单"
    bad_buf = io.BytesIO()
    bad_wb.save(bad_buf)
    with pytest.raises(ValueError, match="单向导出"):
        preview_confirmation_diff(proj, rule_pack, bad_buf.getvalue())


def test_review_http_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, proj, sys_row, rule_pack = _seed_project(tmp_path)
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
        r = client.get(f"/api/projects/{proj.project_id}/review/fields?system_id={sys_row['id']}")
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 17
        first_uid = body["items"][0]["field_uid"]

        r_batch = client.post(
            f"/api/projects/{proj.project_id}/review/fields/batch",
            json={"field_uids": [first_uid], "action": "confirm", "actor": "API测试员"},
        )
        assert r_batch.status_code == 200
        assert r_batch.json()["updated_count"] == 1

        r_qa = client.get(f"/api/projects/{proj.project_id}/review/qa-sample")
        assert r_qa.status_code == 200 and r_qa.json()["sample_size"] == 2

        r_cons = client.get(f"/api/projects/{proj.project_id}/review/consistency")
        assert r_cons.status_code == 200 and "checks" in r_cons.json()

        r_cands = client.get(f"/api/projects/{proj.project_id}/review/candidates")
        assert r_cands.status_code == 200 and "reference_clues" in r_cands.json()

        # Confirmation Excel download -> preview -> apply via HTTP
        r_dl = client.get(f"/api/projects/{proj.project_id}/review/confirmation-excel")
        assert r_dl.status_code == 200
        assert "filename*=UTF-8''" in r_dl.headers["content-disposition"]

        wb = openpyxl.load_workbook(io.BytesIO(r_dl.content))
        ws = wb[SHEET_FIELDS]
        headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        ws.cell(2, headers.index("备注") + 1).value = "HTTP回导备注"
        out = io.BytesIO()
        wb.save(out)
        payload = out.getvalue()

        r_prev = client.post(
            f"/api/projects/{proj.project_id}/review/confirmation-excel/preview?filename=api.xlsx",
            content=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_prev.status_code == 200
        assert r_prev.json()["summary"]["modified"] == 1

        opts = quote(json.dumps({"actor": "HTTP审核员", "filename": "api.xlsx"}, ensure_ascii=False))
        r_app = client.post(
            f"/api/projects/{proj.project_id}/review/confirmation-excel/apply",
            content=payload,
            headers={"Content-Type": "application/octet-stream", "X-Review-Options": opts},
        )
        assert r_app.status_code == 200
        assert r_app.json()["updated_count"] == 1
