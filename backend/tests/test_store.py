from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
import yaml

from app.store import db
from app.store.project_manager import ProjectManager


@pytest.fixture
def project(tmp_path):
    return ProjectManager(tmp_path / "projects").create_project(
        "pilot-01", "试点项目", customer_name="示例单位", industry="交通", owner="工程师"
    )


def test_project_creation_and_reopen(project, tmp_path):
    path = project.path
    assert path == tmp_path / "projects" / "pilot-01"
    assert {p.name for p in path.iterdir() if p.is_dir()} == {"imports", "templates", "exports"}
    assert yaml.safe_load((path / "project.yaml").read_text("utf-8")) == project.metadata.model_dump()
    assert yaml.safe_load((path / "rule_pack.yaml").read_text("utf-8")) == {}
    assert (path / "journal.jsonl").read_bytes() == b""
    assert project.database.journal_mode() == "wal"

    with project.database.connection() as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        assert {row[0] for row in tables} == {
            "systems", "data_sources", "assets_tables", "assets_fields",
            "important_data_candidates", "import_merge_logs",
        }
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1

    existing = project.repositories.create("systems", {"name": "查询系统"})
    manager = ProjectManager(path.parent)
    with pytest.raises(FileExistsError):
        manager.create_project(project.project_id, "重复项目")
    reopened = manager.open_project(project.project_id)
    assert reopened.metadata == project.metadata
    assert reopened.repositories.list("systems") == [existing]


def test_only_complete_projects_under_the_configured_root_can_be_opened(project):
    manager = ProjectManager(project.path.parent)
    with pytest.raises(ValueError):
        manager.create_project("../outside", "目录无效")
    with pytest.raises(ValueError):
        manager.create_project("empty", "  ")
    assert not (project.path.parent / "empty").exists()

    project.journal.path.rename(project.path / "previous.jsonl")
    with pytest.raises(ValueError, match="journal.jsonl"):
        manager.open_project(project.project_id)
    assert not project.journal.path.exists()


def test_migration_rolls_back_ddl_and_version(project, tmp_path, monkeypatch):
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "001_initial.sql").write_text("-- already applied", encoding="utf-8")
    upgrade = folder / "002_test.sql"
    upgrade.write_text("CREATE TABLE probe(id INTEGER); INVALID STATEMENT;", encoding="utf-8")
    monkeypatch.setattr(db, "MIGRATIONS_DIR", folder)
    with pytest.raises(sqlite3.OperationalError):
        project.database.initialize()
    with project.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert not connection.execute("PRAGMA table_info(probe)").fetchall()

    upgrade.write_text("CREATE TABLE probe(id INTEGER);", encoding="utf-8")
    project.database.initialize()
    project.database.initialize()
    with project.database.connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("PRAGMA table_info(probe)").fetchone()["name"] == "id"
        connection.execute("PRAGMA user_version=3")
    with pytest.raises(RuntimeError, match="newer"):
        project.database.initialize()


def test_wal_allows_commits_while_a_reader_holds_a_snapshot(project):
    count_sql = "SELECT count(*) FROM systems"
    repo = project.repositories
    with project.database.connection() as reader:
        reader.execute("BEGIN")
        assert reader.execute(count_sql).fetchone()[0] == 0
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(repo.create, "systems", {"name": f"系统-{index}"})
                for index in range(20)
            ]
            for future in futures:
                future.result(timeout=5)
        assert reader.execute(count_sql).fetchone()[0] == 0
        reader.commit()
        assert reader.execute(count_sql).fetchone()[0] == 20
    assert len(repo.list("systems", limit=5, offset=15)) == 5


def test_table_and_field_metadata_and_soft_exclusion(project):
    repo = project.repositories
    system = repo.create("systems", {"name": "测试", "default_mgmt_attrs_json": {"data_user": "甲"}})
    source = repo.create("data_sources", {
        "system_id": system["id"], "source_type": "mysql", "display_target": "10.x.x.x:3306/db_a"
    })
    assert source["sampling_enabled"] == 0
    table = repo.create("assets_tables", {
        "system_id": system["id"], "source_id": source["id"], "table_name": "customer",
        "mgmt_attrs_json": {"backup_policy": "每日"}, "involved_cat_codes": ["A", "B"],
    })
    field = repo.create("assets_fields", {
        "table_uid": table["table_uid"], "system_id": system["id"], "column_name": "legacy_id",
        "dict_diff_status": "mismatch", "dict_comment": "旧注释", "db_comment": "新注释",
        "dict_data_type": "INT", "db_data_type": "BIGINT", "sample_pattern_tags": ["cn_id_card:0.96"],
    })
    assert table["mgmt_attrs_json"]["backup_policy"] == "每日"
    assert field["dict_data_type"] != field["db_data_type"]
    assert field["sample_pattern_tags"] == ["cn_id_card:0.96"]
    for entity, uid in (("assets_fields", field["field_uid"]), ("assets_tables", table["table_uid"])):
        assert UUID(uid).version == 4
        with pytest.raises(ValueError):
            repo.delete(entity, uid)
        with pytest.raises(ValueError):
            repo.soft_exclude(entity, uid, " ")
        excluded = repo.soft_exclude(entity, uid, "超出本次范围")
        assert excluded["exclude_reason"] == "超出本次范围"
        assert repo.get(entity, uid)["excluded"] == 1
        assert not repo.list(entity, filters={"excluded": 0})
        assert repo.list(entity, filters={"excluded": 1}) == [excluded]


def test_source_table_field_must_share_a_system(project):
    repo = project.repositories
    first, other = [repo.create("systems", {"name": name})["id"] for name in ("甲", "乙")]
    source = repo.create("data_sources", {"system_id": first, "source_type": "ddl"})
    with pytest.raises(sqlite3.IntegrityError):
        repo.create("assets_tables", {"system_id": other, "source_id": source["id"], "table_name": "t"})
    table = repo.create("assets_tables", {"system_id": first, "table_name": "t"})
    with pytest.raises(sqlite3.IntegrityError):
        repo.create("assets_fields", {
            "system_id": other, "table_uid": table["table_uid"], "column_name": "id"
        })
    with pytest.raises(ValueError):
        repo.update("assets_tables", table["table_uid"], {"table_uid": "new"})
    with pytest.raises(ValueError):
        repo.list("systems", filters={"unknown": "x"})
    with pytest.raises(ValueError):
        repo.list("unknown")


def test_fieldless_asset_candidate_and_merge_log(project):
    repo = project.repositories
    system = repo.create("systems", {"name": "测试"})
    file = repo.create("assets_tables", {
        "system_id": system["id"], "asset_kind": "file", "table_name": "服务清单",
        "cat_l1": "业务", "cat_code": "A", "is_public_data": True, "locked_by_human": True,
    })
    candidate = repo.create("important_data_candidates", {
        "system_id": system["id"], "scope_type": "table", "ref_uids": [file["table_uid"]],
        "trigger_source": "manual",
    })
    assert candidate["conclusion"] == "pending"
    assert candidate["ref_uids"] == [file["table_uid"]]
    with pytest.raises(sqlite3.IntegrityError):
        repo.update("important_data_candidates", candidate["id"], {"trigger_source": "unknown"})
    log = repo.create("import_merge_logs", {"op_type": "excel_roundtrip"})
    updated = repo.update("import_merge_logs", log["id"], {"added_count": 2})
    assert updated["added_count"] == 2
    repo.delete("import_merge_logs", log["id"])
    assert repo.get("import_merge_logs", log["id"]) is None
