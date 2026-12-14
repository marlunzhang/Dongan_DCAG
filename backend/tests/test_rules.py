from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
import yaml
from openpyxl import load_workbook
from pydantic import ValidationError

from app.rules.excel_sync import SHEETS, export_excel, import_excel
from app.rules.loader import (
    BUILTIN_DIR, BUILTINS, GB, ZJ, Conflict, RuleLibrary, dump_yaml, edit_category,
    load_builtin, load_project, parse_yaml, save_project,
)
from app.rules.schema import STAGES, RulePack
from app.store.project_manager import ProjectManager


@pytest.mark.parametrize("name", BUILTINS)
def test_each_pack_is_standalone_and_excel_preserves_all_other_values(name):
    pack = load_builtin(name)
    assert RulePack.model_validate(yaml.safe_load((BUILTIN_DIR / f"{name}.yaml").read_bytes())) == pack
    assert parse_yaml(dump_yaml(pack)) == pack
    framework = pack.grading_framework
    assert len(pack.protection_controls) == len(STAGES) * len(framework.industry_levels)
    assert [h.clause for h in pack.escalation_and_important_rules.important_data_clues
            if h.source == "appendix_g"] == [f"G-{x}" for x in "abcdefghijklmnopqr"]
    assert all(len(n.path) in (2, 3) for n in pack.taxonomy)
    assert {"cn_id_card", "cn_phone", "uscc", "bank_card"} <= {
        item.tag for c in pack.detection_clues for item in c.sample_value_regex
    }
    raw = export_excel(pack)
    assert import_excel(raw) == pack
    book = load_workbook(BytesIO(raw))
    assert tuple(book.sheetnames) == SHEETS
    for sheet, cell, value in zip(book.worksheets, ("F3", "E3", "B3", "C3", "C3"),
                                  ("补充说明", "局部授权", "证件号\nsfzh\nid_no,legacy", "补充条件", "双人复核")):
        sheet[cell] = value
    changed = BytesIO()
    book.save(changed)
    book.close()
    pack.taxonomy[0].description = "补充说明"
    framework.industry_levels[0].access = "局部授权"
    pack.detection_clues[0].field_name_keywords = ["证件号", "sfzh", "id_no,legacy"]
    pack.escalation_and_important_rules.important_data_clues[0].description = "补充条件"
    pack.protection_controls[0].summary = "双人复核"
    assert import_excel(changed.getvalue()).model_dump() == pack.model_dump()


def test_sector_specific_rules():
    assert {p.stem for p in BUILTIN_DIR.glob("*.yaml")} == set(BUILTINS)
    _, yd, jt, jr, hc, zj = map(load_builtin, BUILTINS)
    assert "报批稿" in yd.meta.notes
    assert {("specific_group", "people", 100000), ("is_pi", "people", 1000000)} <= {
        (t.condition, t.unit, t.minimum) for t in yd.escalation_and_important_rules.scale_triggers
    }
    controls = {(c.level, c.stage): c for c in jt.protection_controls}
    assert "不公开" in controls["IMP", "公开"].summary
    assert "第四级" in controls["CORE", "等保"].summary
    assert "5.3.3 g)" in controls["T3", "公开"].basis
    five = jr.grading_framework.gb_mapping["F5"]
    assert five.gb_level == "important" and five.review_options == ["important", "core"]
    assert all(m.gb_level == "general" for m in hc.grading_framework.gb_mapping.values())
    assert any("遗传资源" in c.description for c in hc.escalation_and_important_rules.important_data_clues)
    assert zj.grading_framework.public_attributes[1].open_attrs == ["受限开放", "无条件开放"]
    assert zj.grading_framework.public_attributes[-1].share_attr == "不共享"


