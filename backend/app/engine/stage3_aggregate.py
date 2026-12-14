"""Stage 3: floor rules, GB mapping, table aggregation, important data triggers & bidirectional sync."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from app.rules.schema import Category, FloorRule, RulePack
from app.store.project_manager import ProjectWorkspace


_GB_RANK: dict[str, int] = {"general": 1, "important": 2, "core": 3}
_GB_BY_RANK: dict[int, str] = {1: "general", 2: "important", 3: "core"}
_STAFF_HINTS = ("员工", "职工", "人力资源", "人事", "staff", "employee", "emp_")
_SPECIFIC_GROUP_HINTS = ("未成年", "儿童", "患者", "病人", "军人", "公务员", "特定群体", "优抚", "残疾")


@dataclass
class Stage3Stats:
    fields_evaluated: int = 0
    floor_upgrades: int = 0
    tables_aggregated: int = 0
    fieldless_evaluated: int = 0
    candidates_created: int = 0
    candidates_updated: int = 0
    locked_preserved: int = 0
    locked_diffs: list[dict[str, Any]] = field(default_factory=list)


def _rank_maps(rule_pack: RulePack) -> tuple[dict[str, int], dict[str, Category]]:
    ranks = {lvl.code: lvl.rank for lvl in rule_pack.grading_framework.industry_levels}
    cats = {node.code: node for node in rule_pack.taxonomy}
    return ranks, cats


def _find_industry_level_for_gb(rule_pack: RulePack | None, target_gb: str) -> str | None:
    if rule_pack is None:
        return None
    matches = [
        lvl
        for lvl in rule_pack.grading_framework.industry_levels
        if rule_pack.grading_framework.gb_mapping[lvl.code].gb_level == target_gb
    ]
    if matches:
        matches.sort(key=lambda x: x.rank)
        return matches[0].code
    # Fallback for scales like Finance F5 (gb_level=important, review_options=[important, core])
    if target_gb == "core":
        review_matches = [
            lvl
            for lvl in rule_pack.grading_framework.industry_levels
            if "core" in rule_pack.grading_framework.gb_mapping[lvl.code].review_options
        ]
        if review_matches:
            review_matches.sort(key=lambda x: -x.rank)
            return review_matches[0].code
    return None


def _floor_condition_matches(
    rule: FloorRule,
    *,
    is_pi: bool,
    is_sensitive_pi: bool,
    is_public_data: bool,
    share_attr: str | None,
    open_attr: str | None,
    context_text: str,
    derived_type: str | None,
) -> bool:
    cond = rule.condition
    if cond == "is_sensitive_pi":
        return is_sensitive_pi
    if cond == "is_pi":
        return is_pi
    if cond == "no_share":
        return share_attr == "不共享"
    if cond == "no_open":
        return open_attr == "禁止开放"
    if cond == "restricted_share":
        return share_attr == "受限共享"
    if cond == "restricted_open":
        return open_attr == "受限开放"
    if cond == "protected_public":
        return is_public_data and (
            share_attr in ("受限共享", "不共享") or open_attr in ("受限开放", "禁止开放")
        )
    if cond == "staff_pi":
        low = context_text.casefold()
        return is_pi and any(h in low for h in _STAFF_HINTS)
    if cond == "deidentified_pi":
        return is_pi and derived_type == "masked"
    if cond == "personal_tag":
        return is_pi and derived_type == "tagged"
    return False


def apply_floor_and_mapping(
    *,
    rule_pack: RulePack,
    base_industry_level: str | None,
    cat_code: str | None,
    is_pi: bool,
    is_sensitive_pi: bool,
    is_public_data: bool,
    share_attr: str | None,
    open_attr: str | None,
    context_text: str = "",
    derived_type: str | None = None,
) -> tuple[str | None, str | None, str | None, bool, list[str], bool]:
    """Compute (industry_level, gb_level, gb_sub_level, floor_applied, floor_notes, needs_core_review)."""
    ranks, cats = _rank_maps(rule_pack)
    level = base_industry_level
    if (not level or level not in ranks) and cat_code and cat_code in cats:
        level = cats[cat_code].default_industry_level

    effective_pi = bool(is_pi or is_sensitive_pi)
    floor_applied = False
    floor_notes: list[str] = []

    if level and level in ranks:
        for rule in rule_pack.grading_framework.floor_rules:
            if _floor_condition_matches(
                rule,
                is_pi=effective_pi,
                is_sensitive_pi=is_sensitive_pi,
                is_public_data=is_public_data,
                share_attr=share_attr,
                open_attr=open_attr,
                context_text=context_text,
                derived_type=derived_type,
            ):
                if ranks[rule.min_level] > ranks[level]:
                    level = rule.min_level
                    floor_applied = True
                    floor_notes.append(f"底线规则({rule.condition}≥{rule.min_level}，{rule.basis})")

    if not level or level not in ranks:
        return None, None, None, False, [], False

    mapping = rule_pack.grading_framework.gb_mapping[level]
    gb_level = mapping.gb_level
    gb_sub_level = str(mapping.gb_sub_level) if mapping.gb_sub_level is not None else None
    needs_core_review = mapping.review_options == ["important", "core"]
    return level, gb_level, gb_sub_level, floor_applied, floor_notes, needs_core_review


def _upsert_candidate(
    conn: Any,
    *,
    system_id: str,
    scope_type: Literal["table", "field_group", "system_dataset"],
    ref_uids: list[str],
    data_name: str,
    trigger_source: Literal["appendix_g", "industry_rule", "scale_threshold", "manual"],
    matched_clauses: list[str],
    scale_desc: str | None = None,
    impact_analysis: str | None = None,
    suggested_level: Literal["important", "core"] = "important",
    force_conclusion: Literal["pending", "confirmed_important", "confirmed_core", "excluded"] | None = None,
    conclusion_reason: str | None = None,
    reviewer: str | None = None,
) -> tuple[str, bool]:
    """Idempotently create or update an important_data_candidates row without overwriting human decisions."""
    canonical_refs = json.dumps(sorted(set(ref_uids)), ensure_ascii=False)
    existing = conn.execute(
        """
        SELECT * FROM important_data_candidates
        WHERE system_id = ? AND scope_type = ? AND ref_uids = ?
        LIMIT 1
        """,
        (system_id, scope_type, canonical_refs),
    ).fetchone()

    now_iso = datetime.now(timezone.utc).isoformat()
    if existing is None:
        cid = str(uuid4())
        conclusion = force_conclusion or "pending"
        conn.execute(
            """
            INSERT INTO important_data_candidates (
                id, system_id, scope_type, ref_uids, data_name, trigger_source,
                matched_clauses, scale_desc, impact_analysis, suggested_level,
                conclusion, conclusion_reason, reviewer, reviewed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                system_id,
                scope_type,
                canonical_refs,
                data_name,
                trigger_source,
                json.dumps(list(dict.fromkeys(matched_clauses)), ensure_ascii=False),
                scale_desc,
                impact_analysis,
                suggested_level,
                conclusion,
                conclusion_reason,
                reviewer if force_conclusion and force_conclusion != "pending" else None,
                now_iso if force_conclusion and force_conclusion != "pending" else None,
            ),
        )
        return cid, True

    merged_clauses = list(dict.fromkeys(json.loads(existing["matched_clauses"]) + list(matched_clauses)))
    new_scale = scale_desc or existing["scale_desc"]
    new_impact = existing["impact_analysis"] or impact_analysis
    new_suggested = (
        "core"
        if "core" in (existing["suggested_level"], suggested_level)
        else "important"
    )
    if force_conclusion is not None:
        conn.execute(
            """
            UPDATE important_data_candidates
            SET data_name = ?,
                matched_clauses = ?,
                scale_desc = ?,
                impact_analysis = ?,
                suggested_level = ?,
                conclusion = ?,
                conclusion_reason = ?,
                reviewer = ?,
                reviewed_at = ?
            WHERE id = ?
            """,
            (
                data_name,
                json.dumps(merged_clauses, ensure_ascii=False),
                new_scale,
                new_impact,
                new_suggested,
                force_conclusion,
                conclusion_reason,
                reviewer,
                now_iso,
                existing["id"],
            ),
        )
    else:
        # Preserve existing human conclusion & reason! Only enrich clauses/scale metadata.
        conn.execute(
            """
            UPDATE important_data_candidates
            SET data_name = ?,
                matched_clauses = ?,
                scale_desc = ?,
                impact_analysis = ?,
                suggested_level = ?
            WHERE id = ?
            """,
            (
                data_name,
                json.dumps(merged_clauses, ensure_ascii=False),
                new_scale,
                new_impact,
                new_suggested,
                existing["id"],
            ),
        )
    return str(existing["id"]), False


