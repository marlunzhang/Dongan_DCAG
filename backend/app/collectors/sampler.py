"""In-memory small-sample feature extraction.

SECURITY RED LINE:
- Sampling is disabled by default.
- Hard ceiling of 500 rows per table and per-table timeout (default 5s).
- Raw sample values exist ONLY in local variables inside this module, are NEVER
  logged, NEVER written to SQLite/files/tempdir, and NEVER sent to any LLM.
- Only validated "tag:ratio" strings leave this module.
"""

from __future__ import annotations

import datetime
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field

from app.collectors.base import CollectorContract
from app.store.privacy import check_metadata


DEFAULT_SAMPLE_ROWS = 50
HARD_MAX_SAMPLE_ROWS = 500
DEFAULT_TABLE_TIMEOUT_SECONDS = 5.0
HARD_MAX_TABLE_TIMEOUT_SECONDS = 30.0
_MAX_CELL_CHARS = 256

_LARGE_TYPE_SUBSTRINGS = (
    "blob",
    "clob",
    "nclob",
    "bytea",
    "varbinary",
    "binary",
    "image",
    "bfile",
    "longtext",
    "mediumtext",
    "xml",
    "geometry",
    "geography",
    "sdo_geometry",
)
_LARGE_EXACT_TYPES = {"long", "long raw", "raw", "oid", "text[]"}

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK_MAP = "10X98765432"

_USCC_ALPHABET = "0123456789ABCDEFGHJKLMNPQRTUWXY"
_USCC_INDEX = {ch: idx for idx, ch in enumerate(_USCC_ALPHABET)}
_USCC_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)


ChecksumKind = Literal["cn_id_card", "luhn", "uscc"]


class SamplingConfig(CollectorContract):
    """Explicit sampling parameters with hard safety ceilings."""

    enabled: bool = False
    max_rows: int = Field(default=DEFAULT_SAMPLE_ROWS, ge=1, le=HARD_MAX_SAMPLE_ROWS)
    timeout_seconds: float = Field(
        default=DEFAULT_TABLE_TIMEOUT_SECONDS, gt=0.0, le=HARD_MAX_TABLE_TIMEOUT_SECONDS
    )
    skip_large_fields: bool = True


@dataclass(frozen=True)
class PatternRule:
    tag: str
    pattern: str
    threshold: float = 0.85
    checksum: ChecksumKind | None = None


@dataclass(frozen=True)
class _CompiledRule:
    tag: str
    regex: re.Pattern[str]
    threshold: float
    checksum: Callable[[str], bool] | None


def verify_cn_id_card(value: str) -> bool:
    """Validate 18-digit Chinese Resident ID (GB 11643-1999 date + ISO 7064 MOD 11-2)."""
    text = value.strip().upper()
    if len(text) != 18 or not text[:17].isdigit():
        return False
    try:
        year = int(text[6:10])
        month = int(text[10:12])
        day = int(text[12:14])
        if not (1800 <= year <= 2100):
            return False
        datetime.date(year, month, day)
    except ValueError:
        return False
    total = sum(int(text[i]) * _ID_WEIGHTS[i] for i in range(17))
    return _ID_CHECK_MAP[total % 11] == text[17]


