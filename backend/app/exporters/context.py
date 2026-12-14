"""Unified single-source-of-truth snapshot shared by all 4 deliverables for 100% numeric reconciliation."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.review.service import run_consistency_check
from app.rules.schema import RulePack
from app.store.project_manager import ProjectWorkspace


BUILTIN_TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates" / "builtin"
if not BUILTIN_TEMPLATES_DIR.is_dir():
    from templates import BUILTIN_TEMPLATES_DIR  # type: ignore[no-redef]

GB_LABELS = {"core": "核心数据", "important": "重要数据", "general": "一般数据"}
SCOPE_LABELS = {"table": "表/汇聚级", "field_group": "字段级", "system_dataset": "系统数据集级"}
CONCLUSION_LABELS = {
    "pending": "待人工核定",
    "confirmed_important": "重要数据（已确认）",
    "confirmed_core": "核心数据（已确认）",
    "excluded": "已排除",
}


@dataclass
class DeliveryContext:
    project: ProjectWorkspace
    rule_pack: RulePack
    system_id: str | None
    scope_label: str
    generated_date: str
    systems: list[dict[str, Any]]
    systems_by_id: dict[str, dict[str, Any]]
    active_tables: list[dict[str, Any]]
    active_fields: list[dict[str, Any]]
    candidates: list[dict[str, Any]]
    confirmed_candidates: list[dict[str, Any]]
    level_names: dict[str, str]
    level_gb: dict[str, str]
    controls_by_level: dict[str, list[dict[str, str]]]
    protection_groups: list[dict[str, Any]]
    category_dist: list[dict[str, Any]]
    gb_dist: list[dict[str, Any]]
    industry_dist: list[dict[str, Any]]
    consistency: dict[str, Any]
    stats: dict[str, Any]


def build_delivery_context(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
) -> DeliveryContext:
    """Gather all active tables, fields, candidates, and reconciled statistics in one read pass."""
    level_names = {lvl.code: lvl.name for lvl in rule_pack.grading_framework.industry_levels}
    level_gb = {code: m.gb_level for code, m in rule_pack.grading_framework.gb_mapping.items()}
    controls_by_level: dict[str, list[dict[str, str]]] = {}
    for ctrl in rule_pack.protection_controls:
        controls_by_level.setdefault(ctrl.level, []).append(
            {"stage": ctrl.stage, "summary": ctrl.summary, "basis": ctrl.basis}
        )

    sys_clause = "WHERE id = ?" if system_id else ""
    t_clause = "AND t.system_id = ?" if system_id else ""
    f_clause = "AND f.system_id = ?" if system_id else ""
    c_clause = "WHERE c.system_id = ?" if system_id else ""
    s_clause = "WHERE system_id = ?" if system_id else ""
    params = (system_id,) if system_id else ()

    with project.database.connection() as conn:
        systems_raw = [
            dict(r) for r in conn.execute(f"SELECT * FROM systems {sys_clause} ORDER BY name", params).fetchall()
        ]
        if system_id and not systems_raw:
            raise FileNotFoundError("指定的业务系统不存在")
        for s in systems_raw:
            s["default_mgmt_attrs_json"] = json.loads(s.get("default_mgmt_attrs_json") or "{}")

        active_tables = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT t.*, s.name AS system_name, s.business_line, s.owner_dept, s.owner_person
                FROM assets_tables t
                JOIN systems s ON s.id = t.system_id
                WHERE t.excluded = 0 {t_clause}
                ORDER BY s.name, COALESCE(t.schema_name, ''), t.table_name
                """,
                params,
            ).fetchall()
        ]
        for t in active_tables:
            t["involved_cat_codes"] = json.loads(t.get("involved_cat_codes") or "[]")
            t["mgmt_attrs_json"] = json.loads(t.get("mgmt_attrs_json") or "{}")

        active_fields = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT f.*, s.name AS system_name, s.business_line, s.owner_dept, s.owner_person,
                       t.schema_name, t.table_name, t.table_comment, t.row_count_est,
                       t.update_freq, t.retention_period, t.storage_location, t.mgmt_attrs_json
                FROM assets_fields f
                JOIN assets_tables t ON t.table_uid = f.table_uid
                JOIN systems s ON s.id = f.system_id
                WHERE f.excluded = 0 AND t.excluded = 0 {f_clause}
                ORDER BY s.name, COALESCE(t.schema_name, ''), t.table_name, f.column_name
                """,
                params,
            ).fetchall()
        ]
        for f in active_fields:
            f["sample_pattern_tags"] = json.loads(f.get("sample_pattern_tags") or "[]")
            f["mgmt_attrs_json"] = json.loads(f.get("mgmt_attrs_json") or "{}")

        candidates = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT c.*, s.name AS system_name, s.business_line, s.owner_dept
                FROM important_data_candidates c
                JOIN systems s ON s.id = c.system_id
                {c_clause}
                ORDER BY
                    CASE c.conclusion WHEN 'confirmed_core' THEN 1 WHEN 'confirmed_important' THEN 2 WHEN 'pending' THEN 3 ELSE 4 END,
                    s.name, c.data_name
                """,
                params,
            ).fetchall()
        ]
        for c in candidates:
            c["ref_uids"] = json.loads(c.get("ref_uids") or "[]")
            c["matched_clauses"] = json.loads(c.get("matched_clauses") or "[]")
            c["scope_label"] = SCOPE_LABELS.get(c["scope_type"], c["scope_type"])
            c["conclusion_label"] = CONCLUSION_LABELS.get(c["conclusion"], c["conclusion"])

        excl_tables = int(
            conn.execute(
                f"SELECT COUNT(*) FROM assets_tables t WHERE t.excluded = 1 {t_clause}", params
            ).fetchone()[0]
        )
        excl_fields = int(
            conn.execute(
                f"SELECT COUNT(*) FROM assets_fields f WHERE f.excluded = 1 {f_clause}", params
            ).fetchone()[0]
        )
        diff_rows = conn.execute(
            f"""
            SELECT dict_diff_status AS st, COUNT(*) AS cnt
            FROM assets_fields f
            WHERE dict_diff_status IS NOT NULL {f_clause}
            GROUP BY dict_diff_status
            """,
            params,
        ).fetchall()
        src_rows = conn.execute(
            f"SELECT source_type, COUNT(*) AS cnt FROM data_sources {s_clause} GROUP BY source_type",
            params,
        ).fetchall()

    systems_by_id = {str(s["id"]): s for s in systems_raw}
    tbl_count_by_sys = Counter(str(t["system_id"]) for t in active_tables)
    fld_count_by_sys = Counter(str(f["system_id"]) for f in active_fields)
    for s in systems_raw:
        s["active_tables"] = tbl_count_by_sys[str(s["id"])]
        s["active_fields"] = fld_count_by_sys[str(s["id"])]

    # Category distribution (active fields)
    cat_groups: dict[str, dict[str, int]] = {}
    for f in active_fields:
        l1 = f.get("cat_l1") or "未分类"
        g = cat_groups.setdefault(l1, {"count": 0, "pi_count": 0, "sensitive_pi_count": 0, "public_count": 0})
        g["count"] += 1
        if f.get("is_pi") == 1:
            g["pi_count"] += 1
        if f.get("is_sensitive_pi") == 1:
            g["sensitive_pi_count"] += 1
        if f.get("is_public_data") == 1:
            g["public_count"] += 1
    total_f = len(active_fields)
    category_dist = [
        {
            "l1": l1,
            "count": g["count"],
            "pct": round(g["count"] / total_f * 100, 1) if total_f else 0.0,
            "pi_count": g["pi_count"],
            "sensitive_pi_count": g["sensitive_pi_count"],
            "public_count": g["public_count"],
        }
        for l1, g in sorted(cat_groups.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
    ]

    # GB and Industry level distributions (reconciled identically across tables & fields)
    gb_tbl_counts: Counter[str] = Counter()
    ind_tbl_counts: Counter[str] = Counter()
    ind_systems: dict[str, set[str]] = {}
    for t in active_tables:
        eff_gb = t.get("override_gb_level") or t.get("auto_gb_level") or "ungraded"
        eff_ind = t.get("override_industry_level") or t.get("auto_industry_level") or "ungraded"
        gb_tbl_counts[eff_gb] += 1
        ind_tbl_counts[eff_ind] += 1
        ind_systems.setdefault(eff_ind, set()).add(str(t["system_name"]))

    gb_fld_counts: Counter[str] = Counter()
    ind_fld_counts: Counter[str] = Counter()
    for f in active_fields:
        gb_fld_counts[f.get("gb_level") or "ungraded"] += 1
        ind_lvl = f.get("industry_level") or "ungraded"
        ind_fld_counts[ind_lvl] += 1
        ind_systems.setdefault(ind_lvl, set()).add(str(f["system_name"]))

    gb_dist = [
        {"code": "core", "label": "核心数据", "table_count": gb_tbl_counts["core"], "field_count": gb_fld_counts["core"], "note": "含表级覆写确认核心数据"},
        {"code": "important", "label": "重要数据", "table_count": gb_tbl_counts["important"], "field_count": gb_fld_counts["important"], "note": "含汇聚型表级覆写确认重要数据"},
        {"code": "general", "label": "一般数据", "table_count": gb_tbl_counts["general"], "field_count": gb_fld_counts["general"], "note": "按行业/一般细分级实施分级保护"},
        {"code": "ungraded", "label": "未定级/待复核", "table_count": gb_tbl_counts["ungraded"], "field_count": gb_fld_counts["ungraded"], "note": "待补充分类分级"},
    ]

    industry_dist = []
    for lvl in reversed(rule_pack.grading_framework.industry_levels):
        industry_dist.append({
            "code": lvl.code,
            "name": lvl.name,
            "rank": lvl.rank,
            "table_count": ind_tbl_counts[lvl.code],
            "field_count": ind_fld_counts[lvl.code],
            "gb_label": GB_LABELS.get(level_gb.get(lvl.code, ""), "-"),
            "systems": sorted(ind_systems.get(lvl.code, set())),
        })
    if ind_tbl_counts["ungraded"] or ind_fld_counts["ungraded"]:
        industry_dist.append({
            "code": "未定级",
            "name": "待补充",
            "rank": 0,
            "table_count": ind_tbl_counts["ungraded"],
            "field_count": ind_fld_counts["ungraded"],
            "gb_label": "-",
            "systems": sorted(ind_systems.get("ungraded", set())),
        })

    # Protection groups for levels actually hit (or all levels if project has no hits yet)
    hit_levels = [
        lvl for lvl in reversed(rule_pack.grading_framework.industry_levels)
        if ind_tbl_counts[lvl.code] > 0 or ind_fld_counts[lvl.code] > 0
    ]
    if not hit_levels:
        hit_levels = list(reversed(rule_pack.grading_framework.industry_levels))
    protection_groups = [
        {
            "level_code": lvl.code,
            "level_name": lvl.name,
            "gb_label": GB_LABELS.get(level_gb.get(lvl.code, ""), "-"),
            "table_count": ind_tbl_counts[lvl.code],
            "field_count": ind_fld_counts[lvl.code],
            "system_count": len(ind_systems.get(lvl.code, set())),
            "systems": sorted(ind_systems.get(lvl.code, set())),
            "controls": controls_by_level.get(lvl.code, []),
        }
        for lvl in hit_levels
    ]

    confirmed_candidates = [c for c in candidates if c["conclusion"] in ("confirmed_core", "confirmed_important")]
    kind_counts = Counter(str(t["asset_kind"]) for t in active_tables)
    classified_fields = sum(1 for f in active_fields if f.get("cat_code"))
    pi_fields = sum(1 for f in active_fields if f.get("is_pi") == 1)
    sens_pi_fields = sum(1 for f in active_fields if f.get("is_sensitive_pi") == 1)
    pub_fields = sum(1 for f in active_fields if f.get("is_public_data") == 1)

    diff_map = {"matched": 0, "mismatch": 0, "db_only": 0, "dict_only": 0}
    for r in diff_rows:
        if r["st"] in diff_map:
            diff_map[r["st"]] = int(r["cnt"])

    stats = {
        "system_count": len(systems_raw),
        "active_tables_total": len(active_tables),
        "active_rel_tables": kind_counts["table"] + kind_counts["view"],
        "active_fieldless": kind_counts["file"] + kind_counts["api"] + kind_counts["derived"],
        "kind_counts": {k: kind_counts[k] for k in ("table", "view", "file", "api", "derived")},
        "active_fields": total_f,
        "classified_fields": classified_fields,
        "classified_pct": round(classified_fields / total_f * 100, 1) if total_f else 0.0,
        "excluded_tables": excl_tables,
        "excluded_fields": excl_fields,
        "pi_fields": pi_fields,
        "pi_pct": round(pi_fields / total_f * 100, 1) if total_f else 0.0,
        "sensitive_pi_fields": sens_pi_fields,
        "public_fields": pub_fields,
        "candidates_total": len(candidates),
        "confirmed_core": sum(1 for c in candidates if c["conclusion"] == "confirmed_core"),
        "confirmed_important": sum(1 for c in candidates if c["conclusion"] == "confirmed_important"),
        "pending_candidates": sum(1 for c in candidates if c["conclusion"] == "pending"),
        "excluded_candidates": sum(1 for c in candidates if c["conclusion"] == "excluded"),
        "dict_diffs": diff_map,
        "source_type_counts": {str(r["source_type"]): int(r["cnt"]) for r in src_rows},
    }

    scope_label = systems_raw[0]["name"] if system_id and systems_raw else f"全项目（共 {len(systems_raw)} 个系统）"
    consistency = run_consistency_check(project, rule_pack, system_id=system_id)
    return DeliveryContext(
        project=project,
        rule_pack=rule_pack,
        system_id=system_id,
        scope_label=scope_label,
        generated_date=datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d"),
        systems=systems_raw,
        systems_by_id=systems_by_id,
        active_tables=active_tables,
        active_fields=active_fields,
        candidates=candidates,
        confirmed_candidates=confirmed_candidates,
        level_names=level_names,
        level_gb=level_gb,
        controls_by_level=controls_by_level,
        protection_groups=protection_groups,
        category_dist=category_dist,
        gb_dist=gb_dist,
        industry_dist=industry_dist,
        consistency=consistency,
        stats=stats,
    )
