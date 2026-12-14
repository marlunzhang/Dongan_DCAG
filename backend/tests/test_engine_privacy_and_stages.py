from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from app.engine.llm_adapter import (
    LLMAdapter,
    LLMConfig,
    PayloadSanitizer,
    PrivacyViolationError,
    probe_llm,
)
from app.engine.stage1_rules import Stage1RuleEngine
from app.engine.stage2_llm import (
    BM25CategoryPruner,
    build_stage2_batches,
    execute_stage2,
)
from app.engine.stage3_aggregate import (
    execute_stage3,
    resolve_important_candidate,
    sync_manual_asset_level,
)
from app.rules.loader import load_builtin
from app.rules.schema import Category, DetectionClue, RulePack
from app.store.project_manager import ProjectManager


def _clean_raw_batch() -> dict:
    return {
        "system_name": "核心CRM",
        "business_line": "客运",
        "schema_name": "app",
        "table_name": "t_customer",
        "table_comment": "客户表",
        "fields": [
            {
                "uid": "fld-1",
                "column_name": "ext_01",
                "data_type": "VARCHAR(32)",
                "column_comment": "扩展列",
                "sample_pattern_tags": ["cn_phone:0.96"],
            }
        ],
        "candidate_categories": [
            {
                "code": "GB-PHONE",
                "path": "用户数据 / 个人信息 / 联系电话",
                "description": "自然人手机号",
                "semantic_guide": "个人联系方式",
                "default_level": "G3",
            }
        ],
    }


def test_payload_sanitizer_blocks_dirty_sample_and_secret_objects_before_network():
    """M3 Security Exit Gate #1: dirty objects carrying sample values or secrets are rejected."""
    called = 0

    def must_not_be_called(_sys: str, _batch: dict, _repair: str | None) -> str:
        nonlocal called
        called += 1
        return '{"items":[]}'

    adapter = LLMAdapter(
        LLMConfig(mode="local_ollama"),
        completion_hook=must_not_be_called,
    )

    dirty_cases = [
        # Top-level sample rows
        {**_clean_raw_batch(), "sample_rows": [["110105199001011234", "13800138000"]]},
        # Nested field raw_samples
        {
            **_clean_raw_batch(),
            "fields": [{**_clean_raw_batch()["fields"][0], "raw_samples": ["13800138000"]}],
        },
        # Chinese dirty key
        {
            **_clean_raw_batch(),
            "fields": [{**_clean_raw_batch()["fields"][0], "原始样本": "张三"}],
        },
        # Malicious raw value stuffed into sample_pattern_tags
        {
            **_clean_raw_batch(),
            "fields": [{**_clean_raw_batch()["fields"][0], "sample_pattern_tags": ["110105199001011234"]}],
        },
        # Secret / credential injected into payload
        {**_clean_raw_batch(), "db_password": "plain-secret-password"},
        {**_clean_raw_batch(), "api_key": "sk-live-secret-999"},
    ]

    for dirty in dirty_cases:
        with pytest.raises(PrivacyViolationError):
            adapter.complete_sanitized(
                system_prompt="sys",
                raw_batch=dirty,
                batch_kind="table_fields",
            )
    assert called == 0

    # Extra non-whitelisted harmless keys are physically stripped by allowlist constructor
    with_extra = {
        **_clean_raw_batch(),
        "unknown_top_meta": "MUST_BE_STRIPPED",
        "fields": [{**_clean_raw_batch()["fields"][0], "internal_note": "MUST_BE_STRIPPED"}],
    }
    sanitized = PayloadSanitizer.sanitize_table_batch(with_extra, strict=True)
    dumped = json.dumps(sanitized.model_dump(), ensure_ascii=False)
    assert "MUST_BE_STRIPPED" not in dumped
    assert "cn_phone:0.96" in dumped


