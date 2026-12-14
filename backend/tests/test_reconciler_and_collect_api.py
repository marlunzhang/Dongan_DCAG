from __future__ import annotations

import json
from urllib.parse import quote

from fastapi.testclient import TestClient

from app import main
from app.collectors.base import CollectedField, CollectedTable, CollectionResult
from app.collectors.db_scanner import DbScanConfig
from app.collectors.dict_importer import export_unstructured_template
from app.collectors.reconciler import DICT_ONLY_EXCLUDE_REASON, reconcile_collection, set_asset_exclusion
from app.config import AppConfig
from app.store.project_manager import ProjectManager


def _dict_result() -> CollectionResult:
    return CollectionResult(
        source_type="excel",
        origin="dict",
        display_target="old_dict.xlsx",
        tables=[
            CollectedTable(
                schema_name="app",
                table_name="users",
                table_comment="用户主表（字典）",
                row_count_est=100,
                fields=[
                    CollectedField(column_name="id", data_type="INT(11)", column_comment="主键", is_pk=True),
                    CollectedField(column_name="sfzh", data_type="VARCHAR(18)", column_comment="居民身份证号"),
                    CollectedField(column_name="age", data_type="INT", column_comment="年龄"),
                    CollectedField(column_name="status", data_type="VARCHAR(16)", column_comment="旧状态说明"),
                    CollectedField(column_name="legacy_col", data_type="VARCHAR(32)", column_comment="已废弃列"),
                ],
            ),
            CollectedTable(
                schema_name="app",
                table_name="orders",
                table_comment="订单表",
                fields=[
                    CollectedField(column_name="order_id", data_type="BIGINT", column_comment="订单号", is_pk=True),
                ],
            ),
            CollectedTable(
                schema_name="app",
                table_name="legacy_removed",
                table_comment="历史废弃表",
                fields=[
                    CollectedField(column_name="old_id", data_type="INT", column_comment="旧主键"),
                ],
            ),
        ],
    )


def _db_result() -> CollectionResult:
    return CollectionResult(
        source_type="mysql",
        origin="db",
        display_target="10.x.x.12:3306/app",
        sampling_enabled=True,
        tables=[
            CollectedTable(
                schema_name="app",
                table_name="users",
                table_comment=None,  # DB comment empty -> preserve dict table comment!
                row_count_est=250_000,  # DB row count wins!
                fields=[
                    CollectedField(column_name="id", data_type="INT", column_comment="主键", is_pk=True),
                    CollectedField(
                        column_name="sfzh",
                        data_type="VARCHAR(18)",
                        column_comment=None,  # DB comment empty -> preserve dict Chinese comment!
                        sample_pattern_tags=["cn_id_card:0.98"],
                    ),
                    CollectedField(column_name="age", data_type="BIGINT", column_comment="年龄"),  # type mismatch!
                    CollectedField(column_name="status", data_type="VARCHAR(16)", column_comment="新状态说明"),  # comment mismatch!
                    CollectedField(column_name="wechat_openid", data_type="VARCHAR(64)", column_comment="微信OpenID"),  # db_only!
                ],
            ),
            CollectedTable(
                schema_name="app",
                table_name="orders",
                table_comment="订单表",
                row_count_est=80_000,
                fields=[
                    CollectedField(column_name="order_id", data_type="BIGINT", column_comment="订单号", is_pk=True),
                ],
            ),
            CollectedTable(
                schema_name="app",
                table_name="new_live_table",
                table_comment="实库新增表",
                row_count_est=1200,
                fields=[
                    CollectedField(column_name="trace_id", data_type="VARCHAR(64)", column_comment="链路号"),
                ],
            ),
        ],
    )


