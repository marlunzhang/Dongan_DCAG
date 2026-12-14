"""Table-first drafts are returned for review and never written to a project here."""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass, field

from app.rules.documents import DocumentText, Table, read_document
from app.rules.loader import GB, load_builtin
from app.rules.schema import (
    STAGES, Category, Contract, Control, DetectionClue, Flags, GradingFramework, Level,
    Mapping, Metadata, RulePack,
)


class Draft(Contract):
    pack: RulePack
    issues: list[str]
    evidence: list[str]
    counts: dict[str, int]
    gaps: dict[str, list[str]]
    model_applied: bool = False


@dataclass
class Extracts:
    categories: list[dict] = field(default_factory=list)
    levels: list[dict] = field(default_factory=list)
    controls: list[dict] = field(default_factory=list)
    impacts: dict[str, list[str]] = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    gaps: dict[str, list[str]] = field(default_factory=dict)


_HEADER = {
    "code": ("分类编码", "分类代码", "编码", "类别编码", "类别代码", "代码"),
    "description": ("数据描述", "描述", "分类说明", "说明", "典型示例", "典型数据示例", "示例", "定义", "数据示例", "数据范围", "典型数据", "范围", "内容"),
    "level": ("行业级别", "行业等级", "数据级别", "级别代码", "分级", "级别", "安全级别", "等级", "默认级别", "默认行业级别", "默认级别代码", "数据等级", "本地级别"),
    "keywords": ("识别线索", "识别关键词", "关键词", "关键字", "字段名关键词"),
    "guide": ("语义指南", "语义说明", "语义指南和反例", "语义指南与反例", "识别指南"),
    "gb": ("国标级别", "国标映射", "映射国标", "国标三级", "国标数据级别", "国标等级"),
    "sub": ("一般细分级", "一般数据细分级", "一般数据细分"),
    "name": ("级别名称", "等级名称", "级别标识"),
    "rank": ("顺序", "级别顺序", "从低到高序号"),
    "impact": ("危害程度", "危害说明", "判断标准", "影响程度", "分级标准", "影响说明", "定级条件"),
    "access": ("访问范围", "访问边界", "共享要求", "访问要求", "共享边界"),
    "stage": ("环节", "处理环节", "生命周期", "生命周期环节", "数据处理环节"),
    "summary": ("措施", "保护措施", "措施摘要", "安全措施", "安全要求", "保护要求", "分级保护措施"),
    "basis": ("条款", "条款号", "出处", "依据", "标准出处", "依据条款"),
    **{f"l{i}": tuple(f"{p}级{s}" for p in (str(i), char)
                      for s in ("类", "分类", "类别", "子类", "目录", "分类名称", "类目"))
       for i, char in enumerate("一二三四", 1)},
}
_ALIASES = {s: key for key, names in _HEADER.items() for s in names}
_ALIASES.update({"大类": "l1", "中类": "l2", "小类": "l3", "细类": "l4"})


def _key(text: str) -> str:
    word = re.sub(r"[\s*]", "", text).strip("：:").removeprefix("数据")
    word = re.sub(r"[（(](必填|选填|可选)[）)]$", "", word)
    if "典型示例" in word or "典型数据示例" in word:
        return "description"
    return _ALIASES.get(text.strip(), _ALIASES.get(word, word))


def _number(text: str) -> int | None:
    cleaned = text.translate(str.maketrans("一二三四五六七八九", "123456789"))
    found = re.search(r"\d+", cleaned)
    return int(found[0]) if found else None


def _code(text: str) -> bool:
    return bool(re.fullmatch(r"[^\W_][\w.-]{0,63}", text))


