"""Read-only baselines, isolated project copies and reusable team packs."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from threading import RLock

import yaml
from pydantic import TypeAdapter

from app.rules.schema import Category, DetectionClue, PackId, RulePack
from app.store.privacy import check_metadata
from app.store.project_manager import ProjectMetadata, ProjectWorkspace

# A source checkout also works with just backend on PYTHONPATH.
BUILTIN_DIR = Path(__file__).resolve().parents[3] / "rule_packs" / "builtin"
if not BUILTIN_DIR.is_dir():
    from rule_packs import BUILTIN_DIR

GB = "gb_43697_general"
ZJ = "zj_public_db33t2351"
BUILTINS = (GB, "telecom_ydt3813", "transport_jtt1522", "finance_jrt0197",
            "healthcare_gbt39725", ZJ)
_MAX_PACK = 8 * 1024 * 1024
_id = TypeAdapter(PackId)
_write_lock = RLock()


class Conflict(ValueError):
    """The caller must refresh its copy before editing again."""


class _RuleLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("规则文件不接受 YAML 别名")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep=deep)
        if len(result) != len(node.value):
            raise ValueError("规则文件有重复的键")
        return result


def parse_yaml(content: bytes) -> RulePack:
    if len(content) > _MAX_PACK:
        raise ValueError("规则包超过 8 MiB")
    try:
        obj = yaml.load(content, Loader=_RuleLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("规则文件格式错误") from exc
    return RulePack.model_validate(obj)


def dump_yaml(pack: RulePack) -> bytes:
    # Editors can mutate a nested list after construction. Validate again at the boundary.
    data = RulePack.model_validate(pack.model_dump()).model_dump(exclude_none=True)
    content = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=125).encode()
    if len(content) > _MAX_PACK:
        raise ValueError("规则包超过 8 MiB")
    return content


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("规则包不存在")
    with path.open("rb") as stream:
        return stream.read(_MAX_PACK + 1)


@lru_cache(maxsize=len(BUILTINS))
def _builtin(name: str) -> RulePack:
    if name not in BUILTINS:
        raise FileNotFoundError("未知内置规则包")
    pack = parse_yaml(_read(BUILTIN_DIR / f"{name}.yaml"))
    if pack.meta.pack_id != name:
        raise ValueError("底板标识与文件名不符")
    return pack


def load_builtin(name: str = GB) -> RulePack:
    return _builtin(name).model_copy(deep=True)


def _choose_template(pack: RulePack, divisions: int) -> None:
    """Translate the four-band baseline by impact, keeping important/core separate."""
    grading = pack.grading_framework
    target = next((t for t in grading.general_templates if t.divisions == divisions), None)
    if pack.meta.pack_id != GB or not target:
        raise ValueError("只有国标通用底板支持附录 H 的二、三、四级模板")
    if divisions == 4:
        return
    ranks = {2: (1, 1, 1, 2), 3: (1, 1, 2, 3)}[divisions]
    remap = {f"G{i}": f"G{r}" for i, r in enumerate(ranks, 1)}
    grading.industry_levels = deepcopy(target.levels) + grading.industry_levels[4:]
    grading.floor_rules = deepcopy(target.floor_rules)
    for i, level in enumerate(grading.industry_levels, 1):
        level.rank = i
        if i <= divisions:
            grading.gb_mapping[level.code].basis = target.basis
    grading.gb_mapping = {l.code: grading.gb_mapping[l.code] for l in grading.industry_levels}
    for node in pack.taxonomy:
        new = remap.get(node.default_industry_level, node.default_industry_level)
        for floor in grading.floor_rules:
            if getattr(node.default_flags, floor.condition, False):
                new = max(new, floor.min_level, key=lambda k: grading.gb_mapping[k].gb_sub_level or 99)
        node.default_industry_level = new
    # Keep the strictest controls among bands collapsed into the same new level.
    retained = {}
    for control in pack.protection_controls:
        control.level = remap.get(control.level, control.level)
        if control.level.startswith("G"):
            control.basis = target.basis + "（分级依据，具体措施为项目建议）"
        retained[control.level, control.stage] = control
    pack.protection_controls = list(retained.values())
    pack.meta.notes = f"采用 {target.basis}，一般数据分 {divisions} 级。默认分类和措施供项目复核。"


def _add_fallback(pack: RulePack, fallback: RulePack) -> None:
    """Add uncovered general types. Retain the industry's grading and own definitions."""
    gf = pack.grading_framework
    bands = [(x.code, gf.gb_mapping[x.code].gb_sub_level or 1)
             for x in gf.industry_levels if gf.gb_mapping[x.code].gb_level == "general"]
    if not bands:
        raise ValueError("主底板缺少一般数据级别，无法叠加国标分类")
    labels = {node.path[-1] for node in pack.taxonomy}
    existing = {n.code for n in pack.taxonomy}
    clues = {clue.cat_code: clue for clue in fallback.detection_clues}
    for node in fallback.taxonomy:
        if node.path[-1] in labels or node.code in existing:
            continue
        sub = fallback.grading_framework.gb_mapping[node.default_industry_level].gb_sub_level
        node.default_industry_level = next((c for c, n in bands if n >= (sub or 1)), bands[-1][0])
        node.l1 = "通用补充 · " + node.l1
        pack.taxonomy.append(node)
        pack.detection_clues.append(clues[node.code])