def test_invalid_cross_references_and_structures():
    data = load_builtin().model_dump()
    assert data["grading_framework"]["gb_mapping"].keys() == {"G1", "G2", "G3", "G4", "IMP", "CORE"}
    bad_fields = [
        (("taxonomy", 0, "code"), "GB-PHONE"),
        (("taxonomy", 0, "default_industry_level"), "unknown"),
        (("taxonomy", 0, "l2"), None),
        (("taxonomy", 0, "default_flags", "is_pi"), False),
        (("grading_framework", "industry_levels", 0, "rank"), 2),
        (("grading_framework", "gb_mapping"), {}),
        (("grading_framework", "gb_mapping", "IMP", "gb_sub_level"), 3),
        (("grading_framework", "floor_rules", 0, "min_level"), "missing"),
        (("detection_clues", 0, "cat_code"), "unbound"),
        (("detection_clues", 0, "field_name_regex"), ["["]),
        (("detection_clues", 0, "sample_value_regex", 0, "threshold"), 1.01),
        (("escalation_and_important_rules", "derived_rules"), {}),
        (("escalation_and_important_rules", "important_data_clues", 0, "clause"), "G-b"),
        (("escalation_and_important_rules", "important_data_clues", 1, "cat_codes"), ["not-found"]),
        (("protection_controls", 0, "stage"), "其他"),
        (("protection_controls", 0, "basis"), "   "),
        (("protection_controls",), data["protection_controls"][:-1]),
        (("meta", "notes"), "api_key=example-structured-value"),
        (("meta", "raw_samples"), ["reject"]),
    ]
    for path, value in bad_fields:
        record = load_builtin().model_dump()
        obj = record
        for part in path[:-1]:
            obj = obj[part]
        obj[path[-1]] = value
        with pytest.raises(ValidationError):
            RulePack.model_validate(record)
    with pytest.raises(ValueError, match="重复"):
        parse_yaml(b"name: one\nname: two")
    with pytest.raises(ValueError, match="别名"):
        parse_yaml(b"x: &test [1]\ny: *test")


def test_excel_rejects_bad_cells_and_does_not_execute_descriptions():
    pack = load_builtin()
    pack.taxonomy[0].description = "=1+2"
    raw = export_excel(pack)
    assert import_excel(raw) == pack
    for cell, value in (("F3", "=1+2"), ("G3", "wrong"), ("A2", "编号已改"), ("H3", "maybe")):
        book = load_workbook(BytesIO(raw))
        book.worksheets[0][cell] = value
        data = BytesIO()
        book.save(data)
        book.close()
        with pytest.raises(ValueError):
            import_excel(data.getvalue())
    with pytest.raises(ValueError):
        import_excel(b"broken")


@pytest.mark.parametrize("n", (2, 3, 4))
def test_general_subdivision_templates(n, tmp_path):
    pack = RuleLibrary(tmp_path).compose(GB, divisions=n)
    assert len(pack.grading_framework.industry_levels) == n + 2
    assert pack.taxonomy[0].default_industry_level == f"G{n}"
    assert import_excel(export_excel(pack)) == pack


def test_team_reuse_is_scrubbed_and_does_not_mutate_other_projects(tmp_path):
    library = RuleLibrary(tmp_path / "rule_packs/custom")
    manager = ProjectManager(tmp_path / "projects")
    project = manager.create_project("alpha-site", "蓝云一期", customer_name="蓝云公司", owner="王老师")
    project.repositories.create("systems", {"name": "蓝云客服平台"})
    source = load_builtin(BUILTINS[2])
    derived = library.derive(project, BUILTINS[2], actor="审核员", overlays=[ZJ, GB])
    assert derived.grading_framework.industry_levels == source.grading_framework.industry_levels
    assert len(derived.taxonomy) > len(source.taxonomy)
    assert len(derived.grading_framework.public_attributes) == 4
    assert manager.open_project("alpha-site").metadata.rule_packs == [BUILTINS[2], ZJ, GB]
    loaded, revision = load_project(project)
    assert loaded == derived
    loaded.meta.notes = "蓝云公司 · 蓝云一期 · 王老师"
    loaded.detection_clues[0].field_name_keywords.extend(["蓝云客服平台", "alpha-site"])
    revision = save_project(project, loaded, actor="审核员", revision=revision)
    team = library.save_team(project, "sector", "交通团队版", actor="审核员", revision=revision)
    team_text = (library.custom_dir / "sector.yaml").read_text(encoding="utf-8")
    for label in ("蓝云公司", "蓝云一期", "蓝云客服平台", "王老师", "alpha-site"):
        assert label not in team_text
    assert library.catalog()[-1]["source"] == "custom"
    assert library.load("sector") == team
    assert library.derive(manager.create_project("beta", "下一项目"), "sector", actor="乙").taxonomy == team.taxonomy
    with pytest.raises(FileExistsError):
        library.save_team(project, "sector", "同编号", actor="甲", revision=revision)
    with pytest.raises(ValueError):
        library.save_team(project, GB, "内置", actor="甲", revision=revision)
    with pytest.raises(ValueError):
        library.load("../other")
    assert load_project(project) == (loaded, revision)
    assert load_builtin(BUILTINS[2]) == source
    assert [entry["action"] for entry in project.journal.entries()] == [
        "rule_derive", "rule_edit", "rule_save_team"
    ]


