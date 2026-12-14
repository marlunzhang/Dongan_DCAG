from __future__ import annotations

import json
import logging
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.collectors.cli import main as cli_main, run_scan_subprocess
from app.collectors.db_scanner import (
    DbScanConfig,
    DriverUnavailableError,
    probe_drivers,
    scan_database,
)
from app.collectors.reconciler import reconcile_collection
from app.collectors.sampler import (
    SamplingConfig,
    extract_sample_pattern_tags,
    is_large_column_type,
    verify_cn_id_card,
    verify_luhn,
    verify_uscc,
)
from app.store.project_manager import ProjectManager


def _make_valid_cn_id(prefix17: str) -> str:
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    check = "10X98765432"[sum(int(prefix17[i]) * weights[i] for i in range(17)) % 11]
    return prefix17 + check


def _make_valid_luhn(prefix15: str) -> str:
    # Compute 16th Luhn check digit
    for d in range(10):
        candidate = prefix15 + str(d)
        if verify_luhn(candidate):
            return candidate
    raise AssertionError("unreachable")


def _make_valid_uscc(prefix17: str) -> str:
    alpha = "0123456789ABCDEFGHJKLMNPQRTUWXY"
    weights = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)
    total = sum(alpha.index(prefix17[i]) * weights[i] for i in range(17))
    return prefix17 + alpha[(31 - (total % 31)) % 31]


class _MockMysqlOverSqliteCursor:
    """Routes information_schema metadata queries and bounded SELECT LIMIT queries to an in-memory SQLite DB."""

    def __init__(self, sqlite_conn: sqlite3.Connection, meta_rows: list[tuple], observed_sql: list[str]) -> None:
        self._conn = sqlite_conn
        self._meta_rows = meta_rows
        self._observed_sql = observed_sql
        self._results: list[tuple] = []

    def execute(self, sql: str) -> None:
        self._observed_sql.append(sql)
        low = sql.strip().casefold()
        if low.startswith("set "):
            self._results = []
            return
        if "information_schema.tables" in low:
            self._results = list(self._meta_rows)
            return
        # Rewrite MySQL backticks and schema prefix `app`.`tbl` -> "tbl" for local SQLite execution
        rewritten = sql.replace("`app`.", "").replace("`", '"')
        cur = self._conn.execute(rewritten)
        self._results = cur.fetchall()

    def fetchall(self) -> list[tuple]:
        return list(self._results)

    def fetchmany(self, size: int) -> list[tuple]:
        return list(self._results[:size])

    def close(self) -> None:
        self._results = []


class _MockMysqlOverSqliteConnection:
    def __init__(self, sqlite_conn: sqlite3.Connection, meta_rows: list[tuple]) -> None:
        self._conn = sqlite_conn
        self._meta_rows = meta_rows
        self.observed_sql: list[str] = []
        self.closed = False

    def cursor(self) -> _MockMysqlOverSqliteCursor:
        return _MockMysqlOverSqliteCursor(self._conn, self._meta_rows, self.observed_sql)

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self.closed = True


def test_checksum_validators_and_sampling_hard_limits():
    valid_id = _make_valid_cn_id("11010519900307123")
    assert verify_cn_id_card(valid_id)
    assert not verify_cn_id_card(valid_id[:-1] + ("0" if valid_id[-1] != "0" else "1"))
    assert not verify_cn_id_card(_make_valid_cn_id("11010519900230123"))  # invalid Feb 30

    valid_card = _make_valid_luhn("622202100112345")
    assert verify_luhn(valid_card)
    assert not verify_luhn(valid_card[:-1] + str((int(valid_card[-1]) + 1) % 10))

    valid_uscc = _make_valid_uscc("91110000100000001")
    assert verify_uscc(valid_uscc)
    assert not verify_uscc(valid_uscc[:-1] + ("0" if valid_uscc[-1] != "0" else "1"))
    assert not verify_uscc("9111000010000000I1")

    assert SamplingConfig().enabled is False
    assert SamplingConfig().max_rows == 50
    with pytest.raises(ValueError):
        SamplingConfig(enabled=True, max_rows=501)

    assert is_large_column_type("LONGBLOB")
    assert is_large_column_type("CLOB")
    assert is_large_column_type("BYTEA")
    assert is_large_column_type("VARBINARY(MAX)")
    assert not is_large_column_type("VARCHAR(64)")
    assert not is_large_column_type("DECIMAL(12,2)")

    # Timeout guard stops slow iterables promptly
    def slow_rows():
        for i in range(100):
            time.sleep(0.05)
            yield (f"13800138{i:03d}",)

    _, timed_out = extract_sample_pattern_tags(
        ["phone"], slow_rows(), config=SamplingConfig(enabled=True, max_rows=50, timeout_seconds=0.12)
    )
    assert timed_out is True


