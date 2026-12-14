"""FastAPI routes for field/table review, batch operations, QA sampling, consistency checks & Excel roundtrip."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from app.api.rules import Project, _current, _upload, same_origin
from app.engine.llm_adapter import EngineContract
from app.review.excel_roundtrip import (
    apply_confirmation_diff,
    export_confirmation_excel,
    preview_confirmation_diff,
)
from app.review.service import (
    batch_update_fields,
    get_qa_sample_queue,
    query_fields,
    run_consistency_check,
    update_table_review,
)
from app.rules.loader import load_project
from app.rules.schema import Word


router = APIRouter(prefix="/api", dependencies=[Depends(same_origin)])


class BatchFieldRequest(EngineContract):
    field_uids: list[str] = Field(min_length=1, max_length=5000)
    action: Literal["confirm", "flag", "update"]
    actor: Word = "本机操作员"
    reason: Word | None = None
    changes: dict[str, Any] = Field(default_factory=dict)


class TableReviewRequest(EngineContract):
    actor: Word = "本机操作员"
    reason: Word | None = None
    changes: dict[str, Any] = Field(default_factory=dict)


class CandidateDetailUpdate(EngineContract):
    data_name: Word | None = None
    scale_desc: str | None = Field(default=None, max_length=500)
    precision_desc: str | None = Field(default=None, max_length=500)
    depth_desc: str | None = Field(default=None, max_length=500)
    impact_analysis: str | None = Field(default=None, max_length=2000)


def _content_disposition(ascii_fallback: str, utf8_name: str) -> str:
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(utf8_name)}"


def _decode_header_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(unquote(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "选项头 JSON 格式无效") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(422, "选项头必须为 JSON 对象")
    return parsed


@router.get("/projects/{project_id}/review/fields")
def review_query_fields(
    project: Project,
    system_id: str | None = None,
    table_uid: str | None = None,
    cat_code: str | None = None,
    industry_level: str | None = None,
    gb_level: str | None = None,
    judge_source: str | None = None,
    review_status: str | None = None,
    dict_diff_status: str | None = None,
    is_pi: int | None = Query(default=None, ge=0, le=1),
    is_sensitive_pi: int | None = Query(default=None, ge=0, le=1),
    is_public_data: int | None = Query(default=None, ge=0, le=1),
    locked_by_human: int | None = Query(default=None, ge=0, le=1),
    excluded: int | None = Query(default=0, ge=0, le=1),
    confidence_max: float | None = Query(default=None, ge=0.0, le=1.0),
    confidence_min: float | None = Query(default=None, ge=0.0, le=1.0),
    unclassified_only: bool = False,
    search: str | None = None,
    limit: int = Query(default=5000, ge=1, le=20000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    return query_fields(
        project,
        system_id=system_id,
        table_uid=table_uid,
        cat_code=cat_code,
        industry_level=industry_level,
        gb_level=gb_level,
        judge_source=judge_source,
        review_status=review_status,
        dict_diff_status=dict_diff_status,
        is_pi=is_pi,
        is_sensitive_pi=is_sensitive_pi,
        is_public_data=is_public_data,
        locked_by_human=locked_by_human,
        excluded=excluded,
        confidence_max=confidence_max,
        confidence_min=confidence_min,
        unclassified_only=unclassified_only,
        search=search,
        limit=limit,
        offset=offset,
    )


@router.post("/projects/{project_id}/review/fields/batch")
def review_batch_fields(project: Project, body: BatchFieldRequest) -> dict[str, Any]:
    rule_pack, _ = load_project(project)
    return batch_update_fields(
        project,
        field_uids=body.field_uids,
        action=body.action,
        actor=body.actor,
        reason=body.reason,
        changes=body.changes,
        rule_pack=rule_pack,
    )


@router.put("/projects/{project_id}/review/tables/{table_uid}")
def review_update_table(project: Project, table_uid: str, body: TableReviewRequest) -> dict[str, Any]:
    rule_pack, _ = load_project(project)
    return update_table_review(
        project,
        table_uid,
        actor=body.actor,
        reason=body.reason,
        changes=body.changes,
        rule_pack=rule_pack,
    )


@router.get("/projects/{project_id}/review/qa-sample")
def review_qa_sample(
    project: Project,
    system_id: str | None = None,
    ratio: float = Query(default=0.10, gt=0.0, le=1.0),
    seed: int = 42,
) -> dict[str, Any]:
    return get_qa_sample_queue(project, system_id=system_id, ratio=ratio, seed=seed)


@router.get("/projects/{project_id}/review/consistency")
def review_consistency(project: Project, system_id: str | None = None) -> dict[str, Any]:
    rule_pack, _ = load_project(project)
    return run_consistency_check(project, rule_pack, system_id=system_id)


@router.get("/projects/{project_id}/review/candidates")
def review_list_candidates(
    project: Project,
    system_id: str | None = None,
    conclusion: str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if system_id:
        clauses.append("c.system_id = ?")
        params.append(system_id)
    if conclusion:
        clauses.append("c.conclusion = ?")
        params.append(conclusion)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with project.database.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, s.name AS system_name, s.business_line, s.owner_dept
            FROM important_data_candidates c
            JOIN systems s ON s.id = c.system_id
            {where}
            ORDER BY
                CASE c.conclusion WHEN 'pending' THEN 1 WHEN 'confirmed_core' THEN 2 WHEN 'confirmed_important' THEN 3 ELSE 4 END,
                s.name, c.data_name
            """,
            tuple(params),
        ).fetchall()

    items = []
    for r in rows:
        item = dict(r)
        item["ref_uids"] = json.loads(item["ref_uids"])
        item["matched_clauses"] = json.loads(item["matched_clauses"])
        items.append(item)

    rule_pack, _ = load_project(project)
    clues = (
        [c.model_dump() for c in rule_pack.escalation_and_important_rules.important_data_clues]
        if rule_pack
        else []
    )
    resolved = sum(1 for i in items if i["conclusion"] != "pending")
    return {
        "total": len(items),
        "resolved": resolved,
        "progress_pct": round(resolved / len(items) * 100, 1) if items else 100.0,
        "items": items,
        "reference_clues": clues,
    }


