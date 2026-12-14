"""M5 tests: portable DCF_HOME runtime, launcher scripts, wheel unpacker, lsof loopback audit & air-gap canary forensic check."""

from __future__ import annotations

import io
import os
import socket
import sys
from pathlib import Path
from zipfile import ZipFile

import openpyxl
import pytest

from app.collectors.ddl_parser import parse_ddl
from app.collectors.reconciler import reconcile_collection
from app.collectors.sampler import SamplingConfig, extract_sample_pattern_tags
from app.config import AppConfig, MemoryCredentialStore, parse_port_env, reserve_loopback_socket
from app.engine.llm_adapter import LLMConfig
from app.engine.pipeline import PipelineConfig, run_pipeline
from app.exporters.important_catalog import export_important_catalog_excel
from app.exporters.inventory_excel import export_inventory_excel
from app.exporters.protection_list import export_protection_list_excel, export_protection_list_markdown
from app.exporters.report_gen import export_report_docx, export_report_markdown
from app.review.excel_roundtrip import SHEET_FIELDS, apply_confirmation_diff, export_confirmation_excel
from app.review.service import batch_update_fields, query_fields
from app.rules.loader import RuleLibrary, load_builtin, load_project, save_project
from app.store.pack_merge import export_system_dcpack
from app.store.project_manager import ProjectManager

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging"))
from build_bundles import unpack_wheel_to_site_packages  # noqa: E402
from verify_redlines import (  # noqa: E402
    audit_loopback_process,
    audit_static_bundle,
    scan_directory_for_canaries,
)


def test_portable_dcf_home_and_port_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle_home = tmp_path / "portable-bundle"
    monkeypatch.setenv("DCF_HOME", str(bundle_home))
    monkeypatch.delenv("DCF_PROJECTS_DIR", raising=False)
    monkeypatch.delenv("DCF_DRIVERS_DIR", raising=False)
    monkeypatch.delenv("DCF_CUSTOM_RULES_DIR", raising=False)

    cfg = AppConfig.from_environment()
    assert cfg.projects_dir == bundle_home / "data" / "projects"
    assert cfg.drivers_dir == bundle_home / "drivers"
    lib = RuleLibrary()
    assert lib.custom_dir == bundle_home / "data" / "rule_packs" / "custom"

    # Explicit overrides take priority over DCF_HOME
    custom_proj = tmp_path / "override-projects"
    monkeypatch.setenv("DCF_PROJECTS_DIR", str(custom_proj))
    assert AppConfig.from_environment().projects_dir == custom_proj

    # Port parsing & busy fallback
    assert parse_port_env(None) == 0
    assert parse_port_env("80") == 0
    assert parse_port_env("abc") == 0
    assert parse_port_env("18080") == 18080

    with reserve_loopback_socket(0) as sock1:
        host1, port1 = sock1.getsockname()
        assert host1 == "127.0.0.1" and port1 > 0
        # Requesting an already-occupied port cleanly falls back to another 127.0.0.1 port
        with reserve_loopback_socket(port1) as sock2:
            host2, port2 = sock2.getsockname()
            assert host2 == "127.0.0.1" and port2 > 0 and port2 != port1


def test_static_bundle_zero_external_links_and_csp() -> None:
    report = audit_static_bundle(ROOT / "backend" / "app" / "static")
    assert report["csp_ok"] is True
    assert report["external_hits"] == 0
    assert int(report["scanned_files"]) >= 3


def test_real_subprocess_loopback_port_audit_lsof(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'backend'}{os.pathsep}{ROOT}",
        "DCF_HOME": str(tmp_path / "portable-run"),
    }
    report = audit_loopback_process(Path(sys.executable), env, cwd=ROOT)
    assert report["health_ok"] is True
    assert str(report["url"]).startswith("http://127.0.0.1:")
    listeners = report["listeners"]
    assert isinstance(listeners, list) and len(listeners) == 1
    assert listeners[0] == f"127.0.0.1:{report['port']}"