def _impact_matrix(table: Table, result: Extracts) -> bool:
    head = table.rows[0]
    if not ("影响对象" in head and "影响程度" in head and len(table.rows) >= 3):
        return False
    matched, missing = 0, []
    degrees = table.rows[1][1:]
    for row in table.rows[2:]:
        if not row or not row[0]:
            continue
        for i, degree in enumerate(degrees, 1):
            label = row[i] if i < len(row) else ""
            if label in ("核心数据", "重要数据", "一般数据"):
                result.impacts.setdefault(label, []).append(f"{row[0]}{degree}")
                matched += 1
            elif degree and not label:
                missing.append(f"{row[0]}·{degree}")
    if matched:
        result.evidence.append(f"{table.source} · 影响对象与危害程度对照")
        if missing:
            result.issues.append(f"{table.source} 的影响程度对照有 {len(missing)} 处空白"
                                 f"（{'、'.join(missing[:5])}），未据此定级，请查原文。")
        return True
    return False


def _correct_spans(items: list[dict], text: str, issues: list[str]) -> None:
    # Some converted tables swallow the next domain in one rowspan. Only suggest
    # a split if BOTH a closing subtotal and the source prose name that domain.
    start = 0
    for i, item in enumerate(items):
        parent, leaf = item.get("l1", ""), item.get("l2", "")
        if i and parent != items[i - 1].get("l1"):
            start = i
        if not (parent.endswith("域") and leaf.startswith("其他") and leaf.endswith("数据")):
            continue
        domain = leaf[2:-2] + "域"
        if (domain != parent and start and domain in text
                and items[start - 1].get("l2") == "其他" + parent[:-1] + "数据"):
            for row in items[start:i + 1]:
                row["l1"] = domain
            issues.append(f"{item['source']} 合并行与正文不符，按分组末项推定“{domain}”，请复核上级归属。")
        start = i + 1


def _stage(value: str) -> str:
    stage = value.removeprefix("数据")
    return {"采集": "收集", "销毁": "删除", "访问": "使用", "共享": "提供",
            "开放": "公开", "等保要求": "等保", "全过程处理": "通用管理"}.get(stage, stage)


def _listed_categories(text: str, result: Extracts) -> None:
    """Use explicitly enumerated classifications only if no table gave a tree."""
    parent = ""
    for i, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"^[#>*\s-]+|[*]+", "", raw).strip()
        match = re.fullmatch(
            r"(?:\d+(?:\.\d+)*[、. ]+)?(一级分?类(?:别)?|二级分?类(?:别)?|数据类别|数据分类|数据)"
            r"\s*(?:包括|划分为|分为|为|[：:])\s*([^。；;]{1,350})[。；;]?", line,
        )
        if not match:
            continue
        heading, names = match.groups()
        labels = [v.strip() for v in re.split(r"[、,，]|以及|和", names) if v.strip()]
        if (not labels or any(len(v) > 35 or re.search(
                r"^(?:一般|核心|重要)数据|(?:第?[一二三四五\d]+级|个级别|三个级别)$", v
        ) for v in labels)):
            continue
        secondary = heading.startswith("二")
        if (secondary and not parent) or (heading == "数据" and len(labels) < 2):
            continue
        if not secondary:
            parent = labels[0] if heading.startswith("一") and len(labels) == 1 else ""
        for name in labels:
            node = {"l1": parent, "l2": name} if secondary else {"l1": name}
            result.categories.append({**node, "source": f"正文第 {i} 行"})
    if result.categories:
        result.evidence.append("正文 · 分类列举")
        result.issues.append("未找到分类表，已从正文明确列举的分类生成草稿，请核对分隔与上下级关系。")


