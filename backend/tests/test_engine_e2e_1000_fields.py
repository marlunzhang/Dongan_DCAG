from __future__ import annotations

import json
import threading
import time

import httpx
from fastapi.testclient import TestClient

from app import main
from app.config import AppConfig
from app.engine.llm_adapter import LLMConfig
from app.engine.pipeline import PipelineConfig, run_pipeline
from app.engine.stage3_aggregate import resolve_important_candidate, sync_manual_asset_level
from app.rules.loader import load_builtin, save_project
from app.store.project_manager import ProjectManager


def _populate_1000_field_project(project):
    """Build 25 tables x 40 active fields = 1,000 fields + 2 fieldless assets + 20 excluded fields."""
    repo = project.repositories
    sys_core = repo.create("systems", {"name": "核心客运与会员系统", "business_line": "客运服务"})
    sys_ops = repo.create("systems", {"name": "基础运维平台", "business_line": "信息运维"})

    # 20 high-certainty Stage 1 column templates + 20 ambiguous Stage 2 templates per table
    s1_cols = [
        ("kh_sfzh", "VARCHAR(18)", "身份证号", ["cn_id_card:0.98"]),
        ("kh_lxdh", "VARCHAR(20)", "手机号", ["cn_phone:0.97"]),
        ("khxm", "VARCHAR(64)", "客户姓名", []),
        ("jtdz", "VARCHAR(200)", "居住地址", []),
        ("yhkh", "VARCHAR(32)", "银行卡号", ["bank_card:0.95"]),
        ("dlmm", "VARCHAR(128)", "登录密码", []),
        ("face_template", "VARCHAR(256)", "人脸特征", []),
        ("jzjl", "VARCHAR(256)", "就诊记录", []),
        ("gps_track", "VARCHAR(64)", "行踪轨迹", ["geo_pair:0.95"]),
        ("tyshxydm", "VARCHAR(18)", "统一社会信用代码", ["uscc:0.99"]),
        ("dzyx", "VARCHAR(64)", "电子邮箱", ["email:0.96"]),
        ("sys_config", "VARCHAR(128)", "系统配置", []),
        ("run_log", "VARCHAR(256)", "运行日志", []),
        ("mobile_phone", "VARCHAR(20)", "手机号码", []),
        ("home_address", "VARCHAR(200)", "家庭地址", []),
        ("bank_account", "VARCHAR(32)", "银行账号", []),
        ("email_address", "VARCHAR(64)", "邮箱地址", []),
        ("credit_code", "VARCHAR(18)", "社会信用代码", []),
        ("real_name", "VARCHAR(64)", "姓名", []),
        ("identity_no", "VARCHAR(18)", "证件号码", []),
    ]
    s2_cols = [(f"biz_ext_{i:02d}", "VARCHAR(64)", f"业务扩展属性{i}", []) for i in range(20)]

    with project.database.connection() as conn:
        for t_idx in range(25):
            sys_id = sys_core["id"] if t_idx < 20 else sys_ops["id"]
            t_uid = f"tbl-{t_idx:03d}"
            row_est = 1_200_000 if t_idx == 0 else (5000 + t_idx * 100)
            comment = "百万级乘客主表" if t_idx == 0 else ("关基拓扑资产清单" if t_idx == 20 else f"业务表{t_idx}")
            conn.execute(
                """
                INSERT INTO assets_tables (table_uid, system_id, asset_kind, schema_name, table_name, table_comment, row_count_est)
                VALUES (?, ?, 'table', 'prod', ?, ?, ?)
                """,
                (t_uid, sys_id, f"t_biz_{t_idx:02d}", comment, row_est),
            )
            col_idx = 0
            for cname, dtype, cmt, tags in s1_cols + s2_cols:
                col_idx += 1
                conn.execute(
                    """
                    INSERT INTO assets_fields (field_uid, table_uid, system_id, column_name, data_type, column_comment, sample_pattern_tags)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (f"fld-{t_idx:02d}-{col_idx:02d}", t_uid, sys_id, f"{cname}_{t_idx}", dtype, cmt, json.dumps(tags)),
                )
            # Add 1 excluded dict_only field on first 20 tables
            if t_idx < 20:
                conn.execute(
                    """
                    INSERT INTO assets_fields (field_uid, table_uid, system_id, column_name, data_type, excluded, exclude_reason)
                    VALUES (?, ?, ?, 'obsolete_col', 'INT', 1, '仅字典软排除')
                    """,
                    (f"fld-excl-{t_idx:02d}", t_uid, sys_id),
                )

        # Fieldless assets (1 matches Stage 1, 1 goes to Stage 2)
        conn.execute(
            """
            INSERT INTO assets_tables (table_uid, system_id, asset_kind, table_name, asset_desc)
            VALUES ('file-01', ?, 'file', '客户身份证件扫描归档', '客户实名认证身份证号附件集合')
            """,
            (sys_core["id"],),
        )
        conn.execute(
            """
            INSERT INTO assets_tables (table_uid, system_id, asset_kind, table_name, asset_desc)
            VALUES ('api-01', ?, 'api', '通用对账状态同步接口', '内部状态同步回调通道')
            """,
            (sys_ops["id"],),
        )

    return sys_core, sys_ops


def test_e2e_1000_fields_checkpoint_resume_human_lock_and_table_important_sync(tmp_path):
    """M3 Exit Gate #2: 1,000-field mock LLM E2E with cancel/resume, lock protection & aggregation sync."""
    project = ProjectManager(tmp_path / "projects").create_project("m3-1000", "千字段端到端验证")
    pack = load_builtin("gb_43697_general")
    save_project(project, pack, actor="架构师", revision=None, action="rule_publish_editor")
    _populate_1000_field_project(project)

    # Mock LLM over httpx.MockTransport: verifies outbound privacy and supports mid-run cancellation
    cancel_event = threading.Event()
    batches_seen_run1: list[str] = []
    batches_seen_run2: list[str] = []
    active_tracker = batches_seen_run1

    def mock_llm_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        payload = json.loads(body["messages"][1]["content"])
        # Assert NO raw sample keys anywhere in outbound wire payload
        raw_str = json.dumps(payload, ensure_ascii=False)
        assert "raw_samples" not in raw_str and "sample_rows" not in raw_str

        if payload["kind"] == "table_fields":
            active_tracker.append(payload["table_name"])
            items = [
                {
                    "uid": f["uid"],
                    "cat_code": "GB-PROD",
                    "confidence": 0.84,
                    "is_pi": False,
                    "is_sensitive_pi": False,
                    "rationale": f"结合表 {payload['table_name']} 语境归为业务产品目录扩展字段",
                }
                for f in payload["fields"]
            ]
        else:
            active_tracker.append("fieldless:" + payload["system_name"])
            items = [
                {
                    "uid": a["uid"],
                    "cat_code": "GB-OPS",
                    "confidence": 0.83,
                    "is_pi": False,
                    "is_sensitive_pi": False,
                    "rationale": "系统运维回调接口",
                }
                for a in payload["assets"]
            ]

        if active_tracker is batches_seen_run1 and len(batches_seen_run1) == 6:
            cancel_event.set()

        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"items": items})}}]})

    transport = httpx.MockTransport(mock_llm_handler)

    # --- Run 1: Interrupted after 6 Stage 2 batches ---
    cfg1 = PipelineConfig(scope="project", llm=LLMConfig(mode="local_ollama"), actor="张工")
    res1 = run_pipeline(project, pack, cfg1, transport=transport, cancel_event=cancel_event)
    assert res1.status == "cancelled"
    assert res1.stage1_fields_matched == 500  # 25 tables * 20 Stage 1 fields
    assert res1.stage1_fieldless_matched == 1
    assert res1.stage2_batches_completed == 6
    assert res1.stage2_fields_classified == 120  # 6 tables * 20 Stage 2 fields

    # --- Run 2: Checkpoint resume (only_unclassified) skips already-committed tables! ---
    active_tracker = batches_seen_run2
    cfg2 = PipelineConfig(scope="unclassified", llm=LLMConfig(mode="local_ollama"), actor="张工")
    res2 = run_pipeline(project, pack, cfg2, transport=transport)
    assert res2.status == "completed"
    # Zero overlap between Run 1's 6 committed batches and Run 2's remaining 20 batches (19 tables + 1 fieldless)
    assert not (set(batches_seen_run1) & set(batches_seen_run2))
    assert len(batches_seen_run1) + len(batches_seen_run2) == 26  # 25 tables + 1 fieldless batch

    with project.database.connection() as conn:
        classified_active = conn.execute(
            "SELECT COUNT(*) FROM assets_fields WHERE excluded = 0 AND cat_code IS NOT NULL"
        ).fetchone()[0]
        excluded_classified = conn.execute(
            "SELECT COUNT(*) FROM assets_fields WHERE excluded = 1 AND cat_code IS NOT NULL"
        ).fetchone()[0]
        api_row = conn.execute("SELECT * FROM assets_tables WHERE table_uid = 'api-01'").fetchone()
    assert classified_active == 1000
    assert excluded_classified == 0  # Excluded dict_only fields were never touched!
    assert api_row["cat_code"] == "GB-OPS" and api_row["auto_gb_level"] == "general"

    # --- Test Human Lock Protection across full re-run ---
    locked_uid = "fld-00-01"  # kh_sfzh_0 (originally GB-ID / G4)
    sync_manual_asset_level(
        project,
        entity="assets_fields",
        uid=locked_uid,
        gb_level="general",
        industry_level="G1",
        cat_code="GB-PROD",
        reason="人工复核确认为脱敏样例编号",
        actor="张工",
        rule_pack=pack,
    )
    res3 = run_pipeline(project, pack, PipelineConfig(scope="project", llm=LLMConfig(mode="rules_only"), actor="张工"))
    assert res3.locked_preserved >= 1
    assert any(d["uid"] == locked_uid for d in res3.locked_diffs)
    locked_after = project.repositories.get("assets_fields", locked_uid)
    assert locked_after["cat_code"] == "GB-PROD"
    assert locked_after["industry_level"] == "G1"
    assert locked_after["locked_by_human"] == 1

    # --- Test Aggregated 1.2M-row PI Table Confirmation does NOT pollute child fields ---
    cands = project.repositories.list("important_data_candidates")
    big_cand = next(c for c in cands if c["scope_type"] == "table" and "tbl-000" in c["ref_uids"])
    resolve_important_candidate(
        project,
        big_cand["id"],
        conclusion="confirmed_important",
        reason="百万级乘客个人信息汇聚表，核定为重要数据",
        actor="张工",
        rule_pack=pack,
    )
    big_tbl = project.repositories.get("assets_tables", "tbl-000")
    assert big_tbl["override_gb_level"] == "important"
    assert big_tbl["locked_by_human"] == 1
    child_fields = project.repositories.list("assets_fields", filters={"table_uid": "tbl-000", "excluded": 0})
    assert len(child_fields) == 40
    assert all(f["gb_level"] == "general" for f in child_fields)