def _recompute_table_aggregation(
    conn: Any,
    table_row: Mapping[str, Any],
    *,
    rule_pack: RulePack | None,
) -> dict[str, Any]:
    """Recompute relational table auto_industry_level, auto_gb_level, involved_cat_codes, and default cat."""
    t_uid = str(table_row["table_uid"])
    ranks = (
        {lvl.code: lvl.rank for lvl in rule_pack.grading_framework.industry_levels}
        if rule_pack
        else {}
    )
    cats = {node.code: node for node in rule_pack.taxonomy} if rule_pack else {}

    active_fields = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM assets_fields WHERE table_uid = ? AND excluded = 0",
            (t_uid,),
        ).fetchall()
    ]

    involved = sorted({str(f["cat_code"]) for f in active_fields if f.get("cat_code")})
    any_pi = 1 if any(f.get("is_pi") == 1 for f in active_fields) else 0
    any_sens = 1 if any(f.get("is_sensitive_pi") == 1 for f in active_fields) else 0
    any_pub = 1 if any(f.get("is_public_data") == 1 for f in active_fields) else 0

    best_ind_level: str | None = None
    best_ind_rank = -1
    best_gb_rank = 0
    for f in active_fields:
        ind = f.get("industry_level")
        if ind:
            r = ranks.get(ind, 0)
            if r > best_ind_rank:
                best_ind_rank = r
                best_ind_level = ind
        gb = f.get("gb_level")
        if gb in _GB_RANK and _GB_RANK[gb] > best_gb_rank:
            best_gb_rank = _GB_RANK[gb]

    auto_gb = _GB_BY_RANK.get(best_gb_rank) if best_gb_rank > 0 else None

    # Determine default primary cat_code among highest-level fields (deterministic tie-break)
    primary_cat_code: str | None = None
    top_fields = [
        f
        for f in active_fields
        if f.get("cat_code")
        and (
            (auto_gb and f.get("gb_level") == auto_gb)
            or (best_ind_level and f.get("industry_level") == best_ind_level)
        )
    ]
    if not top_fields:
        top_fields = [f for f in active_fields if f.get("cat_code")]
    if top_fields:
        # Prefer fields at highest (gb_rank, ind_rank), then most frequent cat_code, then lexicographic code
        max_pair = max(
            (_GB_RANK.get(str(f.get("gb_level") or ""), 0), ranks.get(str(f.get("industry_level") or ""), 0))
            for f in top_fields
        )
        at_max = [
            str(f["cat_code"])
            for f in top_fields
            if (_GB_RANK.get(str(f.get("gb_level") or ""), 0), ranks.get(str(f.get("industry_level") or ""), 0)) == max_pair
        ]
        counts = Counter(at_max)
        primary_cat_code = sorted(counts.keys(), key=lambda c: (-counts[c], c))[0]

    locked = table_row.get("locked_by_human") == 1
    if locked:
        # Always refresh computed auto_* & involved_cat_codes, NEVER overwrite locked table cat or overrides
        conn.execute(
            """
            UPDATE assets_tables
            SET involved_cat_codes = ?,
                auto_industry_level = ?,
                auto_gb_level = ?
            WHERE table_uid = ?
            """,
            (json.dumps(involved, ensure_ascii=False), best_ind_level, auto_gb, t_uid),
        )
    else:
        cat_node = cats.get(primary_cat_code) if primary_cat_code else None
        conn.execute(
            """
            UPDATE assets_tables
            SET involved_cat_codes = ?,
                auto_industry_level = ?,
                auto_gb_level = ?,
                cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                is_pi = ?, is_sensitive_pi = ?, is_public_data = ?
            WHERE table_uid = ?
            """,
            (
                json.dumps(involved, ensure_ascii=False),
                best_ind_level,
                auto_gb,
                cat_node.l1 if cat_node else None,
                cat_node.l2 if cat_node else None,
                cat_node.l3 if cat_node else None,
                cat_node.l4 if cat_node else None,
                primary_cat_code,
                any_pi,
                any_sens,
                any_pub,
                t_uid,
            ),
        )

    return {
        "auto_industry_level": best_ind_level,
        "auto_gb_level": auto_gb,
        "involved_cat_codes": involved,
        "is_pi": any_pi,
        "is_sensitive_pi": any_sens,
        "is_public_data": any_pub,
        "active_fields": active_fields,
    }


