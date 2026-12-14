"""Standalone read-only collector CLI (`dcf-collect`), shared by terminal and FastAPI subprocesses.

Security note: database passwords are NEVER accepted as CLI arguments (avoiding process-list exposure).
Credentials enter only via stdin (`--spec-stdin` / `--password-stdin`), interactive getpass, or
single-read `DCF_DB_PASSWORD` env var which is immediately removed from `os.environ`.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.collectors.base import CollectionResult, DbDialect, DbEngine
from app.collectors.db_scanner import (
    DbScanConfig,
    DriverUnavailableError,
    probe_drivers,
    scan_database,
)
from app.collectors.ddl_parser import parse_ddl
from app.collectors.sampler import (
    DEFAULT_SAMPLE_ROWS,
    DEFAULT_TABLE_TIMEOUT_SECONDS,
    PatternRule,
    SamplingConfig,
)
from app.collectors.sql_scripts import generate_readonly_sql


def _emit_json(payload: dict[str, Any], output: str | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if output:
        Path(output).write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def _cmd_drivers(args: argparse.Namespace) -> int:
    drivers_dir = Path(args.drivers_dir).expanduser() if args.drivers_dir else None
    statuses = [item.to_dict() for item in probe_drivers(drivers_dir)]
    if args.json:
        _emit_json({"drivers": statuses})
    else:
        for s in statuses:
            mark = "OK" if s["available"] else "MISSING"
            print(f"[{mark:7s}] {s['db_type']:10s} ({s['driver_name']}) - {s['detail']}")
    return 0


def _cmd_sql(args: argparse.Namespace) -> int:
    bundle = generate_readonly_sql(args.dialect, schemas=args.schema or None)
    if args.output:
        Path(args.output).write_text(bundle.sql, encoding="utf-8")
        print(f"已写入 {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(bundle.sql)
    return 0


def _cmd_parse_ddl(args: argparse.Namespace) -> int:
    path = Path(args.file)
    result = parse_ddl(
        path.read_bytes(),
        dialect=args.dialect,
        origin=args.origin,
        filename=path.name,
    )
    _emit_json({"status": "ok", "result": result.model_dump(mode="json")}, args.output)
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    drivers_dir = Path(args.drivers_dir).expanduser() if args.drivers_dir else None
    patterns: list[PatternRule] | None = None

    if args.spec_stdin:
        raw = sys.stdin.read()
        if not raw.strip():
            _emit_json({"status": "error", "detail": "未从标准输入读取到扫描配置"})
            return 1
        spec = json.loads(raw)
        if spec.get("drivers_dir"):
            drivers_dir = Path(spec["drivers_dir"]).expanduser()
        if spec.get("patterns"):
            patterns = [PatternRule(**p) for p in spec["patterns"]]
        config = DbScanConfig.model_validate(spec["config"])
    else:
        if not args.db_type or not args.host or not args.database or not args.user:
            print("缺少必填参数：--db-type、--host、--database、--user", file=sys.stderr)
            return 1
        password = os.environ.pop("DCF_DB_PASSWORD", None)
        if password is None:
            if args.password_stdin:
                password = sys.stdin.readline().rstrip("\r\n")
            else:
                password = getpass.getpass("数据库只读账号密码: ")
        config = DbScanConfig(
            db_type=args.db_type,
            host=args.host,
            port=args.port,
            database=args.database,
            username=args.user,
            password=password,
            schemas=args.schema or [],
            compat_mode=args.compat_mode,
            oracle_thick=args.oracle_thick,
            sampling=SamplingConfig(
                enabled=bool(args.sampling),
                max_rows=args.sample_rows,
                timeout_seconds=args.sample_timeout,
            ),
        )

    def _progress(event: dict[str, Any]) -> None:
        if args.progress_json:
            sys.stderr.write(json.dumps(event, ensure_ascii=False) + "\n")
            sys.stderr.flush()

    try:
        result = scan_database(
            config,
            drivers_dir=drivers_dir,
            patterns=patterns,
            progress_cb=_progress if args.progress_json else None,
        )
    except DriverUnavailableError as exc:
        _emit_json(exc.to_dict(), args.output)
        return 2
    except Exception as exc:
        _emit_json(
            {"status": "error", "detail": f"只读扫描失败（{type(exc).__name__}）：请检查主机端口、只读账号权限与网络连通性"},
            args.output,
        )
        return 1

    _emit_json({"status": "ok", "result": result.model_dump(mode="json")}, args.output)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dcf-collect",
        description="数据分类分级工作台只读元数据采集 CLI（绝不落盘密码与原始样本）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_drv = sub.add_parser("drivers", help="探测内置与外置数据库驱动状态")
    p_drv.add_argument("--drivers-dir", help="外置驱动目录路径")
    p_drv.add_argument("--json", action="store_true", help="输出 JSON")
    p_drv.set_defaults(func=_cmd_drivers)

    p_sql = sub.add_parser("sql", help="生成纯文本只读元数据导出 SQL 脚本")
    p_sql.add_argument(
        "--dialect",
        required=True,
        choices=("mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase_pg", "kingbase_oracle"),
    )
    p_sql.add_argument("--schema", action="append", help="可选限定 Schema（可重复传入）")
    p_sql.add_argument("--output", "-o", help="输出 SQL 文件路径")
    p_sql.set_defaults(func=_cmd_sql)

    p_ddl = sub.add_parser("parse-ddl", help="离线解析多方言建表 DDL SQL")
    p_ddl.add_argument("file", help="DDL SQL 文件路径")
    p_ddl.add_argument(
        "--dialect",
        default="auto",
        choices=("auto", "mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase"),
    )
    p_ddl.add_argument("--origin", default="dict", choices=("dict", "db"))
    p_ddl.add_argument("--output", "-o", help="输出 JSON 文件路径")
    p_ddl.set_defaults(func=_cmd_parse_ddl)

    p_scan = sub.add_parser("scan", help="直连只读扫描数据库元数据（可选内存特征抽样）")
    p_scan.add_argument("--spec-stdin", action="store_true", help="从标准输入读取 JSON 配置（后端子进程调用）")
    p_scan.add_argument("--db-type", choices=("mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase"))
    p_scan.add_argument("--host")
    p_scan.add_argument("--port", type=int)
    p_scan.add_argument("--database")
    p_scan.add_argument("--user")
    p_scan.add_argument("--password-stdin", action="store_true", help="从标准输入读取一行密码")
    p_scan.add_argument("--schema", action="append", help="限定扫描 Schema（可重复传入）")
    p_scan.add_argument("--compat-mode", default="pg", choices=("pg", "oracle"), help="人大金仓兼容模式")
    p_scan.add_argument("--oracle-thick", action="store_true", help="Oracle 11g 启用外置 Instant Client Thick 模式")
    p_scan.add_argument("--sampling", action="store_true", help="开启内存小样本特征抽样（默认关闭）")
    p_scan.add_argument("--sample-rows", type=int, default=DEFAULT_SAMPLE_ROWS, help="每表抽样行数（默认 50，硬上限 500）")
    p_scan.add_argument("--sample-timeout", type=float, default=DEFAULT_TABLE_TIMEOUT_SECONDS, help="单表抽样超时秒数（默认 5）")
    p_scan.add_argument("--drivers-dir", help="外置驱动目录路径")
    p_scan.add_argument("--progress-json", action="store_true", help="向 stderr 输出 NDJSON 进度")
    p_scan.add_argument("--output", "-o", help="输出 JSON 文件路径")
    p_scan.set_defaults(func=_cmd_scan)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


def run_scan_subprocess(
    config: DbScanConfig,
    *,
    drivers_dir: Path | None = None,
    patterns: Sequence[PatternRule] | None = None,
    timeout_seconds: float = 180.0,
) -> CollectionResult:
    """Invoke `dcf-collect` as an isolated child process, passing credentials ONLY via stdin."""
    payload = {
        "config": {
            "db_type": config.db_type,
            "host": config.host,
            "port": config.port,
            "database": config.database,
            "username": config.username,
            "password": config.password.get_secret_value(),
            "schemas": list(config.schemas),
            "compat_mode": config.compat_mode,
            "oracle_thick": config.oracle_thick,
            "connect_timeout": config.connect_timeout,
            "sampling": config.sampling.model_dump(),
        },
        "drivers_dir": str(drivers_dir) if drivers_dir else None,
        "patterns": [
            {"tag": p.tag, "pattern": p.pattern, "threshold": p.threshold, "checksum": p.checksum}
            for p in (patterns or [])
        ],
    }
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    backend_dir = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    if backend_dir not in existing_pp.split(os.pathsep):
        env["PYTHONPATH"] = backend_dir if not existing_pp else f"{backend_dir}{os.pathsep}{existing_pp}"

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "app.collectors.cli", "scan", "--spec-stdin"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        env=env,
        check=False,
    )
    try:
        response = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError("采集子进程未返回有效 JSON 结果") from exc

    status = response.get("status")
    if status == "ok":
        return CollectionResult.model_validate(response["result"])
    if status == "driver_missing":
        raise DriverUnavailableError(
            db_type=response["db_type"],
            dialect=response["dialect"],
            driver_name=response["driver_name"],
            message=response["detail"],
            install_hint=response["install_hint"],
            schemas=config.schemas,
        )
    raise ValueError(response.get("detail") or "只读采集子进程执行失败")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
