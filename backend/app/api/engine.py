"""FastAPI routes for the three-stage classification engine, LLM probe/preview, SSE progress & candidate sync."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, SecretStr
from starlette.concurrency import run_in_threadpool

from app.api.rules import Project, _current, same_origin
from app.engine.llm_adapter import EngineContract, LLMConfig, probe_llm
from app.engine.pipeline import (
    PipelineConfig,
    PipelineRunManager,
    preview_pipeline_llm,
)
from app.engine.stage3_aggregate import resolve_important_candidate, sync_manual_asset_level
from app.rules.loader import load_project
from app.rules.schema import Word


router = APIRouter(prefix="/api", dependencies=[Depends(same_origin)])


class ProbeRequest(EngineContract):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    api_key: SecretStr | None = None


class CredentialRequest(EngineContract):
    api_key: SecretStr | None = None


class CandidateResolveRequest(EngineContract):
    conclusion: Literal["confirmed_important", "confirmed_core", "excluded"]
    reason: Word
    actor: Word = "本机操作员"


class ManualLevelRequest(EngineContract):
    entity: Literal["assets_tables", "assets_fields"]
    uid: Word
    gb_level: Literal["general", "important", "core"]
    industry_level: Word | None = None
    cat_code: Word | None = None
    reason: Word
    actor: Word = "本机操作员"


def _runs(request: Request) -> PipelineRunManager:
    return request.app.state.engine_runs


def _credential(request: Request) -> SecretStr | None:
    return request.app.state.credentials.get("engine_remote")


@router.get("/engine/credential")
def get_credential_status(request: Request) -> dict[str, bool]:
    return {"configured": _credential(request) is not None}


@router.post("/engine/credential")
def set_credential(request: Request, body: CredentialRequest) -> dict[str, bool]:
    store = request.app.state.credentials
    if body.api_key is None or not body.api_key.get_secret_value().strip():
        store.delete("engine_remote")
        return {"configured": False}
    store.set("engine_remote", body.api_key.get_secret_value().strip())
    return {"configured": True}


@router.post("/engine/probe")
async def probe_model(request: Request, body: ProbeRequest) -> dict[str, Any]:
    cred = body.api_key or _credential(request)
    transport = getattr(request.app.state, "llm_transport", None)
    return await run_in_threadpool(probe_llm, body.llm, credential=cred, transport=transport)


@router.post("/projects/{project_id}/engine/preview")
async def preview_engine(project: Project, body: PipelineConfig) -> dict[str, Any]:
    rule_pack = _current(project)
    return await run_in_threadpool(preview_pipeline_llm, project, rule_pack, body)


@router.post("/projects/{project_id}/engine/run", status_code=202)
async def start_engine_run(request: Request, project: Project, body: PipelineConfig) -> dict[str, Any]:
    rule_pack = _current(project)
    if body.llm.mode == "remote_api":
        if not body.llm.remote_confirmed:
            raise HTTPException(422, "远程/私有化模型会外发脱敏元数据，请先预览样例并确认后再启动")
        if not body.llm.preview_checksum:
            raise HTTPException(422, "缺少脱敏样例预览校验码，请先执行一次预览")
        expected = await run_in_threadpool(preview_pipeline_llm, project, rule_pack, body)
        if expected["checksum"] != body.llm.preview_checksum:
            raise HTTPException(409, "待研判范围或模型配置已变更，请重新预览脱敏样例后再确认")

    transport = getattr(request.app.state, "llm_transport", None)
    hook = getattr(request.app.state, "llm_completion_hook", None)
    return _runs(request).start(
        project,
        rule_pack,
        body,
        credential=_credential(request),
        transport=transport,
        completion_hook=hook,
    )


@router.get("/projects/{project_id}/engine/runs/{run_id}")
def get_engine_run(request: Request, project: Project, run_id: str) -> dict[str, Any]:
    return _runs(request).get(project.project_id, run_id)


@router.post("/projects/{project_id}/engine/runs/{run_id}/cancel")
def cancel_engine_run(request: Request, project: Project, run_id: str) -> dict[str, Any]:
    return _runs(request).cancel(project.project_id, run_id)


@router.get("/projects/{project_id}/engine/runs/{run_id}/events")
def stream_engine_events(request: Request, project: Project, run_id: str) -> StreamingResponse:
    # Verify run exists up front before opening stream
    _runs(request).get(project.project_id, run_id)
    return StreamingResponse(
        _runs(request).iter_sse(project.project_id, run_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/projects/{project_id}/engine/results")
def get_engine_results(
    project: Project,
    system_id: str | None = None,
) -> dict[str, Any]:
    sys_clause = "AND t.system_id = ?" if system_id else ""
    f_clause = "AND f.system_id = ?" if system_id else ""
    c_clause = "WHERE system_id = ?" if system_id else ""
    params = (system_id,) if system_id else ()

    with project.database.connection() as conn:
        summary_row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_fields,
                SUM(CASE WHEN cat_code IS NOT NULL THEN 1 ELSE 0 END) AS classified_fields,
                SUM(CASE WHEN judge_source = 'rule' THEN 1 ELSE 0 END) AS by_rule,
                SUM(CASE WHEN judge_source = 'sample' THEN 1 ELSE 0 END) AS by_sample,
                SUM(CASE WHEN judge_source = 'llm' THEN 1 ELSE 0 END) AS by_llm,
                SUM(CASE WHEN judge_source = 'manual' THEN 1 ELSE 0 END) AS by_manual,
                SUM(CASE WHEN locked_by_human = 1 THEN 1 ELSE 0 END) AS locked_fields,
                SUM(CASE WHEN is_pi = 1 THEN 1 ELSE 0 END) AS pi_fields,
                SUM(CASE WHEN is_sensitive_pi = 1 THEN 1 ELSE 0 END) AS sensitive_pi_fields,
                SUM(CASE WHEN gb_level = 'core' THEN 1 ELSE 0 END) AS gb_core,
                SUM(CASE WHEN gb_level = 'important' THEN 1 ELSE 0 END) AS gb_important,
                SUM(CASE WHEN gb_level = 'general' THEN 1 ELSE 0 END) AS gb_general
            FROM assets_fields f
            WHERE f.excluded = 0 {f_clause}
            """,
            params,
        ).fetchone()

        table_rows = conn.execute(
            f"""
            SELECT t.*, s.name AS system_name,
                   COUNT(f.field_uid) AS field_count,
                   SUM(CASE WHEN f.cat_code IS NOT NULL THEN 1 ELSE 0 END) AS classified_count
            FROM assets_tables t
            JOIN systems s ON s.id = t.system_id
            LEFT JOIN assets_fields f ON f.table_uid = t.table_uid AND f.excluded = 0
            WHERE t.excluded = 0 {sys_clause}
            GROUP BY t.table_uid
            ORDER BY
                CASE COALESCE(t.override_gb_level, t.auto_gb_level)
                    WHEN 'core' THEN 1
                    WHEN 'important' THEN 2
                    WHEN 'general' THEN 3
                    ELSE 4
                END,
                s.name, t.table_name
            LIMIT 1000
            """,
            params,
        ).fetchall()

        cand_rows = conn.execute(
            f"""
            SELECT c.*, s.name AS system_name
            FROM important_data_candidates c
            JOIN systems s ON s.id = c.system_id
            {c_clause}
            ORDER BY
                CASE c.conclusion WHEN 'pending' THEN 1 WHEN 'confirmed_core' THEN 2 WHEN 'confirmed_important' THEN 3 ELSE 4 END,
                s.name, c.data_name
            LIMIT 500
            """,
            params,
        ).fetchall()

    tables = []
    for r in table_rows:
        item = dict(r)
        item["involved_cat_codes"] = json.loads(item["involved_cat_codes"])
        item["mgmt_attrs_json"] = json.loads(item["mgmt_attrs_json"])
        item["field_count"] = int(item["field_count"] or 0)
        item["classified_count"] = int(item["classified_count"] or 0)
        tables.append(item)

    candidates = []
    for r in cand_rows:
        item = dict(r)
        item["ref_uids"] = json.loads(item["ref_uids"])
        item["matched_clauses"] = json.loads(item["matched_clauses"])
        candidates.append(item)

    summary = {k: int(summary_row[k] or 0) for k in summary_row.keys()}
    return {"summary": summary, "tables": tables, "candidates": candidates}


@router.post("/projects/{project_id}/candidates/{candidate_id}/resolve")
def resolve_candidate(project: Project, candidate_id: str, body: CandidateResolveRequest) -> dict[str, Any]:
    rule_pack, _ = load_project(project)
    return resolve_important_candidate(
        project,
        candidate_id,
        conclusion=body.conclusion,
        reason=body.reason,
        actor=body.actor,
        rule_pack=rule_pack,
    )


@router.post("/projects/{project_id}/assets/manual-level")
def manual_level(project: Project, body: ManualLevelRequest) -> dict[str, Any]:
    rule_pack, _ = load_project(project)
    return sync_manual_asset_level(
        project,
        entity=body.entity,
        uid=body.uid,
        gb_level=body.gb_level,
        industry_level=body.industry_level,
        cat_code=body.cat_code,
        reason=body.reason,
        actor=body.actor,
        rule_pack=rule_pack,
    )


def install_engine(app: FastAPI) -> None:
    app.include_router(router)