def test_engine_api_sse_remote_confirmation_and_credential_memory_isolation(tmp_path, monkeypatch):
    projects_root = tmp_path / "projects"
    monkeypatch.setenv("DCF_PROJECTS_DIR", str(projects_root))
    monkeypatch.setattr(main, "config", AppConfig.from_environment())

    def mock_http(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "qwen2.5-14b"}]})
        body = json.loads(request.content.decode("utf-8"))
        payload = json.loads(body["messages"][1]["content"])
        items = [
            {"uid": f["uid"], "cat_code": "GB-PROD", "confidence": 0.85, "is_pi": False, "is_sensitive_pi": False, "rationale": "远程模型判定"}
            for f in payload.get("fields", [])
        ]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"items": items})}}]})

    with TestClient(main.app) as client:
        main.app.state.llm_transport = httpx.MockTransport(mock_http)

        # Create project, publish rule pack, create system + 1 table with 2 fields
        assert client.post("/api/projects", json={"project_id": "api-m3", "name": "M3接口测试"}).status_code == 201
        pack = load_builtin("gb_43697_general").model_dump()
        assert client.post(
            "/api/projects/api-m3/rules/publish",
            json={"actor": "张工", "revision": None, "pack": pack, "source": "editor", "confirmed": True},
        ).status_code == 200
        sys_id = client.post("/api/projects/api-m3/systems", json={"name": "测试系统"}).json()["id"]
        ddl = b"CREATE TABLE t_demo (sfzh VARCHAR(18) COMMENT '\xe8\xba\xab\xe4\xbb\xbd\xe8\xaf\x81\xe5\x8f\xb7', ext_1 VARCHAR(64));"
        assert client.post(
            f"/api/projects/api-m3/systems/{sys_id}/collect/ddl?dialect=mysql&origin=db&filename=demo.sql",
            content=ddl,
            headers={"Content-Type": "application/octet-stream"},
        ).status_code == 200

        # Store remote API key strictly in memory
        api_key_marker = "sk-remote-memory-only-66321"
        assert client.post("/api/engine/credential", json={"api_key": api_key_marker}).json() == {"configured": True}
        assert client.get("/api/engine/credential").json() == {"configured": True}

        # Probe remote API
        probe = client.post(
            "/api/engine/probe",
            json={"llm": {"mode": "remote_api", "endpoint": "https://api.example.local/v1", "model": "qwen2.5-14b"}},
        )
        assert probe.status_code == 200 and probe.json()["available"] is True

        # Unconfirmed remote_api run MUST be rejected (HTTP 422)
        unconfirmed = client.post(
            "/api/projects/api-m3/engine/run",
            json={
                "scope": "project",
                "llm": {"mode": "remote_api", "endpoint": "https://api.example.local/v1", "model": "qwen2.5-14b", "remote_confirmed": False},
            },
        )
        assert unconfirmed.status_code == 422

        # Preview -> get checksum -> run confirmed remote_api -> consume SSE stream!
        prev = client.post(
            "/api/projects/api-m3/engine/preview",
            json={
                "scope": "project",
                "llm": {"mode": "remote_api", "endpoint": "https://api.example.local/v1", "model": "qwen2.5-14b"},
            },
        )
        assert prev.status_code == 200
        checksum = prev.json()["checksum"]
        assert prev.json()["pending_items"] == 1  # sfzh matched Stage 1, only ext_1 needs Stage 2

        run_resp = client.post(
            "/api/projects/api-m3/engine/run",
            json={
                "scope": "project",
                "llm": {
                    "mode": "remote_api",
                    "endpoint": "https://api.example.local/v1",
                    "model": "qwen2.5-14b",
                    "remote_confirmed": True,
                    "preview_checksum": checksum,
                },
            },
        )
        assert run_resp.status_code == 202
        run_id = run_resp.json()["run_id"]

        # Stream SSE events until done
        sse_resp = client.get(f"/api/projects/api-m3/engine/runs/{run_id}/events")
        assert sse_resp.status_code == 200
        assert "event: progress" in sse_resp.text
        assert "event: done" in sse_resp.text

        # Poll final run state & results
        final_run = client.get(f"/api/projects/api-m3/engine/runs/{run_id}").json()
        assert final_run["status"] == "completed"
        results = client.get("/api/projects/api-m3/engine/results").json()
        assert results["summary"]["classified_fields"] == 2
        assert results["summary"]["by_rule"] == 1
        assert results["summary"]["by_llm"] == 1

        # Verify remote API key was NEVER written anywhere on disk
        for path in projects_root.rglob("*"):
            if path.is_file():
                assert api_key_marker.encode("utf-8") not in path.read_bytes()
