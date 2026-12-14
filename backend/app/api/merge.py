"""FastAPI routes for multi-system offline .dcpack.zip export, conflict preview, merge & logs."""

from __future__ import annotations

import json
from typing import Annotated, Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from app.api.rules import Project, same_origin
from app.store.pack_merge import (
    MAX_PACK_ZIP_BYTES,
    apply_dcpack_merge,
    export_system_dcpack,
    preview_dcpack_merge,
)


router = APIRouter(prefix="/api", dependencies=[Depends(same_origin)])


async def _upload_zip(request: Request) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > MAX_PACK_ZIP_BYTES:
            raise HTTPException(413, "系统离线包超过 24 MiB 上限")
        buf.extend(chunk)
    return bytes(buf)


def _decode_opts(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(unquote(raw))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, "X-Merge-Options 格式无效") from exc
    if not isinstance(data, dict):
        raise HTTPException(422, "X-Merge-Options 必须为 JSON 对象")
    return data


@router.get("/projects/{project_id}/merge/export/{system_id}")
def download_system_dcpack(project: Project, system_id: str, actor: str = "本机操作员") -> Response:
    filename, content = export_system_dcpack(project, system_id, actor=actor)
    disp = f"attachment; filename=\"system.dcpack.zip\"; filename*=UTF-8''{quote(filename)}"
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": disp},
    )


@router.post("/projects/{project_id}/merge/preview")
async def preview_merge(
    request: Request,
    project: Project,
    filename: str = "system.dcpack.zip",
) -> dict[str, Any]:
    raw = await _upload_zip(request)
    return await run_in_threadpool(preview_dcpack_merge, project, raw, filename=filename)


@router.post("/projects/{project_id}/merge/apply")
async def apply_merge(
    request: Request,
    project: Project,
    filename: str = "system.dcpack.zip",
    actor: str = "本机操作员",
    options_header: Annotated[str | None, Header(alias="X-Merge-Options")] = None,
) -> dict[str, Any]:
    raw = await _upload_zip(request)
    opts = _decode_opts(options_header)
    return await run_in_threadpool(
        apply_dcpack_merge,
        project,
        raw,
        actor=opts.get("actor") or actor,
        filename=opts.get("filename") or filename,
        rule_strategy=opts.get("rule_strategy") or "exact",
        conflict_resolutions=opts.get("conflict_resolutions") or {},
    )


@router.get("/projects/{project_id}/merge/logs")
def list_merge_logs(project: Project) -> list[dict[str, Any]]:
    rows = project.repositories.list("import_merge_logs", limit=200)
    rows.sort(key=lambda r: r.get("applied_at") or "", reverse=True)
    return rows


def install_merge(app: FastAPI) -> None:
    app.include_router(router)