def execute_stage3(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    *,
    system_id: str | None = None,
    stage1_locked_diffs: Sequence[dict[str, Any]] = (),
) -> Stage3Stats:
    """Run deterministic Stage 3: floor rules, GB mapping, table aggregation & candidate triggers."""
    stats = Stage3Stats(locked_diffs=list(stage1_locked_diffs))
    ranks, cats = _rank_maps(rule_pack)
    esc = rule_pack.escalation_and_important_rules

    with project.database.connection() as conn:
        if system_id:
            tables = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM assets_tables WHERE system_id = ? AND excluded = 0 ORDER BY table_uid",
                    (system_id,),
                ).fetchall()
            ]
        else:
            tables = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM assets_tables WHERE excluded = 0 ORDER BY system_id, table_uid"
                ).fetchall()
            ]

        for tbl in tables:
            t_uid = str(tbl["table_uid"])
            sys_id = str(tbl["system_id"])
            kind = str(tbl["asset_kind"])
            derived_type = tbl.get("derived_type")

            if kind in ("file", "api", "derived"):
                # Fieldless first-class asset
                if tbl.get("locked_by_human") == 1:
                    stats.locked_preserved += 1
                    # Compute advisory diff without mutating
                    rec_ind, rec_gb, _, _, _, _ = apply_floor_and_mapping(
                        rule_pack=rule_pack,
                        base_industry_level=tbl.get("auto_industry_level"),
                        cat_code=tbl.get("cat_code"),
                        is_pi=bool(tbl.get("is_pi")),
                        is_sensitive_pi=bool(tbl.get("is_sensitive_pi")),
                        is_public_data=bool(tbl.get("is_public_data")),
                        share_attr=tbl.get("share_attr"),
                        open_attr=tbl.get("open_attr"),
                        context_text=f"{tbl.get('table_name', '')} {tbl.get('asset_desc') or ''}",
                        derived_type=derived_type,
                    )
                    cur_gb = tbl.get("override_gb_level") or tbl.get("auto_gb_level")
                    if rec_gb and cur_gb and rec_gb != cur_gb:
                        stats.locked_diffs.append(
                            {
                                "entity": "assets_tables",
                                "uid": t_uid,
                                "name": tbl["table_name"],
                                "current_gb_level": cur_gb,
                                "suggested_gb_level": rec_gb,
                                "suggested_industry_level": rec_ind,
                                "note": "已人工锁定，未覆写；新规则建议级别存在差异",
                            }
                        )
                    agg_info = {
                        "auto_industry_level": tbl.get("override_industry_level") or tbl.get("auto_industry_level"),
                        "auto_gb_level": tbl.get("override_gb_level") or tbl.get("auto_gb_level"),
                        "involved_cat_codes": [tbl["cat_code"]] if tbl.get("cat_code") else [],
                        "is_pi": tbl.get("is_pi", 0),
                        "is_sensitive_pi": tbl.get("is_sensitive_pi", 0),
                        "is_public_data": tbl.get("is_public_data", 0),
                        "active_fields": [],
                    }
                else:
                    ind, gb, _, floor_hit, floor_notes, needs_core = apply_floor_and_mapping(
                        rule_pack=rule_pack,
                        base_industry_level=tbl.get("auto_industry_level"),
                        cat_code=tbl.get("cat_code"),
                        is_pi=bool(tbl.get("is_pi")),
                        is_sensitive_pi=bool(tbl.get("is_sensitive_pi")),
                        is_public_data=bool(tbl.get("is_public_data")),
                        share_attr=tbl.get("share_attr"),
                        open_attr=tbl.get("open_attr"),
                        context_text=f"{tbl.get('table_name', '')} {tbl.get('asset_desc') or ''}",
                        derived_type=derived_type,
                    )
                    if floor_hit:
                        stats.floor_upgrades += 1
                    rationale = tbl.get("rationale") or ""
                    for note in floor_notes:
                        if note not in rationale:
                            rationale = f"{rationale}；{note}" if rationale else note
                    eff_pi = 1 if (tbl.get("is_pi") or tbl.get("is_sensitive_pi")) else 0
                    conn.execute(
                        """
                        UPDATE assets_tables
                        SET auto_industry_level = ?,
                            auto_gb_level = ?,
                            is_pi = ?,
                            rationale = ?
                        WHERE table_uid = ? AND locked_by_human = 0
                        """,
                        (ind, gb, eff_pi, rationale or None, t_uid),
                    )
                    stats.fieldless_evaluated += 1
                    if needs_core:
                        _, created = _upsert_candidate(
                            conn,
                            system_id=sys_id,
                            scope_type="table",
                            ref_uids=[t_uid],
                            data_name=tbl["table_name"],
                            trigger_source="industry_rule",
                            matched_clauses=[f"{ind}→important/core待核"],
                            impact_analysis="该行业级别映射国标重要/核心数据待核，已默认按重要数据入库，请人工核定是否构成核心数据。",
                            suggested_level="important",
                        )
                        if created:
                            stats.candidates_created += 1
                        else:
                            stats.candidates_updated += 1
                    agg_info = {
                        "auto_industry_level": ind,
                        "auto_gb_level": gb,
                        "involved_cat_codes": [tbl["cat_code"]] if tbl.get("cat_code") else [],
                        "is_pi": eff_pi,
                        "is_sensitive_pi": tbl.get("is_sensitive_pi", 0),
                        "is_public_data": tbl.get("is_public_data", 0),
                        "active_fields": [],
                    }
            else:
                # Relational table / view: evaluate every active field first
                fields = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM assets_fields WHERE table_uid = ? AND excluded = 0 ORDER BY field_uid",
                        (t_uid,),
                    ).fetchall()
                ]
                pending_core_fields: list[str] = []
                pending_core_levels: set[str] = set()

                for fld in fields:
                    f_uid = str(fld["field_uid"])
                    ctx_text = " ".join(
                        filter(
                            None,
                            [
                                tbl.get("table_name"),
                                tbl.get("table_comment"),
                                fld.get("column_name"),
                                fld.get("column_comment"),
                                fld.get("cat_l1"),
                                fld.get("cat_l2"),
                                fld.get("cat_l3"),
                            ],
                        )
                    )
                    ind, gb, gb_sub, floor_hit, floor_notes, needs_core = apply_floor_and_mapping(
                        rule_pack=rule_pack,
                        base_industry_level=fld.get("industry_level"),
                        cat_code=fld.get("cat_code"),
                        is_pi=bool(fld.get("is_pi")),
                        is_sensitive_pi=bool(fld.get("is_sensitive_pi")),
                        is_public_data=bool(fld.get("is_public_data")),
                        share_attr=fld.get("share_attr"),
                        open_attr=fld.get("open_attr"),
                        context_text=ctx_text,
                        derived_type=derived_type,
                    )
                    if fld.get("locked_by_human") == 1:
                        stats.locked_preserved += 1
                        if ind and fld.get("industry_level") and ind != fld.get("industry_level"):
                            stats.locked_diffs.append(
                                {
                                    "entity": "assets_fields",
                                    "uid": f_uid,
                                    "name": f"{tbl['table_name']}.{fld['column_name']}",
                                    "current_industry_level": fld.get("industry_level"),
                                    "suggested_industry_level": ind,
                                    "current_gb_level": fld.get("gb_level"),
                                    "suggested_gb_level": gb,
                                    "note": "已人工锁定，未覆写；新规则建议级别存在差异",
                                }
                            )
                        continue

                    stats.fields_evaluated += 1
                    if floor_hit:
                        stats.floor_upgrades += 1
                    eff_pi = 1 if (fld.get("is_pi") or fld.get("is_sensitive_pi")) else 0
                    rationale = fld.get("rationale") or ""
                    for note in floor_notes:
                        if note not in rationale:
                            rationale = f"{rationale}；{note}" if rationale else note

                    conn.execute(
                        """
                        UPDATE assets_fields
                        SET industry_level = ?,
                            gb_level = ?,
                            gb_sub_level = ?,
                            is_pi = ?,
                            rationale = ?
                        WHERE field_uid = ? AND locked_by_human = 0
                        """,
                        (ind, gb, gb_sub, eff_pi, rationale or None, f_uid),
                    )
                    if needs_core and ind:
                        pending_core_fields.append(f_uid)
                        pending_core_levels.add(ind)

                if pending_core_fields:
                    clauses = [f"{lvl}→important/core待核" for lvl in sorted(pending_core_levels)]
                    _, created = _upsert_candidate(
                        conn,
                        system_id=sys_id,
                        scope_type="field_group",
                        ref_uids=pending_core_fields,
                        data_name=f"{tbl['table_name']} 高敏/待核字段组（{len(pending_core_fields)}项）",
                        trigger_source="industry_rule",
                        matched_clauses=clauses,
                        impact_analysis="命中行业最高级别且国标映射为重要/核心待核，已默认按 important 入库，请人工核定是否构成核心数据。",
                        suggested_level="important",
                    )
                    if created:
                        stats.candidates_created += 1
                    else:
                        stats.candidates_updated += 1

                agg_info = _recompute_table_aggregation(conn, tbl, rule_pack=rule_pack)
                stats.tables_aggregated += 1

            # --- Important Data Candidate Triggers (Scale + Appendix G / Industry Clues) ---
            row_count = tbl.get("row_count_est")
            active_fields = agg_info["active_fields"]
            corpus = " ".join(
                filter(
                    None,
                    [
                        tbl.get("schema_name"),
                        tbl.get("table_name"),
                        tbl.get("table_comment"),
                        tbl.get("asset_desc"),
                        *[f"{f.get('column_name', '')} {f.get('column_comment') or ''}" for f in active_fields],
                    ],
                )
            ).casefold()

            scale_clauses: list[str] = []
            scale_descs: list[str] = []
            if row_count is not None:
                for trig in esc.scale_triggers:
                    hit = False
                    if trig.condition == "is_pi" and agg_info["is_pi"] == 1:
                        hit = row_count >= trig.minimum
                    elif trig.condition == "is_sensitive_pi" and agg_info["is_sensitive_pi"] == 1:
                        hit = row_count >= trig.minimum
                    elif trig.condition == "is_public_data" and agg_info["is_public_data"] == 1:
                        hit = row_count >= trig.minimum
                    elif trig.condition == "all":
                        hit = row_count >= trig.minimum
                    elif trig.condition == "specific_group" and any(h in corpus for h in _SPECIFIC_GROUP_HINTS):
                        hit = row_count >= trig.minimum
                    if hit:
                        scale_clauses.append(f"规模阈值({trig.condition}>={trig.minimum:,}{trig.unit})")
                        scale_descs.append(
                            f"估算约 {row_count:,} 行，达到预警阈值 {trig.minimum:,}（{trig.description}）"
                        )

            clue_clauses_app_g: list[str] = []
            clue_clauses_ind: list[str] = []
            clue_descs: list[str] = []
            involved_set = set(agg_info["involved_cat_codes"])
            active_levels = {
                x
                for x in (
                    agg_info["auto_industry_level"],
                    tbl.get("override_industry_level"),
                    *(f.get("industry_level") for f in active_fields),
                )
                if x
            }

            for clue in esc.important_data_clues:
                kw_hit = any(kw.casefold() in corpus for kw in clue.keywords if kw.strip())
                cat_hit = bool(clue.cat_codes and (set(clue.cat_codes) & involved_set))
                lvl_hit = bool(clue.level_codes and (set(clue.level_codes) & active_levels))
                if kw_hit or cat_hit or lvl_hit:
                    label = f"{clue.clause}({clue.basis})"
                    if clue.source == "appendix_g":
                        clue_clauses_app_g.append(label)
                    else:
                        clue_clauses_ind.append(label)
                    clue_descs.append(f"[{clue.clause}] {clue.description}")

            all_table_clauses = scale_clauses + clue_clauses_app_g + clue_clauses_ind
            if all_table_clauses:
                if scale_clauses and not (clue_clauses_app_g or clue_clauses_ind):
                    trig_src: Literal["appendix_g", "industry_rule", "scale_threshold", "manual"] = "scale_threshold"
                elif clue_clauses_app_g:
                    trig_src = "appendix_g"
                else:
                    trig_src = "industry_rule"
                table_display = tbl.get("table_comment") or tbl["table_name"]
                _, created = _upsert_candidate(
                    conn,
                    system_id=sys_id,
                    scope_type="table",
                    ref_uids=[t_uid],
                    data_name=f"{tbl['table_name']}（{table_display}）" if table_display != tbl["table_name"] else tbl["table_name"],
                    trigger_source=trig_src,
                    matched_clauses=all_table_clauses,
                    scale_desc="；".join(scale_descs) if scale_descs else None,
                    impact_analysis="；".join(clue_descs[:5]) if clue_descs else (scale_descs[0] if scale_descs else None),
                    suggested_level="important",
                )
                if created:
                    stats.candidates_created += 1
                else:
                    stats.candidates_updated += 1

    return stats