def test_airgapped_full_lifecycle_and_zero_credential_sample_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Block ALL non-loopback sockets and audit every persisted file for zero credential/sample leakage."""
    real_connect = socket.socket.connect

    def _airgap_connect(self: socket.socket, address: object) -> None:
        if isinstance(address, tuple) and address and isinstance(address[0], str):
            host = address[0]
            if host not in ("127.0.0.1", "localhost", "::1"):
                raise OSError(f"Air-gap guard blocked outbound connection to {host}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", _airgap_connect)

    # Canary secrets and real sensitive sample rows that MUST NEVER reach disk
    canary_db_pass = "CANARY_DB_PASS_9981!"
    canary_api_key = "sk-canary-secret-key-7742"
    canary_id = "110105199003074317"
    canary_phone = "13912345678"
    canary_bank = "6222021234567890124"
    canary_name = "张三真实客户数据_CANARY"

    creds = MemoryCredentialStore()
    creds.set("db", canary_db_pass)
    creds.set("engine_remote", canary_api_key)

    pm = ProjectManager(tmp_path / "projects")
    proj = pm.create_project("airgap-e2e", "断网全流程红线验收项目", customer_name="验收单位", industry="gb_43697_general")
    pack = load_builtin("gb_43697_general")
    save_project(proj, pack, actor="验收专家", revision=None, reason="离线初始化")
    rule_pack, _ = load_project(proj)
    assert rule_pack is not None

    sys_row = proj.repositories.create(
        "systems",
        {"name": "核心用户中心", "business_line": "公众服务", "mlps_level": "三级", "owner_dept": "信息中心"},
    )
    ddl = """
    CREATE TABLE app.members (
        id BIGINT PRIMARY KEY COMMENT '主键',
        xm VARCHAR(64) COMMENT '客户姓名',
        col_a VARCHAR(32) COMMENT '扩展编码A',
        col_b VARCHAR(32) COMMENT '扩展编码B',
        col_c VARCHAR(32) COMMENT '扩展编码C'
    ) COMMENT '会员基础信息表';
    """
    reconcile_collection(proj, sys_row["id"], parse_ddl(ddl, dialect="mysql", filename="members.sql"), actor="验收专家")

    # Run in-memory small-sample profiling with real canary sensitive values
    fake_rows = [
        (i, canary_name, canary_id, canary_phone, canary_bank)
        for i in range(1, 21)
    ]
    col_tags, timed_out = extract_sample_pattern_tags(
        ["id", "xm", "col_a", "col_b", "col_c"],
        fake_rows,
        config=SamplingConfig(enabled=True, max_rows=50),
    )
    assert timed_out is False
    assert "cn_id_card" in ",".join(col_tags.get("col_a", []))
    assert "cn_phone" in ",".join(col_tags.get("col_b", []))

    # Persist ONLY pattern tags (never raw values) onto assets_fields
    for col_name, tags in col_tags.items():
        found = query_fields(proj, search=col_name)["items"]
        if found:
            proj.repositories.update("assets_fields", found[0]["field_uid"], {"sample_pattern_tags": tags})

    # Run offline Stage 1 + Stage 3 classification
    res = run_pipeline(proj, rule_pack, PipelineConfig(llm=LLMConfig(mode="rules_only")))
    assert res.status == "completed"
    assert res.stage1_fields_matched >= 3

    # Manual review + important-data confirmation
    col_a = query_fields(proj, search="col_a")["items"][0]
    batch_update_fields(
        proj,
        field_uids=[col_a["field_uid"]],
        action="update",
        actor="验收专家",
        reason="抽样特征检出身份证号并核定重要数据",
        changes={"gb_level": "important", "is_sensitive_pi": True},
        rule_pack=rule_pack,
    )

    # Confirmation Excel round-trip (delete hidden UID cols + edit)
    conf_bytes = export_confirmation_excel(proj, rule_pack)
    wb = openpyxl.load_workbook(io.BytesIO(conf_bytes))
    ws = wb[SHEET_FIELDS]
    ws.delete_cols(1, 2)
    hdrs = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
    ws.cell(2, hdrs.index("备注") + 1).value = "断网现场业务确认"
    out_buf = io.BytesIO()
    wb.save(out_buf)
    apply_confirmation_diff(proj, rule_pack, out_buf.getvalue(), actor="业务审核人", filename="offline_back.xlsx")

    # Export .dcpack.zip and all 4 deliverables into project exports/
    pack_name, pack_bytes = export_system_dcpack(proj, sys_row["id"], actor="验收专家")
    (proj.path / "exports" / pack_name).write_bytes(pack_bytes)
    export_inventory_excel(proj, rule_pack, template_id="general_gov_23")
    export_inventory_excel(proj, rule_pack, template_id="telecom_18")
    export_important_catalog_excel(proj, rule_pack)
    export_protection_list_excel(proj, rule_pack)
    export_protection_list_markdown(proj, rule_pack)
    export_report_markdown(proj, rule_pack)
    export_report_docx(proj, rule_pack)

    creds.clear()
    assert creds.get("db") is None and creds.get("engine_remote") is None

    # Byte-level forensic scan across EVERY file (SQLite, WAL, YAML, JSONL, ZIP, XLSX, DOCX)
    leaks = scan_directory_for_canaries(
        tmp_path,
        [canary_db_pass, canary_api_key, canary_id, canary_phone, canary_bank, canary_name],
    )
    assert leaks == [], f"发现敏感凭据或样本值落盘泄漏：{leaks}"


def test_launcher_scripts_and_wheel_unpacker_integrity(tmp_path: Path) -> None:
    pkg_dir = ROOT / "packaging"
    for fname in (
        "启动工作台.bat",
        "采集器命令行.bat",
        "启动工作台.command",
        "dcf-collect.sh",
        "build_bundles.py",
        "verify_redlines.py",
        "离线模型准备指引.md",
        "现场安全红线自检清单.md",
    ):
        p = pkg_dir / fname
        assert p.is_file(), f"缺少打包/验收文件：{fname}"
        text = p.read_text(encoding="utf-8")
        if fname.endswith((".bat", ".command", ".sh")):
            assert "0.0.0.0" not in text
            assert "DCF_HOME" in text

    # Verify PEP 427 unpacker handles purelib/platlib and blocks path traversal
    good_whl = tmp_path / "demo-1.0-py3-none-any.whl"
    with ZipFile(good_whl, "w") as zf:
        zf.writestr("demo_pkg/__init__.py", "X = 1\n")
        zf.writestr("demo-1.0.data/purelib/extra_mod.py", "Y = 2\n")
        zf.writestr("demo-1.0.data/scripts/ignored_script", "#!/bin/sh\n")
    site = tmp_path / "site-packages"
    unpack_wheel_to_site_packages(good_whl, site)
    assert (site / "demo_pkg" / "__init__.py").is_file()
    assert (site / "extra_mod.py").is_file()
    assert not (site / "ignored_script").exists()

    evil_whl = tmp_path / "evil-1.0-py3-none-any.whl"
    with ZipFile(evil_whl, "w") as zf:
        zf.writestr("../escape.py", "boom\n")
    with pytest.raises(ValueError, match="非法路径"):
        unpack_wheel_to_site_packages(evil_whl, site)