def test_field_level_reconciliation_four_states_comments_and_soft_exclusion(tmp_path):
    """M2 Exit Gate #2: all 4 diff states, comment merging, dict_only soft exclusion, and human lock protection."""
    project = ProjectManager(tmp_path / "projects").create_project("rec-01", "对账验收项目")
    repo = project.repositories
    system = repo.create("systems", {"name": "订单与会员系统"})

    # Add an unstructured file asset first — DB reconciliation must NEVER soft-exclude it!
    unstruct = CollectionResult(
        source_type="excel",
        origin="unstructured",
        display_target="files.xlsx",
        tables=[CollectedTable(table_name="客户合同归档目录", asset_kind="file", asset_desc="电子合同PDF")],
    )
    reconcile_collection(project, system["id"], unstruct, actor="张工")

    # Step 1: Import old dictionary
    s1 = reconcile_collection(project, system["id"], _dict_result(), actor="张工")
    assert s1.reconciled is False

    # Step 2: Scan live DB and reconcile
    s2 = reconcile_collection(project, system["id"], _db_result(), actor="张工")
    assert s2.reconciled is True
    assert s2.field_diffs == {"matched": 3, "mismatch": 2, "db_only": 2, "dict_only": 2}
    assert s2.soft_excluded_tables == 1
    assert s2.soft_excluded_fields == 2

    tables = {t["table_name"]: t for t in repo.list("assets_tables", filters={"system_id": system["id"]})}
    assert tables["users"]["dict_diff_status"] == "mismatch"
    assert tables["users"]["table_comment"] == "用户主表（字典）"  # Preserved dict comment when DB empty
    assert tables["users"]["row_count_est"] == 250_000  # Live DB estimate wins
    assert tables["users"]["excluded"] == 0

    assert tables["orders"]["dict_diff_status"] == "matched"
    assert tables["new_live_table"]["dict_diff_status"] == "db_only"
    assert tables["new_live_table"]["excluded"] == 0

    assert tables["legacy_removed"]["dict_diff_status"] == "dict_only"
    assert tables["legacy_removed"]["excluded"] == 1
    assert tables["legacy_removed"]["exclude_reason"] == DICT_ONLY_EXCLUDE_REASON

    # Unstructured file asset untouched!
    assert tables["客户合同归档目录"]["excluded"] == 0
    assert tables["客户合同归档目录"]["dict_diff_status"] is None

    fields_by_col = {
        (repo.get("assets_tables", f["table_uid"])["table_name"], f["column_name"]): f
        for f in repo.list("assets_fields", filters={"system_id": system["id"]})
    }

    # INT(11) vs INT normalized to matched
    assert fields_by_col[("users", "id")]["dict_diff_status"] == "matched"

    # Empty DB comment preserves dict Chinese comment + sample tags kept
    sfzh = fields_by_col[("users", "sfzh")]
    assert sfzh["dict_diff_status"] == "matched"
    assert sfzh["column_comment"] == "居民身份证号"
    assert sfzh["dict_comment"] == "居民身份证号"
    assert sfzh["db_comment"] is None
    assert sfzh["sample_pattern_tags"] == ["cn_id_card:0.98"]

    # Type mismatch: DB BIGINT wins as effective data_type, both snapshots preserved
    age = fields_by_col[("users", "age")]
    assert age["dict_diff_status"] == "mismatch"
    assert age["data_type"] == "BIGINT"
    assert age["dict_data_type"] == "INT"
    assert age["db_data_type"] == "BIGINT"

    # Comment mismatch: DB non-empty comment wins as effective comment, both snapshots preserved
    status = fields_by_col[("users", "status")]
    assert status["dict_diff_status"] == "mismatch"
    assert status["column_comment"] == "新状态说明"
    assert status["dict_comment"] == "旧状态说明"
    assert status["db_comment"] == "新状态说明"

    # db_only field active
    openid = fields_by_col[("users", "wechat_openid")]
    assert openid["dict_diff_status"] == "db_only"
    assert openid["excluded"] == 0

    # dict_only field soft-excluded
    legacy_col = fields_by_col[("users", "legacy_col")]
    assert legacy_col["dict_diff_status"] == "dict_only"
    assert legacy_col["excluded"] == 1

    # Human manually restores legacy_col -> locked_by_human=1 -> survives DB re-scan!
    restored = set_asset_exclusion(
        project,
        entity="assets_fields",
        uid=legacy_col["field_uid"],
        excluded=False,
        reason="该字段在归档库仍需纳入梳理",
        actor="张工",
    )
    assert restored["excluded"] == 0 and restored["locked_by_human"] == 1

    # Re-scan DB again: human restore must NOT be overwritten
    reconcile_collection(project, system["id"], _db_result(), actor="张工")
    after_rescan = repo.get("assets_fields", legacy_col["field_uid"])
    assert after_rescan["excluded"] == 0 and after_rescan["locked_by_human"] == 1