class RuleLibrary:
    def __init__(self, custom_dir: Path | None = None):
        dcf_home_raw = (os.getenv("DCF_HOME") or "").strip()
        if dcf_home_raw:
            default = Path(dcf_home_raw).expanduser() / "data" / "rule_packs" / "custom"
        else:
            default = BUILTIN_DIR.parent / "custom"
            if not (BUILTIN_DIR.parent.parent / "pyproject.toml").is_file():
                default = Path.home() / ".dcf-workbench" / "rule_packs" / "custom"
        self.custom_dir = custom_dir or Path(os.getenv("DCF_CUSTOM_RULES_DIR") or default).expanduser()

    def _team_path(self, name: str) -> Path:
        name = _id.validate_python(name)
        if (name in BUILTINS or self.custom_dir.is_symlink()
                or self.custom_dir.resolve() == BUILTIN_DIR.resolve()):
            raise ValueError("团队规则目录或规则标识无效")
        return self.custom_dir / f"{name}.yaml"

    def load(self, name: str) -> RulePack:
        if name in BUILTINS:
            return load_builtin(name)
        pack = parse_yaml(_read(self._team_path(name)))
        if pack.meta.pack_id != name:
            raise ValueError("团队规则标识与文件名不符")
        return pack

    def catalog(self) -> list[dict]:
        entries = []
        for name in BUILTINS:
            entries.append(self._summary(_builtin(name), "builtin"))
        if not self.custom_dir.is_symlink():
            for path in sorted(self.custom_dir.glob("*.yaml")):
                try:
                    if path.stem not in BUILTINS:
                        entries.append(self._summary(self.load(path.stem), "custom"))
                except (OSError, ValueError):
                    # One incomplete team file must not hide the built-ins.
                    continue
        return entries

    @staticmethod
    def _summary(pack: RulePack, source: str) -> dict:
        return {**pack.meta.model_dump(), "source": source, "categories": len(pack.taxonomy),
                "levels": len(pack.grading_framework.industry_levels)}

    def compose(self, primary: str, overlays: list[str] | None = None,
                divisions: int | None = None) -> RulePack:
        pack = self.load(primary)
        sources = [primary]
        if divisions is not None:
            _choose_template(pack, divisions)
        for name in overlays or []:
            if name in sources:
                raise ValueError("请勿重复叠加同一底板")
            overlay = self.load(name)
            if name == GB:
                _add_fallback(pack, overlay)
            elif overlay.grading_framework.public_attributes:
                if pack.grading_framework.public_attributes:
                    raise ValueError("主底板已包含公共数据属性，不能覆盖现有口径")
                pack.grading_framework.public_attributes = overlay.grading_framework.public_attributes
                pack.meta.notes = (pack.meta.notes or "") + " 公共数据按叠加的共享、开放条件单独审校。"
            else:
                raise ValueError("辅助底板须提供公共数据维度或国标兜底分类")
            sources.append(name)
            pack.meta.base_standards = list(dict.fromkeys(
                pack.meta.base_standards + overlay.meta.base_standards
            ))
        pack.meta.source_packs = sources
        return RulePack.model_validate(pack.model_dump())

    def derive(self, project: ProjectWorkspace, primary: str, *, actor: str,
               overlays: list[str] | None = None, divisions: int | None = None,
               revision: str | None = None) -> RulePack:
        pack = self.compose(primary, overlays, divisions)
        save_project(project, pack, actor=actor, revision=revision, action="rule_derive")
        return pack

    def save_team(self, project: ProjectWorkspace, pack_id: str, name: str, *,
                  actor: str, revision: str) -> RulePack:
        path = self._team_path(pack_id)
        with _write_lock:
            pack, current = load_project(project)
            if not pack or current != revision:
                raise Conflict("请重新打开项目确认生效版本")
            pack = _deidentify(project, pack, pack_id, name)
            content = dump_yaml(pack)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.open("xb") as stream:
                try:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                    project.journal.append({
                        "actor": actor, "target_uid": pack_id, "action": "rule_save_team",
                        "before": {"sha256": current}, "after": {"sha256": _sha(content)},
                    })
                except Exception:
                    stream.close()
                    path.unlink(missing_ok=True)
                    raise
            return pack