def resolve_important_candidate(
    project: ProjectWorkspace,
    candidate_id: str,
    *,
    conclusion: Literal["confirmed_important", "confirmed_core", "excluded"],
    reason: str,
    actor: str,
    rule_pack: RulePack | None = None,
) -> dict[str, Any]:
    """Forward bidirectional sync from important_data_candidates -> assets_tables / assets_fields.

    CRITICAL INVARIANT:
    - scope_type in ('table', 'system_dataset'): ONLY updates assets_tables.override_gb_level
      (sets locked_by_human=1) and NEVER mutates child assets_fields.gb_level!
    - scope_type == 'field_group': updates referenced assets_fields.gb_level (sets locked_by_human=1)
      and recomputes parent table auto_gb_level upwards.
    """
    if not reason or not reason.strip():
        raise ValueError("定性重要/核心数据或排除候选时必须填写研判理由")
    if not actor or not actor.strip():
        raise ValueError("请填写复核人")

    repo = project.repositories
    existing = repo.get("important_data_candidates", candidate_id)
    if existing is None:
        raise FileNotFoundError("重要数据候选记录不存在")

    now_iso = datetime.now(timezone.utc).isoformat()
    clean_reason = reason.strip()
    clean_actor = actor.strip()
    ref_uids: list[str] = list(existing.get("ref_uids") or [])
    scope_type = existing["scope_type"]

    with project.database.connection() as conn:
        conn.execute(
            """
            UPDATE important_data_candidates
            SET conclusion = ?, conclusion_reason = ?, reviewer = ?, reviewed_at = ?
            WHERE id = ?
            """,
            (conclusion, clean_reason, clean_actor, now_iso, candidate_id),
        )

        if conclusion in ("confirmed_important", "confirmed_core"):
            target_gb = "important" if conclusion == "confirmed_important" else "core"
            target_ind = _find_industry_level_for_gb(rule_pack, target_gb)

            if scope_type in ("table", "system_dataset"):
                for t_uid in ref_uids:
                    conn.execute(
                        """
                        UPDATE assets_tables
                        SET override_gb_level = ?,
                            override_industry_level = COALESCE(?, override_industry_level),
                            override_reason = ?,
                            locked_by_human = 1,
                            review_status = 'overridden'
                        WHERE table_uid = ?
                        """,
                        (target_gb, target_ind, clean_reason, t_uid),
                    )
            elif scope_type == "field_group":
                touched_tables: set[str] = set()
                for f_uid in ref_uids:
                    row = conn.execute(
                        "SELECT table_uid FROM assets_fields WHERE field_uid = ?", (f_uid,)
                    ).fetchone()
                    if row is None:
                        continue
                    touched_tables.add(str(row["table_uid"]))
                    conn.execute(
                        """
                        UPDATE assets_fields
                        SET gb_level = ?,
                            gb_sub_level = NULL,
                            industry_level = COALESCE(?, industry_level),
                            locked_by_human = 1,
                            review_status = 'overridden',
                            reviewer = ?,
                            reviewed_at = ?,
                            remarks = ?
                        WHERE field_uid = ?
                        """,
                        (target_gb, target_ind, clean_actor, now_iso, clean_reason, f_uid),
                    )
                for t_uid in touched_tables:
                    t_row = conn.execute("SELECT * FROM assets_tables WHERE table_uid = ?", (t_uid,)).fetchone()
                    if t_row is not None:
                        _recompute_table_aggregation(conn, dict(t_row), rule_pack=rule_pack)
        elif conclusion == "excluded":
            # Clear previous candidate-driven override only if candidate had been confirmed earlier
            if existing.get("conclusion") in ("confirmed_important", "confirmed_core") and scope_type in ("table", "system_dataset"):
                for t_uid in ref_uids:
                    conn.execute(
                        """
                        UPDATE assets_tables
                        SET override_gb_level = NULL,
                            override_industry_level = NULL,
                            override_reason = ?
                        WHERE table_uid = ?
                        """,
                        (f"已排除重要数据候选：{clean_reason}", t_uid),
                    )

    updated = repo.get("important_data_candidates", candidate_id)
    assert updated is not None
    project.journal.append(
        {
            "actor": clean_actor,
            "action": "candidate_resolve",
            "target_uid": candidate_id,
            "before": {"conclusion": existing["conclusion"], "scope_type": scope_type, "ref_uids": ref_uids},
            "after": {"conclusion": conclusion, "scope_type": scope_type, "ref_uids": ref_uids},
            "reason": clean_reason,
        }
    )
    return updated