def test_reconciliation_reverse_order_db_first_then_dict(tmp_path):
    project = ProjectManager(tmp_path / "projects").create_project("rec-02", "反向对账项目")
    repo = project.repositories
    system = repo.create("systems", {"name": "先库后字典系统"})

    reconcile_collection(project, system["id"], _db_result(), actor="李工")
    summary = reconcile_collection(project, system["id"], _dict_result(), actor="李工")
    assert summary.reconciled is True
    assert summary.field_diffs == {"matched": 3, "mismatch": 2, "db_only": 2, "dict_only": 2}

    fields = {
        f["column_name"]: f
        for f in repo.list("assets_fields", filters={"system_id": system["id"]})
    }
    assert fields["sfzh"]["column_comment"] == "居民身份证号"
    assert fields["age"]["data_type"] == "BIGINT"  # Live DB type stays authoritative
    assert fields["legacy_col"]["dict_diff_status"] == "dict_only"
    assert fields["legacy_col"]["excluded"] == 1
    assert fields["wechat_openid"]["dict_diff_status"] == "db_only"


def test_collect_api_end_to_end_offline_scan_fallback_and_diffs(tmp_path, monkeypatch):
    projects_root = tmp_path / "projects"
    empty_drivers = tmp_path / "drivers"
    empty_drivers.mkdir()
    monkeypatch.setenv("DCF_PROJECTS_DIR", str(projects_root))
    monkeypatch.setenv("DCF_DRIVERS_DIR", str(empty_drivers))
    monkeypatch.setattr(main, "config", AppConfig.from_environment())

    with TestClient(main.app) as client:
        # Create project & system
        r_proj = client.post("/api/projects", json={"project_id": "m2-e2e", "name": "M2端到端测试"})
        assert r_proj.status_code == 201
        r_sys = client.post(
            "/api/projects/m2-e2e/systems",
            json={"name": "客户系统", "business_line": "零售", "mlps_level": "三级"},
        )
        assert r_sys.status_code == 201
        sys_id = r_sys.json()["id"]

        # Drivers & SQL scripts & template
        assert len(client.get("/api/collect/drivers").json()) == 6
        sql_res = client.post("/api/collect/sql-script", json={"dialect": "dm", "schemas": ["BIZ"]})
        assert sql_res.status_code == 200
        assert "ALL_TAB_COLUMNS" in sql_res.json()["sql"]
        tpl_res = client.get("/api/collect/unstructured-template")
        assert tpl_res.status_code == 200 and len(tpl_res.content) > 1000

        # 1) Upload DDL (as dict) with 1 broken table quarantined
        ddl = (
            "CREATE TABLE t_cust (id INT PRIMARY KEY, sfzh VARCHAR(18) COMMENT '身份证号', old_flag INT);\n"
            "CREATE TABLE t_broken (id INT (( BAD;\n"
        ).encode("utf-8")
        r_ddl = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/ddl?dialect=mysql&origin=dict&filename=cust.sql",
            content=ddl,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_ddl.status_code == 200
        assert len(r_ddl.json()["result"]["issues"]) == 1

        # 2) Upload unstructured template
        r_un = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/unstructured?fmt=xlsx&filename=files.xlsx",
            content=export_unstructured_template(),
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_un.status_code == 200

        # 3) Inspect & import CSV dictionary via X-Collect-Options
        csv_dict = "表名,字段名,类型,注释\nt_cust,sfzh,VARCHAR(18),居民身份证号\nt_cust,old_flag,INT,旧标记\n".encode("utf-8")
        r_ins = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/tabular/inspect?fmt=csv&mode=dict",
            content=csv_dict,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_ins.status_code == 200
        mapping = r_ins.json()["effective_mapping"]
        r_dict = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/dict?fmt=csv&origin=dict&filename=d.csv",
            content=csv_dict,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Collect-Options": quote(json.dumps({"mapping": mapping, "fill_down_table": True})),
            },
        )
        assert r_dict.status_code == 200

        # 4) Upload DBA readonly SQL CSV (as db) -> reconciles against dict!
        dba_csv = (
            "schema_name,table_name,asset_kind,table_comment,row_count_est,column_name,data_type,column_comment,is_pk,nullable\n"
            "prod,t_cust,table,客户表,12000,id,BIGINT,主键,1,0\n"
            "prod,t_cust,table,客户表,12000,sfzh,VARCHAR(18),,0,0\n"
            "prod,t_cust,table,客户表,12000,mobile,VARCHAR(20),手机号,0,1\n"
        ).encode("utf-8")
        r_csv = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/readonly-csv?db_type=mysql&filename=live.csv",
            content=dba_csv,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert r_csv.status_code == 200
        rec = r_csv.json()["reconcile"]
        assert rec["reconciled"] is True
        assert rec["field_diffs"] == {"matched": 1, "mismatch": 1, "db_only": 1, "dict_only": 1}

        # 5) Verify diffs API and manual restore
        diffs = client.get(f"/api/projects/m2-e2e/assets/diffs?system_id={sys_id}").json()
        old_flag = next(i for i in diffs["items"] if i["column_name"] == "old_flag")
        assert old_flag["dict_diff_status"] == "dict_only" and old_flag["excluded"] == 1
        r_restore = client.post(
            "/api/projects/m2-e2e/assets/exclude",
            json={"entity": "assets_fields", "uid": old_flag["field_uid"], "excluded": False, "actor": "张工"},
        )
        assert r_restore.status_code == 200 and r_restore.json()["excluded"] == 0

        # 6) Direct scan safety checks: unconfirmed sampling rejected (422), >500 rows rejected (422)
        r_unconfirmed = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/scan",
            json={
                "db_type": "dm", "host": "10.0.0.1", "database": "DM", "username": "ro", "password": "pw",
                "sampling_enabled": True, "sampling_confirmed": False,
            },
        )
        assert r_unconfirmed.status_code == 422

        r_overlimit = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/scan",
            json={
                "db_type": "dm", "host": "10.0.0.1", "database": "DM", "username": "ro", "password": "pw",
                "sampling_enabled": True, "sampling_confirmed": True, "sample_rows": 501,
            },
        )
        assert r_overlimit.status_code == 422

        # 7) Direct scan with missing external DM driver returns graceful fallback SQL
        r_dm = client.post(
            f"/api/projects/m2-e2e/systems/{sys_id}/collect/scan",
            json={
                "db_type": "dm", "host": "10.0.0.1", "database": "DM", "username": "ro", "password": "pw",
                "sampling_enabled": False,
            },
        )
        assert r_dm.status_code == 200
        assert r_dm.json()["status"] == "driver_missing"
        assert "ALL_TAB_COLUMNS" in r_dm.json()["fallback_sql"]

        # 8) Direct scan with injected mock runner verifies full scan -> reconcile path
        def fake_runner(cfg: DbScanConfig, **kwargs) -> CollectionResult:
            assert cfg.sampling.enabled is True
            return _db_result()

        main.app.state.scan_runner = fake_runner
        try:
            r_scan = client.post(
                f"/api/projects/m2-e2e/systems/{sys_id}/collect/scan",
                json={
                    "db_type": "mysql", "host": "10.10.10.12", "database": "app", "username": "ro", "password": "pw-never-saved",
                    "sampling_enabled": True, "sampling_confirmed": True, "sample_rows": 50,
                },
            )
            assert r_scan.status_code == 200
            assert r_scan.json()["status"] == "ok"
            assert r_scan.json()["result"]["sampling_enabled"] is True
        finally:
            delattr(main.app.state, "scan_runner")

        # Confirm zero password persisted anywhere under projects_root
        for path in projects_root.rglob("*"):
            if path.is_file():
                assert b"pw-never-saved" not in path.read_bytes()