def test_sampling_zero_raw_value_leakage_across_db_logs_and_disk(tmp_path, caplog):
    """M2 Security Exit Gate: zero raw sample values or DB password in SQLite, logs, or temp dir."""
    caplog.set_level(logging.DEBUG)

    canary_note = "CANARY_SECRET_ROW_VALUE_88412"
    db_password = "SUPER_SECRET_DB_PASS_99102"
    sample_ids = [_make_valid_cn_id(f"11010519900307{i:03d}") for i in range(100, 110)]
    sample_phones = [f"1381234{i:04d}" for i in range(1000, 1010)]
    sample_cards = [_make_valid_luhn(f"622202100112{i:03d}") for i in range(100, 110)]
    sample_emails = [f"citizen_{i}@example-gov.cn" for i in range(10)]
    sample_usccs = [_make_valid_uscc(f"91110000100000{i:03d}") for i in range(100, 110)]
    sample_plates = [f"京A{i:05d}" for i in range(10001, 10011)]
    sample_geos = [f"39.{9000 + i},116.{4000 + i}" for i in range(10)]

    mock_db = sqlite3.connect(":memory:", check_same_thread=False)
    mock_db.execute(
        """
        CREATE TABLE customer_profile (
            id_no TEXT,
            mobile TEXT,
            card_no TEXT,
            mail TEXT,
            org_code TEXT,
            plate TEXT,
            gps TEXT,
            free_note TEXT,
            avatar BLOB
        )
        """
    )
    for i in range(10):
        mock_db.execute(
            "INSERT INTO customer_profile VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                sample_ids[i],
                sample_phones[i],
                sample_cards[i],
                sample_emails[i],
                sample_usccs[i],
                sample_plates[i],
                sample_geos[i],
                f"{canary_note}_{i}",
                b"RAW_BINARY_BLOB_CANARY_7731",
            ),
        )
    mock_db.commit()

    meta_rows = [
        ("app", "customer_profile", "table", "客户档案表", 10, "id_no", "VARCHAR(18)", "证件号", 0, 0),
        ("app", "customer_profile", "table", "客户档案表", 10, "mobile", "VARCHAR(20)", "手机", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "card_no", "VARCHAR(24)", "卡号", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "mail", "VARCHAR(64)", "邮箱", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "org_code", "VARCHAR(18)", "信用代码", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "plate", "VARCHAR(12)", "车牌", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "gps", "VARCHAR(32)", "坐标", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "free_note", "VARCHAR(128)", "备注", 0, 1),
        ("app", "customer_profile", "table", "客户档案表", 10, "avatar", "LONGBLOB", "头像", 0, 1),
    ]
    fake_conn = _MockMysqlOverSqliteConnection(mock_db, meta_rows)

    cfg = DbScanConfig(
        db_type="mysql",
        host="10.20.30.40",
        port=3306,
        database="prod_crm",
        username="readonly_audit",
        password=db_password,
        sampling=SamplingConfig(enabled=True, max_rows=50, timeout_seconds=5.0),
    )
    result = scan_database(cfg, connection_factory=lambda _: fake_conn)
    assert fake_conn.closed is True
    assert result.display_target == "10.x.x.40:3306/prod_crm"
    # Verify BLOB column was excluded from the sampling SELECT statement
    sample_queries = [q for q in fake_conn.observed_sql if "customer_profile" in q]
    assert len(sample_queries) == 1
    assert "avatar" not in sample_queries[0]
    assert "LIMIT 50" in sample_queries[0]

    project = ProjectManager(tmp_path / "projects").create_project("sec-01", "零泄漏验证项目")
    system = project.repositories.create("systems", {"name": "核心CRM"})
    reconcile_collection(project, system["id"], result, actor="安全测试员")

    stored_fields = {
        f["column_name"]: f["sample_pattern_tags"]
        for f in project.repositories.list("assets_fields", filters={"system_id": system["id"]})
    }
    assert stored_fields["id_no"] == ["cn_id_card:1.00"]
    assert stored_fields["mobile"] == ["cn_phone:1.00"]
    assert stored_fields["card_no"] == ["bank_card:1.00"]
    assert stored_fields["mail"] == ["email:1.00"]
    assert stored_fields["org_code"] == ["uscc:1.00"]
    assert stored_fields["plate"] == ["cn_plate:1.00"]
    assert stored_fields["gps"] == ["geo_pair:1.00"]
    assert stored_fields["free_note"] == []
    assert stored_fields["avatar"] == []

    # HARD ASSERTION: zero raw sample values or DB password anywhere on disk or in logs
    forbidden_tokens = [
        canary_note,
        db_password,
        "RAW_BINARY_BLOB_CANARY_7731",
        *sample_ids,
        *sample_phones,
        *sample_cards,
        *sample_emails,
        *sample_usccs,
        *sample_plates,
        *sample_geos,
    ]
    serialized_result = json.dumps(result.model_dump(mode="json"), ensure_ascii=False)
    for token in forbidden_tokens:
        assert token not in serialized_result
        assert token not in caplog.text

    for file_path in tmp_path.rglob("*"):
        if file_path.is_file():
            raw = file_path.read_bytes()
            for token in forbidden_tokens:
                assert token.encode("utf-8") not in raw, f"Raw value leaked into {file_path}"

    mock_db.close()