def sync_manual_asset_level(
    project: ProjectWorkspace,
    *,
    entity: Literal["assets_tables", "assets_fields"],
    uid: str,
    gb_level: Literal["general", "important", "core"],
    industry_level: str | None = None,
    cat_code: str | None = None,
    reason: str,
    actor: str,
    rule_pack: RulePack | None = None,
) -> dict[str, Any]:
    """Reverse bidirectional sync: manual table/field grading locks asset and syncs important_data_candidates."""
    if not reason or not reason.strip():
        raise ValueError("人工定级/覆写必须填写理由")
    if not actor or not actor.strip():
        raise ValueError("请填写复核人")

    repo = project.repositories
    existing = repo.get(entity, uid)
    if existing is None:
        raise FileNotFoundError("指定的资产表或字段不存在")

    now_iso = datetime.now(timezone.utc).isoformat()
    clean_reason = reason.strip()
    clean_actor = actor.strip()
    cats = {n.code: n for n in rule_pack.taxonomy} if rule_pack else {}
    resolved_ind = industry_level or _find_industry_level_for_gb(rule_pack, gb_level)

    with project.database.connection() as conn:
        if entity == "assets_tables":
            cat_node = cats.get(cat_code) if cat_code else None
            if cat_node:
                conn.execute(
                    """
                    UPDATE assets_tables
                    SET override_gb_level = ?,
                        override_industry_level = COALESCE(?, override_industry_level),
                        override_reason = ?,
                        cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                        locked_by_human = 1,
                        review_status = 'overridden'
                    WHERE table_uid = ?
                    """,
                    (
                        gb_level,
                        resolved_ind,
                        clean_reason,
                        cat_node.l1,
                        cat_node.l2,
                        cat_node.l3,
                        cat_node.l4,
                        cat_node.code,
                        uid,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE assets_tables
                    SET override_gb_level = ?,
                        override_industry_level = COALESCE(?, override_industry_level),
                        override_reason = ?,
                        locked_by_human = 1,
                        review_status = 'overridden'
                    WHERE table_uid = ?
                    """,
                    (gb_level, resolved_ind, clean_reason, uid),
                )
            asset_label = str(existing["table_name"])
            scope_type: Literal["table", "field_group"] = "table"
        else:
            cat_node = cats.get(cat_code) if cat_code else None
            if cat_node:
                conn.execute(
                    """
                    UPDATE assets_fields
                    SET gb_level = ?,
                        gb_sub_level = CASE WHEN ? = 'general' THEN gb_sub_level ELSE NULL END,
                        industry_level = COALESCE(?, industry_level),
                        cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                        judge_source = 'manual',
                        locked_by_human = 1,
                        review_status = 'overridden',
                        reviewer = ?,
                        reviewed_at = ?,
                        remarks = ?
                    WHERE field_uid = ?
                    """,
                    (
                        gb_level,
                        gb_level,
                        resolved_ind,
                        cat_node.l1,
                        cat_node.l2,
                        cat_node.l3,
                        cat_node.l4,
                        cat_node.code,
                        clean_actor,
                        now_iso,
                        clean_reason,
                        uid,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE assets_fields
                    SET gb_level = ?,
                        gb_sub_level = CASE WHEN ? = 'general' THEN gb_sub_level ELSE NULL END,
                        industry_level = COALESCE(?, industry_level),
                        judge_source = 'manual',
                        locked_by_human = 1,
                        review_status = 'overridden',
                        reviewer = ?,
                        reviewed_at = ?,
                        remarks = ?
                    WHERE field_uid = ?
                    """,
                    (gb_level, gb_level, resolved_ind, clean_actor, now_iso, clean_reason, uid),
                )
            parent = conn.execute(
                "SELECT * FROM assets_tables WHERE table_uid = ?", (existing["table_uid"],)
            ).fetchone()
            if parent is not None:
                _recompute_table_aggregation(conn, dict(parent), rule_pack=rule_pack)
                asset_label = f"{parent['table_name']}.{existing['column_name']}"
            else:
                asset_label = str(existing["column_name"])
            scope_type = "field_group"

        candidate_id: str | None = None
        if gb_level in ("important", "core"):
            conclusion: Literal["confirmed_important", "confirmed_core"] = (
                "confirmed_core" if gb_level == "core" else "confirmed_important"
            )
            candidate_id, _ = _upsert_candidate(
                conn,
                system_id=str(existing["system_id"]),
                scope_type=scope_type,
                ref_uids=[uid],
                data_name=asset_label,
                trigger_source="manual",
                matched_clauses=[f"人工定级({gb_level})"],
                impact_analysis=clean_reason,
                suggested_level=gb_level,
                force_conclusion=conclusion,
                conclusion_reason=clean_reason,
                reviewer=clean_actor,
            )

    updated = repo.get(entity, uid)
    assert updated is not None
    project.journal.append(
        {
            "actor": clean_actor,
            "action": "table_override" if entity == "assets_tables" else "field_override",
            "target_uid": uid,
            "before": {
                "cat_code": existing.get("cat_code"),
                "gb_level": existing.get("override_gb_level") if entity == "assets_tables" else existing.get("gb_level"),
            },
            "after": {
                "cat_code": updated.get("cat_code"),
                "gb_level": gb_level,
                "industry_level": resolved_ind,
                "candidate_id": candidate_id,
            },
            "reason": clean_reason,
        }
    )
    return {"asset": updated, "candidate_id": candidate_id}
