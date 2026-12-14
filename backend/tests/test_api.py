from __future__ import annotations

import re
import socket
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import AppConfig


def test_health_does_not_open_projects_or_expose_credentials(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    monkeypatch.setenv("DCF_PROJECTS_DIR", str(root))
    monkeypatch.setattr(main, "config", AppConfig.from_environment())
    with TestClient(main.app) as client:
        assert main.app.state.projects.projects_dir == root
        store = main.app.state.credentials
        store.set("db", "test-only-value")
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok", "service": "data-classification-workbench", "version": "0.1.0",
        }
        assert not root.exists()
    assert store.get("db") is None


def test_static_bundle_is_local_and_complete():
    with TestClient(main.app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "数据分类分级工作台" in page.text
        urls = re.findall(r'(?:src|href)="([^"]+)"', page.text)
        assert any(url.endswith(".css") for url in urls)
        assert any(url.endswith(".js") for url in urls)
        for url in urls:
            assert not urlsplit(url).netloc and not urlsplit(url).scheme
            resource = client.get(url)
            assert resource.status_code == 200 and resource.content
            if url.endswith(".css"):
                assert not re.search(r"@import|url\(\s*['\"]?(?:https?:)?//", resource.text, re.I)
        assert "connect-src 'self'" in page.text
        for private_url in ("/references/README.md", "/docs", "/redoc", "/openapi.json"):
            assert client.get(private_url).status_code == 404


def test_launcher_hands_a_reserved_loopback_port_to_uvicorn(monkeypatch):
    observed = []

    def capture_run(server, *, sockets):
        (listener,) = sockets
        host, port = listener.getsockname()
        assert host == server.config.host == "127.0.0.1"
        assert port == server.config.port and 0 < port <= 65535
        assert not server.config.reload
        with socket.socket() as other, pytest.raises(OSError):
            other.bind((host, port))
        observed.append(listener)

    monkeypatch.setattr(main.uvicorn.Server, "run", capture_run)
    main.main()
    assert len(observed) == 1 and observed[0].fileno() == -1