def test_probe_llm_three_modes_without_leaking_credentials():
    assert probe_llm(LLMConfig(mode="rules_only"))["available"] is True

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://llm.internal/v1/models":
            assert request.headers.get("authorization") == "Bearer secret-key-771"
            return httpx.Response(200, json={"data": [{"id": "qwen2.5:14b"}]})
        raise httpx.ConnectError("connection refused", request=request)

    transport = httpx.MockTransport(handler)
    remote = probe_llm(
        LLMConfig(mode="remote_api", endpoint="https://llm.internal/v1", model="qwen2.5:14b"),
        credential=SecretStr("secret-key-771"),
        transport=transport,
    )
    assert remote["available"] is True and remote["model_present"] is True
    assert "secret-key-771" not in json.dumps(remote, ensure_ascii=False)

    offline = probe_llm(LLMConfig(mode="local_ollama"), transport=transport)
    assert offline["available"] is False
    assert "纯规则降级模式" in offline["detail"]


def test_stage1_pinyin_normalization_sample_tags_excludes_and_fieldless():
    pack = load_builtin("gb_43697_general")
    s1 = Stage1RuleEngine(pack)

    # Pinyin abbreviation with vendor prefix
    m_sfz = s1.match_field({"column_name": "kh_sfzh", "column_comment": None, "sample_pattern_tags": []})
    assert m_sfz is not None and m_sfz.cat_code == "GB-ID" and m_sfz.confidence >= 0.85

    # Sample tag takes deterministic priority with judge_source='sample'
    m_sample = s1.match_field({
        "column_name": "ext_col_9",
        "column_comment": "备用字段",
        "sample_pattern_tags": ["cn_id_card:0.98"],
    })
    assert m_sample is not None and m_sample.cat_code == "GB-ID" and m_sample.judge_source == "sample"

    # Pinyin phone & camelCase
    m_phone = s1.match_field({"column_name": "kh_lxdh", "column_comment": None, "sample_pattern_tags": []})
    assert m_phone is not None and m_phone.cat_code == "GB-PHONE"

    # Exclusion keywords must prevent false positives!
    assert s1.match_field({"column_name": "update_time", "column_comment": "更新时间"}) is None
    assert s1.match_field({"column_name": "id_type", "column_comment": "证件类型"}) is None
    assert s1.match_field({"column_name": "company_name", "column_comment": "企业名称"}) is None
    assert s1.match_field({"column_name": "password_time", "column_comment": "密码修改时间"}) is None
    assert s1.match_field({"column_name": "ip_address", "column_comment": "IP地址"}) is None

    # Fieldless asset screening
    m_api = s1.match_fieldless_asset({
        "table_name": "居民身份证号核验接口",
        "asset_desc": "提供自然人身份证号与实名一致性核验",
    })
    assert m_api is not None and m_api.cat_code == "GB-ID"


