"""Thin local routes. A draft or Excel import never implicitly replaces a project."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError
from starlette.concurrency import run_in_threadpool

from app.rules.draft_model import Material, Mode, prepare_draft
from app.rules.excel_sync import export_excel, import_excel
from app.rules.loader import (
    Conflict, RuleLibrary, edit_category, load_project, save_project,
)
from app.rules.office import MAX_UPLOAD
from app.rules.schema import Category, Contract, DetectionClue, PackId, RulePack, Word
from app.store.project_manager import ProjectManager, ProjectWorkspace


def same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise HTTPException(403, "只接受工作台同源请求")


router = APIRouter(prefix="/api", dependencies=[Depends(same_origin)])


class ProjectInput(Contract):
    project_id: str = Field(pattern=r"^[\w-]{1,64}$")
    name: Word
    customer_name: Word | None = None
    owner: Word | None = None


class Compose(Contract):
    primary: PackId
    overlays: list[PackId] = Field(default_factory=list, max_length=2)
    divisions: int | None = Field(default=None, ge=2, le=4)


class Change(Contract):
    actor: Word
    revision: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    reason: Word | None = None


class Derive(Change, Compose):
    pass


class Edit(Change):
    node: Category
    clue: DetectionClue


class Publish(Change):
    pack: RulePack
    source: Literal["editor", "excel", "draft"]
    confirmed: bool


class SaveTeam(Change):
    pack_id: PackId
    name: Word


def _library(request: Request) -> RuleLibrary:
    return request.app.state.rules


def _project(request: Request, project_id: str) -> ProjectWorkspace:
    return request.app.state.projects.open_project(project_id)


Library = Annotated[RuleLibrary, Depends(_library)]
Project = Annotated[ProjectWorkspace, Depends(_project)]


def _state(project: ProjectWorkspace) -> dict:
    pack, revision = load_project(project)
    return {"project_id": project.project_id, "name": project.name, "pack": pack, "revision": revision}


def _current(project: ProjectWorkspace) -> RulePack:
    pack, _ = load_project(project)
    if pack is None:
        raise HTTPException(404, "项目尚未启用规则")
    return pack


@router.get("/projects")
def projects(request: Request) -> list[dict]:
    manager: ProjectManager = request.app.state.projects
    return manager.list_projects()


@router.post("/projects", status_code=201)
def create_project(request: Request, body: ProjectInput) -> dict:
    project = request.app.state.projects.create_project(**body.model_dump())
    return _state(project)


@router.get("/rules/packs")
def list_packs(library: Library) -> list[dict]:
    return library.catalog()


@router.get("/rules/packs/{pack_id}")
def get_pack(pack_id: PackId, library: Library) -> RulePack:
    return library.load(pack_id)


@router.post("/rules/compose")
def compose(body: Compose, library: Library) -> RulePack:
    return library.compose(**body.model_dump())


@router.get("/projects/{project_id}/rules")
def get_rules(project: Project) -> dict:
    return _state(project)


@router.post("/projects/{project_id}/rules/derive")
def derive(body: Derive, project: Project, library: Library) -> dict:
    library.derive(project, body.primary, overlays=body.overlays, divisions=body.divisions,
                   actor=body.actor, revision=body.revision)
    return _state(project)


@router.get("/projects/{project_id}/rules/taxonomy")
def taxonomy(project: Project) -> list[Category]:
    return _current(project).taxonomy


def _edit(project: ProjectWorkspace, change: Change, code: str | None) -> dict:
    pack = _current(project)
    if isinstance(change, Edit):
        updated = edit_category(pack, code, change.node, change.clue)
        action = "category_edit" if code else "category_create"
    else:
        updated = edit_category(pack, code, None, None)
        action = "category_delete"
    save_project(project, updated, actor=change.actor, revision=change.revision,
                 action=action, reason=change.reason or code or updated.taxonomy[-1].code)
    return _state(project)


@router.post("/projects/{project_id}/rules/taxonomy", status_code=201)
def add_category(project: Project, body: Edit) -> dict:
    return _edit(project, body, None)


@router.put("/projects/{project_id}/rules/taxonomy/{code}")
def update_category(project: Project, code: str, body: Edit) -> dict:
    return _edit(project, body, code)


@router.delete("/projects/{project_id}/rules/taxonomy/{code}")
def delete_category(project: Project, code: str, body: Change) -> dict:
    return _edit(project, body, code)


def _workbook(pack: RulePack) -> Response:
    return Response(
        content=export_excel(pack),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{pack.meta.pack_id}.xlsx"'},
    )


@router.get("/projects/{project_id}/rules/excel")
def project_excel(project: Project) -> Response:
    return _workbook(_current(project))


@router.post("/rules/excel/export")
def export_edited(pack: RulePack) -> Response:
    return _workbook(pack)


async def _upload(request: Request) -> bytes:
    # Use raw bytes. No multipart spool or temporary copy of a customer document.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_UPLOAD:
            raise HTTPException(413, "文件超过 12 MiB")
        body.extend(chunk)
    return bytes(body)


@router.post("/rules/excel/import")
async def excel_preview(request: Request) -> RulePack:
    return await run_in_threadpool(import_excel, await _upload(request))


@router.post("/rules/drafts")
async def draft_preview(request: Request, fmt: Literal["md", "docx", "pdf"],
                        mode: Mode = "rules_only", material: Material = "sensitive",
                        confirmation: Annotated[str | None, Header(alias="X-Confirm-Preview")] = None) -> dict:
    return await run_in_threadpool(
        prepare_draft, await _upload(request), fmt, mode=mode, material=material,
        confirmation=confirmation, credential=request.app.state.credentials.get("draft_remote"),
    )


@router.post("/rules/review")
def review(pack: RulePack) -> dict:
    return {"valid": True, "pack": pack}


@router.post("/projects/{project_id}/rules/publish")
def publish(project: Project, body: Publish) -> dict:
    if not body.confirmed:
        raise HTTPException(422, "须完成人工审校并确认发布")
    save_project(project, body.pack, actor=body.actor, revision=body.revision,
                 action=f"rule_publish_{body.source}", reason=body.reason)
    return _state(project)


@router.post("/projects/{project_id}/rules/team", status_code=201)
def save_team(project: Project, body: SaveTeam, library: Library) -> RulePack:
    if body.revision is None:
        raise Conflict("请先发布项目规则")
    return library.save_team(project, body.pack_id, body.name, actor=body.actor, revision=body.revision)


_FIELD_NAMES = {
    "meta": "规则包信息", "taxonomy": "分类树", "grading_framework": "分级与映射",
    "detection_clues": "识别线索", "escalation_and_important_rules": "升级与重要数据",
    "protection_controls": "保护措施", "code": "编码", "description": "说明",
    "field_name_keywords": "关键词", "semantic_guide": "语义指南", "basis": "依据",
    "industry_levels": "行业级别", "gb_mapping": "国标映射", "floor_rules": "最低级别",
    "scale_triggers": "规模预警", "minimum": "触发下限", "threshold": "命中率下限",
    "pack_id": "规则包编号", "project_id": "项目编号", "name": "名称", "actor": "操作人",
    "l1": "一级分类", "l2": "二级分类", "l3": "三级分类", "l4": "四级分类",
}


def _validation_message(item: dict) -> str:
    path = []
    for key in item["loc"]:
        if isinstance(key, int):
            path.append(f"第 {key + 1} 项")
        elif key in _FIELD_NAMES:
            path.append(_FIELD_NAMES[key])
    kind = item["type"]
    message = {
        "missing": "缺少必填项", "string_too_short": "不能为空", "string_too_long": "文字过长",
        "string_type": "请填写文本", "int_type": "请填写整数", "float_type": "请填写数字",
        "greater_than": "数值必须高于下限", "less_than_equal": "数值超出上限",
        "extra_forbidden": "含有未定义字段", "literal_error": "请使用规定的选项",
        "string_pattern_mismatch": "格式不符合要求",
    }.get(kind, item["msg"].removeprefix("Value error, "))
    return f"{' / '.join(path) or '规则包'} · {message}"


def _problem(request: Request, error: Exception) -> JSONResponse:
    status = 422
    if isinstance(error, (RequestValidationError, ValidationError)):
        message = "。".join(_validation_message(item) for item in error.errors()[:6])
    elif isinstance(error, FileNotFoundError):
        status, message = 404, "项目、分类或规则包不存在"
    elif isinstance(error, FileExistsError):
        status, message = 409, "该编号已存在，请使用其他编号"
    elif isinstance(error, Conflict):
        status, message = 409, str(error)
    elif isinstance(error, OSError):
        status, message = 500, "本地读写失败，请检查项目状态与目录权限"
    else:
        message = str(error)
    return JSONResponse({"detail": message}, status_code=status)


def install_rules(app: FastAPI) -> None:
    for exc_type in (ValueError, RequestValidationError, OSError):
        app.add_exception_handler(exc_type, _problem)
    app.include_router(router)