def extract(document: DocumentText) -> Extracts:
    result = Extracts()
    for table in document.tables:
        if not table.rows or _impact_matrix(table, result):
            continue
        header = [_key(c) for c in table.rows[0]]
        if "l1" in header and "l3" in header and "l2" not in header and "小类" in table.rows[0]:
            header[header.index("l3")] = "l2"
        if "载体" in header and ("来源" in header or any("数量" in h for h in header)):
            # Inventory examples can repeat the same paths and include fictitious volumes.
            result.evidence.append(f"{table.source} · 跳过资产清单示例")
            continue
        if "l1" not in header and "类别" in header and ("code" in header or "level" in header):
            header[header.index("类别")] = "l1"
        for label in ("分类名称", "分类", "类别名称", "类目"):
            if label in header and "l1" not in header:
                header[header.index(label)] = "l1"
        if "level" not in header and "name" in header and "gb" in header:
            header[header.index("code" if "code" in header else "name")] = "level"
        if "l1" in header:
            mode = "分类"
        elif "level" in header and "stage" in header and "summary" in header:
            mode = "措施"
        elif "level" in header and any(_stage(c) in STAGES for c in header):
            mode = "按级别列措施"
        elif ("stage" in header and "summary" not in header and "level" not in header
              and any(re.search(r"级|一般|重要|核心|\d", h) for h in header)):
            mode = "按环节列措施"
        elif "level" in header and {"gb", "impact", "access", "name", "description"} & set(header):
            mode = "级别"
        else:
            continue
        block = []
        previous = {}
        for index, row in enumerate(table.rows[1:], 2):
            if (not any(row) or row == table.rows[0]
                    or (len(row) > 1 and all(v == row[0] for v in row))):
                continue
            values = dict(zip(header, row))
            values["source"] = table.source + f" 第 {index} 行"
            if mode == "分类":
                if not any(values.get(f"l{n}") for n in range(1, 5)):
                    continue
                # Fill a vertically merged parent, never manufacture a leaf.
                for n in range(1, 4):
                    key = f"l{n}"
                    if values.get(key) and values[key] != previous.get(key):
                        break
                    if not values.get(key) and any(values.get(f"l{j}") for j in range(n + 1, 5)):
                        values[key] = previous.get(key, "")
                previous = values
            elif mode == "按级别列措施":
                block.extend({**values, "stage": _stage(c), "summary": v}
                             for c, v in zip(header, row) if _stage(c) in STAGES and v)
                continue
            elif mode == "按环节列措施":
                block.extend({**values, "level": c, "summary": v}
                             for c, v in zip(header, row) if c not in ("stage", "basis") and v)
                continue
            block.append(values)
        if not block:
            continue
        if mode == "分类":
            _correct_spans(block, document.text, result.issues)
            result.categories.extend(block)
        elif mode == "级别":
            result.levels.extend(block)
        else:
            result.controls.extend(block)
        result.evidence.append(f"{table.source} · {mode} {len(block)} 条")
    if not result.categories:
        _listed_categories(document.text, result)
    return result


def _mapped(label: str, sub: str, default: int, basis: str) -> Mapping:
    if ("重要" in label or "important" in label) and ("核心" in label or "core" in label):
        return Mapping(gb_level="important", review_options=["important", "core"], basis=basis)
    if "核心" in label or "core" in label:
        return Mapping(gb_level="core", basis=basis)
    if "重要" in label or "important" in label:
        return Mapping(gb_level="important", basis=basis)
    return Mapping(gb_level="general", gb_sub_level=_number(sub) or _number(label) or default,
                   basis=basis)


