"""FastAPI routes for the 4 core delivery artifacts and custom template listing."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, Response
from starlette.concurrency import run_in_threadpool

from app.api.rules import Project, _current, same_origin
from app.exporters.context import build_delivery_context
from app.exporters.important_catalog import export_important_catalog_excel
from app.exporters.inventory_excel import export_inventory_excel, list_inventory_templates
from app.exporters.protection_list import export_protection_list_excel, export_protection_list_markdown
from app.exporters.report_gen import export_report_docx, export_report_markdown


router = APIRouter(prefix="/api", dependencies=[Depends(same_origin)])

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_MD_MIME = "text/markdown; charset=utf-8"


def _disp(ascii_fallback: str, utf8_name: str) -> str:
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(utf8_name)}"


@router.get("/projects/{project_id}/exports/templates")
def get_export_templates(project: Project) -> list[dict[str, str]]:
    return list_inventory_templates(project)


@router.get("/projects/{project_id}/exports/history")
def get_export_history(project: Project) -> list[dict[str, Any]]:
    exp_dir = project.path / "exports"
    if not exp_dir.is_dir():
        return []
    items = []
    for path in sorted(exp_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.is_file() and not path.is_symlink():
            st = path.stat()
            items.append({
                "filename": path.name,
                "size_bytes": st.st_size,
                "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            })
    return items[:100]


@router.get("/projects/{project_id}/exports/inventory")
async def download_inventory(
    project: Project,
    template_id: str = "general_gov_23",
    system_id: str | None = None,
) -> Response:
    rule_pack = _current(project)
    filename, data = await run_in_threadpool(
        export_inventory_excel, project, rule_pack, template_id=template_id, system_id=system_id
    )
    return Response(
        content=data,
        media_type=_XLSX_MIME,
        headers={"Content-Disposition": _disp(f"inventory_{template_id}.xlsx", filename)},
    )


@router.get("/projects/{project_id}/exports/important-catalog")
async def download_important_catalog(
    project: Project,
    system_id: str | None = None,
    include_pending: bool = False,
) -> Response:
    rule_pack = _current(project)
    filename, data = await run_in_threadpool(
        export_important_catalog_excel,
        project,
        rule_pack,
        system_id=system_id,
        include_pending=include_pending,
    )
    return Response(
        content=data,
        media_type=_XLSX_MIME,
        headers={"Content-Disposition": _disp("important_catalog.xlsx", filename)},
    )


@router.get("/projects/{project_id}/exports/protection-list")
async def download_protection_list(
    project: Project,
    fmt: Literal["xlsx", "md"] = "xlsx",
    system_id: str | None = None,
) -> Response:
    rule_pack = _current(project)
    if fmt == "md":
        filename, text = await run_in_threadpool(
            export_protection_list_markdown, project, rule_pack, system_id=system_id
        )
        return Response(
            content=text.encode("utf-8"),
            media_type=_MD_MIME,
            headers={"Content-Disposition": _disp("protection_list.md", filename)},
        )
    filename, data = await run_in_threadpool(
        export_protection_list_excel, project, rule_pack, system_id=system_id
    )
    return Response(
        content=data,
        media_type=_XLSX_MIME,
        headers={"Content-Disposition": _disp("protection_list.xlsx", filename)},
    )


@router.get("/projects/{project_id}/exports/report")
async def download_report(
    project: Project,
    fmt: Literal["docx", "md"] = "docx",
    system_id: str | None = None,
) -> Response:
    rule_pack = _current(project)
    if fmt == "md":
        filename, text = await run_in_threadpool(
            export_report_markdown, project, rule_pack, system_id=system_id
        )
        return Response(
            content=text.encode("utf-8"),
            media_type=_MD_MIME,
            headers={"Content-Disposition": _disp("classification_report.md", filename)},
        )
    filename, data = await run_in_threadpool(
        export_report_docx, project, rule_pack, system_id=system_id
    )
    return Response(
        content=data,
        media_type=_DOCX_MIME,
        headers={"Content-Disposition": _disp("classification_report.docx", filename)},
    )


@router.get("/projects/{project_id}/exports/report-preview")
async def preview_report_markdown(project: Project, system_id: str | None = None) -> dict[str, Any]:
    rule_pack = _current(project)

    def _run() -> dict[str, Any]:
        ctx = build_delivery_context(project, rule_pack, system_id=system_id)
        filename, markdown = export_report_markdown(
            project, rule_pack, system_id=system_id, archive=False
        )
        return {
            "filename": filename,
            "markdown": markdown,
            "stats": ctx.stats,
            "consistency": ctx.consistency,
        }

    return await run_in_threadpool(_run)


def install_exports(app: FastAPI) -> None:
    app.include_router(router)
