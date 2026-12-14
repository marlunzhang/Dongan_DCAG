"""Build in the task runtime directory so dependency caches stay outside OneDrive."""

import argparse
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp


FRONTEND = Path(__file__).resolve().parent
STATIC = FRONTEND.parent / "backend" / "app" / "static"
RUNTIME = Path(os.environ.get("DCF_BUILD_DIR") or
               Path.home() / ".dcf-workbench" / "frontend-build").expanduser()


def publish(built: Path) -> None:
    """Archive obsolete Vite entry files without clearing the sync-managed folder."""
    index = STATIC / "index.html"
    old = index.read_text(encoding="utf-8") if index.is_file() else ""
    entries = re.findall(r'"\./assets/(index-[\w-]{8}\.(?:js|css))"', old)
    shutil.copytree(built / "assets", STATIC / "assets", dirs_exist_ok=True)
    shutil.copyfile(built / "index.html", index)
    archive = None
    for name in entries:
        asset = STATIC / "assets" / name
        if asset.is_file() and not asset.is_symlink() and not (built / "assets" / name).exists():
            if archive is None:
                archive = Path(mkdtemp(prefix="previous-assets-", dir=RUNTIME))
            shutil.move(asset, archive / name)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true", help="use only the local npm cache")
    args = parser.parse_args()
    npm = shutil.which("npm")
    if not npm:
        parser.error("npm is required for frontend builds")

    RUNTIME.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=RUNTIME, prefix="vite-") as folder:
        source = Path(folder) / "frontend"
        shutil.copytree(FRONTEND / "src", source / "src")
        for name in ("package.json", "package-lock.json", "vite.config.ts", "tsconfig.json", "index.html"):
            shutil.copyfile(FRONTEND / name, source / name)
        env = dict(os.environ, TMPDIR=folder, TEMP=folder, TMP=folder)
        env["npm_config_cache"] = str(RUNTIME / "npm-cache")
        if args.offline:
            env["npm_config_offline"] = "true"
        subprocess.run(
            [npm, "ci", "--no-audit", "--no-fund", "--ignore-scripts"], cwd=source, env=env, check=True
        )
        subprocess.run([npm, "run", "build"], cwd=source, env=env, check=True)

        publish(Path(folder) / "backend" / "app" / "static")


if __name__ == "__main__":
    main()