def _deidentify(project: ProjectWorkspace, pack: RulePack, pack_id: str, name: str) -> RulePack:
    meta = project.metadata
    private = {meta.name, meta.customer_name, meta.owner, meta.project_id}
    with project.database.connection() as db:
        for row in db.execute("SELECT name, id FROM systems"):
            private.update(row)

    def token(value: str, technical: bool) -> str:
        literal = re.escape(value)
        # In technical strings "p" and "01" can mean Appendix G p) or the regex [01].
        if technical and value.isascii() and len(value) <= 2:
            return rf"\A{literal}\Z"
        if value.isascii() and (len(value) <= 3 or value.isdecimal()):
            return rf"(?<![a-z0-9]){literal}(?![a-z0-9])"
        return literal

    values = sorted(filter(None, private), key=len, reverse=True)
    patterns = {
        technical: re.compile("|".join(token(s, technical) for s in values), re.IGNORECASE)
        for technical in (False, True)
    }
    data = pack.model_dump()
    data["meta"].update(pack_id=pack_id, name=name, source_packs=[])
    # Closed enumerations are part of the contract, not user-provided labels.
    fixed = {"condition", "unit", "share_attr", "open_attr", "open_attrs", "gb_level",
             "review_options", "checksum", "table_aggregation", "stage", "source"}
    technical = {"basis", "base_standards", "clause", "version", "pattern", "field_name_regex"}

    def scrub(value, field=""):
        if field in fixed:
            return value
        if isinstance(value, str):
            return patterns[field in technical].sub("已隐去", value)
        if isinstance(value, list):
            return [scrub(v, field) for v in value]
        if isinstance(value, dict):
            if field == "gb_mapping":
                return {scrub(k): scrub(v) for k, v in value.items()}
            result = {k: scrub(v, k) for k, v in value.items()}
            if value.get("source") == "appendix_g":
                result["clause"] = value["clause"]
            return result
        return value

    cleaned = scrub(data)
    if cleaned["meta"]["pack_id"] != pack_id:
        raise ValueError("请使用不含客户及项目标识的团队规则编号")
    try:
        return RulePack.model_validate(cleaned)
    except ValueError as error:
        raise ValueError("脱敏会破坏编码或引用，请先移除规则中的项目专有标识") from error


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def load_project(project: ProjectWorkspace) -> tuple[RulePack | None, str | None]:
    with _write_lock:
        content = _read(project.path / "rule_pack.yaml")
        if content.strip() == b"{}":
            return None, None
        return parse_yaml(content), _sha(content)


def _replace(path: Path, data: bytes) -> None:
    # Same-volume atomic replacement works on Windows too after closing the handle.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(staged, path)
        finally:
            tmp.close()
            staged.unlink(missing_ok=True)


def save_project(project: ProjectWorkspace, pack: RulePack, *, actor: str,
                 revision: str | None, action: str = "rule_edit", reason: str | None = None) -> str:
    content = dump_yaml(pack)
    check_metadata([actor, reason, action])
    with _write_lock:
        rule_file = project.path / "rule_pack.yaml"
        metadata_file = project.path / "project.yaml"
        old = _read(rule_file)
        current = None if old.strip() == b"{}" else _sha(old)
        if current != revision:
            raise Conflict("规则已更新，请重新加载后合并修改")
        old_meta = _read(metadata_file)
        metadata = ProjectMetadata.model_validate(yaml.safe_load(old_meta))
        metadata.rule_packs = pack.meta.source_packs or [pack.meta.pack_id]
        check_metadata(metadata.model_dump())
        updated = yaml.safe_dump(metadata.model_dump(), allow_unicode=True, sort_keys=False).encode()
        digest = _sha(content)
        _replace(rule_file, content)
        try:
            if updated != old_meta:
                _replace(metadata_file, updated)
            project.journal.append({
                "actor": actor, "action": action, "reason": reason, "target_uid": project.project_id,
                "before": {"sha256": current},
                "after": {"sha256": digest, "pack_id": pack.meta.pack_id, "version": pack.meta.version},
            })
        except Exception:
            _replace(rule_file, old)
            if updated != old_meta:
                _replace(metadata_file, old_meta)
            raise
        project.metadata.rule_packs = metadata.rule_packs
        return digest


def edit_category(pack: RulePack, code: str | None, node: Category | None,
                  clue: DetectionClue | None) -> RulePack:
    """Rename references together. Don't silently discard a trigger on deletion."""
    updated = pack.model_copy(deep=True)
    if node and (not clue or clue.cat_code != node.code):
        raise ValueError("分类与识别线索的编码须一致")
    if code is not None:
        index = next((i for i, item in enumerate(updated.taxonomy) if item.code == code), None)
        if index is None:
            raise FileNotFoundError("分类节点不存在")
        clue_index = next(i for i, item in enumerate(updated.detection_clues) if item.cat_code == code)
        if node and clue:
            updated.taxonomy[index] = node
            updated.detection_clues[clue_index] = clue
            for hint in updated.escalation_and_important_rules.important_data_clues:
                hint.cat_codes = [node.code if old == code else old for old in hint.cat_codes]
        else:
            updated.taxonomy.pop(index)
            updated.detection_clues.pop(clue_index)
    elif node and clue:
        updated.taxonomy.append(node)
        updated.detection_clues.append(clue)
    return RulePack.model_validate(updated.model_dump())
