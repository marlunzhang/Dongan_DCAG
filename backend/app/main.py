from __future__ import annotations

import os
import threading
import time
import urllib.request
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.api.collect import install_collect
from app.api.engine import install_engine
from app.api.exports import install_exports
from app.api.merge import install_merge
from app.api.review import install_review
from app.api.rules import install_rules
from app.config import AppConfig, LOOPBACK_HOST, MemoryCredentialStore, parse_port_env, reserve_loopback_socket
from app.engine.pipeline import PipelineRunManager
from app.rules.loader import RuleLibrary
from app.store.project_manager import ProjectManager


config = AppConfig.from_environment()


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    application.state.projects = ProjectManager(config.projects_dir)
    application.state.rules = RuleLibrary()
    application.state.drivers_dir = config.drivers_dir
    application.state.engine_runs = PipelineRunManager()
    application.state.credentials = MemoryCredentialStore()
    if key := os.getenv("DCF_DRAFT_REMOTE_KEY"):
        application.state.credentials.set("draft_remote", key)
    if key := os.getenv("DCF_LLM_REMOTE_KEY"):
        application.state.credentials.set("engine_remote", key)
    try:
        yield
    finally:
        application.state.credentials.clear()


app = FastAPI(title="数据分类分级工作台", openapi_url=None, lifespan=lifespan)


class Health(BaseModel):
    status: Literal["ok"] = "ok"
    service: str = "data-classification-workbench"
    version: str = "0.1.0"


@app.get("/api/health", tags=["system"])
def health() -> Health:
    return Health()


install_rules(app)
install_collect(app)
install_engine(app)
install_review(app)
install_merge(app)
install_exports(app)

if (config.static_dir / "index.html").is_file():
    app.mount("/", StaticFiles(directory=config.static_dir, html=True), name="static")
else:
    @app.get("/", include_in_schema=False)
    def frontend_not_built() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "缺少前端资源，请按 README 的构建步骤生成静态文件。"},
        )


def _open_browser_when_ready(url: str) -> None:
    """Wait until local /api/health replies 200 (bypassing any corporate HTTP proxy), then open browser."""
    health_url = f"{url.rstrip('/')}/api/health"

    def _worker() -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with opener.open(health_url, timeout=1.0) as resp:
                    if resp.status == 200:
                        webbrowser.open(url)
                        return
            except Exception:
                time.sleep(0.2)

    threading.Thread(target=_worker, name="dcf-open-browser", daemon=True).start()


def main() -> None:
    preferred_port = parse_port_env(os.getenv("DCF_PORT"))
    with reserve_loopback_socket(preferred_port) as listener:
        port = listener.getsockname()[1]
        url = f"http://{LOOPBACK_HOST}:{port}"
        server = uvicorn.Server(uvicorn.Config(
            app, host=LOOPBACK_HOST, port=port, proxy_headers=False, access_log=False
        ))
        print(f"本机工作台 {url}", flush=True)
        print(f"项目目录   {config.projects_dir}", flush=True)
        print(f"外置驱动   {config.drivers_dir}", flush=True)
        print("安全提示   仅监听 127.0.0.1 本机回环端口，关闭本窗口或按 Ctrl+C 即停止服务。", flush=True)
        if (os.getenv("DCF_OPEN_BROWSER") or "").strip().lower() in ("1", "true", "yes"):
            _open_browser_when_ready(url)
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
