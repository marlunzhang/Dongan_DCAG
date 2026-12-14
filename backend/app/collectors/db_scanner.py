"""Read-only database metadata scanner with built-in drivers and external drivers/ probing."""

from __future__ import annotations

import importlib
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr

from app.collectors.base import (
    AssetKind,
    CollectedField,
    CollectedTable,
    CollectionResult,
    CollectorContract,
    DbDialect,
    DbEngine,
    mask_display_target,
    normalize_identifier,
)
from app.collectors.sampler import (
    HARD_MAX_SAMPLE_ROWS,
    PatternRule,
    SamplingConfig,
    extract_sample_pattern_tags,
    is_large_column_type,
)
from app.collectors.sql_scripts import generate_readonly_sql


DEFAULT_PORTS: dict[DbEngine, int] = {
    "mysql": 3306,
    "postgres": 5432,
    "oracle": 1521,
    "sqlserver": 1433,
    "dm": 5236,
    "kingbase": 54321,
}


@dataclass(frozen=True)
class DriverStatus:
    db_type: DbEngine
    label: str
    driver_name: str
    tier: Literal["builtin", "external"]
    available: bool
    platform_note: str
    install_hint: str
    detail: str
    oracle_thick_available: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_type": self.db_type,
            "label": self.label,
            "driver_name": self.driver_name,
            "tier": self.tier,
            "available": self.available,
            "platform_note": self.platform_note,
            "install_hint": self.install_hint,
            "detail": self.detail,
            "oracle_thick_available": self.oracle_thick_available,
        }


class DriverUnavailableError(RuntimeError):
    """Raised cleanly when a database driver is absent, bundled with fallback read-only SQL."""

    def __init__(
        self,
        *,
        db_type: DbEngine,
        dialect: DbDialect,
        driver_name: str,
        message: str,
        install_hint: str,
        schemas: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        bundle = generate_readonly_sql(dialect, schemas=schemas)
        self.db_type = db_type
        self.dialect = dialect
        self.driver_name = driver_name
        self.message = message
        self.install_hint = install_hint
        self.fallback_sql = bundle.sql
        self.fallback_filename = bundle.filename
        self.instructions = bundle.instructions

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "driver_missing",
            "db_type": self.db_type,
            "dialect": self.dialect,
            "driver_name": self.driver_name,
            "detail": self.message,
            "install_hint": self.install_hint,
            "fallback_sql": self.fallback_sql,
            "fallback_filename": self.fallback_filename,
            "instructions": self.instructions,
        }