def _grading(found: Extracts, base: RulePack) -> tuple[GradingFramework, list[Control], dict[str, str]]:
    aliases = {}
    # A classification table may be the only source of industry level codes.
    # Keep those codes for review even when the document omits its crosswalk.
    if not found.levels and not found.impacts:
        labels = {}
        for row in [*found.categories, *found.controls]:
            label = row.get("level", "")
            if re.fullmatch(r"(?:[a-zA-Z]{0,6}\d{1,2}|第?[一二三四五六七八九\d]{1,2}级)", label):
                labels.setdefault(label, row["source"])
        if labels and not set(labels) <= {item.code for item in base.grading_framework.industry_levels}:
            found.levels.extend({"level": code, "source": source} for code, source in labels.items())
            found.issues.append("未找到分级表，暂按分类及措施表出现的级别建表，请核实完整级别和排序。")
    if not found.levels:
        framework = base.grading_framework
        for level in framework.industry_levels:
            aliases[level.name] = aliases[level.code] = level.code
            if level.name in found.impacts:
                level.impact = "、".join(found.impacts[level.name]) + "等，按原文复核"
                framework.gb_mapping[level.code].basis = "来源文档的影响程度对照表"
            elif "一般数据" in found.impacts and framework.gb_mapping[level.code].gb_level == "general":
                framework.gb_mapping[level.code].basis = "原表一般数据，细分暂用 GB/T 43697 附录 H.1"
        aliases["一般数据"] = "G1"
        found.issues.append("缺少独立的分级映射表。一般数据暂按国标附录 H 四级细分，请核对级别与国标映射。")
        return framework, base.protection_controls, aliases

    def order(row):
        label = row.get("level", "")
        return _number(row.get("rank", "")) or _number(label) or (
            9999 if "核心" in label else 9998 if "重要" in label else 1
        )

    levels, mappings, controls = [], {}, []
    for row in sorted(found.levels, key=order):
        label = row.get("level", "")
        if not label or label in aliases:
            found.issues.append(f"{row['source']} 缺少级别或与已有级别重复，须核对。")
            continue
        index = len(levels) + 1
        code = label if _code(label) else f"D{index}"
        name = row.get("name") or label
        levels.append(Level(code=code, rank=index, name=name,
                            impact=row.get("impact") or row.get("description") or "按原文核定危害程度",
                            access=row.get("access") or "待复核访问范围"))
        aliases[label] = aliases[name] = aliases[code] = code
        explicit = (row.get("gb") or "").lower()
        if not re.search("一般|重要|核心|general|important|core", explicit):
            found.gaps.setdefault("gb_mapping", []).append(code)
            found.issues.append(f"级别 {code} 缺少明确的国标映射，暂用推定值。")
            explicit = ""
        mapping = _mapped(explicit or label, row.get("sub", ""), index, row.get("basis") or row["source"])
        mappings[code] = mapping
        template = {"general": f"G{min(mapping.gb_sub_level or 1, 4)}",
                    "important": "IMP", "core": "CORE"}[mapping.gb_level]
        for control in base.protection_controls:
            if control.level == template:
                controls.append(control.model_copy(update={"level": code}))
    if not levels:
        raise ValueError("无法识别分级表，请补充级别名称")
    floors = deepcopy(base.grading_framework.floor_rules)
    general = [l.code for l in levels if mappings[l.code].gb_level == "general"]
    if general:
        for floor in floors:
            floor.min_level = general[min(len(general), _number(floor.min_level)) - 1]
            floor.basis = "参照国标附录 H.4 推定，待核对"
    else:
        floors = []
    found.issues.append("底线规则由通用模板适配，请按原文核对。")
    return GradingFramework(industry_levels=levels, gb_mapping=mappings, floor_rules=floors), controls, aliases


