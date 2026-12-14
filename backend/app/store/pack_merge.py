"""Multi-system offline .dcpack.zip export, SHA-256 rule-pack check, and conflict-safe merge."""

from __future__ import annotations

import hashlib
import io
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from app.collectors.base import normalize_identifier
from app.engine.stage3_aggregate import _recompute_table_aggregation, apply_floor_and_mapping
from app.rules.loader import load_project, parse_yaml
from app.rules.schema import RulePack
from app.store.privacy import check_metadata
from app.store.project_manager import ProjectWorkspace


MAX_PACK_ZIP_BYTES = 24 * 1024 * 1024
MAX_PACK_UNCOMPRESSED = 128 * 1024 * 1024
RuleMergeStrategy = Literal["exact", "remap", "keep_pending"]
ConflictChoice = Literal["keep_local", "take_incoming"]


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", name.strip()).strip("_")
    return (cleaned or "system")[:80]


def export_system_dcpack(
    project: ProjectWorkspace,
    system_id: str,
    *,
    actor: str = "本机操作员",
) -> tuple[str, bytes]:
    """Export one system's assets, candidates, rule-pack SHA-256 & filtered journal as .dcpack.zip."""
    repo = project.repositories
    system = repo.get("systems", system_id)
    if system is None:
        raise FileNotFoundError("指定的业务系统不存在")
    rule_bytes = (project.path / "rule_pack.yaml").read_bytes()
    rule_sha = hashlib.sha256(rule_bytes).hexdigest()
    pack, _ = load_project(project)

    sources = repo.list("data_sources", filters={"system_id": system_id}, limit=5000)
    tables = repo.list("assets_tables", filters={"system_id": system_id}, limit=5000)
    candidates = repo.list("important_data_candidates", filters={"system_id": system_id}, limit=5000)

    # Fetch all fields (supporting >5000)
    fields: list[dict[str, Any]] = []
    offset = 0
    while True:
        batch = repo.list("assets_fields", filters={"system_id": system_id}, limit=5000, offset=offset)
        fields.extend(batch)
        if len(batch) < 5000:
            break
        offset += 5000

    tracked_uids = {
        system_id,
        *(str(t["table_uid"]) for t in tables),
        *(str(f["field_uid"]) for f in fields),
        *(str(c["id"]) for c in candidates),
    }
    journal_lines = [
        json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        for entry in project.journal.entries()
        if entry.get("target_uid") in tracked_uids
    ]

    manifest = {
        "format_version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "actor": actor.strip() or "本机操作员",
        "source_project_id": project.project_id,
        "source_project_name": project.name,
        "system_id": system_id,
        "system_name": system["name"],
        "rule_pack_sha256": rule_sha,
        "rule_pack_id": pack.meta.pack_id if pack else None,
        "rule_pack_version": pack.meta.version if pack else None,
        "counts": {
            "sources": len(sources),
            "tables": len(tables),
            "fields": len(fields),
            "candidates": len(candidates),
            "journal_entries": len(journal_lines),
        },
    }
    for obj in (manifest, system, sources, tables, fields, candidates):
        check_metadata(obj)

    buf = io.BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("system.json", json.dumps(system, ensure_ascii=False, indent=2))
        zf.writestr("data_sources.json", json.dumps(sources, ensure_ascii=False, indent=2))
        zf.writestr("assets_tables.json", json.dumps(tables, ensure_ascii=False, indent=2))
        zf.writestr("assets_fields.json", json.dumps(fields, ensure_ascii=False, indent=2))
        zf.writestr("important_data_candidates.json", json.dumps(candidates, ensure_ascii=False, indent=2))
        zf.writestr("rule_pack.yaml", rule_bytes)
        zf.writestr("journal.jsonl", ("\n".join(journal_lines) + "\n") if journal_lines else "")

    filename = f"{_safe_filename(system['name'])}.dcpack.zip"
    return filename, buf.getvalue()