def test_stage2_bm25_pruning_wide_table_chunking_and_retry_on_bad_code(tmp_path):
    # Expand GB pack beyond 60 categories to verify BM25 Top-25 pruning
    base = load_builtin("gb_43697_general")
    extra_cats = list(base.taxonomy)
    extra_clues = list(base.detection_clues)
    for i in range(60):
        code = f"GB-EXT-{i:03d}"
        extra_cats.append(
            Category(
                code=code, l1="扩展域", l2=f"子类{i}", description=f"通用业务扩展分类{i}",
                default_industry_level="G1", basis="测试扩展",
            )
        )
        extra_clues.append(
            DetectionClue(
                cat_code=code, field_name_keywords=[f"ext_kw_{i}"], semantic_guide=f"扩展语义{i}"
            )
        )
    large_pack = RulePack.model_validate({
        **base.model_dump(),
        "taxonomy": [c.model_dump() for c in extra_cats],
        "detection_clues": [c.model_dump() for c in extra_clues],
    })
    assert len(large_pack.taxonomy) > 60

    pruner = BM25CategoryPruner(large_pack)
    pruned = pruner.select("客户手机号码 联系电话 居民身份证号 电子邮箱")
    assert len(pruned) == 25
    pruned_codes = {c["code"] for c in pruned}
    assert {"GB-PHONE", "GB-ID", "GB-MAIL"} <= pruned_codes

    # Wide table (85 fields) -> 3 batches: 40 + 40 + 5
    project = ProjectManager(tmp_path / "projects").create_project("s2-test", "Stage2测试")
    repo = project.repositories
    sys_row = repo.create("systems", {"name": "宽表系统"})
    tbl = repo.create("assets_tables", {"system_id": sys_row["id"], "table_name": "wide_tbl"})
    f_uids = []
    for i in range(85):
        f = repo.create("assets_fields", {
            "system_id": sys_row["id"], "table_uid": tbl["table_uid"], "column_name": f"col_{i:03d}",
        })
        f_uids.append(f["field_uid"])

    fields_rows = repo.list("assets_fields", filters={"table_uid": tbl["table_uid"]}, limit=500)
    batches = build_stage2_batches(
        systems_by_id={sys_row["id"]: sys_row},
        tables=[tbl],
        fields_by_table={tbl["table_uid"]: fields_rows},
        rule_pack=large_pack,
        pruner=pruner,
    )
    assert [len(b.expected_uids) for b in batches] == [40, 40, 5]
    assert all(len(b.raw_batch["candidate_categories"]) == 25 for b in batches)

    # Batch 1 fabricates illegal cat_code once -> retries once -> succeeds!
    # Batch 2 fails JSON twice -> isolated pending, does not block Batch 3!
    first_batch_uid = batches[0].expected_uids[0]
    second_batch_uid = batches[1].expected_uids[0]
    call_log: list[tuple[str, bool]] = []

    def mock_http(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_payload = json.loads(body["messages"][1]["content"])
        is_retry = len(body["messages"]) > 2
        t_fields = user_payload["fields"]
        uids_in_batch = {f["uid"] for f in t_fields}
        call_log.append((t_fields[0]["uid"], is_retry))
        allowed_first = user_payload["candidate_categories"][0]["code"]

        if first_batch_uid in uids_in_batch and not is_retry:
            # Fabricate invalid cat_code on first try
            resp_items = [{"uid": first_batch_uid, "cat_code": "INVALID-FAKE-999", "confidence": 0.9, "is_pi": False, "is_sensitive_pi": False, "rationale": "bad"}]
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"items": resp_items})}}]})
        if second_batch_uid in uids_in_batch:
            # Always broken JSON on batch 2
            return httpx.Response(200, json={"choices": [{"message": {"content": "NOT VALID JSON {"}}]})
        resp_items = [
            {"uid": f["uid"], "cat_code": allowed_first, "confidence": 0.86, "is_pi": False, "is_sensitive_pi": False, "rationale": "上下文匹配"}
            for f in t_fields
        ]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"items": resp_items})}}]})

    adapter = LLMAdapter(
        LLMConfig(mode="local_ollama"),
        transport=httpx.MockTransport(mock_http),
    )
    stats = execute_stage2(
        database=project.database,
        rule_pack=large_pack,
        batches=batches,
        adapter=adapter,
    )
    assert stats.batches_completed == 2
    assert stats.batches_failed == 1
    assert stats.retries == 2  # 1 retry for batch 1 (succeeded), 1 retry for batch 2 (failed)
    assert stats.fields_classified == 45  # 40 from batch 1 + 5 from batch 3