def test_short_identifiers_do_not_break_shared_codes_or_reference_text(tmp_path):
    library = RuleLibrary(tmp_path / "team")
    project = ProjectManager(tmp_path / "projects").create_project(
        "p", "01", customer_name="悦海", owner="李"
    )
    project.repositories.create("systems", {"name": "CRM"})
    original = load_builtin(BUILTINS[1])
    pack = original.model_copy(deep=True)
    pack.meta.notes = "p / 01 / 李 / 悦海客户 / CRM系统 / phone / 2017"
    pack.detection_clues[0].field_name_keywords.append("crm_custom_id")
    revision = save_project(project, pack, actor="测试", revision=None)
    team = library.save_team(project, "public_rules", "悦海电信", actor="测试", revision=revision)
    assert team.meta.notes == "已隐去 / 已隐去 / 已隐去 / 已隐去客户 / 已隐去系统 / phone / 2017"
    assert team.meta.name == "已隐去电信"
    assert team.detection_clues[0].field_name_keywords[-1] == "已隐去_custom_id"
    assert team.detection_clues[0].sample_value_regex == original.detection_clues[0].sample_value_regex
    assert team.grading_framework == original.grading_framework
    assert team.taxonomy == original.taxonomy
    assert team.escalation_and_important_rules == original.escalation_and_important_rules
    assert team.protection_controls == original.protection_controls
    assert load_project(project)[0] == pack


def test_renaming_updates_references_without_reordering_and_deletion_checks_links():
    pack = load_builtin()
    before = pack.taxonomy[0].code
    pack.escalation_and_important_rules.important_data_clues[0].cat_codes = [before]
    node = pack.taxonomy[0].model_copy(update={"code": "AC-100"})
    clue = pack.detection_clues[0].model_copy(update={"cat_code": node.code})
    edited = edit_category(pack, before, node, clue)
    assert edited.taxonomy[0] == node and edited.detection_clues[0] == clue
    assert edited.escalation_and_important_rules.important_data_clues[0].cat_codes == [node.code]
    with pytest.raises(ValueError, match="引用不存在"):
        edit_category(edited, node.code, None, None)
    assert pack.taxonomy[0].code == before


def test_optimistic_write_and_journal_failure_rollback(tmp_path):
    project = ProjectManager(tmp_path).create_project("work", "交付")
    pack = RuleLibrary().derive(project, GB, actor="林工")
    _, revision = load_project(project)
    def commit(n):
        updated = pack.model_copy(deep=True)
        updated.meta.name = f"版本{n}"
        try:
            save_project(project, updated, actor="林工", revision=revision)
            return True
        except Conflict:
            return False
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sum(workers.map(commit, range(2))) == 1
    previous = load_project(project)
    meta = (project.path / "project.yaml").read_bytes()
    with project.journal.path.open("ab") as stream:
        stream.write(b"partial")
    with pytest.raises(ValueError):
        RuleLibrary().derive(project, ZJ, actor="林工", revision=previous[1])
    assert load_project(project) == previous
    assert (project.path / "project.yaml").read_bytes() == meta