def _read_dcpack(zip_bytes: bytes) -> dict[str, Any]:
    if not zip_bytes or len(zip_bytes) > MAX_PACK_ZIP_BYTES:
        raise ValueError("系统包文件为空或超过 24 MiB 上限")
    required = {
        "manifest.json", "system.json", "data_sources.json",
        "assets_tables.json", "assets_fields.json", "important_data_candidates.json",
    }
    try:
        with ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            infos = zf.infolist()
            if len(infos) > 100 or sum(i.file_size for i in infos) > MAX_PACK_UNCOMPRESSED:
                raise ValueError("系统包内容异常或解压体积超限")
            names = {i.filename for i in infos}
            if any(n.startswith("/") or ".." in n.split("/") for n in names):
                raise ValueError("系统包路径非法")
            if not required <= names:
                raise ValueError("系统包缺少必要数据文件，请确认其为工作台导出的 .dcpack.zip")

            payload = {
                "manifest": json.loads(zf.read("manifest.json").decode("utf-8")),
                "system": json.loads(zf.read("system.json").decode("utf-8")),
                "data_sources": json.loads(zf.read("data_sources.json").decode("utf-8")),
                "assets_tables": json.loads(zf.read("assets_tables.json").decode("utf-8")),
                "assets_fields": json.loads(zf.read("assets_fields.json").decode("utf-8")),
                "important_data_candidates": json.loads(zf.read("important_data_candidates.json").decode("utf-8")),
                "rule_pack_bytes": zf.read("rule_pack.yaml") if "rule_pack.yaml" in names else b"{}\n",
                "journal_lines": [
                    json.loads(line)
                    for line in (zf.read("journal.jsonl").decode("utf-8").splitlines() if "journal.jsonl" in names else [])
                    if line.strip()
                ],
            }
    except (BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("系统包损坏或 JSON 格式无效") from exc

    for key in ("manifest", "system", "data_sources", "assets_tables", "assets_fields", "important_data_candidates"):
        check_metadata(payload[key])
    return payload


def _diff_rule_packs(local_pack: RulePack | None, incoming_bytes: bytes) -> dict[str, Any]:
    inc_pack: RulePack | None = None
    if incoming_bytes.strip() != b"{}":
        try:
            inc_pack = parse_yaml(incoming_bytes)
        except ValueError:
            inc_pack = None
    local_cats = {n.code for n in local_pack.taxonomy} if local_pack else set()
    inc_cats = {n.code for n in inc_pack.taxonomy} if inc_pack else set()
    local_lvls = {l.code for l in local_pack.grading_framework.industry_levels} if local_pack else set()
    inc_lvls = {l.code for l in inc_pack.grading_framework.industry_levels} if inc_pack else set()
    return {
        "only_in_incoming_cats": sorted(inc_cats - local_cats),
        "only_in_local_cats": sorted(local_cats - inc_cats),
        "only_in_incoming_levels": sorted(inc_lvls - local_lvls),
        "only_in_local_levels": sorted(local_lvls - inc_lvls),
    }


def _field_conflict_summary(local: Mapping[str, Any], incoming: Mapping[str, Any]) -> bool:
    keys = ("cat_code", "industry_level", "gb_level", "is_pi", "is_sensitive_pi", "excluded")
    differs = any(local.get(k) != incoming.get(k) for k in keys)
    if not differs:
        return False
    # Conflict if local is human-locked or both sides have non-empty differing judgments
    if local.get("locked_by_human") == 1:
        return True
    if local.get("cat_code") and incoming.get("cat_code") and local.get("cat_code") != incoming.get("cat_code"):
        return True
    if local.get("gb_level") and incoming.get("gb_level") and local.get("gb_level") != incoming.get("gb_level"):
        return True
    return False


def _table_conflict_summary(local: Mapping[str, Any], incoming: Mapping[str, Any]) -> bool:
    keys = ("cat_code", "override_industry_level", "override_gb_level", "derived_type", "excluded")
    differs = any(local.get(k) != incoming.get(k) for k in keys)
    return differs and (local.get("locked_by_human") == 1 or bool(local.get("override_gb_level")))


def preview_dcpack_merge(
    project: ProjectWorkspace,
    zip_bytes: bytes,
    *,
    filename: str = "system.dcpack.zip",
) -> dict[str, Any]:
    """Inspect a .dcpack.zip, compare rule-pack SHA-256, and list additions/updates/conflicts."""
    pkg = _read_dcpack(zip_bytes)
    manifest = pkg["manifest"]
    inc_sys = pkg["system"]

    local_rule_bytes = (project.path / "rule_pack.yaml").read_bytes()
    local_sha = hashlib.sha256(local_rule_bytes).hexdigest()
    local_pack, _ = load_project(project)
    rule_match = (local_sha == manifest.get("rule_pack_sha256"))
    rule_diff = {} if rule_match else _diff_rule_packs(local_pack, pkg["rule_pack_bytes"])

    with project.database.connection() as conn:
        existing_sys = conn.execute(
            "SELECT * FROM systems WHERE id = ? OR lower(trim(name)) = lower(trim(?)) LIMIT 1",
            (inc_sys["id"], inc_sys["name"]),
        ).fetchone()
        existing_tables = {
            str(r["table_uid"]): dict(r)
            for r in conn.execute("SELECT * FROM assets_tables").fetchall()
        }
        existing_fields = {
            str(r["field_uid"]): dict(r)
            for r in conn.execute("SELECT * FROM assets_fields").fetchall()
        }
        existing_cands = {
            str(r["id"]): dict(r)
            for r in conn.execute("SELECT * FROM important_data_candidates").fetchall()
        }

    # Secondary composite-key lookups if same system was re-scanned independently with new UUIDs
    target_sys_id = str(existing_sys["id"]) if existing_sys else str(inc_sys["id"])
    tbl_by_key = {
        (str(t["system_id"]), normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"])): t
        for t in existing_tables.values()
        if str(t["system_id"]) == target_sys_id
    }
    fld_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for f in existing_fields.values():
        if str(f["system_id"]) != target_sys_id:
            continue
        t = existing_tables.get(str(f["table_uid"]))
        if t:
            fld_by_key[(normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"]), normalize_identifier(f["column_name"]))] = f

    inc_tbl_map = {str(t["table_uid"]): t for t in pkg["assets_tables"]}

    tables_add = 0
    tables_update = 0
    fields_add = 0
    fields_update = 0
    conflicts: list[dict[str, Any]] = []

    for t in pkg["assets_tables"]:
        local_t = existing_tables.get(str(t["table_uid"])) or tbl_by_key.get(
            (target_sys_id, normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"]))
        )
        if local_t is None:
            tables_add += 1
        elif _table_conflict_summary(local_t, t):
            conflicts.append({
                "entity": "assets_tables",
                "uid": str(local_t["table_uid"]),
                "incoming_uid": str(t["table_uid"]),
                "display_key": f"{inc_sys['name']} / {t['table_name']}",
                "local": {
                    "cat_code": local_t.get("cat_code"),
                    "override_gb_level": local_t.get("override_gb_level"),
                    "locked_by_human": local_t.get("locked_by_human"),
                },
                "incoming": {
                    "cat_code": t.get("cat_code"),
                    "override_gb_level": t.get("override_gb_level"),
                    "locked_by_human": t.get("locked_by_human"),
                },
            })
        else:
            tables_update += 1

    for f in pkg["assets_fields"]:
        parent_inc = inc_tbl_map.get(str(f["table_uid"]))
        local_f = existing_fields.get(str(f["field_uid"]))
        if local_f is None and parent_inc is not None:
            local_f = fld_by_key.get((
                normalize_identifier(parent_inc.get("schema_name")),
                normalize_identifier(parent_inc["table_name"]),
                normalize_identifier(f["column_name"]),
            ))
        if local_f is None:
            fields_add += 1
        elif _field_conflict_summary(local_f, f):
            t_name = parent_inc["table_name"] if parent_inc else "?"
            conflicts.append({
                "entity": "assets_fields",
                "uid": str(local_f["field_uid"]),
                "incoming_uid": str(f["field_uid"]),
                "display_key": f"{inc_sys['name']} / {t_name}.{f['column_name']}",
                "local": {
                    "cat_code": local_f.get("cat_code"),
                    "industry_level": local_f.get("industry_level"),
                    "gb_level": local_f.get("gb_level"),
                    "locked_by_human": local_f.get("locked_by_human"),
                    "reviewed_at": local_f.get("reviewed_at"),
                },
                "incoming": {
                    "cat_code": f.get("cat_code"),
                    "industry_level": f.get("industry_level"),
                    "gb_level": f.get("gb_level"),
                    "locked_by_human": f.get("locked_by_human"),
                    "reviewed_at": f.get("reviewed_at"),
                },
            })
        else:
            fields_update += 1

    cands_add = sum(1 for c in pkg["important_data_candidates"] if str(c["id"]) not in existing_cands)

    return {
        "filename": filename,
        "manifest": manifest,
        "system_exists": existing_sys is not None,
        "target_system_id": target_sys_id,
        "rule_pack_match": rule_match,
        "local_rule_pack_sha256": local_sha,
        "incoming_rule_pack_sha256": manifest.get("rule_pack_sha256"),
        "rule_pack_diff": rule_diff,
        "summary": {
            "tables_add": tables_add,
            "tables_update": tables_update,
            "fields_add": fields_add,
            "fields_update": fields_update,
            "candidates_add": cands_add,
            "conflicts": len(conflicts),
        },
        "conflicts": conflicts,
    }


def apply_dcpack_merge(
    project: ProjectWorkspace,
    zip_bytes: bytes,
    *,
    actor: str,
    filename: str = "system.dcpack.zip",
    rule_strategy: RuleMergeStrategy = "exact",
    conflict_resolutions: Mapping[str, ConflictChoice] | None = None,
) -> dict[str, Any]:
    """Safely merge a .dcpack.zip into the main project without silent overwrites."""
    if not actor or not actor.strip():
        raise ValueError("请提供汇总操作人")
    clean_actor = actor.strip()
    preview = preview_dcpack_merge(project, zip_bytes, filename=filename)
    if not preview["rule_pack_match"] and rule_strategy == "exact":
        raise ValueError("导入包的规则包哈希与主项目不一致，请选择“按主项目规则重映射(remap)”或“保留原判定并标待复核(keep_pending)”")

    pkg = _read_dcpack(zip_bytes)
    inc_sys = pkg["system"]
    local_pack, _ = load_project(project)
    resolutions = dict(conflict_resolutions or {})
    conflict_uids = {c["uid"] for c in preview["conflicts"]}

    cats = {n.code: n for n in local_pack.taxonomy} if local_pack else {}
    gb_map = local_pack.grading_framework.gb_mapping if local_pack else {}

    def _adapt_field(f: dict[str, Any]) -> dict[str, Any]:
        row = dict(f)
        if rule_strategy == "exact" or local_pack is None:
            return row
        if rule_strategy == "keep_pending":
            row["review_status"] = "flagged"
            if row.get("cat_code") and row["cat_code"] not in cats:
                row["remarks"] = ((row.get("remarks") or "") + " [跨规则版本保留，编码需核对]").strip()
            return row
        # rule_strategy == "remap"
        if row.get("cat_code") and row["cat_code"] not in cats:
            row["cat_code"] = row["cat_l1"] = row["cat_l2"] = row["cat_l3"] = row["cat_l4"] = None
            row["industry_level"] = row["gb_level"] = row["gb_sub_level"] = None
            row["review_status"] = "pending"
            row["locked_by_human"] = 0
        elif row.get("cat_code") in cats:
            node = cats[row["cat_code"]]
            row["cat_l1"], row["cat_l2"], row["cat_l3"], row["cat_l4"] = node.l1, node.l2, node.l3, node.l4
            ind, gb, gb_sub, _, _, _ = apply_floor_and_mapping(
                rule_pack=local_pack,
                base_industry_level=row.get("industry_level") if row.get("industry_level") in gb_map else node.default_industry_level,
                cat_code=node.code,
                is_pi=bool(row.get("is_pi")),
                is_sensitive_pi=bool(row.get("is_sensitive_pi")),
                is_public_data=bool(row.get("is_public_data")),
                share_attr=row.get("share_attr"),
                open_attr=row.get("open_attr"),
            )
            row["industry_level"], row["gb_level"], row["gb_sub_level"] = ind, gb, gb_sub
        return row

    added = 0
    updated = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    target_sys_id = preview["target_system_id"]
    table_uid_remap: dict[str, str] = {}
    field_uid_remap: dict[str, str] = {}
    touched_tables: set[str] = set()

    with project.database.connection() as conn:
        if not preview["system_exists"]:
            conn.execute(
                """
                INSERT INTO systems (
                    id, name, business_line, mlps_level, deploy_mode, network_zone,
                    vendor, owner_dept, owner_person, notes, default_mgmt_attrs_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_sys_id, inc_sys["name"], inc_sys.get("business_line"), inc_sys.get("mlps_level"),
                    inc_sys.get("deploy_mode"), inc_sys.get("network_zone"), inc_sys.get("vendor"),
                    inc_sys.get("owner_dept"), inc_sys.get("owner_person"), inc_sys.get("notes"),
                    json.dumps(inc_sys.get("default_mgmt_attrs_json") or {}, ensure_ascii=False, sort_keys=True),
                ),
            )

        existing_sources = {r["id"] for r in conn.execute("SELECT id FROM data_sources").fetchall()}
        source_remap: dict[str, str] = {}
        for src in pkg["data_sources"]:
            sid = str(src["id"])
            if sid in existing_sources:
                # Ensure FK matches target_sys_id; if collision on another system generate fresh ID
                owner = conn.execute("SELECT system_id FROM data_sources WHERE id = ?", (sid,)).fetchone()
                if owner and str(owner["system_id"]) == target_sys_id:
                    source_remap[sid] = sid
                    continue
                new_sid = str(uuid4())
            else:
                new_sid = sid
            source_remap[sid] = new_sid
            conn.execute(
                """
                INSERT INTO data_sources (id, system_id, source_type, display_target, sampling_enabled, scanned_at, summary_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_sid, target_sys_id, src["source_type"], src.get("display_target"),
                    int(src.get("sampling_enabled") or 0), src.get("scanned_at"),
                    json.dumps(src.get("summary_json") or {}, ensure_ascii=False, sort_keys=True),
                ),
            )

        existing_tables = {
            str(r["table_uid"]): dict(r)
            for r in conn.execute("SELECT * FROM assets_tables WHERE system_id = ?", (target_sys_id,)).fetchall()
        }
        tbl_by_key = {
            (normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"])): t
            for t in existing_tables.values()
        }

        for t in pkg["assets_tables"]:
            inc_uid = str(t["table_uid"])
            local_t = existing_tables.get(inc_uid) or tbl_by_key.get(
                (normalize_identifier(t.get("schema_name")), normalize_identifier(t["table_name"]))
            )
            src_id = source_remap.get(str(t["source_id"])) if t.get("source_id") else None
            if local_t is None:
                # Ensure no UID clash in another system
                clash = conn.execute("SELECT 1 FROM assets_tables WHERE table_uid = ?", (inc_uid,)).fetchone()
                new_uid = str(uuid4()) if clash else inc_uid
                table_uid_remap[inc_uid] = new_uid
                conn.execute(
                    """
                    INSERT INTO assets_tables (
                        table_uid, system_id, source_id, asset_kind, schema_name, table_name,
                        table_comment, asset_desc, row_count_est, update_freq, retention_period,
                        storage_location, dict_diff_status, excluded, exclude_reason,
                        cat_l1, cat_l2, cat_l3, cat_l4, cat_code, involved_cat_codes,
                        is_pi, is_sensitive_pi, is_public_data, share_attr, open_attr,
                        judge_source, confidence, rationale, locked_by_human,
                        auto_industry_level, auto_gb_level, override_industry_level, override_gb_level,
                        override_reason, is_derived, derived_type, review_status, mgmt_attrs_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_uid, target_sys_id, src_id, t["asset_kind"], t.get("schema_name"), t["table_name"],
                        t.get("table_comment"), t.get("asset_desc"), t.get("row_count_est"),
                        t.get("update_freq"), t.get("retention_period"), t.get("storage_location"),
                        t.get("dict_diff_status"), int(t.get("excluded") or 0), t.get("exclude_reason"),
                        t.get("cat_l1"), t.get("cat_l2"), t.get("cat_l3"), t.get("cat_l4"), t.get("cat_code"),
                        json.dumps(t.get("involved_cat_codes") or [], ensure_ascii=False),
                        int(t.get("is_pi") or 0), int(t.get("is_sensitive_pi") or 0), int(t.get("is_public_data") or 0),
                        t.get("share_attr"), t.get("open_attr"), t.get("judge_source"), t.get("confidence"),
                        t.get("rationale"), int(t.get("locked_by_human") or 0),
                        t.get("auto_industry_level"), t.get("auto_gb_level"),
                        t.get("override_industry_level"), t.get("override_gb_level"), t.get("override_reason"),
                        int(t.get("is_derived") or 0), t.get("derived_type"),
                        "flagged" if rule_strategy == "keep_pending" else (t.get("review_status") or "pending"),
                        json.dumps(t.get("mgmt_attrs_json") or {}, ensure_ascii=False, sort_keys=True),
                    ),
                )
                added += 1
                touched_tables.add(new_uid)
            else:
                local_uid = str(local_t["table_uid"])
                table_uid_remap[inc_uid] = local_uid
                if local_uid in conflict_uids and resolutions.get(local_uid, "keep_local") != "take_incoming":
                    continue
                conn.execute(
                    """
                    UPDATE assets_tables
                    SET table_comment = COALESCE(?, table_comment),
                        asset_desc = COALESCE(?, asset_desc),
                        row_count_est = COALESCE(?, row_count_est),
                        cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                        override_industry_level = ?, override_gb_level = ?, override_reason = ?,
                        is_derived = ?, derived_type = ?, locked_by_human = ?,
                        review_status = ?, excluded = ?, exclude_reason = ?, mgmt_attrs_json = ?
                    WHERE table_uid = ?
                    """,
                    (
                        t.get("table_comment"), t.get("asset_desc"), t.get("row_count_est"),
                        t.get("cat_l1"), t.get("cat_l2"), t.get("cat_l3"), t.get("cat_l4"), t.get("cat_code"),
                        t.get("override_industry_level"), t.get("override_gb_level"), t.get("override_reason"),
                        int(t.get("is_derived") or 0), t.get("derived_type"), int(t.get("locked_by_human") or 0),
                        "flagged" if rule_strategy == "keep_pending" else (t.get("review_status") or "pending"),
                        int(t.get("excluded") or 0), t.get("exclude_reason"),
                        json.dumps(t.get("mgmt_attrs_json") or {}, ensure_ascii=False, sort_keys=True),
                        local_uid,
                    ),
                )
                updated += 1
                touched_tables.add(local_uid)

        existing_fields = {
            str(r["field_uid"]): dict(r)
            for r in conn.execute("SELECT * FROM assets_fields WHERE system_id = ?", (target_sys_id,)).fetchall()
        }
        fld_by_key = {
            (str(f["table_uid"]), normalize_identifier(f["column_name"])): f
            for f in existing_fields.values()
        }

        for raw_f in pkg["assets_fields"]:
            f = _adapt_field(raw_f)
            inc_f_uid = str(f["field_uid"])
            mapped_t_uid = table_uid_remap.get(str(f["table_uid"]))
            if not mapped_t_uid:
                continue
            local_f = existing_fields.get(inc_f_uid) or fld_by_key.get(
                (mapped_t_uid, normalize_identifier(f["column_name"]))
            )
            if local_f is None:
                clash = conn.execute("SELECT 1 FROM assets_fields WHERE field_uid = ?", (inc_f_uid,)).fetchone()
                new_f_uid = str(uuid4()) if clash else inc_f_uid
                field_uid_remap[inc_f_uid] = new_f_uid
                conn.execute(
                    """
                    INSERT INTO assets_fields (
                        field_uid, table_uid, system_id, column_name, column_comment, data_type,
                        is_pk, nullable, sample_pattern_tags, dict_diff_status,
                        dict_comment, db_comment, dict_data_type, db_data_type,
                        excluded, exclude_reason, cat_l1, cat_l2, cat_l3, cat_l4, cat_code,
                        data_subject, is_pi, is_sensitive_pi, is_public_data, share_attr, open_attr,
                        industry_level, gb_level, gb_sub_level, impact_objects, impact_degree,
                        grading_factors, judge_source, confidence, rationale, review_status,
                        locked_by_human, reviewer, reviewed_at, remarks
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_f_uid, mapped_t_uid, target_sys_id, f["column_name"], f.get("column_comment"),
                        f.get("data_type"), int(f.get("is_pk") or 0), f.get("nullable"),
                        json.dumps(f.get("sample_pattern_tags") or [], ensure_ascii=False),
                        f.get("dict_diff_status"), f.get("dict_comment"), f.get("db_comment"),
                        f.get("dict_data_type"), f.get("db_data_type"),
                        int(f.get("excluded") or 0), f.get("exclude_reason"),
                        f.get("cat_l1"), f.get("cat_l2"), f.get("cat_l3"), f.get("cat_l4"), f.get("cat_code"),
                        f.get("data_subject"), int(f.get("is_pi") or 0), int(f.get("is_sensitive_pi") or 0),
                        int(f.get("is_public_data") or 0), f.get("share_attr"), f.get("open_attr"),
                        f.get("industry_level"), f.get("gb_level"), f.get("gb_sub_level"),
                        f.get("impact_objects"), f.get("impact_degree"), f.get("grading_factors"),
                        f.get("judge_source"), f.get("confidence"), f.get("rationale"),
                        f.get("review_status") or "pending", int(f.get("locked_by_human") or 0),
                        f.get("reviewer"), f.get("reviewed_at"), f.get("remarks"),
                    ),
                )
                added += 1
                touched_tables.add(mapped_t_uid)
            else:
                local_f_uid = str(local_f["field_uid"])
                field_uid_remap[inc_f_uid] = local_f_uid
                if local_f_uid in conflict_uids and resolutions.get(local_f_uid, "keep_local") != "take_incoming":
                    continue
                conn.execute(
                    """
                    UPDATE assets_fields
                    SET column_comment = ?, data_type = ?, sample_pattern_tags = ?,
                        excluded = ?, exclude_reason = ?,
                        cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                        is_pi = ?, is_sensitive_pi = ?, is_public_data = ?, share_attr = ?, open_attr = ?,
                        industry_level = ?, gb_level = ?, gb_sub_level = ?,
                        judge_source = ?, confidence = ?, rationale = ?, review_status = ?,
                        locked_by_human = ?, reviewer = ?, reviewed_at = ?, remarks = ?
                    WHERE field_uid = ?
                    """,
                    (
                        f.get("column_comment"), f.get("data_type"),
                        json.dumps(f.get("sample_pattern_tags") or [], ensure_ascii=False),
                        int(f.get("excluded") or 0), f.get("exclude_reason"),
                        f.get("cat_l1"), f.get("cat_l2"), f.get("cat_l3"), f.get("cat_l4"), f.get("cat_code"),
                        int(f.get("is_pi") or 0), int(f.get("is_sensitive_pi") or 0),
                        int(f.get("is_public_data") or 0), f.get("share_attr"), f.get("open_attr"),
                        f.get("industry_level"), f.get("gb_level"), f.get("gb_sub_level"),
                        f.get("judge_source"), f.get("confidence"), f.get("rationale"),
                        f.get("review_status") or "pending", int(f.get("locked_by_human") or 0),
                        f.get("reviewer"), f.get("reviewed_at"), f.get("remarks"),
                        local_f_uid,
                    ),
                )
                updated += 1
                touched_tables.add(mapped_t_uid)

        # Merge important_data_candidates with remapped ref_uids
        existing_cand_ids = {r["id"] for r in conn.execute("SELECT id FROM important_data_candidates").fetchall()}
        for c in pkg["important_data_candidates"]:
            remapped_refs = [
                table_uid_remap.get(u, field_uid_remap.get(u, u)) for u in (c.get("ref_uids") or [])
            ]
            canonical_refs = json.dumps(sorted(set(remapped_refs)), ensure_ascii=False)
            dup = conn.execute(
                "SELECT id FROM important_data_candidates WHERE system_id = ? AND scope_type = ? AND ref_uids = ? LIMIT 1",
                (target_sys_id, c["scope_type"], canonical_refs),
            ).fetchone()
            if dup is not None:
                continue
            cid = str(c["id"]) if str(c["id"]) not in existing_cand_ids else str(uuid4())
            conn.execute(
                """
                INSERT INTO important_data_candidates (
                    id, system_id, scope_type, ref_uids, data_name, trigger_source,
                    matched_clauses, scale_desc, precision_desc, depth_desc, impact_analysis,
                    suggested_level, conclusion, conclusion_reason, reviewer, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid, target_sys_id, c["scope_type"], canonical_refs, c.get("data_name"),
                    c.get("trigger_source"),
                    json.dumps(c.get("matched_clauses") or [], ensure_ascii=False),
                    c.get("scale_desc"), c.get("precision_desc"), c.get("depth_desc"),
                    c.get("impact_analysis"), c.get("suggested_level"),
                    c.get("conclusion") or "pending", c.get("conclusion_reason"),
                    c.get("reviewer"), c.get("reviewed_at"),
                ),
            )
            added += 1

        if rule_strategy == "remap" and local_pack is not None:
            for t_uid in touched_tables:
                t_row = conn.execute("SELECT * FROM assets_tables WHERE table_uid = ?", (t_uid,)).fetchone()
                if t_row is not None and t_row["asset_kind"] in ("table", "view"):
                    _recompute_table_aggregation(conn, dict(t_row), rule_pack=local_pack)

        log_id = str(uuid4())
        conn.execute(
            """
            INSERT INTO import_merge_logs (id, op_type, source_file, rule_pack_hash, added_count, updated_count, conflict_count, applied_at, operator)
            VALUES (?, 'dcpack_merge', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                log_id, filename, preview["incoming_rule_pack_sha256"],
                added, updated, len(preview["conflicts"]), now_iso, clean_actor,
            ),
        )

    project.journal.append(
        {
            "actor": clean_actor,
            "action": "dcpack_merge",
            "target_uid": target_sys_id,
            "after": {
                "source_file": filename,
                "system_name": inc_sys["name"],
                "rule_strategy": rule_strategy,
                "rule_pack_match": preview["rule_pack_match"],
                "added_count": added,
                "updated_count": updated,
                "conflict_count": len(preview["conflicts"]),
                "imported_journal_entries": len(pkg["journal_lines"]),
            },
            "reason": f"合并系统离线包：{filename}",
        }
    )

    return {
        "log_id": log_id,
        "system_id": target_sys_id,
        "system_name": inc_sys["name"],
        "rule_strategy": rule_strategy,
        "added_count": added,
        "updated_count": updated,
        "conflict_count": len(preview["conflicts"]),
    }