class DbScanConfig(CollectorContract):
    """Connection parameters for a single read-only scan. Password is never serialized."""

    db_type: DbEngine
    host: str = Field(min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    database: str = Field(min_length=1, max_length=255)
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr
    schemas: list[str] = Field(default_factory=list)
    compat_mode: Literal["pg", "oracle"] = "pg"
    oracle_thick: bool = False
    connect_timeout: float = Field(default=10.0, gt=0.0, le=60.0)
    sampling: SamplingConfig = Field(default_factory=SamplingConfig)

    def resolved_port(self) -> int:
        return self.port or DEFAULT_PORTS[self.db_type]

    def resolved_dialect(self) -> DbDialect:
        if self.db_type == "kingbase":
            return "kingbase_oracle" if self.compat_mode == "oracle" else "kingbase_pg"
        return self.db_type


def _external_search_paths(drivers_dir: Path | None, subdir: str) -> list[Path]:
    if drivers_dir is None:
        return []
    candidates = [drivers_dir / subdir, drivers_dir]
    return [p for p in candidates if p.is_dir() and not p.is_symlink()]


@contextmanager
def _with_driver_paths(paths: Sequence[Path]):
    added: list[str] = []
    for path in paths:
        s = str(path)
        if s not in sys.path:
            sys.path.insert(0, s)
            added.append(s)
    try:
        yield
    finally:
        for s in added:
            try:
                sys.path.remove(s)
            except ValueError:
                pass


def _find_oracle_instant_client(drivers_dir: Path | None) -> Path | None:
    if drivers_dir is None or not drivers_dir.is_dir():
        return None
    candidates = [
        drivers_dir / "oracle" / "instantclient",
        drivers_dir / "oracle",
        drivers_dir,
    ]
    markers = ("oci.dll", "libclntsh.dylib", "libclntsh.so")
    for folder in candidates:
        if not folder.is_dir() or folder.is_symlink():
            continue
        for marker in markers:
            if (folder / marker).is_file() or list(folder.glob(f"{marker}*")):
                return folder
    return None


def _try_import(module_name: str, extra_paths: Sequence[Path] = ()) -> tuple[Any | None, str | None]:
    with _with_driver_paths(extra_paths):
        try:
            mod = importlib.import_module(module_name)
            return mod, None
        except Exception as exc:
            return None, f"{type(exc).__name__}: {str(exc)[:160]}"


def probe_drivers(drivers_dir: Path | None = None) -> list[DriverStatus]:
    """Probe all 4 built-in drivers and external信创/Oracle 11g drivers without crashing."""
    statuses: list[DriverStatus] = []

    pymysql_mod, pymysql_err = _try_import("pymysql")
    statuses.append(
        DriverStatus(
            db_type="mysql",
            label="MySQL / MariaDB",
            driver_name="PyMySQL",
            tier="builtin",
            available=pymysql_mod is not None,
            platform_note="Windows / macOS 开箱即用（纯 Python）",
            install_hint="已随工作台内置；如缺失请安装 PyMySQL。",
            detail="已就绪" if pymysql_mod else f"未加载（{pymysql_err}）",
        )
    )

    psycopg_mod, psycopg_err = _try_import("psycopg")
    statuses.append(
        DriverStatus(
            db_type="postgres",
            label="PostgreSQL",
            driver_name="psycopg",
            tier="builtin",
            available=psycopg_mod is not None,
            platform_note="Windows / macOS 开箱即用",
            install_hint="已随工作台内置；如缺失请安装 psycopg[binary]。",
            detail="已就绪" if psycopg_mod else f"未加载（{psycopg_err}）",
        )
    )

    oracle_mod, oracle_err = _try_import("oracledb")
    instant_client = _find_oracle_instant_client(drivers_dir)
    statuses.append(
        DriverStatus(
            db_type="oracle",
            label="Oracle（12c+ Thin / 11g 外置 Thick）",
            driver_name="oracledb",
            tier="builtin",
            available=oracle_mod is not None,
            platform_note="12c+ Thin 模式双端开箱即用；Oracle 11g 需在 drivers/oracle/ 放置 Instant Client",
            install_hint="Oracle 12c+ 可直接扫描；11g 请将官方 Instant Client 放入 drivers/oracle/instantclient/，或改用只读 SQL 脚本。",
            detail=(
                "Thin 模式已就绪，已检测到 Thick 客户端"
                if oracle_mod and instant_client
                else "Thin 模式已就绪（12c+）"
                if oracle_mod
                else f"未加载（{oracle_err}）"
            ),
            oracle_thick_available=instant_client is not None,
        )
    )

    pytds_mod, pytds_err = _try_import("pytds")
    statuses.append(
        DriverStatus(
            db_type="sqlserver",
            label="SQL Server",
            driver_name="python-tds",
            tier="builtin",
            available=pytds_mod is not None,
            platform_note="Windows / macOS 开箱即用（纯 Python，免装 ODBC）",
            install_hint="已随工作台内置；如缺失请安装 python-tds。",
            detail="已就绪" if pytds_mod else f"未加载（{pytds_err}）",
        )
    )

    dm_paths = _external_search_paths(drivers_dir, "dm")
    dm_mod, dm_err = _try_import("dmPython", dm_paths)
    statuses.append(
        DriverStatus(
            db_type="dm",
            label="达梦 DM8",
            driver_name="dmPython",
            tier="external",
            available=dm_mod is not None,
            platform_note="外置驱动（仅保证 Windows 现场直连；缺失自动降级导出只读 SQL）",
            install_hint="请按官方许可将达梦 dmPython 及客户端动态库放入 drivers/dm/ 目录，或直接使用只读 SQL 脚本导出 CSV 回导。",
            detail="已探测到外置 dmPython" if dm_mod else "未检测到外置 dmPython（可一键导出只读 SQL 脚本）",
        )
    )

    kb_paths = _external_search_paths(drivers_dir, "kingbase")
    kb_mod, kb_err = _try_import("ksycopg2", kb_paths)
    statuses.append(
        DriverStatus(
            db_type="kingbase",
            label="人大金仓 KingbaseES",
            driver_name="ksycopg2",
            tier="external",
            available=kb_mod is not None,
            platform_note="外置驱动（支持 PG / Oracle 双兼容模式，仅保证 Windows 现场直连）",
            install_hint="请按官方许可将人大金仓 ksycopg2 驱动放入 drivers/kingbase/ 目录，或直接导出对应模式的只读 SQL 脚本。",
            detail="已探测到外置 ksycopg2" if kb_mod else "未检测到外置 ksycopg2（可一键导出只读 SQL 脚本）",
        )
    )

    return statuses


def _open_real_connection(config: DbScanConfig, drivers_dir: Path | None) -> Any:
    dialect = config.resolved_dialect()
    port = config.resolved_port()
    pwd = config.password.get_secret_value()

    if config.db_type == "mysql":
        mod, err = _try_import("pymysql")
        if mod is None:
            raise DriverUnavailableError(
                db_type="mysql", dialect=dialect, driver_name="PyMySQL",
                message=f"未加载 MySQL 驱动 PyMySQL（{err}），已为您生成只读元数据导出 SQL 脚本。",
                install_hint="请检查工作台依赖 PyMySQL 或改用只读 SQL 脚本。",
                schemas=config.schemas,
            )
        conn = mod.connect(
            host=config.host,
            port=port,
            user=config.username,
            password=pwd,
            database=config.database,
            charset="utf8mb4",
            connect_timeout=int(config.connect_timeout),
            read_timeout=int(max(config.connect_timeout, config.sampling.timeout_seconds)),
            autocommit=False,
        )
        _best_effort_readonly(conn, "SET SESSION TRANSACTION READ ONLY")
        return conn

    if config.db_type == "postgres":
        mod, err = _try_import("psycopg")
        if mod is None:
            raise DriverUnavailableError(
                db_type="postgres", dialect=dialect, driver_name="psycopg",
                message=f"未加载 PostgreSQL 驱动 psycopg（{err}），已为您生成只读元数据导出 SQL 脚本。",
                install_hint="请检查工作台依赖 psycopg[binary] 或改用只读 SQL 脚本。",
                schemas=config.schemas,
            )
        conn = mod.connect(
            host=config.host,
            port=port,
            dbname=config.database,
            user=config.username,
            password=pwd,
            connect_timeout=int(config.connect_timeout),
            autocommit=False,
        )
        _best_effort_readonly(conn, "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        return conn

    if config.db_type == "oracle":
        mod, err = _try_import("oracledb")
        if mod is None:
            raise DriverUnavailableError(
                db_type="oracle", dialect=dialect, driver_name="oracledb",
                message=f"未加载 Oracle 驱动 oracledb（{err}），已为您生成只读元数据导出 SQL 脚本。",
                install_hint="请检查工作台依赖 oracledb 或改用只读 SQL 脚本。",
                schemas=config.schemas,
            )
        if config.oracle_thick:
            ic_dir = _find_oracle_instant_client(drivers_dir)
            if ic_dir is None:
                raise DriverUnavailableError(
                    db_type="oracle", dialect=dialect, driver_name="Oracle Instant Client",
                    message="连接 Oracle 11g 需要外置 Instant Client，未在 drivers/oracle/ 检测到客户端库，已生成只读导出 SQL 脚本。",
                    install_hint="请将官方 Oracle Instant Client 放入 drivers/oracle/instantclient/，或使用只读 SQL 脚本。",
                    schemas=config.schemas,
                )
            try:
                mod.init_oracle_client(lib_dir=str(ic_dir))
            except Exception:
                # init_oracle_client can only be called once per process
                pass
        dsn = f"{config.host}:{port}/{config.database}"
        conn = mod.connect(user=config.username, password=pwd, dsn=dsn)
        _best_effort_readonly(conn, "SET TRANSACTION READ ONLY")
        return conn

    if config.db_type == "sqlserver":
        mod, err = _try_import("pytds")
        if mod is None:
            raise DriverUnavailableError(
                db_type="sqlserver", dialect=dialect, driver_name="python-tds",
                message=f"未加载 SQL Server 驱动 python-tds（{err}），已为您生成只读元数据导出 SQL 脚本。",
                install_hint="请检查工作台依赖 python-tds 或改用只读 SQL 脚本。",
                schemas=config.schemas,
            )
        conn = mod.connect(
            server=config.host,
            port=port,
            database=config.database,
            user=config.username,
            password=pwd,
            timeout=int(config.connect_timeout),
            login_timeout=int(config.connect_timeout),
            autocommit=False,
        )
        return conn

    if config.db_type == "dm":
        dm_paths = _external_search_paths(drivers_dir, "dm")
        mod, err = _try_import("dmPython", dm_paths)
        if mod is None:
            raise DriverUnavailableError(
                db_type="dm", dialect="dm", driver_name="dmPython",
                message="未检测到外置达梦驱动 dmPython，已自动切换为离线降级方案并生成达梦 DM8 只读元数据导出 SQL 脚本。",
                install_hint="如需直连达梦（Windows），请将官方 dmPython 与客户端库放入 drivers/dm/ 目录；否则直接将下方只读 SQL 发运维导出 CSV 回导。",
                schemas=config.schemas,
            )
        conn = mod.connect(
            user=config.username,
            password=pwd,
            server=config.host,
            port=port,
        )
        _best_effort_readonly(conn, "SET TRANSACTION READ ONLY")
        return conn

    if config.db_type == "kingbase":
        kb_paths = _external_search_paths(drivers_dir, "kingbase")
        mod, err = _try_import("ksycopg2", kb_paths)
        if mod is None:
            raise DriverUnavailableError(
                db_type="kingbase", dialect=dialect, driver_name="ksycopg2",
                message=f"未检测到外置人大金仓驱动 ksycopg2，已自动切换为离线降级方案并生成金仓（{config.compat_mode.upper()} 模式）只读元数据导出 SQL 脚本。",
                install_hint="如需直连人大金仓（Windows），请将官方 ksycopg2 驱动放入 drivers/kingbase/ 目录；否则直接使用下方只读 SQL 导出 CSV 回导。",
                schemas=config.schemas,
            )
        conn = mod.connect(
            host=config.host,
            port=port,
            dbname=config.database,
            user=config.username,
            password=pwd,
            connect_timeout=int(config.connect_timeout),
        )
        if config.compat_mode == "pg":
            _best_effort_readonly(conn, "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
        return conn

    raise ValueError(f"不支持的数据库类型：{config.db_type}")  # pragma: no cover


def _best_effort_readonly(conn: Any, sql: str) -> None:
    try:
        cur = conn.cursor()
        try:
            cur.execute(sql)
        finally:
            cur.close()
    except Exception:
        pass


def _strip_sql_comments(sql: str) -> str:
    lines = [line for line in sql.splitlines() if not line.lstrip().startswith("--")]
    return "\n".join(lines).strip().rstrip(";")


def _quote_ident(name: str, dialect: DbDialect) -> str:
    if dialect == "mysql":
        return "`" + name.replace("`", "``") + "`"
    if dialect == "sqlserver":
        return "[" + name.replace("]", "]]") + "]"
    return '"' + name.replace('"', '""') + '"'


def _build_sample_sql(
    dialect: DbDialect,
    schema_name: str | None,
    table_name: str,
    columns: Sequence[str],
    limit: int,
) -> str:
    safe_limit = max(1, min(int(limit), HARD_MAX_SAMPLE_ROWS))
    col_list = ", ".join(_quote_ident(c, dialect) for c in columns)
    target = (
        f"{_quote_ident(schema_name, dialect)}.{_quote_ident(table_name, dialect)}"
        if schema_name
        else _quote_ident(table_name, dialect)
    )
    if dialect == "sqlserver":
        return f"SELECT TOP ({safe_limit}) {col_list} FROM {target}"
    if dialect in ("oracle", "kingbase_oracle"):
        return f"SELECT {col_list} FROM {target} WHERE ROWNUM <= {safe_limit}"
    return f"SELECT {col_list} FROM {target} LIMIT {safe_limit}"


def _sample_single_table(
    conn: Any,
    dialect: DbDialect,
    table: CollectedTable,
    *,
    sampling: SamplingConfig,
    patterns: Sequence[PatternRule] | None,
) -> tuple[dict[str, list[str]], str | None]:
    """Execute a bounded read-only sample query on one table with per-table timeout."""
    eligible_cols = [
        f.column_name
        for f in table.fields
        if not (sampling.skip_large_fields and is_large_column_type(f.data_type))
    ]
    if not eligible_cols:
        return {}, None

    query = _build_sample_sql(
        dialect, table.schema_name, table.table_name, eligible_cols, sampling.max_rows
    )

    result_box: dict[str, Any] = {}
    error_box: list[str] = []

    def worker() -> None:
        cur = None
        rows: list[Sequence[Any]] = []
        try:
            cur = conn.cursor()
            # Apply statement-level timeout on engines that support it safely
            timeout_ms = int(sampling.timeout_seconds * 1000)
            if dialect in ("postgres", "kingbase_pg"):
                try:
                    cur.execute(f"SET LOCAL statement_timeout = {timeout_ms}")
                except Exception:
                    pass
            elif dialect == "mysql":
                try:
                    cur.execute(f"SET SESSION max_execution_time = {timeout_ms}")
                except Exception:
                    pass
            cur.execute(query)
            fetched = cur.fetchmany(min(sampling.max_rows, HARD_MAX_SAMPLE_ROWS))
            rows = list(fetched or [])
            tags, timed_out = extract_sample_pattern_tags(
                eligible_cols, rows, config=sampling, patterns=patterns
            )
            result_box["tags"] = tags
            result_box["timed_out"] = timed_out
        except Exception as exc:
            # NEVER include str(exc) in case a DB error echoed a data value.
            error_box.append(type(exc).__name__)
        finally:
            rows.clear()
            del rows
            if cur is not None:
                try:
                    cur.close()
                except Exception:
                    pass

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=sampling.timeout_seconds + 0.5)

    if thread.is_alive():
        # Best-effort cancel if the driver supports it
        cancel = getattr(conn, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass
        return {}, f"表 {table.table_name} 抽样超过 {sampling.timeout_seconds:.1f} 秒已跳过"

    if error_box:
        return {}, f"表 {table.table_name} 抽样跳过（{error_box[0]}）"

    tags = result_box.get("tags", {})
    warning = (
        f"表 {table.table_name} 抽样达到时间上限，仅统计已完成行"
        if result_box.get("timed_out")
        else None
    )
    return tags, warning


def _rows_to_tables(rows: Sequence[Sequence[Any]]) -> list[CollectedTable]:
    tables_by_key: dict[tuple[str, str], CollectedTable] = {}
    order: list[tuple[str, str]] = []
    seen_cols: dict[tuple[str, str], set[str]] = {}

    for row in rows:
        if len(row) < 10:
            continue
        schema_name = str(row[0]).strip() if row[0] is not None and str(row[0]).strip() else None
        table_name = str(row[1]).strip() if row[1] is not None else ""
        column_name = str(row[5]).strip() if row[5] is not None else ""
        if not table_name or not column_name:
            continue
        raw_kind = str(row[2] or "table").strip().casefold()
        asset_kind: AssetKind = "view" if "view" in raw_kind else "table"
        table_comment = str(row[3]).strip() if row[3] is not None and str(row[3]).strip() else None
        row_count_est: int | None = None
        if row[4] is not None:
            try:
                row_count_est = max(0, int(float(row[4])))
            except (TypeError, ValueError):
                row_count_est = None
        data_type = str(row[6]).strip() if row[6] is not None and str(row[6]).strip() else None
        column_comment = str(row[7]).strip() if row[7] is not None and str(row[7]).strip() else None
        is_pk = bool(int(row[8])) if row[8] not in (None, "") else False
        nullable = bool(int(row[9])) if row[9] not in (None, "") else None
        if is_pk:
            nullable = False

        tkey = (normalize_identifier(schema_name), normalize_identifier(table_name))
        if tkey not in tables_by_key:
            order.append(tkey)
            tables_by_key[tkey] = CollectedTable(
                schema_name=schema_name,
                table_name=table_name,
                asset_kind=asset_kind,
                table_comment=table_comment,
                row_count_est=row_count_est,
            )
            seen_cols[tkey] = set()
        ckey = normalize_identifier(column_name)
        if ckey in seen_cols[tkey]:
            continue
        seen_cols[tkey].add(ckey)
        tables_by_key[tkey].fields.append(
            CollectedField(
                column_name=column_name,
                data_type=data_type,
                column_comment=column_comment,
                is_pk=is_pk,
                nullable=nullable,
            )
        )

    return [tables_by_key[k] for k in order]


ConnectionFactory = Callable[[DbScanConfig], Any]


def scan_database(
    config: DbScanConfig,
    *,
    drivers_dir: Path | None = None,
    patterns: Sequence[PatternRule] | None = None,
    connection_factory: ConnectionFactory | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> CollectionResult:
    """Connect read-only to a database, collect catalog metadata, and optionally run in-memory sampling."""
    dialect = config.resolved_dialect()
    display_target = mask_display_target(
        config.host,
        config.resolved_port(),
        config.database,
        config.schemas[0] if len(config.schemas) == 1 else None,
    )

    conn = connection_factory(config) if connection_factory is not None else _open_real_connection(config, drivers_dir)
    warnings: list[str] = []
    sampled_tables = 0
    tagged_fields = 0

    try:
        if progress_cb:
            progress_cb({"stage": "metadata", "message": f"正在读取 {display_target} 系统元数据视图"})
        meta_sql = _strip_sql_comments(generate_readonly_sql(dialect, schemas=config.schemas).sql)
        cur = conn.cursor()
        try:
            cur.execute(meta_sql)
            meta_rows = cur.fetchall()
        finally:
            cur.close()

        tables = _rows_to_tables(meta_rows)

        if config.sampling.enabled:
            total_tables = len(tables)
            for idx, table in enumerate(tables, start=1):
                if progress_cb:
                    progress_cb({
                        "stage": "sampling",
                        "current": idx,
                        "total": total_tables,
                        "table": table.table_name,
                    })
                if table.asset_kind != "table" or not table.fields:
                    continue
                tags_by_col, warn = _sample_single_table(
                    conn,
                    dialect,
                    table,
                    sampling=config.sampling,
                    patterns=patterns,
                )
                sampled_tables += 1
                if warn:
                    warnings.append(warn)
                if tags_by_col:
                    for field in table.fields:
                        col_tags = tags_by_col.get(field.column_name)
                        if col_tags:
                            field.sample_pattern_tags = col_tags
                            tagged_fields += 1
    finally:
        try:
            rollback = getattr(conn, "rollback", None)
            if callable(rollback):
                rollback()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    return CollectionResult(
        source_type=config.db_type,
        origin="db",
        display_target=display_target,
        sampling_enabled=config.sampling.enabled,
        tables=tables,
        issues=[],
        warnings=warnings,
        summary={
            "dialect": dialect,
            "table_count": len(tables),
            "field_count": sum(len(t.fields) for t in tables),
            "sampling_enabled": config.sampling.enabled,
            "sampled_tables": sampled_tables,
            "tagged_fields": tagged_fields,
            "schemas": list(config.schemas),
        },
    )