def verify_luhn(value: str) -> bool:
    """Validate payment/bank card number via Luhn mod-10 checksum."""
    digits = value.strip()
    if not (12 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        d = ord(ch) - 48
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def verify_uscc(value: str) -> bool:
    """Validate 18-char Unified Social Credit Code (GB 32100-2015 MOD 31)."""
    text = value.strip().upper()
    if len(text) != 18:
        return False
    total = 0
    for idx in range(17):
        val = _USCC_INDEX.get(text[idx])
        if val is None:
            return False
        total += val * _USCC_WEIGHTS[idx]
    check_idx = (31 - (total % 31)) % 31
    return _USCC_ALPHABET[check_idx] == text[17]


_CHECKSUMS: dict[ChecksumKind, Callable[[str], bool]] = {
    "cn_id_card": verify_cn_id_card,
    "luhn": verify_luhn,
    "uscc": verify_uscc,
}

DEFAULT_PATTERNS: tuple[PatternRule, ...] = (
    PatternRule(
        tag="cn_id_card",
        pattern=r"^[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]$",
        threshold=0.90,
        checksum="cn_id_card",
    ),
    PatternRule(
        tag="cn_phone",
        pattern=r"^(?:\+?86[- ]?)?1[3-9]\d{9}$",
        threshold=0.90,
    ),
    PatternRule(
        tag="bank_card",
        pattern=r"^[1-9]\d{11,18}$",
        threshold=0.90,
        checksum="luhn",
    ),
    PatternRule(
        tag="email",
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
        threshold=0.90,
    ),
    PatternRule(
        tag="uscc",
        pattern=r"^[0-9A-HJ-NPQRTUWXY]{18}$",
        threshold=0.90,
        checksum="uscc",
    ),
    PatternRule(
        tag="cn_plate",
        pattern=r"^[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼][A-Z][0-9A-HJ-NP-Z]{5,6}$",
        threshold=0.90,
    ),
    PatternRule(
        tag="geo_pair",
        pattern=r"^-?(?:[0-8]?\d(?:\.\d+)?|90(?:\.0+)?),\s*-?(?:(?:1[0-7]\d|\d{1,2})(?:\.\d+)?|180(?:\.0+)?)$",
        threshold=0.90,
    ),
)


def is_large_column_type(data_type: str | None) -> bool:
    """Return True when a column type is binary/LOB/huge and must be skipped during sampling."""
    if not data_type:
        return False
    norm = data_type.strip().casefold()
    base = norm.split("(", 1)[0].strip()
    if base in _LARGE_EXACT_TYPES:
        return True
    return any(marker in base for marker in _LARGE_TYPE_SUBSTRINGS)


def patterns_from_rule_pack(rule_pack: Any | None) -> list[PatternRule]:
    """Build deduplicated pattern rules from a RulePack combined with safe built-in defaults."""
    by_tag: dict[str, PatternRule] = {rule.tag: rule for rule in DEFAULT_PATTERNS}
    if rule_pack is not None:
        clues = getattr(rule_pack, "detection_clues", None) or []
        for clue in clues:
            for item in getattr(clue, "sample_value_regex", None) or []:
                by_tag[item.tag] = PatternRule(
                    tag=item.tag,
                    pattern=item.pattern,
                    threshold=float(item.threshold),
                    checksum=item.checksum,
                )
    return list(by_tag.values())


def _compile_patterns(patterns: Sequence[PatternRule] | None) -> list[_CompiledRule]:
    rules = list(patterns) if patterns else list(DEFAULT_PATTERNS)
    compiled: list[_CompiledRule] = []
    for rule in rules:
        compiled.append(
            _CompiledRule(
                tag=rule.tag,
                regex=re.compile(rule.pattern),
                threshold=rule.threshold,
                checksum=_CHECKSUMS.get(rule.checksum) if rule.checksum else None,
            )
        )
    return compiled


def extract_sample_pattern_tags(
    columns: Sequence[str],
    rows_iterable: Iterable[Sequence[Any]],
    *,
    config: SamplingConfig,
    patterns: Sequence[PatternRule] | None = None,
) -> tuple[dict[str, list[str]], bool]:
    """Evaluate bounded in-memory sample rows and return ONLY pattern tags + timed_out flag.

    Raw rows are explicitly purged in a finally block before returning.
    """
    if not config.enabled or not columns:
        return {}, False

    compiled = _compile_patterns(patterns)
    row_cap = min(int(config.max_rows), HARD_MAX_SAMPLE_ROWS)
    deadline = time.monotonic() + min(float(config.timeout_seconds), HARD_MAX_TABLE_TIMEOUT_SECONDS)

    non_empty = [0] * len(columns)
    hits: list[dict[str, int]] = [{} for _ in columns]
    timed_out = False
    buffered_rows: list[tuple[Any, ...]] = []

    try:
        for row in rows_iterable:
            if len(buffered_rows) >= row_cap:
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
            buffered_rows.append(tuple(row))

        for row in buffered_rows:
            if time.monotonic() > deadline:
                timed_out = True
                break
            for idx in range(min(len(columns), len(row))):
                raw_val = row[idx]
                if raw_val is None or isinstance(raw_val, (bytes, bytearray, memoryview)):
                    continue
                text = str(raw_val).strip()
                if not text:
                    continue
                non_empty[idx] += 1
                if len(text) > _MAX_CELL_CHARS:
                    continue
                col_hits = hits[idx]
                for rule in compiled:
                    if rule.regex.match(text):
                        if rule.checksum is None or rule.checksum(text):
                            col_hits[rule.tag] = col_hits.get(rule.tag, 0) + 1
    finally:
        # Immediately release any references to sample values.
        buffered_rows.clear()
        del buffered_rows

    result: dict[str, list[str]] = {}
    for idx, col_name in enumerate(columns):
        total = non_empty[idx]
        if total <= 0:
            continue
        matched: list[tuple[float, str]] = []
        for rule in compiled:
            count = hits[idx].get(rule.tag, 0)
            if count <= 0:
                continue
            ratio = count / total
            if ratio >= rule.threshold:
                matched.append((ratio, f"{rule.tag}:{ratio:.2f}"))
        if matched:
            matched.sort(key=lambda item: (-item[0], item[1]))
            tags = [tag for _, tag in matched]
            check_metadata({"sample_pattern_tags": tags})
            result[col_name] = tags

    return result, timed_out
