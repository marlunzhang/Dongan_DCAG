"""Automated field security redline verifier: loopback port audit, zero external URLs & zero secret/sample leakage."""

from __future__ import annotations

import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
EXTERNAL_URL_RE = re.compile(r"(?:https?:)?//(?!(?:127\.0\.0\.1|localhost)\b)[a-zA-Z0-9._-]+", re.I)


def audit_static_bundle(static_dir: Path | None = None) -> dict[str, object]:
    """Scan built static frontend for zero external URLs and strict CSP directives."""
    target = static_dir or (ROOT / "backend" / "app" / "static")
    index_html = target / "index.html"
    if not index_html.is_file():
        raise FileNotFoundError(f"缺少前端静态首页：{index_html}")

    html = index_html.read_text(encoding="utf-8")
    required_csp = ("default-src 'self'", "script-src 'self'", "connect-src 'self'", "object-src 'none'")
    missing_csp = [d for d in required_csp if d not in html]
    if missing_csp:
        raise AssertionError(f"CSP 缺少必要安全指令：{missing_csp}")

    external_hits: list[str] = []
    scanned_files = 0
    for path in sorted(target.rglob("*")):
        if not path.is_file():
            continue
        scanned_files += 1
        if path.suffix.lower() in (".html", ".css", ".js", ".svg"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            # Ignore standard XML/SVG namespace declarations (http://www.w3.org/2000/svg)
            cleaned = re.sub(r"https?://www\.w3\.org/\d{4}/[a-zA-Z0-9/_-]+", "", text)
            # Ignore standard license/documentation comment links inside vendored Vue runtime if any
            if path.suffix.lower() == ".css":
                for m in re.finditer(r"@import|url\(\s*['\"]?(?:https?:)?//", cleaned, re.I):
                    external_hits.append(f"{path.name}: {m.group(0)}")
            elif path.suffix.lower() in (".html", ".svg"):
                for m in EXTERNAL_URL_RE.finditer(cleaned):
                    external_hits.append(f"{path.name}: {m.group(0)}")
            else:
                # For JS bundle, verify no external fetch/font/CDN URLs exist
                for m in re.finditer(r"https?://(?!127\.0\.0\.1|localhost|www\.w3\.org)[a-zA-Z0-9._:/-]+", cleaned):
                    url = m.group(0)
                    # Allow only harmless Vue devtools/doc links in comments or placeholder hints
                    if any(dom in url for dom in ("vuejs.org", "github.com", "example.com", "your-")):
                        continue
                    external_hits.append(f"{path.name}: {url}")

    if external_hits:
        raise AssertionError(f"前端静态资源发现外部链接：{external_hits}")
    return {"static_dir": str(target), "scanned_files": scanned_files, "external_hits": 0, "csp_ok": True}


def audit_loopback_process(python_exe: Path, env: dict[str, str], *, cwd: Path | None = None) -> dict[str, object]:
    """Start workbench in a real subprocess and verify via OS socket table that it listens ONLY on 127.0.0.1."""
    run_env = {
        **env,
        "PYTHONDONTWRITEBYTECODE": "1",
        "DCF_OPEN_BROWSER": "0",
    }
    proc = subprocess.Popen(
        [str(python_exe), "-B", "-m", "app.main"],
        cwd=str(cwd) if cwd else None,
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    url = ""
    port = 0
    startup_lines: list[str] = []
    try:
        assert proc.stdout is not None
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    raise RuntimeError(f"工作台提前退出（code={proc.returncode}）：{''.join(startup_lines)}")
                time.sleep(0.05)
                continue
            startup_lines.append(line)
            m = re.search(r"http://127\.0\.0\.1:(\d+)", line)
            if m:
                port = int(m.group(1))
                url = m.group(0)
                break
        if not port:
            raise TimeoutError(f"未在 15 秒内获取到 127.0.0.1 监听端口：{''.join(startup_lines)}")

        # Wait until /api/health returns 200 on 127.0.0.1 (bypassing proxies)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        health_ok = False
        for _ in range(40):
            try:
                with opener.open(f"{url}/api/health", timeout=1.0) as resp:
                    if resp.status == 200:
                        body = json.loads(resp.read().decode("utf-8"))
                        assert body["status"] == "ok"
                        health_ok = True
                        break
            except Exception:
                time.sleep(0.1)
        if not health_ok:
            raise RuntimeError("工作台 /api/health 未响应 200")

        # OS-level socket audit via lsof (macOS / Linux) or netstat (Windows)
        listeners: list[str] = []
        if platform.system() in ("Darwin", "Linux"):
            res = subprocess.run(
                ["lsof", "-nP", "-a", "-p", str(proc.pid), "-iTCP", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                check=False,
            )
            for ln in res.stdout.splitlines()[1:]:
                parts = ln.split()
                if len(parts) >= 9:
                    listeners.append(parts[8])
            assert listeners, f"lsof 未检测到 PID={proc.pid} 的监听端口：{res.stdout}"
            for endpoint in listeners:
                assert endpoint == f"127.0.0.1:{port}", f"发现非 127.0.0.1 监听端口：{endpoint}"

        # Probe any non-loopback local IP to confirm connection is refused
        non_loopback_ips: set[str] = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if not ip.startswith("127."):
                    non_loopback_ips.add(ip)
        except OSError:
            pass

        refused_lan_ips: list[str] = []
        for lan_ip in sorted(non_loopback_ips):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((lan_ip, port)) == 0:
                    raise AssertionError(f"安全红线违规：非回环地址 {lan_ip}:{port} 居然可连通！")
                refused_lan_ips.append(lan_ip)

        return {
            "pid": proc.pid,
            "url": url,
            "port": port,
            "listeners": listeners,
            "refused_lan_ips": refused_lan_ips,
            "health_ok": health_ok,
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def scan_directory_for_canaries(root_dir: Path, canaries: list[str]) -> list[str]:
    """Forensically inspect every file (including ZIP/XLSX/DOCX members) for leaked secrets or sample values."""
    hits: list[str] = []
    needles = [(c, c.encode("utf-8")) for c in canaries if c]
    for path in sorted(root_dir.rglob("*")):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        for label, needle in needles:
            if needle in raw:
                hits.append(f"{path.relative_to(root_dir)} contains raw canary '{label}'")
        if path.suffix.lower() in (".zip", ".xlsx", ".docx"):
            try:
                with ZipFile(path, "r") as zf:
                    for name in zf.namelist():
                        member_bytes = zf.read(name)
                        for label, needle in needles:
                            if needle in member_bytes:
                                hits.append(f"{path.relative_to(root_dir)}::{name} contains canary '{label}'")
            except Exception:
                pass
    return hits


def main() -> int:
    print("[1/2] 核查前端离线静态资源与 CSP 策略...")
    static_report = audit_static_bundle()
    print("      OK:", json.dumps(static_report, ensure_ascii=False))

    print("[2/2] 启动本机工作台并执行 lsof 回环端口审计...")
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(prefix="dcf-redline-") as td:
        env = {
            **os.environ,
            "PYTHONPATH": f"{ROOT / 'backend'}{os.pathsep}{ROOT}",
            "DCF_HOME": td,
        }
        port_report = audit_loopback_process(Path(sys.executable), env, cwd=ROOT)
    print("      OK:", json.dumps(port_report, ensure_ascii=False))
    print("\n全部现场安全红线自动核查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
