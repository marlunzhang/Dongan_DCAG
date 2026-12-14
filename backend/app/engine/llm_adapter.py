"""Three-mode OpenAI-compatible LLM adapter with physical PayloadSanitizer privacy gate.

SECURITY RED LINE:
- Raw customer sample rows/values MUST NEVER cross this boundary (neither local nor remote).
- PayloadSanitizer enforces a strict allowlist AND actively rejects any input object carrying
  sample/credential fields with PrivacyViolationError.
- Remote API keys are passed transiently as SecretStr / MemoryCredentialStore only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.store.privacy import check_metadata


LLMMode = Literal["local_ollama", "remote_api", "rules_only"]

DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11434/v1"
DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"

_PATTERN_TAG_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*:(?:0(?:\.\d+)?|1(?:\.0+)?)$")

# Dirty keys that indicate raw sample payloads or credentials attempting to enter the LLM path.
_FORBIDDEN_KEY_FRAGMENTS = (
    "sample",
    "rawsample",
    "rawvalue",
    "rawrow",
    "rowdata",
    "rowvalue",
    "examplevalue",
    "cellvalue",
    "password",
    "passwd",
    "pwd",
    "apikey",
    "secret",
    "token",
    "authorization",
    "credential",
    "connectionstring",
    "dsn",
    "密码",
    "口令",
    "密钥",
    "原始样本",
    "样本值",
    "样本行",
)

# Exact allowed keys that happen to contain "sample" (strictly validated as pattern tags only!)
_ALLOWED_SAMPLE_METADATA_KEYS = {"sample_pattern_tags"}


class PrivacyViolationError(ValueError):
    """Raised when a dirty object carrying raw sample data or secrets hits the LLM privacy gate."""


class EngineContract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
    )


class LLMConfig(EngineContract):
    """Runtime model configuration. Never contains API keys."""

    mode: LLMMode = "local_ollama"
    endpoint: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    timeout_seconds: float = Field(default=60.0, gt=1.0, le=300.0)
    remote_confirmed: bool = False
    preview_checksum: str | None = Field(default=None, max_length=128)

    def resolved_endpoint(self) -> str:
        if self.mode == "rules_only":
            return ""
        if self.mode == "local_ollama":
            raw = (self.endpoint or os.getenv("DCF_OLLAMA_URL") or DEFAULT_OLLAMA_ENDPOINT).strip().rstrip("/")
            url = urlsplit(raw)
            if url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "localhost", "::1"):
                raise ValueError("local_ollama 模式仅允许连接本机回环地址（127.0.0.1 / localhost）")
            if "@" in url.netloc or url.query or url.fragment:
                raise ValueError("本机模型端点格式无效")
            return raw
        raw = (self.endpoint or os.getenv("DCF_LLM_REMOTE_URL") or "").strip().rstrip("/")
        url = urlsplit(raw)
        if url.scheme not in ("https", "http") or not url.hostname or "@" in url.netloc or url.query or url.fragment:
            raise ValueError("请先配置有效的远程/私有化 OpenAI 兼容模型地址（不含凭据）")
        return raw

    def resolved_model(self) -> str:
        if self.mode == "rules_only":
            return ""
        if self.mode == "local_ollama":
            return (self.model or os.getenv("DCF_LLM_MODEL") or DEFAULT_OLLAMA_MODEL).strip()
        resolved = (self.model or os.getenv("DCF_LLM_REMOTE_MODEL") or "").strip()
        if not resolved:
            raise ValueError("请填写远程/私有化模型名称")
        return resolved


class SanitizedCategoryOption(EngineContract):
    code: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=300)
    description: str = Field(max_length=280)
    semantic_guide: str = Field(max_length=280)
    default_level: str = Field(min_length=1, max_length=64)


class SanitizedFieldMeta(EngineContract):
    """Strict allowlist for field metadata sent to an LLM. Raw values are structurally impossible."""

    uid: str = Field(min_length=1, max_length=128)
    column_name: str = Field(min_length=1, max_length=256)
    data_type: str | None = Field(default=None, max_length=128)
    column_comment: str | None = Field(default=None, max_length=300)
    is_pk: bool = False
    nullable: bool | None = None
    sample_pattern_tags: list[str] = Field(default_factory=list)

    @field_validator("sample_pattern_tags")
    @classmethod
    def _strict_tags(cls, tags: list[str]) -> list[str]:
        for tag in tags:
            if not isinstance(tag, str) or not _PATTERN_TAG_RE.fullmatch(tag):
                raise PrivacyViolationError("检测到非法的 sample_pattern_tags（疑似含原始样本值），隐私闸门已拦截")
        return tags


class SanitizedTableBatch(EngineContract):
    kind: Literal["table_fields"] = "table_fields"
    system_name: str = Field(min_length=1, max_length=200)
    business_line: str | None = Field(default=None, max_length=200)
    schema_name: str | None = Field(default=None, max_length=128)
    table_name: str = Field(min_length=1, max_length=256)
    table_comment: str | None = Field(default=None, max_length=300)
    sibling_context: list[str] = Field(default_factory=list, max_length=25)
    fields: list[SanitizedFieldMeta] = Field(min_length=1, max_length=40)
    candidate_categories: list[SanitizedCategoryOption] = Field(min_length=1, max_length=80)


class SanitizedFieldlessMeta(EngineContract):
    uid: str = Field(min_length=1, max_length=128)
    asset_kind: Literal["file", "api", "derived"]
    asset_name: str = Field(min_length=1, max_length=256)
    asset_desc: str | None = Field(default=None, max_length=500)
    storage_location: str | None = Field(default=None, max_length=256)


class SanitizedFieldlessBatch(EngineContract):
    kind: Literal["fieldless_assets"] = "fieldless_assets"
    system_name: str = Field(min_length=1, max_length=200)
    business_line: str | None = Field(default=None, max_length=200)
    assets: list[SanitizedFieldlessMeta] = Field(min_length=1, max_length=25)
    candidate_categories: list[SanitizedCategoryOption] = Field(min_length=1, max_length=80)


def _norm_key(key: str) -> str:
    return re.sub(r"[\s._-]+", "", key.casefold())


def _assert_no_dirty_keys(obj: Any, *, path: str = "$") -> None:
    """Recursively reject any object carrying raw sample or secret keys before allowlist construction."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise PrivacyViolationError("请求元数据包含非字符串键，已拦截")
            if k not in _ALLOWED_SAMPLE_METADATA_KEYS:
                nk = _norm_key(k)
                if any(frag in nk for frag in _FORBIDDEN_KEY_FRAGMENTS):
                    raise PrivacyViolationError(
                        f"隐私闸门拦截：检测到禁止透传字段 {path}.{k}（严禁将样本值或凭据发送至模型）"
                    )
            if k == "sample_pattern_tags":
                if not isinstance(v, (list, tuple)) or any(
                    not isinstance(item, str) or not _PATTERN_TAG_RE.fullmatch(item) for item in v
                ):
                    raise PrivacyViolationError(
                        f"隐私闸门拦截：{path}.sample_pattern_tags 含有非特征标签内容"
                    )
            _assert_no_dirty_keys(v, path=f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_no_dirty_keys(item, path=f"{path}[{idx}]")


class PayloadSanitizer:
    """Physical allowlist gateway ensuring only desensitized schema metadata reaches any LLM."""

    @staticmethod
    def _clip(value: Any, max_len: int) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return text[:max_len]

    @classmethod
    def sanitize_categories(cls, categories: Sequence[Mapping[str, Any]]) -> list[SanitizedCategoryOption]:
        _assert_no_dirty_keys(list(categories), path="categories")
        out: list[SanitizedCategoryOption] = []
        for c in categories:
            out.append(
                SanitizedCategoryOption(
                    code=str(c["code"]).strip(),
                    path=str(c["path"]).strip()[:300],
                    description=str(c.get("description") or "").strip()[:280],
                    semantic_guide=str(c.get("semantic_guide") or "").strip()[:280],
                    default_level=str(c["default_level"]).strip(),
                )
            )
        return out

    @classmethod
    def sanitize_table_batch(
        cls,
        raw_batch: Mapping[str, Any],
        *,
        strict: bool = True,
    ) -> SanitizedTableBatch:
        """Construct an allowlisted table batch. Rejects dirty sample/secret keys when strict=True."""
        if strict:
            _assert_no_dirty_keys(raw_batch, path="batch")
        raw_fields = raw_batch.get("fields") or []
        fields: list[SanitizedFieldMeta] = []
        for f in raw_fields:
            if strict:
                _assert_no_dirty_keys(f, path="field")
            tags = list(f.get("sample_pattern_tags") or [])
            fields.append(
                SanitizedFieldMeta(
                    uid=str(f.get("uid") or f.get("field_uid") or ""),
                    column_name=str(f["column_name"]),
                    data_type=cls._clip(f.get("data_type"), 128),
                    column_comment=cls._clip(f.get("column_comment"), 300),
                    is_pk=bool(f.get("is_pk")),
                    nullable=None if f.get("nullable") is None else bool(f.get("nullable")),
                    sample_pattern_tags=tags,
                )
            )

        cats = cls.sanitize_categories(raw_batch.get("candidate_categories") or [])
        siblings = [str(s).strip()[:120] for s in (raw_batch.get("sibling_context") or []) if str(s).strip()][:25]

        batch = SanitizedTableBatch(
            system_name=str(raw_batch.get("system_name") or "未命名系统")[:200],
            business_line=cls._clip(raw_batch.get("business_line"), 200),
            schema_name=cls._clip(raw_batch.get("schema_name"), 128),
            table_name=str(raw_batch["table_name"])[:256],
            table_comment=cls._clip(raw_batch.get("table_comment"), 300),
            sibling_context=siblings,
            fields=fields,
            candidate_categories=cats,
        )
        # Final metadata/secret assertion on exact outbound dict
        try:
            check_metadata(batch.model_dump())
        except ValueError as exc:
            raise PrivacyViolationError(f"隐私闸门拦截：{exc}") from exc
        return batch

    @classmethod
    def sanitize_fieldless_batch(
        cls,
        raw_batch: Mapping[str, Any],
        *,
        strict: bool = True,
    ) -> SanitizedFieldlessBatch:
        if strict:
            _assert_no_dirty_keys(raw_batch, path="batch")
        assets: list[SanitizedFieldlessMeta] = []
        for a in raw_batch.get("assets") or []:
            if strict:
                _assert_no_dirty_keys(a, path="asset")
            assets.append(
                SanitizedFieldlessMeta(
                    uid=str(a.get("uid") or a.get("table_uid") or ""),
                    asset_kind=a["asset_kind"],
                    asset_name=str(a.get("asset_name") or a.get("table_name") or "")[:256],
                    asset_desc=cls._clip(a.get("asset_desc") or a.get("table_comment"), 500),
                    storage_location=cls._clip(a.get("storage_location"), 256),
                )
            )
        cats = cls.sanitize_categories(raw_batch.get("candidate_categories") or [])
        batch = SanitizedFieldlessBatch(
            system_name=str(raw_batch.get("system_name") or "未命名系统")[:200],
            business_line=cls._clip(raw_batch.get("business_line"), 200),
            assets=assets,
            candidate_categories=cats,
        )
        try:
            check_metadata(batch.model_dump())
        except ValueError as exc:
            raise PrivacyViolationError(f"隐私闸门拦截：{exc}") from exc
        return batch


@dataclass(frozen=True)
class LLMCallMetric:
    batch_label: str
    mode: LLMMode
    model: str
    item_count: int
    duration_ms: int
    success: bool
    error_kind: str | None = None


def compute_preview_checksum(
    config: LLMConfig,
    example_payload: Mapping[str, Any],
    batch_count: int,
) -> str:
    binding = json.dumps(
        [config.mode, config.resolved_endpoint(), config.resolved_model(), batch_count, example_payload],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(binding.encode("utf-8")).hexdigest()


def probe_llm(
    config: LLMConfig,
    *,
    credential: SecretStr | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Check model endpoint connectivity without leaking credentials or failing startup."""
    if config.mode == "rules_only":
        return {
            "mode": "rules_only",
            "available": True,
            "endpoint": "",
            "model": "",
            "models": [],
            "model_present": True,
            "detail": "纯规则降级模式已就绪（无需调用大模型）",
        }
    try:
        endpoint = config.resolved_endpoint()
        model = config.resolved_model()
    except ValueError as exc:
        return {
            "mode": config.mode,
            "available": False,
            "endpoint": config.endpoint or "",
            "model": config.model or "",
            "models": [],
            "model_present": False,
            "detail": str(exc),
        }

    headers: dict[str, str] = {}
    if config.mode == "remote_api" and credential is not None:
        headers["Authorization"] = f"Bearer {credential.get_secret_value()}"

    try:
        with httpx.Client(
            trust_env=False,
            follow_redirects=False,
            timeout=3.5,
            headers=headers,
            transport=transport,
        ) as client:
            resp = client.get(f"{endpoint}/models")
            resp.raise_for_status()
            body = resp.json()
            data = body.get("data") if isinstance(body, dict) else []
            models = [str(m["id"]) for m in data if isinstance(m, dict) and m.get("id")]
            present = (not models) or (model in models) or any(m.startswith(f"{model}:") for m in models)
            detail = (
                f"已连通 {endpoint}，目标模型 {model} 可用"
                if present
                else f"已连通 {endpoint}，但未在模型列表中找到 {model}（可用：{', '.join(models[:5])}）"
            )
            return {
                "mode": config.mode,
                "available": True,
                "endpoint": endpoint,
                "model": model,
                "models": models[:30],
                "model_present": present,
                "detail": detail,
            }
    except Exception as exc:
        hint = (
            "本机 Ollama 未启动或端口不可达，可一键切换为「纯规则降级模式」照常完成初筛与复核。"
            if config.mode == "local_ollama"
            else f"远程/私有化模型连通失败（{type(exc).__name__}），请检查端点地址、网络与内存 API Key。"
        )
        return {
            "mode": config.mode,
            "available": False,
            "endpoint": endpoint,
            "model": model,
            "models": [],
            "model_present": False,
            "detail": hint,
        }


CompletionHook = Callable[[str, dict[str, Any], str | None], str]


class LLMAdapter:
    """Executes sanitized classification requests against local_ollama or remote_api."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        credential: SecretStr | None = None,
        transport: httpx.BaseTransport | None = None,
        completion_hook: CompletionHook | None = None,
    ) -> None:
        self.config = config
        self._credential = credential
        self._transport = transport
        self._completion_hook = completion_hook
        self.metrics: list[LLMCallMetric] = []

    def complete_sanitized(
        self,
        *,
        system_prompt: str,
        raw_batch: Mapping[str, Any],
        batch_kind: Literal["table_fields", "fieldless_assets"],
        repair_instruction: str | None = None,
    ) -> str:
        """Force every outbound LLM call through PayloadSanitizer before touching the network."""
        if self.config.mode == "rules_only":
            raise ValueError("当前处于纯规则降级模式，不调用大模型")

        if batch_kind == "table_fields":
            sanitized = PayloadSanitizer.sanitize_table_batch(raw_batch, strict=True)
            item_count = len(sanitized.fields)
            label = f"{sanitized.schema_name + '.' if sanitized.schema_name else ''}{sanitized.table_name}"
        else:
            sanitized = PayloadSanitizer.sanitize_fieldless_batch(raw_batch, strict=True)
            item_count = len(sanitized.assets)
            label = f"{sanitized.system_name}:fieldless"

        outbound_dict = sanitized.model_dump(exclude_none=True)
        # Double-check serialized metadata before transmission
        check_metadata(outbound_dict)

        endpoint = self.config.resolved_endpoint()
        model = self.config.resolved_model()
        t0 = time.monotonic()

        try:
            if self._completion_hook is not None:
                text = self._completion_hook(system_prompt, outbound_dict, repair_instruction)
            else:
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(outbound_dict, ensure_ascii=False)},
                ]
                if repair_instruction:
                    messages.append({"role": "user", "content": repair_instruction})

                headers: dict[str, str] = {"Content-Type": "application/json"}
                if self.config.mode == "remote_api" and self._credential is not None:
                    headers["Authorization"] = f"Bearer {self._credential.get_secret_value()}"

                body: dict[str, Any] = {
                    "model": model,
                    "temperature": 0,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                }
                with httpx.Client(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self.config.timeout_seconds,
                    headers=headers,
                    transport=self._transport,
                ) as client:
                    resp = client.post(f"{endpoint}/chat/completions", json=body)
                    resp.raise_for_status()
                    data = resp.json()
                    text = str(data["choices"][0]["message"]["content"])

            self.metrics.append(
                LLMCallMetric(
                    batch_label=label,
                    mode=self.config.mode,
                    model=model,
                    item_count=item_count,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    success=True,
                )
            )
            return text
        except Exception as exc:
            self.metrics.append(
                LLMCallMetric(
                    batch_label=label,
                    mode=self.config.mode,
                    model=model,
                    item_count=item_count,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    success=False,
                    error_kind=type(exc).__name__,
                )
            )
            raise
