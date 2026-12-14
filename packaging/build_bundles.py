"""Cross-platform offline portable bundle builder (Windows Embeddable + macOS offline wheelhouse)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tomllib
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
PACKAGING_DIR = ROOT / "packaging"
WIN_PYTHON_VERSION = "3.12.10"
WIN_EMBED_URL = f"https://www.python.org/ftp/python/{WIN_PYTHON_VERSION}/python-{WIN_PYTHON_VERSION}-embed-amd64.zip"


def _read_app_version() -> str:
    try:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        return str(data["project"]["version"])
    except Exception:
        return "0.1.0"


APP_VERSION = _read_app_version()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_workbench_sources() -> None:
    required = [
        ROOT / "pyproject.toml",
        ROOT / "backend" / "app" / "static" / "index.html",
        ROOT / "drivers" / "README.md",
        ROOT / "templates" / "builtin" / "telecom_18.yaml",
        ROOT / "templates" / "builtin" / "general_gov_23.yaml",
        ROOT / "templates" / "builtin" / "report_default.md.j2",
        ROOT / "templates" / "builtin" / "report_master.docx",
    ]
    missing = [str(p.relative_to(ROOT)) for p in required if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"打包前缺少必要产物：{', '.join(missing)}")
    packs = list((ROOT / "rule_packs" / "builtin").glob("*.yaml"))
    if len(packs) < 6:
        raise FileNotFoundError(f"内置规则底板不足 6 套（当前 {len(packs)} 套）")


def build_app_wheel(dest_dir: Path, *, cache_dir: Path) -> Path:
    """Build data_classification_workbench wheel in an isolated temp dir (safe under OneDrive)."""
    _verify_workbench_sources()
    dest_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="dcf-wheel-src-") as td:
        src = Path(td) / "src"
        src.mkdir()
        shutil.copy2(ROOT / "pyproject.toml", src)
        shutil.copytree(ROOT / "backend" / "app", src / "backend" / "app")
        shutil.copytree(ROOT / "rule_packs" / "builtin", src / "rule_packs" / "builtin")
        shutil.copy2(ROOT / "rule_packs" / "__init__.py", src / "rule_packs")
        shutil.copytree(ROOT / "templates" / "builtin", src / "templates" / "builtin")
        shutil.copy2(ROOT / "templates" / "__init__.py", src / "templates")

        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_CACHE_DIR": str(cache_dir / "pip-cache"),
        }
        subprocess.run(
            [
                sys.executable, "-B", "-m", "pip", "wheel",
                "--no-deps",
                str(src),
                "-w", str(dest_dir),
            ],
            check=True,
            env=env,
        )
    wheels = sorted(dest_dir.glob("data_classification_workbench-*.whl"))
    if not wheels:
        raise RuntimeError("未生成工作台 wheel 包")
    return wheels[-1]


def unpack_wheel_to_site_packages(wheel_path: Path, site_packages: Path) -> None:
    """PEP 427 wheel extraction into a target site-packages directory (cross-platform safe)."""
    site_packages.mkdir(parents=True, exist_ok=True)
    resolved_root = site_packages.resolve()
    with ZipFile(wheel_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            parts = Path(info.filename).parts
            if not parts or any(p in ("..", "") for p in parts):
                raise ValueError(f"Wheel 内含非法路径：{info.filename}")
            if parts[0].endswith(".data"):
                if len(parts) >= 3 and parts[1] in ("purelib", "platlib"):
                    rel = Path(*parts[2:])
                else:
                    continue
            else:
                rel = Path(*parts)
            target = (site_packages / rel).resolve()
            if not target.is_relative_to(resolved_root):
                raise ValueError(f"Wheel 解压越界：{info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, target.open("wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)


def _download_file(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "dcf-workbench-builder/0.1"})
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out)
    tmp.replace(dest)
    return dest


def _write_crlf(src: Path, dst: Path) -> None:
    text = src.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))


def _copy_docs_and_drivers(bundle_dir: Path) -> None:
    (bundle_dir / "drivers").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "drivers" / "README.md", bundle_dir / "drivers" / "README.md")
    (bundle_dir / "data" / "projects").mkdir(parents=True, exist_ok=True)
    (bundle_dir / "data" / "rule_packs" / "custom").mkdir(parents=True, exist_ok=True)

    docs_dir = bundle_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    for doc_name in ("离线模型准备指引.md", "现场安全红线自检清单.md"):
        src_doc = PACKAGING_DIR / doc_name
        if src_doc.is_file():
            shutil.copy2(src_doc, docs_dir / doc_name)


def _zip_directory(source_dir: Path, zip_path: Path, root_folder_name: str) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(zip_path, "w", compression=ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(source_dir.rglob("*")):
            rel = path.relative_to(source_dir).as_posix()
            arcname = f"{root_folder_name}/{rel}"
            if path.is_dir():
                if not any(path.iterdir()):
                    zi = ZipInfo(arcname + "/")
                    zi.external_attr = (0o040755 << 16)
                    zf.writestr(zi, b"")
                continue
            st = path.stat()
            zi = ZipInfo(arcname)
            zi.date_time = datetime.fromtimestamp(st.st_mtime).timetuple()[:6]
            mode = stat.S_IMODE(st.st_mode)
            if path.suffix in (".command", ".sh"):
                mode |= 0o755
            zi.external_attr = ((0o100000 | mode) << 16)
            zi.compress_type = ZIP_DEFLATED
            with path.open("rb") as fh:
                zf.writestr(zi, fh.read())
    return zip_path


def _extract_requirements_from_pyproject() -> list[str]:
    import tomllib
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["project"]["dependencies"])


def build_windows_bundle(
    output_dir: Path,
    *,
    cache_dir: Path,
    win_embed_zip: Path | None = None,
    win_wheelhouse: Path | None = None,
    keep_wheelhouse: bool = True,
) -> Path:
    """Build portable Windows x64 zip with Python 3.12 Embeddable + pre-unpacked site-packages."""
    embed_zip = win_embed_zip or _download_file(
        WIN_EMBED_URL, cache_dir / f"python-{WIN_PYTHON_VERSION}-embed-amd64.zip"
    )
    wh_cache = win_wheelhouse or (cache_dir / "wheelhouse-win-amd64-cp312")
    wh_cache.mkdir(parents=True, exist_ok=True)

    deps = _extract_requirements_from_pyproject()
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_CACHE_DIR": str(cache_dir / "pip-cache"),
    }
    if not win_wheelhouse:
        subprocess.run(
            [
                sys.executable, "-B", "-m", "pip", "download",
                "--dest", str(wh_cache),
                "--platform", "win_amd64",
                "--python-version", "312",
                "--implementation", "cp",
                "--abi", "cp312",
                "--only-binary=:all:",
                *deps,
            ],
            check=True,
            env=env,
        )

    bundle_name = f"data-classification-workbench-{APP_VERSION}-win-amd64"
    with TemporaryDirectory(prefix="dcf-win-bundle-") as td:
        stage = Path(td) / bundle_name
        stage.mkdir()

        # 1. Unpack Python 3.12 Embeddable and configure ._pth for pre-unpacked site-packages
        py_dir = stage / "runtime" / "python"
        py_dir.mkdir(parents=True)
        with ZipFile(embed_zip, "r") as zf:
            zf.extractall(py_dir)
        pth_files = list(py_dir.glob("python*._pth"))
        if not pth_files:
            raise RuntimeError("Python Embeddable 包中缺少 python*._pth 文件")
        pth_file = pth_files[0]
        pth_lines = [
            line.strip()
            for line in pth_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for extra in (r"..\..\site-packages", "import site"):
            if extra not in pth_lines:
                pth_lines.append(extra)
        pth_file.write_text("\r\n".join(pth_lines) + "\r\n", encoding="utf-8")

        # 2. Build app wheel + unpack all wheels into site-packages/
        app_wh_dir = Path(td) / "app-wh"
        app_wheel = build_app_wheel(app_wh_dir, cache_dir=cache_dir)
        all_wheels = sorted(wh_cache.glob("*.whl")) + [app_wheel]

        site_packages = stage / "site-packages"
        for whl in all_wheels:
            unpack_wheel_to_site_packages(whl, site_packages)

        if keep_wheelhouse:
            out_wh = stage / "wheelhouse"
            out_wh.mkdir()
            for whl in all_wheels:
                shutil.copy2(whl, out_wh / whl.name)

        # 3. Copy CRLF Windows launchers, drivers/ and docs/
        _write_crlf(PACKAGING_DIR / "启动工作台.bat", stage / "启动工作台.bat")
        _write_crlf(PACKAGING_DIR / "采集器命令行.bat", stage / "采集器命令行.bat")
        _copy_docs_and_drivers(stage)

        manifest = {
            "name": "data-classification-workbench",
            "version": APP_VERSION,
            "target": "win-amd64",
            "python_embed": WIN_PYTHON_VERSION,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "loopback_only": "127.0.0.1",
            "wheel_count": len(all_wheels),
            "wheels": [w.name for w in all_wheels],
            "checksums": {
                "启动工作台.bat": _sha256(stage / "启动工作台.bat"),
                "采集器命令行.bat": _sha256(stage / "采集器命令行.bat"),
                app_wheel.name: _sha256(app_wheel),
            },
        }
        (stage / "MANIFEST.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        zip_path = output_dir / f"{bundle_name}.zip"
        return _zip_directory(stage, zip_path, bundle_name)


def build_macos_bundle(
    output_dir: Path,
    *,
    cache_dir: Path,
    macos_wheelhouse: Path | None = None,
    python_version: str | None = None,
) -> Path:
    """Build portable macOS offline zip with wheelhouse + 启动工作台.command."""
    py_ver = python_version or f"{sys.version_info.major}.{sys.version_info.minor}"
    py_tag = py_ver.replace(".", "")
    arch = platform.machine().lower()
    wh_cache = macos_wheelhouse or (cache_dir / f"wheelhouse-macos-{arch}-cp{py_tag}")
    wh_cache.mkdir(parents=True, exist_ok=True)

    deps = _extract_requirements_from_pyproject()
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PIP_CACHE_DIR": str(cache_dir / "pip-cache"),
    }
    if not macos_wheelhouse:
        cmd = [
            sys.executable, "-B", "-m", "pip", "download",
            "--dest", str(wh_cache),
            "--only-binary=:all:",
        ]
        if python_version and python_version != f"{sys.version_info.major}.{sys.version_info.minor}":
            cmd.extend([
                "--python-version", py_tag,
                "--implementation", "cp",
                "--abi", f"cp{py_tag}",
                "--platform", f"macosx_11_0_{arch}" if arch == "arm64" else "macosx_10_15_x86_64",
            ])
        cmd.extend(deps)
        subprocess.run(cmd, check=True, env=env)

    bundle_name = f"data-classification-workbench-{APP_VERSION}-macos-{arch}-py{py_tag}"
    with TemporaryDirectory(prefix="dcf-macos-bundle-") as td:
        stage = Path(td) / bundle_name
        stage.mkdir()

        app_wh_dir = Path(td) / "app-wh"
        app_wheel = build_app_wheel(app_wh_dir, cache_dir=cache_dir)
        all_wheels = sorted(wh_cache.glob("*.whl")) + [app_wheel]

        out_wh = stage / "wheelhouse"
        out_wh.mkdir()
        for whl in all_wheels:
            shutil.copy2(whl, out_wh / whl.name)

        for script_name in ("启动工作台.command", "dcf-collect.sh"):
            dst = stage / script_name
            shutil.copy2(PACKAGING_DIR / script_name, dst)
            dst.chmod(0o755)

        _copy_docs_and_drivers(stage)

        manifest = {
            "name": "data-classification-workbench",
            "version": APP_VERSION,
            "target": f"macos-{arch}",
            "python_target": py_ver,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "loopback_only": "127.0.0.1",
            "wheel_count": len(all_wheels),
            "wheels": [w.name for w in all_wheels],
            "checksums": {
                "启动工作台.command": _sha256(stage / "启动工作台.command"),
                "dcf-collect.sh": _sha256(stage / "dcf-collect.sh"),
                app_wheel.name: _sha256(app_wheel),
            },
        }
        (stage / "MANIFEST.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        zip_path = output_dir / f"{bundle_name}.zip"
        return _zip_directory(stage, zip_path, bundle_name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建数据分类分级工作台离线一键启动包")
    parser.add_argument(
        "--target",
        choices=("win-amd64", "macos", "all"),
        default="all",
        help="打包目标平台（默认 all）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path.home() / ".dcf-workbench" / "dist",
        help="输出 zip 目录（建议置于同步网盘目录之外）",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path.home() / ".dcf-workbench" / "build-cache",
        help="下载缓存目录（复用已下载的 Embeddable Python 与 wheel）",
    )
    parser.add_argument("--win-embed-zip", type=Path, default=None, help="已有 Windows Python Embeddable zip 路径")
    parser.add_argument("--win-wheelhouse", type=Path, default=None, help="已有 Windows 离线 wheel 目录")
    parser.add_argument("--macos-wheelhouse", type=Path, default=None, help="已有 macOS 离线 wheel 目录")
    parser.add_argument("--macos-python-version", type=str, default=None, help="macOS 目标 Python 版本，如 3.12")
    parser.add_argument(
        "--omit-win-wheelhouse",
        action="store_true",
        help="Windows 包仅保留已预解压的 site-packages，不重复打包 wheelhouse 以减小体积",
    )
    args = parser.parse_args(argv)

    built: list[Path] = []
    if args.target in ("win-amd64", "all"):
        z = build_windows_bundle(
            args.output_dir,
            cache_dir=args.cache_dir,
            win_embed_zip=args.win_embed_zip,
            win_wheelhouse=args.win_wheelhouse,
            keep_wheelhouse=not args.omit_win_wheelhouse,
        )
        built.append(z)
        print(f"[WIN]   {z} ({z.stat().st_size / (1024 * 1024):.1f} MiB)")

    if args.target in ("macos", "all"):
        z = build_macos_bundle(
            args.output_dir,
            cache_dir=args.cache_dir,
            macos_wheelhouse=args.macos_wheelhouse,
            python_version=args.macos_python_version,
        )
        built.append(z)
        print(f"[MACOS] {z} ({z.stat().st_size / (1024 * 1024):.1f} MiB)")

    return 0 if built else 1


if __name__ == "__main__":
    raise SystemExit(main())
