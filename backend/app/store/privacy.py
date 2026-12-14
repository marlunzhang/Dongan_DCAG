"""Guard the project metadata, JSON columns and journal before serialization."""

from __future__ import annotations

import re
from collections.abc import Mapping


_PRIVATE_KEYS = (
    "password", "passwd", "pwd", "apikey", "secret", "token", "authorization",
    "credential", "credentials", "connectionstring", "dsn", "rawsample", "rawsamples",
    "sample", "samples", "sampledata", "samplevalue", "samplevalues", "samplerows",
    "密码", "口令", "密钥", "原始样本",
)
_ASSIGNMENT = re.compile(
    r"""(?:password|passwd|pwd|api[ _-]?key|secret|token|authorization|密码|口令|密钥)["']?\s*[:=：]\s*\S""",
    re.IGNORECASE,
)
_USERINFO = re.compile(r"://[^/\s]*@")
_PATTERN_TAG = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*:(?:0(?:\.\d+)?|1(?:\.0+)?)")


def check_metadata(value: object) -> None:
    """Reject structured secrets, credential-bearing targets and raw sample payloads."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Metadata keys must be strings")
            name = re.sub(r"[\s._-]", "", key.casefold())
            if name.endswith(_PRIVATE_KEYS):
                raise ValueError("Credentials and raw samples cannot be stored")
            if name == "samplepatterntags":
                if not isinstance(item, list) or any(
                    not isinstance(tag, str) or not _PATTERN_TAG.fullmatch(tag) for tag in item
                ):
                    raise ValueError("Only pattern name and hit ratio may be stored")
            if name == "displaytarget" and item is not None:
                if not isinstance(item, str) or any(x in item for x in ("://", "@", "?", "=", ";")):
                    raise ValueError("Expected a masked display label, not a connection string")
            check_metadata(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            check_metadata(item)
    elif isinstance(value, str):
        if _ASSIGNMENT.search(value) or _USERINFO.search(value):
            raise ValueError("Credential-bearing text cannot be stored")
    elif value is not None and not isinstance(value, (int, float)):
        raise ValueError("Unsupported value in project metadata")
