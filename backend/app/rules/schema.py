"""The same contract applies to built-ins, Excel, drafts and published YAML."""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.store.privacy import check_metadata

PackId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Code = Annotated[str, StringConstraints(pattern=r"^[\p{L}\p{N}][\p{L}\p{N}_.-]{0,63}$")]
Word = Annotated[str, StringConstraints(min_length=1, max_length=500, pattern=r"^[^\r\n]+$")]
GBLevel = Literal["general", "important", "core"]
Share = Literal["无条件共享", "受限共享", "不共享"]
Open = Literal["无条件开放", "受限开放", "禁止开放"]
Stage = Literal["收集", "存储", "使用", "加工", "传输", "提供", "公开", "删除", "通用管理", "等保"]
STAGES = get_args(Stage)
DERIVED_TYPES = ("masked", "tagged", "stat", "fused")
FloorCondition = Literal[
    "is_pi", "is_sensitive_pi", "staff_pi", "deidentified_pi", "personal_tag",
    "restricted_share", "restricted_open", "no_share", "no_open", "protected_public",
]


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1,
        str_max_length=4000, allow_inf_nan=False, hide_input_in_errors=True,
    )


class Metadata(Contract):
    pack_id: PackId
    name: Word
    version: Word
    base_standards: list[Word] = Field(min_length=1)
    encoding_pattern: Word
    notes: str | None = None
    source_packs: list[PackId] = Field(default_factory=list)


class Flags(Contract):
    is_pi: bool = False
    is_sensitive_pi: bool = False
    is_public_data: bool = False
    share_attr: Share | None = None
    open_attr: Open | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.is_sensitive_pi and not self.is_pi:
            raise ValueError("敏感个人信息必须同时标记为个人信息")
        if (self.share_attr or self.open_attr) and not self.is_public_data:
            raise ValueError("共享、开放属性只适用于公共数据")
        return self


class Category(Contract):
    code: Code
    l1: Word
    l2: Word | None = None
    l3: Word | None = None
    l4: Word | None = None
    description: str
    default_industry_level: Code
    default_flags: Flags = Field(default_factory=Flags)
    basis: str

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(item for item in (self.l1, self.l2, self.l3, self.l4) if item)

    @model_validator(mode="after")
    def contiguous(self) -> Self:
        if self.l3 and not self.l2 or self.l4 and not self.l3:
            raise ValueError("分类路径不能跳级")
        return self


class Level(Contract):
    code: Code
    rank: int = Field(gt=0)
    name: Word
    impact: str
    access: str


class Mapping(Contract):
    gb_level: GBLevel
    gb_sub_level: int | None = Field(default=None, gt=0)
    review_options: list[GBLevel] = Field(default_factory=list)
    basis: str

    @model_validator(mode="after")
    def review(self) -> Self:
        if self.gb_level != "general" and self.gb_sub_level is not None:
            raise ValueError("只有一般数据可指定细分级")
        if self.review_options and (
            self.gb_level != "important" or self.review_options != ["important", "core"]
        ):
            raise ValueError("待核映射须默认重要数据，核心数据由人工核定")
        return self


class FloorRule(Contract):
    condition: FloorCondition
    min_level: Code
    basis: str


def _validate_levels(levels: list[Level], floors: list[FloorRule]) -> set[str]:
    codes = {level.code for level in levels}
    if len(codes) != len(levels) or len({level.name for level in levels}) != len(levels):
        raise ValueError("级别代码或名称重复")
    if [level.rank for level in levels] != list(range(1, len(levels) + 1)):
        raise ValueError("行业级别须从低到高按 1 起连续排序")
    if len({rule.condition for rule in floors}) != len(floors):
        raise ValueError("底线规则条件重复")
    for rule in floors:
        if rule.min_level not in codes:
            raise ValueError(f"底线 {rule.condition} 引用的级别不存在")
    return codes


class GeneralTemplate(Contract):
    """GB/T 43697 Appendix H alternatives apply to the general band only."""

    divisions: int = Field(ge=2, le=4)
    levels: list[Level]
    floor_rules: list[FloorRule] = Field(min_length=1)
    basis: str

    @model_validator(mode="after")
    def scale(self) -> Self:
        _validate_levels(self.levels, self.floor_rules)
        if len(self.levels) != self.divisions:
            raise ValueError("一般数据细分模板的级数不符")
        return self


class PublicTier(Contract):
    """A secondary public-data dimension never replaces the main grading scale."""

    tier: Code
    criteria: str
    share_attr: Share
    open_attrs: list[Open] = Field(min_length=1)
    conditions: str
    basis: str


class GradingFramework(Contract):
    industry_levels: list[Level] = Field(min_length=1)
    gb_mapping: dict[Code, Mapping]
    floor_rules: list[FloorRule]
    general_templates: list[GeneralTemplate] = Field(default_factory=list)
    public_attributes: list[PublicTier] = Field(default_factory=list)

    @model_validator(mode="after")
    def coverage(self) -> Self:
        codes = _validate_levels(self.industry_levels, self.floor_rules)
        if set(self.gb_mapping) != codes:
            raise ValueError("国标映射必须完整且仅覆盖当前行业级别")
        order = [("general", "important", "core").index(self.gb_mapping[x.code].gb_level)
                 for x in self.industry_levels]
        if order != sorted(order):
            raise ValueError("国标映射不能随行业级别升高而降低")
        subs = [self.gb_mapping[x.code].gb_sub_level or 0 for x in self.industry_levels
                if self.gb_mapping[x.code].gb_level == "general"]
        if subs != sorted(subs):
            raise ValueError("一般数据细分级次序颠倒")
        if len({t.divisions for t in self.general_templates}) != len(self.general_templates):
            raise ValueError("一般数据细分模板重复")
        if len({p.tier for p in self.public_attributes}) != len(self.public_attributes):
            raise ValueError("公共属性维度的级别重复")
        return self


