"""Unified collector protocol and standardized asset metadata DTOs."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.store.privacy import check_metadata


SourceType = Literal[
    "mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase",
    "ddl", "excel", "csv", "manual",
]
DbEngine = Literal["mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase"]
DbDialect = Literal[
    "mysql", "postgres", "oracle", "sqlserver", "dm", "kingbase_pg", "kingbase_oracle",
]
AssetKind = Literal["table", "view", "file", "api", "derived"]
OriginKind = Literal["dict", "db", "unstructured"]

_PATTERN_TAG_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*:(?:0(?:\.\d+)?|1(?:\.0+)?)$")
_FORBIDDEN_TARGET_CHARS = re.compile(r"(?:://|@|\?|=|;)")


class CollectorContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class CollectedField(CollectorContract):
    """Standardized column metadata produced by any collector. Never holds raw sample values."""

    column_name: str = Field(min_length=1, max_length=256)
    data_type: str | None = Field(default=None, max_length=256)
    column_comment: str | None = Field(default=None, max_length=2000)
    is_pk: bool = False
    nullable: bool | None = None
    sample_pattern_tags: list[str] = Field(default_factory=list)

    @field_validator("data_type", "column_comment", mode="before")
    @classmethod
    def _empty_to_none(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("sample_pattern_tags")
    @classmethod
    def _validate_tags(cls, tags: list[str]) -> list[str]:
        cleaned: list[str] = []
        for tag in tags:
            if not _PATTERN_TAG_RE.fullmatch(tag):
                raise ValueError("抽样特征标签仅允许“特征名:命中率”格式，禁止写入样本值")
            cleaned.append(tag)
        return cleaned


class CollectedTable(CollectorContract):
    """Standardized table, view, or fieldless (file/api/derived) asset metadata."""

    schema_name: str | None = Field(default=None, max_length=256)
    table_name: str = Field(min_length=1, max_length=256)
    asset_kind: AssetKind = "table"
    table_comment: str | None = Field(default=None, max_length=2000)
    asset_desc: str | None = Field(default=None, max_length=4000)
    row_count_est: int | None = Field(default=None, ge=0)
    update_freq: str | None = Field(default=None, max_length=128)
    retention_period: str | None = Field(default=None, max_length=128)
    storage_location: str | None = Field(default=None, max_length=500)
    mgmt_attrs: dict[str, str] = Field(default_factory=dict)
    fields: list[CollectedField] = Field(default_factory=list)

    @field_validator(
        "schema_name", "table_comment", "asset_desc", "update_freq",
        "retention_period", "storage_location", mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None


class ParseIssue(CollectorContract):
    """Isolated malformed DDL statement or tabular row that did not block other assets."""

    index: int = Field(ge=1)
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)
    statement_preview: str = Field(max_length=500)
    error: str = Field(min_length=1, max_length=500)


class CollectionResult(CollectorContract):
    """Normalized collector output independent of any classification rule pack."""

    source_type: SourceType
    origin: OriginKind
    display_target: str = Field(min_length=1, max_length=256)
    sampling_enabled: bool = False
    tables: list[CollectedTable] = Field(default_factory=list)
    issues: list[ParseIssue] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)

    @field_validator("display_target")
    @classmethod
    def _safe_target(cls, value: str) -> str:
        if _FORBIDDEN_TARGET_CHARS.search(value):
            raise ValueError("display_target 必须为脱敏标识，禁止包含连接串或凭据")
        check_metadata({"display_target": value})
        return value


@runtime_checkable
class Collector(Protocol):
    """Uniform protocol implemented by offline importers and read-only DB scanners."""

    def collect(self) -> CollectionResult: ...


def normalize_identifier(value: str | None) -> str:
    """Case-insensitive canonical identifier key for cross-source reconciliation."""
    if not value:
        return ""
    return value.strip().strip('"`[]').casefold()


def sanitize_filename_target(filename: str | None, fallback: str = "upload") -> str:
    """Turn an uploaded filename into a safe display_target without path or URI characters."""
    raw = Path(filename or fallback).name.strip() or fallback
    cleaned = re.sub(r"[:/@?=;\\]+", "_", raw)
    return cleaned[:200] or fallback


def mask_host(host: str) -> str:
    """Mask middle IPv4 octets or hostname suffix so display_target is safe to persist."""
    cleaned = host.strip()
    if not cleaned:
        return "unknown"
    if "@" in cleaned:
        cleaned = cleaned.rsplit("@", 1)[-1]
    cleaned = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", cleaned)
    cleaned = cleaned.split("/", 1)[0].split("?", 1)[0]
    try:
        addr = ipaddress.ip_address(cleaned)
        if addr.is_loopback:
            return cleaned
        if isinstance(addr, ipaddress.IPv4Address):
            parts = cleaned.split(".")
            return f"{parts[0]}.x.x.{parts[3]}"
        return f"{cleaned.split(':', 1)[0]}:xxxx"
    except ValueError:
        safe = re.sub(r"[:/@?=;]+", "_", cleaned)
        return safe[:80] or "host"


def mask_display_target(
    host: str,
    port: int | None,
    database: str | None = None,
    schema: str | None = None,
) -> str:
    """Build a masked connection label like 10.x.x.40:3306/app_db, never a DSN or credential."""
    masked = mask_host(host)
    target = f"{masked}:{port}" if port else masked
    db_clean = re.sub(r"[:/@?=;]+", "_", (database or "").strip())
    if db_clean:
        target = f"{target}/{db_clean}"
    schema_clean = re.sub(r"[:/@?=;]+", "_", (schema or "").strip())
    if schema_clean and schema_clean != db_clean:
        target = f"{target}.{schema_clean}"
    check_metadata({"display_target": target})
    return target


def decode_text_bytes(data: bytes, *, max_bytes: int = 12 * 1024 * 1024) -> str:
    """Decode UTF-8/UTF-8-SIG/GB18030 text files cleanly without writing temp files."""
    if not data:
        raise ValueError("导入文件为空")
    if len(data) > max_bytes:
        raise ValueError("导入文件超过 12 MiB 上限")
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("文件编码无法识别，请转为 UTF-8 或 GB18030 后重试")
