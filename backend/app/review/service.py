"""High-density field review queries, batch editing, table overrides, 10% QA sampling & consistency checks."""

from __future__ import annotations

import json
import random
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Literal

from app.engine.stage3_aggregate import (
    _recompute_table_aggregation,
    _upsert_candidate,
    apply_floor_and_mapping,
)
from app.rules.schema import RulePack
from app.store.privacy import check_metadata
from app.store.project_manager import ProjectWorkspace


def query_fields(
    project: ProjectWorkspace,
    *,
    system_id: str | None = None,
    table_uid: str | None = None,
    cat_code: str | None = None,
    industry_level: str | None = None,
    gb_level: str | None = None,
    judge_source: str | None = None,
    review_status: str | None = None,
    dict_diff_status: str | None = None,
    is_pi: int | None = None,
    is_sensitive_pi: int | None = None,
    is_public_data: int | None = None,
    locked_by_human: int | None = None,
    excluded: int | None = 0,
    confidence_max: float | None = None,
    confidence_min: float | None = None,
    unclassified_only: bool = False,
    search: str | None = None,
    limit: int = 2000,
    offset: int = 0,
) -> dict[str, Any]:
    """Multi-dimensional field query tuned for 10,000+ fields (<300ms response)."""
    clauses: list[str] = []
    params: list[Any] = []

    if system_id:
        clauses.append("f.system_id = ?")
        params.append(system_id)
    if table_uid:
        clauses.append("f.table_uid = ?")
        params.append(table_uid)
    if cat_code:
        clauses.append("f.cat_code = ?")
        params.append(cat_code)
    if unclassified_only:
        clauses.append("f.cat_code IS NULL")
    if industry_level:
        clauses.append("f.industry_level = ?")
        params.append(industry_level)
    if gb_level:
        clauses.append("f.gb_level = ?")
        params.append(gb_level)
    if judge_source:
        clauses.append("f.judge_source = ?")
        params.append(judge_source)
    if review_status:
        clauses.append("f.review_status = ?")
        params.append(review_status)
    if dict_diff_status:
        clauses.append("f.dict_diff_status = ?")
        params.append(dict_diff_status)
    if is_pi is not None:
        clauses.append("f.is_pi = ?")
        params.append(is_pi)
    if is_sensitive_pi is not None:
        clauses.append("f.is_sensitive_pi = ?")
        params.append(is_sensitive_pi)
    if is_public_data is not None:
        clauses.append("f.is_public_data = ?")
        params.append(is_public_data)
    if locked_by_human is not None:
        clauses.append("f.locked_by_human = ?")
        params.append(locked_by_human)
    if excluded is not None:
        clauses.append("f.excluded = ?")
        params.append(excluded)
        if excluded == 0:
            clauses.append("t.excluded = 0")
    if confidence_max is not None:
        clauses.append("f.confidence IS NOT NULL AND f.confidence < ?")
        params.append(float(confidence_max))
    if confidence_min is not None:
        clauses.append("f.confidence IS NOT NULL AND f.confidence >= ?")
        params.append(float(confidence_min))
    if search and search.strip():
        like = f"%{search.strip()}%"
        clauses.append(
            "(f.column_name LIKE ? OR COALESCE(f.column_comment, '') LIKE ? "
            "OR t.table_name LIKE ? OR COALESCE(f.cat_code, '') LIKE ? OR COALESCE(f.rationale, '') LIKE ?)"
        )
        params.extend([like, like, like, like, like])

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(int(limit), 20000))
    safe_offset = max(0, int(offset))

    with project.database.connection() as conn:
        total = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM assets_fields f
                JOIN assets_tables t ON t.table_uid = f.table_uid
                {where}
                """,
                tuple(params),
            ).fetchone()[0]
        )
        rows = conn.execute(
            f"""
            SELECT f.field_uid, f.table_uid, f.system_id, s.name AS system_name,
                   t.schema_name, t.table_name, t.table_comment,
                   f.column_name, f.column_comment, f.data_type, f.is_pk, f.nullable,
                   f.sample_pattern_tags, f.dict_diff_status, f.excluded, f.exclude_reason,
                   f.cat_l1, f.cat_l2, f.cat_l3, f.cat_l4, f.cat_code,
                   f.is_pi, f.is_sensitive_pi, f.is_public_data, f.share_attr, f.open_attr,
                   f.industry_level, f.gb_level, f.gb_sub_level,
                   f.impact_objects, f.impact_degree, f.grading_factors,
                   f.judge_source, f.confidence, f.rationale,
                   f.review_status, f.locked_by_human, f.reviewer, f.reviewed_at, f.remarks
            FROM assets_fields f
            JOIN assets_tables t ON t.table_uid = f.table_uid
            JOIN systems s ON s.id = f.system_id
            {where}
            ORDER BY
                CASE f.gb_level WHEN 'core' THEN 1 WHEN 'important' THEN 2 WHEN 'general' THEN 3 ELSE 4 END,
                s.name, t.table_name, f.column_name
            LIMIT ? OFFSET ?
            """,
            (*params, safe_limit, safe_offset),
        ).fetchall()

        facet_row = conn.execute(
            """
            SELECT
                COUNT(*) AS active_total,
                SUM(CASE WHEN f.review_status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                SUM(CASE WHEN f.review_status IN ('confirmed', 'overridden') THEN 1 ELSE 0 END) AS reviewed_count,
                SUM(CASE WHEN f.review_status = 'flagged' THEN 1 ELSE 0 END) AS flagged_count,
                SUM(CASE WHEN f.confidence IS NOT NULL AND f.confidence < 0.7 THEN 1 ELSE 0 END) AS low_conf_count,
                SUM(CASE WHEN f.is_sensitive_pi = 1 THEN 1 ELSE 0 END) AS sensitive_pi_count,
                SUM(CASE WHEN f.cat_code IS NULL THEN 1 ELSE 0 END) AS unclassified_count
            FROM assets_fields f
            JOIN assets_tables t ON t.table_uid = f.table_uid
            WHERE f.excluded = 0 AND t.excluded = 0
            """
        ).fetchone()

    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["sample_pattern_tags"] = json.loads(item["sample_pattern_tags"])
        items.append(item)

    facets = {k: int(facet_row[k] or 0) for k in facet_row.keys()}
    return {"total": total, "limit": safe_limit, "offset": safe_offset, "items": items, "facets": facets}


def batch_update_fields(
    project: ProjectWorkspace,
    *,
    field_uids: Sequence[str],
    action: Literal["confirm", "flag", "update"],
    actor: str,
    reason: str | None = None,
    changes: dict[str, Any] | None = None,
    rule_pack: RulePack | None = None,
) -> dict[str, Any]:
    """Atomically confirm, flag, or batch-edit up to 5,000 fields with table re-aggregation & journal."""
    uids = list(dict.fromkeys(u.strip() for u in field_uids if u and u.strip()))
    if not uids:
        raise ValueError("请至少勾选一条字段记录")
    if len(uids) > 5000:
        raise ValueError("单次批量操作上限为 5000 条字段")
    if not actor or not actor.strip():
        raise ValueError("请提供复核人名称")

    clean_actor = actor.strip()
    clean_reason = (reason or "").strip() or None
    now_iso = datetime.now(timezone.utc).isoformat()
    updates = dict(changes or {})
    check_metadata({"actor": clean_actor, "reason": clean_reason, "changes": updates})

    cats = {n.code: n for n in rule_pack.taxonomy} if rule_pack else {}
    gb_map = rule_pack.grading_framework.gb_mapping if rule_pack else {}

    if "cat_code" in updates and updates["cat_code"]:
        code = str(updates["cat_code"]).strip()
        if rule_pack and code not in cats:
            raise ValueError(f"分类编码 {code} 不存在于当前项目规则包")
    if "industry_level" in updates and updates["industry_level"]:
        lvl = str(updates["industry_level"]).strip()
        if rule_pack and lvl not in gb_map:
            raise ValueError(f"行业级别 {lvl} 不存在于当前项目规则包")

    touched_tables: set[str] = set()
    updated_count = 0
    synced_candidates = 0

    with project.database.connection() as conn:
        placeholders = ",".join("?" for _ in uids)
        existing_rows = {
            str(r["field_uid"]): dict(r)
            for r in conn.execute(
                f"""
                SELECT f.*, t.table_name
                FROM assets_fields f
                JOIN assets_tables t ON t.table_uid = f.table_uid
                WHERE f.field_uid IN ({placeholders})
                """,
                tuple(uids),
            ).fetchall()
        }
        if not existing_rows:
            raise FileNotFoundError("未找到勾选的字段记录")

        for uid in uids:
            row = existing_rows.get(uid)
            if row is None:
                continue
            touched_tables.add(str(row["table_uid"]))

            if action == "confirm":
                conn.execute(
                    """
                    UPDATE assets_fields
                    SET review_status = 'confirmed',
                        locked_by_human = 1,
                        reviewer = ?,
                        reviewed_at = ?,
                        remarks = COALESCE(?, remarks)
                    WHERE field_uid = ?
                    """,
                    (clean_actor, now_iso, clean_reason, uid),
                )
                updated_count += 1
                continue

            if action == "flag":
                conn.execute(
                    """
                    UPDATE assets_fields
                    SET review_status = 'flagged',
                        reviewer = ?,
                        reviewed_at = ?,
                        remarks = COALESCE(?, remarks)
                    WHERE field_uid = ?
                    """,
                    (clean_actor, now_iso, clean_reason, uid),
                )
                updated_count += 1
                continue

            # action == "update"
            col_updates: dict[str, Any] = {
                "review_status": "overridden",
                "locked_by_human": 1,
                "reviewer": clean_actor,
                "reviewed_at": now_iso,
            }
            if clean_reason:
                col_updates["remarks"] = clean_reason

            if "cat_code" in updates:
                code = updates["cat_code"]
                if code:
                    node = cats.get(code)
                    col_updates["cat_code"] = code
                    if node:
                        col_updates["cat_l1"] = node.l1
                        col_updates["cat_l2"] = node.l2
                        col_updates["cat_l3"] = node.l3
                        col_updates["cat_l4"] = node.l4
                        if "industry_level" not in updates:
                            col_updates["industry_level"] = node.default_industry_level
                            if node.default_industry_level in gb_map and "gb_level" not in updates:
                                m = gb_map[node.default_industry_level]
                                col_updates["gb_level"] = m.gb_level
                                col_updates["gb_sub_level"] = str(m.gb_sub_level) if m.gb_sub_level else None
                        if "is_pi" not in updates:
                            col_updates["is_pi"] = 1 if node.default_flags.is_pi else 0
                        if "is_sensitive_pi" not in updates:
                            col_updates["is_sensitive_pi"] = 1 if node.default_flags.is_sensitive_pi else 0
                        if "is_public_data" not in updates:
                            col_updates["is_public_data"] = 1 if node.default_flags.is_public_data else 0

            if "industry_level" in updates and updates["industry_level"]:
                lvl = str(updates["industry_level"])
                col_updates["industry_level"] = lvl
                if lvl in gb_map and "gb_level" not in updates:
                    m = gb_map[lvl]
                    col_updates["gb_level"] = m.gb_level
                    col_updates["gb_sub_level"] = str(m.gb_sub_level) if m.gb_sub_level else None

            if "gb_level" in updates and updates["gb_level"]:
                gbl = str(updates["gb_level"])
                if gbl not in ("general", "important", "core"):
                    raise ValueError(f"无效的国标级别：{gbl}")
                col_updates["gb_level"] = gbl
                if gbl != "general":
                    col_updates["gb_sub_level"] = None

            for flag_key in ("is_pi", "is_sensitive_pi", "is_public_data"):
                if flag_key in updates and updates[flag_key] is not None:
                    col_updates[flag_key] = 1 if updates[flag_key] else 0
            if col_updates.get("is_sensitive_pi") == 1:
                col_updates["is_pi"] = 1

            for text_key in (
                "share_attr", "open_attr", "data_subject",
                "impact_objects", "impact_degree", "grading_factors", "remarks",
            ):
                if text_key in updates:
                    val = updates[text_key]
                    col_updates[text_key] = str(val).strip() or None if val is not None else None

            assigns = ", ".join(f"{k} = ?" for k in col_updates)
            conn.execute(
                f"UPDATE assets_fields SET {assigns} WHERE field_uid = ?",
                (*col_updates.values(), uid),
            )
            updated_count += 1

            eff_gb = col_updates.get("gb_level", row.get("gb_level"))
            if eff_gb in ("important", "core"):
                _upsert_candidate(
                    conn,
                    system_id=str(row["system_id"]),
                    scope_type="field_group",
                    ref_uids=[uid],
                    data_name=f"{row['table_name']}.{row['column_name']}",
                    trigger_source="manual",
                    matched_clauses=[f"人工定级({eff_gb})"],
                    impact_analysis=clean_reason or "复核台人工定级为重要/核心数据",
                    suggested_level=eff_gb,
                    force_conclusion="confirmed_core" if eff_gb == "core" else "confirmed_important",
                    conclusion_reason=clean_reason or "复核台批量定级",
                    reviewer=clean_actor,
                )
                synced_candidates += 1

        # Recompute affected parent tables
        for t_uid in touched_tables:
            t_row = conn.execute("SELECT * FROM assets_tables WHERE table_uid = ?", (t_uid,)).fetchone()
            if t_row is not None and t_row["asset_kind"] in ("table", "view"):
                _recompute_table_aggregation(conn, dict(t_row), rule_pack=rule_pack)

    project.journal.append(
        {
            "actor": clean_actor,
            "action": f"batch_field_{action}",
            "target_uid": uids[0] if len(uids) == 1 else f"batch:{len(uids)}",
            "after": {
                "count": updated_count,
                "sample_uids": uids[:10],
                "changes": updates if action == "update" else {"action": action},
                "synced_candidates": synced_candidates,
            },
            "reason": clean_reason or f"批量{action} {updated_count} 条字段",
        }
    )

    return {
        "updated_count": updated_count,
        "touched_tables": len(touched_tables),
        "synced_candidates": synced_candidates,
    }


def update_table_review(
    project: ProjectWorkspace,
    table_uid: str,
    *,
    actor: str,
    reason: str | None = None,
    changes: dict[str, Any],
    rule_pack: RulePack | None = None,
) -> dict[str, Any]:
    """Update table/derived-data override, management attributes, or review status with journal & sync."""
    repo = project.repositories
    existing = repo.get("assets_tables", table_uid)
    if existing is None:
        raise FileNotFoundError("资产表不存在")
    if not actor or not actor.strip():
        raise ValueError("请提供复核人")

    clean_actor = actor.strip()
    clean_reason = (reason or "").strip() or None
    check_metadata({"actor": clean_actor, "reason": clean_reason, "changes": changes})

    cats = {n.code: n for n in rule_pack.taxonomy} if rule_pack else {}
    gb_map = rule_pack.grading_framework.gb_mapping if rule_pack else {}

    col_updates: dict[str, Any] = {"locked_by_human": 1}
    if "review_status" in changes and changes["review_status"] in ("pending", "confirmed", "flagged", "overridden"):
        col_updates["review_status"] = changes["review_status"]
    else:
        col_updates["review_status"] = "overridden"

    if "is_derived" in changes and changes["is_derived"] is not None:
        col_updates["is_derived"] = 1 if changes["is_derived"] else 0
    if "derived_type" in changes:
        dt = changes["derived_type"]
        if dt is not None and dt not in ("raw", "masked", "tagged", "stat", "fused"):
            raise ValueError(f"无效的衍生数据类型：{dt}")
        col_updates["derived_type"] = dt

    if "cat_code" in changes:
        code = changes["cat_code"]
        if code:
            if rule_pack and code not in cats:
                raise ValueError(f"分类编码 {code} 不存在于当前规则包")
            col_updates["cat_code"] = code
            if code in cats:
                node = cats[code]
                col_updates["cat_l1"] = node.l1
                col_updates["cat_l2"] = node.l2
                col_updates["cat_l3"] = node.l3
                col_updates["cat_l4"] = node.l4

    if "override_industry_level" in changes:
        ov_ind = changes["override_industry_level"]
        if ov_ind and rule_pack and ov_ind not in gb_map:
            raise ValueError(f"行业级别 {ov_ind} 不存在于当前规则包")
        col_updates["override_industry_level"] = ov_ind
        if ov_ind and ov_ind in gb_map and "override_gb_level" not in changes:
            col_updates["override_gb_level"] = gb_map[ov_ind].gb_level

    if "override_gb_level" in changes:
        ov_gb = changes["override_gb_level"]
        if ov_gb is not None and ov_gb not in ("general", "important", "core"):
            raise ValueError(f"无效的国标级别：{ov_gb}")
        col_updates["override_gb_level"] = ov_gb

    if "override_reason" in changes or clean_reason:
        col_updates["override_reason"] = (changes.get("override_reason") or clean_reason)

    for key in ("update_freq", "retention_period", "storage_location", "table_comment", "asset_desc"):
        if key in changes:
            val = changes[key]
            col_updates[key] = str(val).strip() or None if val is not None else None

    if "mgmt_attrs_json" in changes and isinstance(changes["mgmt_attrs_json"], dict):
        merged = dict(existing.get("mgmt_attrs_json") or {})
        for k, v in changes["mgmt_attrs_json"].items():
            if v is None or str(v).strip() == "":
                merged.pop(k, None)
            else:
                merged[str(k)] = str(v).strip()
        col_updates["mgmt_attrs_json"] = merged

    updated = repo.update("assets_tables", table_uid, col_updates)

    eff_ov_gb = updated.get("override_gb_level")
    candidate_id: str | None = None
    if eff_ov_gb in ("important", "core"):
        with project.database.connection() as conn:
            candidate_id, _ = _upsert_candidate(
                conn,
                system_id=str(existing["system_id"]),
                scope_type="table",
                ref_uids=[table_uid],
                data_name=str(updated["table_name"]),
                trigger_source="manual",
                matched_clauses=[f"表级人工覆写({eff_ov_gb})"],
                impact_analysis=updated.get("override_reason") or "表级复核人工覆写",
                suggested_level=eff_ov_gb,
                force_conclusion="confirmed_core" if eff_ov_gb == "core" else "confirmed_important",
                conclusion_reason=updated.get("override_reason") or "表级人工覆写",
                reviewer=clean_actor,
            )

    project.journal.append(
        {
            "actor": clean_actor,
            "action": "table_review_update",
            "target_uid": table_uid,
            "before": {
                "override_industry_level": existing.get("override_industry_level"),
                "override_gb_level": existing.get("override_gb_level"),
                "derived_type": existing.get("derived_type"),
            },
            "after": {
                "override_industry_level": updated.get("override_industry_level"),
                "override_gb_level": updated.get("override_gb_level"),
                "derived_type": updated.get("derived_type"),
                "candidate_id": candidate_id,
            },
            "reason": clean_reason or updated.get("override_reason") or "表级复核更新",
        }
    )
    return {"table": updated, "candidate_id": candidate_id}


def get_qa_sample_queue(
    project: ProjectWorkspace,
    *,
    system_id: str | None = None,
    ratio: float = 0.10,
    seed: int = 42,
) -> dict[str, Any]:
    """Generate a deterministic 10% random QA sampling queue plus 100% important-data progress."""
    ratio = max(0.01, min(float(ratio), 1.0))
    sys_clause = "AND f.system_id = ?" if system_id else ""
    c_clause = "WHERE system_id = ?" if system_id else ""
    params = (system_id,) if system_id else ()

    with project.database.connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT f.field_uid, f.table_uid, f.system_id, s.name AS system_name,
                       t.table_name, f.column_name, f.column_comment, f.data_type,
                       f.cat_code, f.industry_level, f.gb_level, f.judge_source,
                       f.confidence, f.review_status, f.locked_by_human, f.is_sensitive_pi
                FROM assets_fields f
                JOIN assets_tables t ON t.table_uid = f.table_uid
                JOIN systems s ON s.id = f.system_id
                WHERE f.excluded = 0 AND t.excluded = 0 {sys_clause}
                ORDER BY f.field_uid
                """,
                params,
            ).fetchall()
        ]
        cand_row = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN conclusion != 'pending' THEN 1 ELSE 0 END) AS resolved
            FROM important_data_candidates
            {c_clause}
            """,
            params,
        ).fetchone()

    total_active = len(rows)
    sample_size = max(1, round(total_active * ratio)) if total_active else 0
    rng = random.Random(seed)
    sampled = rng.sample(rows, min(sample_size, total_active)) if sample_size else []
    sampled.sort(
        key=lambda r: (
            0 if r["review_status"] == "pending" else 1,
            0 if r["is_sensitive_pi"] == 1 else 1,
            r["system_name"],
            r["table_name"],
            r["column_name"],
        )
    )
    confirmed_in_sample = sum(1 for r in sampled if r["review_status"] in ("confirmed", "overridden"))
    cand_total = int(cand_row["total"] or 0)
    cand_resolved = int(cand_row["resolved"] or 0)
    return {
        "total_active_fields": total_active,
        "sample_size": len(sampled),
        "confirmed_in_sample": confirmed_in_sample,
        "sample_progress_pct": round(confirmed_in_sample / len(sampled) * 100, 1) if sampled else 100.0,
        "important_candidates_total": cand_total,
        "important_candidates_resolved": cand_resolved,
        "important_progress_pct": round(cand_resolved / cand_total * 100, 1) if cand_total else 100.0,
        "seed": seed,
        "items": sampled,
    }


def run_consistency_check(
    project: ProjectWorkspace,
    rule_pack: RulePack | None,
    *,
    system_id: str | None = None,
) -> dict[str, Any]:
    """Run automated quality consistency checks before final deliverable generation."""
    f_clause = "AND f.system_id = ?" if system_id else ""
    t_clause = "AND t.system_id = ?" if system_id else ""
    c_clause = "WHERE system_id = ?" if system_id else ""
    params = (system_id,) if system_id else ()

    with project.database.connection() as conn:
        fields = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT f.*, t.table_name, t.derived_type, s.name AS system_name
                FROM assets_fields f
                JOIN assets_tables t ON t.table_uid = f.table_uid
                JOIN systems s ON s.id = f.system_id
                WHERE f.excluded = 0 AND t.excluded = 0 {f_clause}
                """,
                params,
            ).fetchall()
        ]
        tables = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT t.*, s.name AS system_name
                FROM assets_tables t
                JOIN systems s ON s.id = t.system_id
                WHERE t.excluded = 0 {t_clause}
                """,
                params,
            ).fetchall()
        ]
        candidates = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM important_data_candidates {c_clause}",
                params,
            ).fetchall()
        ]
        diff_counts = {
            r["status"]: int(r["cnt"])
            for r in conn.execute(
                f"""
                SELECT dict_diff_status AS status, COUNT(*) AS cnt
                FROM assets_fields f
                WHERE dict_diff_status IS NOT NULL {f_clause}
                GROUP BY dict_diff_status
                """,
                params,
            ).fetchall()
        }

    missing_code: list[dict[str, Any]] = []
    floor_violations: list[dict[str, Any]] = []
    unreviewed_high: list[dict[str, Any]] = []
    catalog_gaps: list[dict[str, Any]] = []

    confirmed_refs: set[str] = set()
    pending_cands: list[dict[str, Any]] = []
    for c in candidates:
        refs = json.loads(c["ref_uids"])
        if c["conclusion"] == "pending":
            pending_cands.append({"id": c["id"], "data_name": c["data_name"], "scope_type": c["scope_type"]})
        elif c["conclusion"] in ("confirmed_important", "confirmed_core"):
            confirmed_refs.update(refs)

    ranks = {lvl.code: lvl.rank for lvl in rule_pack.grading_framework.industry_levels} if rule_pack else {}

    for f in fields:
        label = f"{f['system_name']} / {f['table_name']}.{f['column_name']}"
        if not f.get("cat_code"):
            missing_code.append({"entity": "assets_fields", "uid": f["field_uid"], "label": label})
        if f.get("review_status") == "pending" and (
            f.get("is_sensitive_pi") == 1 or f.get("gb_level") in ("important", "core")
        ):
            unreviewed_high.append({"uid": f["field_uid"], "label": label, "gb_level": f.get("gb_level")})
        if f.get("gb_level") in ("important", "core") and f["field_uid"] not in confirmed_refs:
            catalog_gaps.append({"entity": "assets_fields", "uid": f["field_uid"], "label": label, "gb_level": f["gb_level"]})
        if rule_pack and f.get("industry_level") in ranks:
            rec_ind, _, _, floor_hit, floor_notes, _ = apply_floor_and_mapping(
                rule_pack=rule_pack,
                base_industry_level=f["industry_level"],
                cat_code=f.get("cat_code"),
                is_pi=bool(f.get("is_pi")),
                is_sensitive_pi=bool(f.get("is_sensitive_pi")),
                is_public_data=bool(f.get("is_public_data")),
                share_attr=f.get("share_attr"),
                open_attr=f.get("open_attr"),
                context_text=f"{f['table_name']} {f['column_name']} {f.get('column_comment') or ''}",
                derived_type=f.get("derived_type"),
            )
            if floor_hit and rec_ind and ranks[rec_ind] > ranks[f["industry_level"]]:
                floor_violations.append({
                    "uid": f["field_uid"],
                    "label": label,
                    "current_level": f["industry_level"],
                    "required_min_level": rec_ind,
                    "reason": "；".join(floor_notes),
                })

    for t in tables:
        label = f"{t['system_name']} / {t['table_name']}"
        if t["asset_kind"] in ("file", "api", "derived") and not t.get("cat_code"):
            missing_code.append({"entity": "assets_tables", "uid": t["table_uid"], "label": label})
        eff_gb = t.get("override_gb_level") or t.get("auto_gb_level")
        if eff_gb in ("important", "core"):
            # Covered if table itself OR one of its fields is confirmed in catalog
            t_fields_confirmed = any(
                f["field_uid"] in confirmed_refs for f in fields if f["table_uid"] == t["table_uid"]
            )
            if t["table_uid"] not in confirmed_refs and not t_fields_confirmed:
                catalog_gaps.append({"entity": "assets_tables", "uid": t["table_uid"], "label": label, "gb_level": eff_gb})

    checks = [
        {
            "key": "missing_cat_code",
            "title": "未赋分类编码的有效资产",
            "status": "pass" if not missing_code else "warn",
            "count": len(missing_code),
            "samples": missing_code[:20],
        },
        {
            "key": "floor_violations",
            "title": "低于底线红线的字段",
            "status": "pass" if not floor_violations else "fail",
            "count": len(floor_violations),
            "samples": floor_violations[:20],
        },
        {
            "key": "pending_candidates",
            "title": "未给结论的重要数据候选",
            "status": "pass" if not pending_cands else "warn",
            "count": len(pending_cands),
            "samples": pending_cands[:20],
        },
        {
            "key": "unreviewed_high_sensitivity",
            "title": "未人工复核的敏感个信/重要核心字段",
            "status": "pass" if not unreviewed_high else "warn",
            "count": len(unreviewed_high),
            "samples": unreviewed_high[:20],
        },
        {
            "key": "catalog_consistency",
            "title": "清单与重要数据目录勾稽一致性",
            "status": "pass" if not catalog_gaps else "fail",
            "count": len(catalog_gaps),
            "samples": catalog_gaps[:20],
        },
    ]

    overall = "fail" if any(c["status"] == "fail" for c in checks) else ("warn" if any(c["status"] == "warn" for c in checks) else "pass")
    return {
        "overall": overall,
        "checks": checks,
        "dict_db_diffs": diff_counts,
    }
