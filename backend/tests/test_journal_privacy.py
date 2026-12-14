from __future__ import annotations

import json
import pickle
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from app.config import MemoryCredentialStore
from app.store.journal import Journal
from app.store.project_manager import ProjectManager


EVENT = {
    "actor": "张工", "action": "field_override", "target_uid": "fld_01",
    "before": {"cat_code": "A"}, "after": {"cat_code": "B"}, "reason": "校对\n修订",
}


def test_journal_preserves_bytes_across_concurrent_appends_and_reopen(tmp_path):
    journal = Journal(tmp_path / "journal.jsonl")
    record = journal.append(EVENT)
    prefix = journal.path.read_bytes()
    assert prefix.count(b"\n") == 1
    assert datetime.fromisoformat(record["ts"]).tzinfo is not None

    def append(index):
        return Journal(journal.path).append({**EVENT, "target_uid": f"other_{index}"})

    with ThreadPoolExecutor(max_workers=4) as workers:
        appended = list(workers.map(append, range(24)))
    assert journal.path.read_bytes().startswith(prefix)
    assert list(journal.entries(target_uid="fld_01")) == [record]
    rows = list(Journal(journal.path).entries())
    assert len(rows) == 25
    assert {r["target_uid"] for r in rows[1:]} == {r["target_uid"] for r in appended}


def test_partial_line_or_invalid_entry_cannot_modify_history(tmp_path):
    journal = Journal(tmp_path / "journal.jsonl")
    with pytest.raises(ValueError):
        journal.append({**EVENT, "actor": " "})
    assert not journal.path.exists()
    partial = b'{"actor":"unfinished'
    journal.path.write_bytes(partial)
    with pytest.raises(ValueError, match="Incomplete"):
        journal.append(EVENT)
    assert journal.path.read_bytes() == partial


def test_credentials_stay_in_memory_and_cannot_enter_metadata_or_journal(tmp_path):
    store = MemoryCredentialStore()
    marker = "test-only-value-9641"
    store.set("database", marker)
    value = store.get("database")
    assert value.get_secret_value() == marker
    assert marker not in repr(value) and marker not in repr(store)
    with pytest.raises(TypeError):
        pickle.dumps(store)
    with pytest.raises(TypeError):
        json.dumps(store)

    manager = ProjectManager(tmp_path)
    with pytest.raises(ValueError):
        manager.create_project("bad", "测试", owner={"password": marker})
    with pytest.raises(ValueError):
        manager.create_project("bad", "测试", owner=f"API_Key={marker}")
    project = manager.create_project("safe", "正常项目")
    repo = project.repositories
    system = repo.create("systems", {"name": "系统"})
    for data in [
        {"password": marker}, {"display_target": f"mysql://user:{marker}@host/db"},
        {"summary_json": {"stats": [{"apiKey": marker}]}},
        {"summary_json": json.dumps({"raw_samples": [marker]})},
    ]:
        with pytest.raises(ValueError):
            repo.create("data_sources", {"system_id": system["id"], "source_type": "mysql", **data})
    table = repo.create("assets_tables", {"system_id": system["id"], "table_name": "t"})
    for tags in ([marker], ["cn_phone:1.5"], json.dumps([marker])):
        with pytest.raises(ValueError):
            repo.create("assets_fields", {
                "system_id": system["id"], "table_uid": table["table_uid"],
                "column_name": "id", "sample_pattern_tags": tags,
            })
    with pytest.raises(ValueError):
        repo.update("systems", system["id"], {"default_mgmt_attrs_json": {"api-key": marker}})
    with pytest.raises(ValueError):
        project.journal.append({**EVENT, "before": {"nested": {"db_password": marker}}})
    assert project.journal.path.read_bytes() == b""
    assert not repo.list("data_sources") and not repo.list("assets_fields")
    assert all(marker.encode() not in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
    store.delete("database")
    assert store.get("database") is None