def _categories(found: Extracts, framework: GradingFramework, aliases: dict[str, str]):
    nodes, clues, codes, paths = [], [], set(), set()
    all_paths = [tuple(row[key] for key in ("l1", "l2", "l3", "l4") if row.get(key))
                 for row in found.categories]
    parents = {path[:i] for path in all_paths for i in range(1, len(path))}
    reserved = {row["code"] for row in found.categories if _code(row.get("code", ""))}
    general = [item for item in framework.industry_levels
               if framework.gb_mapping[item.code].gb_level == "general"]
    choices = general or framework.industry_levels
    floors = {r.condition: r.min_level for r in framework.floor_rules}
    for i, (row, path) in enumerate(zip(found.categories, all_paths), 1):
        if path in parents:
            if row.get("code") or row.get("level"):
                found.issues.append(f"{row['source']} 同时出现父类和末级，已保留其子类，请核对父类编码和级别。")
            continue
        if not path or path in paths:
            found.issues.append(f"{row['source']} 路径缺失或重复，须核对原表。")
            continue
        if any(not row.get(f"l{n}") for n in range(1, len(path) + 1)):
            found.issues.append(f"{row['source']} 分类层级有缺项，请核对上级归属。")
        paths.add(path)
        code = row.get("code", "")
        if not _code(code) or code in codes:
            code = f"DOC-{i:04}"
            while code in codes or code in reserved:
                code += "A"
            found.gaps.setdefault("code", []).append(code)
        codes.add(code)
        description = row.get("description") or path[-1]
        if description in ("-", "—"):
            description = path[-1]
        sensitive = bool(re.search("生物识别|诊疗|体检|健康医疗|个人轨迹|敏感个人信息", description + path[-1]))
        pi = sensitive or bool(re.search("个人信息|人员信息|旅客|姓名|身份证|联系方式|人员资质", description + path[-1]))
        level = aliases.get(row.get("level", ""))
        if not level:
            found.gaps.setdefault("default_industry_level", []).append(code)
            level = choices[min(len(choices), 2) - 1].code
            if pi:
                level = floors.get("is_sensitive_pi" if sensitive else "is_pi", level)
        nodes.append(Category(code=code, **{f"l{n}": val for n, val in enumerate(path, 1)},
                              description=description, default_industry_level=level,
                              default_flags=Flags(is_pi=pi, is_sensitive_pi=sensitive),
                              basis=row.get("basis") or row["source"]))
        words = row.get("keywords", "")
        if not words:
            found.gaps.setdefault("field_name_keywords", []).append(code)
            words = path[-1] + "、" + description.removesuffix("等数据")
        limit = 500 if row.get("keywords") else 80
        kw = [s.strip() for s in re.split(r"[,，;；、\n]", words) if s.strip() and len(s) <= limit]
        guide = row.get("guide")
        if not guide:
            found.gaps.setdefault("semantic_guide", []).append(code)
            guide = "按“" + " / ".join(path) + "”识别，结合业务核对" + description
        clues.append(DetectionClue(cat_code=code, field_name_keywords=list(dict.fromkeys(kw or [path[-1]])),
                                   semantic_guide=guide))
    for field_name, key in (("code", "编码"), ("default_industry_level", "默认级别"),
                            ("field_name_keywords", "识别线索"), ("semantic_guide", "语义指南")):
        count = len(found.gaps.get(field_name, []))
        if count:
            found.issues.append(f"{count} 项分类缺少有效{key}，已生成建议值，请逐项审校。")
    if not nodes:
        raise ValueError("未识别到分类主干，请提供带一级分类表头的表格，或在正文列举一级分类和二级分类")
    return nodes, clues


def draft_document(data: bytes, fmt: str, *, title: str | None = None,
                   document: DocumentText | None = None) -> Draft:
    doc = document or read_document(data, fmt)
    found = extract(doc)
    base = load_builtin(GB)
    framework, controls, aliases = _grading(found, base)
    taxonomy, clues = _categories(found, framework, aliases)
    indexed = {(c.level, c.stage): c for c in controls}
    used = set()
    for row in found.controls:
        key = (aliases.get(row.get("level")), _stage(row.get("stage", "")))
        if key not in indexed or key in used or not row.get("summary"):
            found.issues.append(f"{row['source']} 措施级别、环节缺失或重复，未自动合并。")
            continue
        used.add(key)
        indexed[key].summary = row["summary"]
        indexed[key].basis = row.get("basis") or row["source"]
    if len(used) < len(controls):
        found.issues.append(f"{len(controls) - len(used)} 项保护措施缺少原文对照，暂用通用建议。")
    source = title or next((s.strip("# ") for s in doc.text.splitlines() if s.strip("# ")), "导入文档")
    source = source[:120]
    metadata = Metadata(
        pack_id="draft_" + hashlib.sha256(data).hexdigest()[:12], name=source + "（草案）",
        version="0.1", base_standards=[source, *base.meta.base_standards], encoding_pattern="DOC-{SEQ}",
        notes="表格优先抽取。标识、底线、规模预警及未提供的映射和保护措施为建议值。确认前不生效。",
    )
    pack = RulePack(meta=metadata, taxonomy=taxonomy, grading_framework=framework,
                    detection_clues=clues, escalation_and_important_rules=base.escalation_and_important_rules,
                    protection_controls=controls)
    return Draft(pack=pack, issues=found.issues, evidence=found.evidence, gaps=found.gaps, counts={
        "tables": len(doc.tables), "categories": len(taxonomy), "levels": len(found.levels),
        "impact_rows": len(found.impacts), "controls": len(used),
    })
