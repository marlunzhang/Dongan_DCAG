import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import AppConfig
from app.rules.loader import GB, ZJ


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DCF_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("DCF_CUSTOM_RULES_DIR", str(tmp_path / "rule_packs/custom"))
    monkeypatch.setattr(main, "config", AppConfig.from_environment())
    with TestClient(main.app) as session:
        yield session


PATH = "/api/projects/office-test/rules"
PROJECT = {"project_id": "office-test", "name": "交通项目", "customer_name": "示范客户"}


def test_project_and_taxonomy_endpoints(client):
    summaries = client.get("/api/rules/packs").json()
    assert len(summaries) == 6 and summaries[0]["pack_id"] == GB
    assert client.get("/api/projects").json() == []
    assert client.post("/api/projects", json=PROJECT).status_code == 201
    assert client.post("/api/projects", json=PROJECT).status_code == 409
    assert client.get("/api/projects").json() == [{"project_id": "office-test", "name": "交通项目"}]
    assert client.get(PATH).json()["pack"] is None
    change = {"actor": "评审员", "revision": None}
    derived = client.post(PATH + "/derive", json={**change, "primary": GB, "overlays": [ZJ], "divisions": 3})
    assert derived.status_code == 200, derived.text
    initial = derived.json()
    assert len(initial["pack"]["grading_framework"]["industry_levels"]) == 5
    assert len(initial["pack"]["grading_framework"]["public_attributes"]) == 4
    assert client.post(PATH + "/derive", json={**change, "primary": ZJ}).status_code == 409
    change["revision"] = initial["revision"]
    node, clue = initial["pack"]["taxonomy"][0], initial["pack"]["detection_clues"][0]
    node["code"] = clue["cat_code"] = "TEST-1"
    node["l3"] = "示范分类"
    path = PATH + "/taxonomy"
    response = client.post(path, json={**change, "node": node, "clue": clue})
    assert response.status_code == 201
    change["revision"] = response.json()["revision"]
    node["code"] = clue["cat_code"] = "TEST-2"
    response = client.put(path + "/TEST-1", json={**change, "node": node, "clue": clue})
    assert response.status_code == 200
    assert any(n["code"] == "TEST-2" for n in client.get(path).json())
    change["revision"] = response.json()["revision"]
    assert client.request("DELETE", path + "/TEST-2", json=change).status_code == 200
    assert not any(n["code"] == "TEST-2" for n in client.get(path).json())
    change["revision"] = client.get(PATH).json()["revision"]
    res = client.post(PATH + "/team", json={**change, "pack_id": "demo_team", "name": "示范客户定制"})
    assert res.status_code == 201 and "示范客户" not in res.text
    assert client.get("/api/rules/packs/demo_team").json() == res.json()
    assert client.get("/api/rules/packs/" + GB).json()["taxonomy"][0]["code"] == "GB-ID"


def test_draft_and_excel_changes_require_explicit_validated_publish(client):
    assert client.post("/api/projects", json=PROJECT).is_success
    doc = "# 规则\n|一级分类|二级分类|\n|---|---|\n|交通|车站|"
    draft = client.post("/api/rules/drafts?fmt=md", content=doc.encode()).json()
    assert draft["issues"] and draft["pack"]["taxonomy"][0]["l2"] == "车站"
    assert client.get(PATH).json()["pack"] is None
    body = {"actor": "审校员", "source": "draft", "revision": None, "pack": draft["pack"], "confirmed": False}
    assert client.post(PATH + "/publish", json=body).status_code == 422
    assert client.get(PATH).json()["pack"] is None
    body["confirmed"] = True
    pub = client.post(PATH + "/publish", json=body)
    assert pub.status_code == 200
    before = pub.json()
    raw = client.get(PATH + "/excel")
    assert raw.content[:2] == b"PK"
    assert client.post("/api/rules/excel/import", content=raw.content).json() == body["pack"]
    edited = deepcopy(body["pack"])
    edited["taxonomy"][0]["l2"] = "车站运行"
    exported = client.post("/api/rules/excel/export", json=edited)
    preview = client.post("/api/rules/excel/import", content=exported.content)
    assert preview.json() == edited
    assert client.post("/api/rules/review", json=edited).json()["valid"]
    assert client.post("/api/rules/excel/import", content=b"bad").status_code == 422
    assert client.get(PATH).json() == before
    bad = deepcopy(edited)
    bad["taxonomy"][0]["default_industry_level"] = "unknown"
    body.update(source="excel", pack=bad, revision=before["revision"])
    assert client.post(PATH + "/publish", json=body).status_code == 422
    assert client.get(PATH).json() == before
    body["pack"] = preview.json()
    assert client.post(PATH + "/publish", json=body).json()["pack"] == edited
    project = main.app.state.projects.open_project("office-test")
    events = list(project.journal.entries())
    assert [e["action"] for e in events] == ["rule_publish_draft", "rule_publish_excel"]
    assert not list((project.path / "imports").iterdir())
    assert "车站" not in json.dumps(events, ensure_ascii=False)


def test_rules_bad_inputs_do_not_echo_secret_fields_or_write_state(client):
    malicious = {**PROJECT, "owner": "api_key=marker-not-allowed"}
    response = client.post("/api/projects", json=malicious)
    assert response.status_code == 422 and "marker-not-allowed" not in response.text
    assert client.post("/api/projects", json=PROJECT, headers={"Origin": "https://example.invalid"}).status_code == 403
    assert client.get("/api/projects").json() == []
    assert client.get("/api/projects/missing/rules").status_code == 404
    assert client.get("/api/rules/packs/missing").status_code == 404
    assert client.post("/api/rules/compose", json={"primary": "../secret"}).status_code == 422
    assert client.post("/api/rules/drafts?fmt=xls", content=b"bad").status_code == 422


def test_review_reports_one_based_locations_and_omits_unknown_keys(client):
    rules = client.get("/api/rules/packs/" + GB).json()
    rules["taxonomy"][2]["description"] = ""
    rules["detection_clues"][2]["semantic_guide"] = " "
    rules["meta"]["customer-only-key"] = "customer-only-value"
    error = client.post("/api/rules/review", json=rules)
    assert error.status_code == 422
    detail = error.json()["detail"]
    assert "分类树 / 第 3 项 / 说明" in detail and "识别线索 / 第 3 项 / 语义指南" in detail
    assert "customer-only" not in detail
