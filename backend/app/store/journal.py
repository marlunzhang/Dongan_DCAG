from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

from app.store.privacy import check_metadata


# A project can be opened more than once in the same FastAPI process.
_journal_lock = Lock()


class JournalEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)

    ts: AwareDatetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    actor: str = Field(pattern=r"\S")
    action: str = Field(pattern=r"\S")
    target_uid: str = Field(pattern=r"\S")
    before: dict[str, JsonValue] | None = None
    after: dict[str, JsonValue] | None = None
    reason: str | None = None


class Journal:
    """Append complete UTF-8 JSON lines without editing earlier decisions."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, entry: Mapping[str, Any]) -> dict[str, Any]:
        record = JournalEntry.model_validate(entry).model_dump(mode="json")
        check_metadata(record)
        line = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _journal_lock, self.path.open("a+b") as stream:
            if stream.seek(0, os.SEEK_END):
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    raise ValueError("Incomplete final journal line, refusing to append")
            stream.write((line + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        return record

    def entries(self, *, target_uid: str | None = None) -> Iterator[dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open("rb") as stream:
            while True:
                with _journal_lock:
                    line = stream.readline()
                if not line:
                    break
                record = json.loads(line)
                if target_uid is None or record["target_uid"] == target_uid:
                    yield record
