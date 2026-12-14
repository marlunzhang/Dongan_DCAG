from __future__ import annotations

import os
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr


LOOPBACK_HOST = "127.0.0.1"


@dataclass(frozen=True)
class AppConfig:
    projects_dir: Path
    static_dir: Path
    drivers_dir: Path

    @classmethod
    def from_environment(cls) -> "AppConfig":
        dcf_home_raw = (os.getenv("DCF_HOME") or "").strip()
        dcf_home = Path(dcf_home_raw).expanduser() if dcf_home_raw else None

        default_root = (dcf_home / "data" / "projects") if dcf_home else (Path.home() / ".dcf-workbench" / "projects")
        projects_dir = Path(os.getenv("DCF_PROJECTS_DIR") or default_root).expanduser()
        static_dir = Path(__file__).resolve().parent / "static"
        repo_root = Path(__file__).resolve().parents[2]
        if dcf_home:
            default_drivers = dcf_home / "drivers"
        elif (repo_root / "pyproject.toml").is_file():
            default_drivers = repo_root / "drivers"
        else:
            default_drivers = Path.home() / ".dcf-workbench" / "drivers"
        drivers_dir = Path(os.getenv("DCF_DRIVERS_DIR") or default_drivers).expanduser()
        return cls(projects_dir=projects_dir, static_dir=static_dir, drivers_dir=drivers_dir)


class MemoryCredentialStore:
    """Process-local credentials with no serialization or file-backed interface."""

    __slots__ = ("_values", "_lock")

    def __init__(self) -> None:
        self._values: dict[str, SecretStr] = {}
        self._lock = threading.RLock()

    def __getstate__(self) -> None:
        raise TypeError("The credential store is process-local")

    def set(self, name: str, value: str) -> None:
        if not name.strip() or not isinstance(value, str):
            raise ValueError("Expected a credential name and a string value")
        with self._lock:
            self._values[name] = SecretStr(value)

    def get(self, name: str) -> SecretStr | None:
        with self._lock:
            return self._values.get(name)

    def delete(self, name: str) -> None:
        with self._lock:
            self._values.pop(name, None)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


def parse_port_env(raw: str | None) -> int:
    """Parse optional DCF_PORT (1024-65535); returns 0 for kernel-assigned ephemeral loopback port."""
    if not raw or not raw.strip():
        return 0
    try:
        port = int(raw.strip())
    except ValueError:
        return 0
    return port if 1024 <= port <= 65535 else 0


@contextmanager
def reserve_loopback_socket(port: int = 0) -> Iterator[socket.socket]:
    """Keep the kernel-assigned (or preferred) 127.0.0.1 port bound until uvicorn takes over."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if port:
            try:
                listener.bind((LOOPBACK_HOST, port))
            except OSError:
                listener.bind((LOOPBACK_HOST, 0))
        else:
            listener.bind((LOOPBACK_HOST, 0))
        yield listener