@router.put("/projects/{project_id}/candidates/{candidate_id}")
def update_candidate_details(project: Project, candidate_id: str, body: CandidateDetailUpdate) -> dict[str, Any]:
    if project.repositories.get("important_data_candidates", candidate_id) is None:
        raise HTTPException(404, "重要数据候选不存在")
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    if not payload:
        return project.repositories.get("important_data_candidates", candidate_id) or {}
    return project.repositories.update("important_data_candidates", candidate_id, payload)


@router.get("/projects/{project_id}/review/confirmation-excel")
def download_confirmation_excel(project: Project, system_id: str | None = None) -> Response:
    rule_pack = _current(project)
    content = export_confirmation_excel(project, rule_pack, system_id=system_id)
    utf8_name = f"业务确认版_{project.project_id}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": _content_disposition(f"confirmation_{project.project_id}.xlsx", utf8_name)},
    )


@router.post("/projects/{project_id}/review/confirmation-excel/preview")
async def preview_confirmation_excel(
    request: Request,
    project: Project,
    filename: str = "confirmation.xlsx",
) -> dict[str, Any]:
    rule_pack = _current(project)
    raw = await _upload(request)
    return await run_in_threadpool(preview_confirmation_diff, project, rule_pack, raw, filename=filename)


@router.post("/projects/{project_id}/review/confirmation-excel/apply")
async def apply_confirmation_excel(
    request: Request,
    project: Project,
    filename: str = "confirmation.xlsx",
    actor: str = "本机操作员",
    options_header: Annotated[str | None, Header(alias="X-Review-Options")] = None,
) -> dict[str, Any]:
    rule_pack = _current(project)
    raw = await _upload(request)
    opts = _decode_header_json(options_header)
    selected = opts.get("selected_change_ids")
    return await run_in_threadpool(
        apply_confirmation_diff,
        project,
        rule_pack,
        raw,
        actor=opts.get("actor") or actor,
        filename=opts.get("filename") or filename,
        selected_change_ids=selected,
    )


def install_review(app: FastAPI) -> None:
    app.include_router(router)
