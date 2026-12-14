from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.store.db import Database
from app.store.journal import Journal
from app.store.privacy import check_metadata
from app.store.repositories import Repositories


_DIRECTORIES = ("imports", "templates", "exports")
_FILES = ("project.yaml", "rule_pack.yaml", "project.db", "journal.jsonl")


class ProjectMetadata(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, hide_input_in_errors=True
    )

    version: Literal[1] = 1
    project_id: str
    name: str = Field(min_length=1)
    customer_name: str | None = None
    industry: str | None = None
    owner: str | None = None
    rule_packs: list[str] = Field(default_factory=list)
    llm_mode: Literal["local_ollama", "remote_api", "rules_only"] = "local_ollama"


@dataclass(frozen=True)
class ProjectWorkspace:
    metadata: ProjectMetadata
    path: Path
    database: Database
    repositories: Repositories
    journal: Journal

    @property
    def project_id(self) -> str:
        return self.metadata.project_id

    @property
    def name(self) -> str:
        return self.metadata.name


class ProjectManager:
    def __init__(self, projects_dir: str | Path) -> None:
        self.projects_dir = Path(projects_dir).expanduser().resolve()

    def _path(self, project_id: str) -> Path:
        if not re.fullmatch(r"[\w-]+", project_id):
            raise ValueError("Invalid project directory name")
        return self.projects_dir / project_id

    def list_projects(self) -> list[dict[str, str]]:
        """List valid metadata only. Browsing the catalog must not create or migrate a database."""
        if not self.projects_dir.is_dir():
            return []
        items = []
        for path in sorted(self.projects_dir.iterdir()):
            meta = path / "project.yaml"
            if path.is_symlink() or meta.is_symlink() or not meta.is_file():
                continue
            try:
                data = ProjectMetadata.model_validate(yaml.safe_load(meta.read_text(encoding="utf-8")))
                if self._path(data.project_id) == path:
                    items.append({"project_id": data.project_id, "name": data.name})
            except (ValueError, yaml.YAMLError, OSError):
                continue
        return items

    def create_project(
        self,
        project_id: str,
        name: str,
        *,
        customer_name: str | None = None,
        industry: str | None = None,
        owner: str | None = None,
    ) -> ProjectWorkspace:
        path = self._path(project_id)
        metadata = ProjectMetadata(
            project_id=project_id, name=name, customer_name=customer_name, industry=industry, owner=owner
        )
        check_metadata(metadata.model_dump())
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        # Exclusive creation precedes the cleanup block. A duplicate never touches an existing project.
        path.mkdir(mode=0o700)
        try:
            for directory in _DIRECTORIES:
                (path / directory).mkdir()
            (path / "rule_pack.yaml").write_text("{}\n", encoding="utf-8")
            (path / "journal.jsonl").touch(mode=0o600, exist_ok=False)
            database = Database(path / "project.db")
            database.initialize()
            # Publish metadata last so an interrupted creation cannot look ready.
            (path / "project.yaml").write_text(
                yaml.safe_dump(metadata.model_dump(), allow_unicode=True, sort_keys=False), encoding="utf-8"
            )
            return self._workspace(path, metadata, database)
        except Exception:
            shutil.rmtree(path)
            raise

    def open_project(self, project_id: str) -> ProjectWorkspace:
        path = self._path(project_id)
        if not path.is_dir() or path.is_symlink() or path.resolve().parent != self.projects_dir:
            raise FileNotFoundError("Project not found")
        for name in (*_FILES, *_DIRECTORIES):
            entry = path / name
            valid = entry.is_file() if name in _FILES else entry.is_dir()
            if entry.is_symlink() or not valid:
                raise ValueError(f"Missing or invalid project entry: {name}")
        raw = yaml.safe_load((path / "project.yaml").read_text(encoding="utf-8"))
        metadata = ProjectMetadata.model_validate(raw)
        if metadata.project_id != project_id:
            raise ValueError("Project ID does not match its folder")
        database = Database(path / "project.db")
        if not database.path.stat().st_size:
            raise ValueError("Empty project database")
        database.initialize()
        return self._workspace(path, metadata, database)

    @staticmethod
    def _workspace(path: Path, metadata: ProjectMetadata, database: Database) -> ProjectWorkspace:
        return ProjectWorkspace(
            metadata=metadata, path=path, database=database,
            repositories=Repositories(database), journal=Journal(path / "journal.jsonl"),
        )