def test_missing_external_driver_degrades_gracefully_and_dynamic_plugin_probing(tmp_path):
    """M2 Exit Gate #3: missing DM/Kingbase driver returns read-only SQL without crashing."""
    empty_drivers = tmp_path / "drivers_empty"
    empty_drivers.mkdir()

    statuses = {s.db_type: s for s in probe_drivers(empty_drivers)}
    assert statuses["mysql"].available is True
    assert statuses["postgres"].available is True
    assert statuses["oracle"].available is True
    assert statuses["sqlserver"].available is True
    assert statuses["dm"].available is False
    assert statuses["kingbase"].available is False

    # Direct scan_database call degrades with DriverUnavailableError + fallback SQL
    dm_cfg = DbScanConfig(
        db_type="dm",
        host="10.1.2.3",
        database="DMDB",
        username="audit_ro",
        password="secret-not-echoed-551",
        schemas=["BIZ"],
    )
    with pytest.raises(DriverUnavailableError) as dm_exc:
        scan_database(dm_cfg, drivers_dir=empty_drivers)
    assert dm_exc.value.db_type == "dm"
    assert "ALL_TAB_COLUMNS" in dm_exc.value.fallback_sql
    assert "secret-not-echoed-551" not in json.dumps(dm_exc.value.to_dict(), ensure_ascii=False)

    # Subprocess CLI execution (`dcf-collect scan --spec-stdin`) also degrades cleanly without crash
    with pytest.raises(DriverUnavailableError) as sub_exc:
        run_scan_subprocess(dm_cfg, drivers_dir=empty_drivers)
    assert sub_exc.value.dialect == "dm"
    assert "ALL_TABLES" in sub_exc.value.fallback_sql

    # Kingbase Oracle mode fallback
    kb_cfg = DbScanConfig(
        db_type="kingbase",
        host="10.1.2.4",
        database="KBDB",
        username="audit_ro",
        password="secret-kb-442",
        compat_mode="oracle",
    )
    with pytest.raises(DriverUnavailableError) as kb_exc:
        scan_database(kb_cfg, drivers_dir=empty_drivers)
    assert kb_exc.value.dialect == "kingbase_oracle"
    assert "ALL_TAB_COLUMNS" in kb_exc.value.fallback_sql

    # Dynamic external plugin detection in drivers/dm/
    fake_drivers = tmp_path / "drivers_with_dm"
    (fake_drivers / "dm").mkdir(parents=True)
    (fake_drivers / "dm" / "dmPython.py").write_text("# mock plugin for discovery test\n", encoding="utf-8")
    try:
        detected = {s.db_type: s for s in probe_drivers(fake_drivers)}
        assert detected["dm"].available is True
    finally:
        sys.modules.pop("dmPython", None)


def test_cli_subcommands_drivers_sql_and_parse_ddl(tmp_path, capsys):
    assert cli_main(["drivers", "--drivers-dir", str(tmp_path), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["drivers"]) == 6

    sql_file = tmp_path / "export_pg.sql"
    assert cli_main(["sql", "--dialect", "postgres", "--schema", "public", "-o", str(sql_file)]) == 0
    assert "pg_catalog.pg_class" in sql_file.read_text(encoding="utf-8")

    ddl_path = tmp_path / "demo.sql"
    ddl_path.write_text("CREATE TABLE demo_t (id INT PRIMARY KEY, name VARCHAR(32));", encoding="utf-8")
    out_json = tmp_path / "ddl_out.json"
    assert cli_main(["parse-ddl", str(ddl_path), "--dialect", "mysql", "-o", str(out_json)]) == 0
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["status"] == "ok"
    assert parsed["result"]["tables"][0]["table_name"] == "demo_t"

    # Also test subprocess direct invocation of `python -m app.collectors.cli sql`
    backend_dir = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "app.collectors.cli", "sql", "--dialect", "kingbase_pg"],
        capture_output=True,
        text=True,
        env={"PATH": "", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": backend_dir},
        check=True,
    )
    assert "pg_catalog.pg_attribute" in proc.stdout
