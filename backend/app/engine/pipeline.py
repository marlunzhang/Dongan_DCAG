"""Three-stage hybrid pipeline orchestrator with checkpoint resume, cancellation, and SSE progress."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

import httpx
from pydantic import Field, SecretStr

from app.engine.llm_adapter import (
    CompletionHook,
    EngineContract,
    LLMAdapter,
    LLMConfig,
)
from app.engine.stage1_rules import Stage1RuleEngine
from app.engine.stage2_llm import (
    BM25CategoryPruner,
    build_stage2_batches,
    build_stage2_preview,
    execute_stage2,
)
from app.engine.stage3_aggregate import execute_stage3
from app.rules.schema import RulePack
from app.store.project_manager import ProjectWorkspace


RunScope = Literal["project", "system", "unclassified"]
RunStatus = Literal["queued", "running", "completed", "cancelled", "failed"]


class PipelineConfig(EngineContract):
    scope: RunScope = "project"
    system_id: str | None = None
    only_unclassified: bool = False
    llm: LLMConfig = Field(default_factory=LLMConfig)
    actor: str = Field(default="本机操作员", min_length=1, max_length=100)


@dataclass
class PipelineResult:
    status: Literal["completed", "cancelled"]
    scope: RunScope
    mode: str
    stage1_fields_matched: int = 0
    stage1_fieldless_matched: int = 0
    stage2_batches_total: int = 0
    stage2_batches_completed: int = 0
    stage2_batches_failed: int = 0
    stage2_retries: int = 0
    stage2_fields_classified: int = 0
    stage2_fieldless_classified: int = 0
    stage2_unmatched: int = 0
    stage3_fields_evaluated: int = 0
    stage3_floor_upgrades: int = 0
    stage3_tables_aggregated: int = 0
    stage3_candidates_created: int = 0
    stage3_candidates_updated: int = 0
    locked_preserved: int = 0
    locked_diffs: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "scope": self.scope,
            "mode": self.mode,
            "stage1": {
                "fields_matched": self.stage1_fields_matched,
                "fieldless_matched": self.stage1_fieldless_matched,
            },
            "stage2": {
                "batches_total": self.stage2_batches_total,
                "batches_completed": self.stage2_batches_completed,
                "batches_failed": self.stage2_batches_failed,
                "retries": self.stage2_retries,
                "fields_classified": self.stage2_fields_classified,
                "fieldless_classified": self.stage2_fieldless_classified,
                "unmatched": self.stage2_unmatched,
            },
            "stage3": {
                "fields_evaluated": self.stage3_fields_evaluated,
                "floor_upgrades": self.stage3_floor_upgrades,
                "tables_aggregated": self.stage3_tables_aggregated,
                "candidates_created": self.stage3_candidates_created,
                "candidates_updated": self.stage3_candidates_updated,
                "locked_preserved": self.locked_preserved,
            },
            "locked_diffs": self.locked_diffs,
            "warnings": self.warnings,
            "duration_ms": self.duration_ms,
        }


def _load_scope_data(
    project: ProjectWorkspace,
    *,
    system_id: str | None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    with project.database.connection() as conn:
        if system_id:
            sys_rows = [
                dict(r)
                for r in conn.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchall()
            ]
            if not sys_rows:
                raise FileNotFoundError("指定的业务系统不存在")
            table_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM assets_tables WHERE system_id = ? AND excluded = 0 ORDER BY table_uid",
                    (system_id,),
                ).fetchall()
            ]
            field_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM assets_fields WHERE system_id = ? AND excluded = 0 ORDER BY table_uid, field_uid",
                    (system_id,),
                ).fetchall()
            ]
        else:
            sys_rows = [dict(r) for r in conn.execute("SELECT * FROM systems ORDER BY id").fetchall()]
            table_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM assets_tables WHERE excluded = 0 ORDER BY system_id, table_uid"
                ).fetchall()
            ]
            field_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM assets_fields WHERE excluded = 0 ORDER BY table_uid, field_uid"
                ).fetchall()
            ]

    systems_by_id = {str(s["id"]): s for s in sys_rows}
    fields_by_table: dict[str, list[dict[str, Any]]] = {}
    for f in field_rows:
        f["sample_pattern_tags"] = json.loads(f["sample_pattern_tags"])
        fields_by_table.setdefault(str(f["table_uid"]), []).append(f)
    return systems_by_id, table_rows, fields_by_table


def preview_pipeline_llm(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    config: PipelineConfig,
) -> dict[str, Any]:
    """Simulate Stage 1 without writing DB, then build a sanitized Stage 2 request preview."""
    if config.scope == "system" and not config.system_id:
        raise ValueError("单系统模式必须指定 system_id")
    target_system = config.system_id if config.scope in ("system", "unclassified") else None
    systems_by_id, tables, fields_by_table = _load_scope_data(project, system_id=target_system)
    only_unclassified = config.only_unclassified or config.scope == "unclassified"

    s1 = Stage1RuleEngine(rule_pack)
    simulated_tables = [dict(t) for t in tables]
    simulated_fields: dict[str, list[dict[str, Any]]] = {
        uid: [dict(f) for f in flist] for uid, flist in fields_by_table.items()
    }

    for tbl in simulated_tables:
        if tbl["asset_kind"] in ("file", "api", "derived"):
            if tbl.get("locked_by_human") == 1:
                continue
            if only_unclassified and tbl.get("cat_code"):
                continue
            m = s1.match_fieldless_asset(tbl)
            if m:
                tbl["cat_code"] = m.cat_code
                tbl["confidence"] = m.confidence
                tbl["judge_source"] = m.judge_source
        else:
            for fld in simulated_fields.get(tbl["table_uid"], []):
                if fld.get("locked_by_human") == 1:
                    continue
                if only_unclassified and fld.get("cat_code"):
                    continue
                m = s1.match_field(fld)
                if m:
                    fld["cat_code"] = m.cat_code
                    fld["confidence"] = m.confidence
                    fld["judge_source"] = m.judge_source

    pruner = BM25CategoryPruner(rule_pack)
    batches = build_stage2_batches(
        systems_by_id=systems_by_id,
        tables=simulated_tables,
        fields_by_table=simulated_fields,
        rule_pack=rule_pack,
        pruner=pruner,
    )
    return build_stage2_preview(config.llm, batches)


def run_pipeline(
    project: ProjectWorkspace,
    rule_pack: RulePack,
    config: PipelineConfig,
    *,
    credential: SecretStr | None = None,
    transport: httpx.BaseTransport | None = None,
    completion_hook: CompletionHook | None = None,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> PipelineResult:
    """Execute Stage 1 -> Stage 2 -> Stage 3 serially with per-table checkpoints and human lock safety."""
    if config.scope == "system" and not config.system_id:
        raise ValueError("单系统模式必须指定 system_id")

    t0 = time.monotonic()
    target_system = config.system_id if config.scope in ("system", "unclassified") else None
    only_unclassified = config.only_unclassified or config.scope == "unclassified"
    systems_by_id, tables, fields_by_table = _load_scope_data(project, system_id=target_system)

    result = PipelineResult(status="completed", scope=config.scope, mode=config.llm.mode)
    s1 = Stage1RuleEngine(rule_pack)
    cat_map = {node.code: node for node in rule_pack.taxonomy}
    s1_locked_diffs: list[dict[str, Any]] = []

    # --- Stage 1: Deterministic local rules & sample-tag screening (per-table commits) ---
    total_tables = len(tables)
    for idx, tbl in enumerate(tables, start=1):
        if cancel_event is not None and cancel_event.is_set():
            result.status = "cancelled"
            break
        if progress_cb:
            progress_cb(
                {
                    "stage": "stage1_rules",
                    "stage_label": "Stage 1 · 本地规则与抽样初筛",
                    "current": idx,
                    "total": max(total_tables, 1),
                    "message": f"正在初筛 {tbl['table_name']}（{idx}/{total_tables}）",
                }
            )

        t_uid = str(tbl["table_uid"])
        if tbl["asset_kind"] in ("file", "api", "derived"):
            match = s1.match_fieldless_asset(tbl)
            if tbl.get("locked_by_human") == 1:
                if match and match.cat_code != tbl.get("cat_code"):
                    s1_locked_diffs.append(
                        {
                            "entity": "assets_tables",
                            "uid": t_uid,
                            "name": tbl["table_name"],
                            "current_cat_code": tbl.get("cat_code"),
                            "suggested_cat_code": match.cat_code,
                            "note": "已人工锁定，未覆写；规则初筛建议不同分类",
                        }
                    )
                continue
            if only_unclassified and tbl.get("cat_code"):
                continue
            if match:
                cat = cat_map[match.cat_code]
                with project.database.connection() as conn:
                    conn.execute(
                        """
                        UPDATE assets_tables
                        SET cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                            auto_industry_level = ?,
                            is_pi = ?, is_sensitive_pi = ?, is_public_data = ?,
                            share_attr = COALESCE(share_attr, ?),
                            open_attr = COALESCE(open_attr, ?),
                            judge_source = ?, confidence = ?, rationale = ?, review_status = 'pending'
                        WHERE table_uid = ? AND locked_by_human = 0 AND excluded = 0
                        """,
                        (
                            cat.l1, cat.l2, cat.l3, cat.l4, cat.code,
                            cat.default_industry_level,
                            1 if cat.default_flags.is_pi else 0,
                            1 if cat.default_flags.is_sensitive_pi else 0,
                            1 if cat.default_flags.is_public_data else 0,
                            cat.default_flags.share_attr,
                            cat.default_flags.open_attr,
                            match.judge_source, match.confidence, match.rationale, t_uid,
                        ),
                    )
                result.stage1_fieldless_matched += 1
            continue

        # Relational table fields
        t_fields = fields_by_table.get(t_uid, [])
        updates: list[tuple[Any, ...]] = []
        for fld in t_fields:
            f_uid = str(fld["field_uid"])
            match = s1.match_field(fld)
            if fld.get("locked_by_human") == 1:
                if match and match.cat_code != fld.get("cat_code"):
                    s1_locked_diffs.append(
                        {
                            "entity": "assets_fields",
                            "uid": f_uid,
                            "name": f"{tbl['table_name']}.{fld['column_name']}",
                            "current_cat_code": fld.get("cat_code"),
                            "suggested_cat_code": match.cat_code,
                            "note": "已人工锁定，未覆写；规则初筛建议不同分类",
                        }
                    )
                continue
            if only_unclassified and fld.get("cat_code"):
                continue
            if match:
                cat = cat_map[match.cat_code]
                updates.append(
                    (
                        cat.l1, cat.l2, cat.l3, cat.l4, cat.code,
                        cat.default_industry_level,
                        1 if cat.default_flags.is_pi else 0,
                        1 if cat.default_flags.is_sensitive_pi else 0,
                        1 if cat.default_flags.is_public_data else 0,
                        cat.default_flags.share_attr,
                        cat.default_flags.open_attr,
                        match.judge_source, match.confidence, match.rationale, f_uid,
                    )
                )
        if updates:
            with project.database.connection() as conn:
                conn.executemany(
                    """
                    UPDATE assets_fields
                    SET cat_l1 = ?, cat_l2 = ?, cat_l3 = ?, cat_l4 = ?, cat_code = ?,
                        industry_level = ?,
                        is_pi = ?, is_sensitive_pi = ?, is_public_data = ?,
                        share_attr = COALESCE(share_attr, ?),
                        open_attr = COALESCE(open_attr, ?),
                        judge_source = ?, confidence = ?, rationale = ?, review_status = 'pending'
                    WHERE field_uid = ? AND locked_by_human = 0 AND excluded = 0
                    """,
                    updates,
                )
            result.stage1_fields_matched += len(updates)

    # --- Stage 2: Optional LLM batch semantic understanding (skips if rules_only or cancelled) ---
    if result.status != "cancelled" and config.llm.mode != "rules_only":
        systems_by_id, tables, fields_by_table = _load_scope_data(project, system_id=target_system)
        pruner = BM25CategoryPruner(rule_pack)
        batches = build_stage2_batches(
            systems_by_id=systems_by_id,
            tables=tables,
            fields_by_table=fields_by_table,
            rule_pack=rule_pack,
            pruner=pruner,
        )
        adapter = LLMAdapter(
            config.llm,
            credential=credential,
            transport=transport,
            completion_hook=completion_hook,
        )
        s2_stats = execute_stage2(
            database=project.database,
            rule_pack=rule_pack,
            batches=batches,
            adapter=adapter,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
        )
        result.stage2_batches_total = s2_stats.batches_total
        result.stage2_batches_completed = s2_stats.batches_completed
        result.stage2_batches_failed = s2_stats.batches_failed
        result.stage2_retries = s2_stats.retries
        result.stage2_fields_classified = s2_stats.fields_classified
        result.stage2_fieldless_classified = s2_stats.fieldless_classified
        result.stage2_unmatched = s2_stats.unmatched
        if s2_stats.warnings:
            result.warnings.extend(s2_stats.warnings)
        if s2_stats.cancelled:
            result.status = "cancelled"

    # --- Stage 3: Always finalize deterministic floor rules, GB mapping & table aggregation ---
    if progress_cb:
        progress_cb(
            {
                "stage": "stage3_aggregate",
                "stage_label": "Stage 3 · 底线校验、表级聚合与重要数据触发",
                "current": 1,
                "total": 1,
                "message": "正在执行底线红线、国标映射、表级就高汇总与附录 G 候选触发…",
            }
        )
    s3 = execute_stage3(
        project,
        rule_pack,
        system_id=target_system,
        stage1_locked_diffs=s1_locked_diffs,
    )
    result.stage3_fields_evaluated = s3.fields_evaluated
    result.stage3_floor_upgrades = s3.floor_upgrades
    result.stage3_tables_aggregated = s3.tables_aggregated
    result.stage3_candidates_created = s3.candidates_created
    result.stage3_candidates_updated = s3.candidates_updated
    result.locked_preserved = s3.locked_preserved
    result.locked_diffs = s3.locked_diffs
    result.duration_ms = int((time.monotonic() - t0) * 1000)

    project.journal.append(
        {
            "actor": config.actor,
            "action": "engine_run",
            "target_uid": target_system or project.project_id,
            "after": {
                "status": result.status,
                "scope": result.scope,
                "mode": result.mode,
                "stage1_fields": result.stage1_fields_matched,
                "stage2_fields": result.stage2_fields_classified,
                "stage2_batches_completed": result.stage2_batches_completed,
                "stage2_batches_total": result.stage2_batches_total,
                "stage3_tables": result.stage3_tables_aggregated,
                "candidates_created": result.stage3_candidates_created,
                "locked_preserved": result.locked_preserved,
            },
            "reason": f"三级混合语义研判（{result.mode} / {result.scope}）",
        }
    )

    return result


@dataclass
class _RunRecord:
    run_id: str
    project_id: str
    status: RunStatus
    started_at: str
    finished_at: str | None = None
    progress: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cond: threading.Condition = field(default_factory=threading.Condition)

    def snapshot(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "progress": self.progress,
            "result": self.result,
            "error": self.error,
        }


class PipelineRunManager:
    """In-memory coordinator for background pipeline runs with live SSE streaming & cancel."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, _RunRecord] = {}

    def start(
        self,
        project: ProjectWorkspace,
        rule_pack: RulePack,
        config: PipelineConfig,
        *,
        credential: SecretStr | None = None,
        transport: httpx.BaseTransport | None = None,
        completion_hook: CompletionHook | None = None,
    ) -> dict[str, Any]:
        run_id = str(uuid4())
        rec = _RunRecord(
            run_id=run_id,
            project_id=project.project_id,
            status="running",
            started_at=datetime.now(timezone.utc).isoformat(),
            progress={"stage": "init", "stage_label": "准备启动", "current": 0, "total": 1, "message": "正在加载资产与规则包…"},
        )
        with self._lock:
            self._runs[run_id] = rec
            # Keep memory bounded to last 50 runs
            if len(self._runs) > 50:
                oldest = next(iter(self._runs))
                if oldest != run_id:
                    self._runs.pop(oldest, None)

        def _push(event: dict[str, Any]) -> None:
            with rec.cond:
                rec.progress = event
                rec.events.append({"type": "progress", "data": event})
                rec.cond.notify_all()

        def _worker() -> None:
            try:
                res = run_pipeline(
                    project,
                    rule_pack,
                    config,
                    credential=credential,
                    transport=transport,
                    completion_hook=completion_hook,
                    cancel_event=rec.cancel_event,
                    progress_cb=_push,
                )
                with rec.cond:
                    rec.status = "cancelled" if res.status == "cancelled" else "completed"
                    rec.finished_at = datetime.now(timezone.utc).isoformat()
                    rec.result = res.to_dict()
                    rec.events.append({"type": "done", "data": rec.snapshot()})
                    rec.cond.notify_all()
            except Exception as exc:
                with rec.cond:
                    rec.status = "failed"
                    rec.finished_at = datetime.now(timezone.utc).isoformat()
                    rec.error = str(exc) or type(exc).__name__
                    rec.events.append({"type": "error", "data": rec.snapshot()})
                    rec.cond.notify_all()

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return rec.snapshot()

    def get(self, project_id: str, run_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(run_id)
        if rec is None or rec.project_id != project_id:
            raise FileNotFoundError("研判任务不存在")
        with rec.cond:
            return rec.snapshot()

    def cancel(self, project_id: str, run_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._runs.get(run_id)
        if rec is None or rec.project_id != project_id:
            raise FileNotFoundError("研判任务不存在")
        rec.cancel_event.set()
        with rec.cond:
            return rec.snapshot()

    def iter_sse(self, project_id: str, run_id: str) -> Iterator[str]:
        with self._lock:
            rec = self._runs.get(run_id)
        if rec is None or rec.project_id != project_id:
            raise FileNotFoundError("研判任务不存在")

        cursor = 0
        while True:
            heartbeat = False
            with rec.cond:
                if cursor >= len(rec.events) and rec.status in ("queued", "running"):
                    rec.cond.wait(timeout=1.0)
                    if cursor >= len(rec.events) and rec.status in ("queued", "running"):
                        heartbeat = True
                pending = rec.events[cursor:]
                cursor = len(rec.events)
                terminal = rec.status in ("completed", "cancelled", "failed")

            if heartbeat:
                yield ": heartbeat\n\n"
            for ev in pending:
                payload = json.dumps(ev["data"], ensure_ascii=False)
                yield f"event: {ev['type']}\ndata: {payload}\n\n"

            if terminal and cursor >= len(rec.events):
                break