def test_stage3_floor_rules_finance_f5_pending_core_excluded_filter_and_bidirectional_sync(tmp_path):
    pack = load_builtin("finance_jrt0197")
    project = ProjectManager(tmp_path / "projects").create_project("s3-test", "Stage3金融测试")
    repo = project.repositories
    sys_row = repo.create("systems", {"name": "核心银行系统"})

    # Table 1: 1.5M-row customer table (triggers scale_threshold) + an excluded F5 field (must NOT elevate table!)
    tbl_pi = repo.create("assets_tables", {
        "system_id": sys_row["id"], "table_name": "t_customer_big", "table_comment": "百万客户资料表",
        "row_count_est": 1_500_000,
    })
    f_phone = repo.create("assets_fields", {
        "system_id": sys_row["id"], "table_uid": tbl_pi["table_uid"],
        "column_name": "mobile", "cat_code": "JR-PHONE", "industry_level": "F1",  # artificially low -> floor upgrades to F2
        "is_pi": 1, "is_sensitive_pi": 0,
    })
    f_id = repo.create("assets_fields", {
        "system_id": sys_row["id"], "table_uid": tbl_pi["table_uid"],
        "column_name": "sfzh", "cat_code": "JR-ID", "industry_level": "F2",  # sensitive_pi -> floor upgrades to F4!
        "is_pi": 1, "is_sensitive_pi": 1,
    })
    # Excluded field with F5 must NOT affect table aggregation!
    repo.create("assets_fields", {
        "system_id": sys_row["id"], "table_uid": tbl_pi["table_uid"],
        "column_name": "removed_secret", "cat_code": "JR-ID", "industry_level": "F5",
        "excluded": 1, "exclude_reason": "仅字典软排除",
    })

    # Table 2: Table with active F5 field (multi-option pending core!) + Appendix G keyword
    tbl_f5 = repo.create("assets_tables", {
        "system_id": sys_row["id"], "table_name": "t_clearing_core", "table_comment": "关基拓扑与清算核心参数",
    })
    f_f5 = repo.create("assets_fields", {
        "system_id": sys_row["id"], "table_uid": tbl_f5["table_uid"],
        "column_name": "settlement_key", "cat_code": "JR-TX", "industry_level": "F5",
    })

    s3 = execute_stage3(project, pack)
    assert s3.floor_upgrades >= 2
    assert s3.candidates_created >= 2

    # Verify floor upgrades & excluded field filtering on tbl_pi
    phone_after = repo.get("assets_fields", f_phone["field_uid"])
    id_after = repo.get("assets_fields", f_id["field_uid"])
    assert phone_after["industry_level"] == "F2" and phone_after["gb_level"] == "general"
    assert id_after["industry_level"] == "F4" and id_after["gb_level"] == "general" and id_after["gb_sub_level"] == "4"

    tbl_pi_after = repo.get("assets_tables", tbl_pi["table_uid"])
    assert tbl_pi_after["auto_industry_level"] == "F4"  # Excluded F5 ignored!
    assert tbl_pi_after["auto_gb_level"] == "general"

    # Verify F5 multi-option pending core defaulted to important + created field_group candidate
    f5_after = repo.get("assets_fields", f_f5["field_uid"])
    assert f5_after["gb_level"] == "important"

    cands = repo.list("important_data_candidates", filters={"system_id": sys_row["id"]})
    big_cand = next(c for c in cands if c["scope_type"] == "table" and tbl_pi["table_uid"] in c["ref_uids"])
    f5_cand = next(c for c in cands if c["scope_type"] == "field_group" and f_f5["field_uid"] in c["ref_uids"])
    assert big_cand["conclusion"] == "pending"
    assert f5_cand["conclusion"] == "pending"

    # Forward sync (table aggregation): confirming big_cand -> ONLY sets override_gb_level, NEVER mutates child fields!
    resolve_important_candidate(
        project, big_cand["id"], conclusion="confirmed_important",
        reason="汇聚超过百万自然人个人信息，构成重要数据", actor="张工", rule_pack=pack,
    )
    tbl_pi_confirmed = repo.get("assets_tables", tbl_pi["table_uid"])
    assert tbl_pi_confirmed["override_gb_level"] == "important"
    assert tbl_pi_confirmed["locked_by_human"] == 1
    assert repo.get("assets_fields", f_phone["field_uid"])["gb_level"] == "general"
    assert repo.get("assets_fields", f_id["field_uid"])["gb_level"] == "general"

    # Forward sync (field_group): confirming f5_cand as core -> updates field AND recomputes parent table!
    resolve_important_candidate(
        project, f5_cand["id"], conclusion="confirmed_core",
        reason="涉及国家金融清算核心运行参数", actor="张工", rule_pack=pack,
    )
    assert repo.get("assets_fields", f_f5["field_uid"])["gb_level"] == "core"
    assert repo.get("assets_tables", tbl_f5["table_uid"])["auto_gb_level"] == "core"

    # Reverse sync: manually marking a normal field as important auto-creates important_data_candidates entry
    rev = sync_manual_asset_level(
        project, entity="assets_fields", uid=f_id["field_uid"],
        gb_level="important", reason="专项业务核定为重要字段", actor="李工", rule_pack=pack,
    )
    assert rev["candidate_id"] is not None
    rev_cand = repo.get("important_data_candidates", rev["candidate_id"])
    assert rev_cand["conclusion"] == "confirmed_important"
    assert rev_cand["ref_uids"] == [f_id["field_uid"]]