class SamplePattern(Contract):
    tag: Code
    pattern: Word
    threshold: float = Field(gt=0, le=1)
    checksum: Literal["cn_id_card", "luhn", "uscc"] | None = None


class DetectionClue(Contract):
    cat_code: Code
    field_name_keywords: list[Word] = Field(default_factory=list)
    field_name_regex: list[Word] = Field(default_factory=list)
    exclude_keywords: list[Word] = Field(default_factory=list)
    sample_value_regex: list[SamplePattern] = Field(default_factory=list)
    semantic_guide: str

    @model_validator(mode="after")
    def matchers(self) -> Self:
        if not (self.field_name_keywords or self.field_name_regex or self.sample_value_regex):
            raise ValueError("缺少识别线索，请补充关键词或正则")
        for pattern in self.field_name_regex + [x.pattern for x in self.sample_value_regex]:
            try:
                re.compile(pattern)
            except (re.error, OverflowError, RecursionError) as error:
                raise ValueError("识别正则格式错误") from error
        return self


class ScaleTrigger(Contract):
    condition: Literal["is_pi", "is_sensitive_pi", "specific_group", "is_public_data", "all"]
    unit: Literal["rows", "people"]
    minimum: int = Field(gt=0, le=10**15 - 1)
    description: str
    basis: str


class ImportantClue(Contract):
    clause: Code
    source: Literal["appendix_g", "industry_rule"]
    description: str
    keywords: list[Word]
    cat_codes: list[Code] = Field(default_factory=list)
    level_codes: list[Code] = Field(default_factory=list)
    basis: str

    @model_validator(mode="after")
    def meaningful(self) -> Self:
        if not (self.keywords or self.cat_codes or self.level_codes):
            raise ValueError("重要数据线索缺少触发条件")
        if self.source == "appendix_g" and not re.fullmatch("G-[a-r]", self.clause):
            raise ValueError("附录 G 条款号须为 G-a 至 G-r")
        return self


class EscalationRules(Contract):
    table_aggregation: Literal["max_of_fields"]
    scale_triggers: list[ScaleTrigger]
    derived_rules: dict[Code, str]
    important_data_clues: list[ImportantClue]

    @model_validator(mode="after")
    def appendices(self) -> Self:
        clues = self.important_data_clues
        if len({c.clause for c in clues}) != len(clues):
            raise ValueError("重要数据线索编号重复")
        general = {c.clause for c in clues if c.source == "appendix_g"}
        if general != {f"G-{letter}" for letter in "abcdefghijklmnopqr"}:
            raise ValueError("须完整保留附录 G 的 a 至 r 共 18 项通用线索")
        if set(self.derived_rules) != set(DERIVED_TYPES):
            raise ValueError("须覆盖脱敏、标签、统计和融合四类衍生数据")
        return self


class Control(Contract):
    level: Code
    stage: Stage
    summary: str
    basis: str


class RulePack(Contract):
    meta: Metadata
    taxonomy: list[Category] = Field(min_length=1)
    grading_framework: GradingFramework
    detection_clues: list[DetectionClue]
    escalation_and_important_rules: EscalationRules
    protection_controls: list[Control]

    @model_validator(mode="after")
    def references(self) -> Self:
        codes = {n.code for n in self.taxonomy}
        if len(codes) != len(self.taxonomy):
            raise ValueError("分类编码重复")
        paths = {n.path for n in self.taxonomy}
        if len(paths) != len(codes) or any(p[:i] in paths for p in paths for i in range(1, len(p))):
            raise ValueError("分类路径重复或同时用作末级和父节点")
        levels = set(self.grading_framework.gb_mapping)
        for node in self.taxonomy:
            if node.default_industry_level not in levels:
                raise ValueError(f"分类 {node.code} 的默认级别不存在")
        bound = {clue.cat_code for clue in self.detection_clues}
        if bound != codes or len(bound) != len(self.detection_clues):
            raise ValueError("每个末级编码应恰好对应一组识别线索，请检查缺失、重复或悬空编码")
        for clue in self.escalation_and_important_rules.important_data_clues:
            if set(clue.cat_codes) - codes or set(clue.level_codes) - levels:
                raise ValueError(f"重要数据线索 {clue.clause} 引用不存在的分类或级别")
        expected = {(code, stage) for code in levels for stage in STAGES}
        actual = {(c.level, c.stage) for c in self.protection_controls}
        if expected != actual or len(expected) != len(self.protection_controls):
            raise ValueError("保护措施须按当前级别覆盖八个处理环节、通用管理和等保，且不能重复")
        check_metadata(self.model_dump())
        return self
