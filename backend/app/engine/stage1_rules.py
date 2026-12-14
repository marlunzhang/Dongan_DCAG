"""Stage 1: deterministic local rule, pinyin abbreviation, regex, and sample-tag screener."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from app.rules.schema import Category, DetectionClue, RulePack


STAGE1_CONFIDENCE_THRESHOLD = 0.85

# Common table/column vendor prefixes stripped when checking exact abbreviations/regexes.
_COMMON_PREFIXES = (
    "f_", "c_", "col_", "fld_", "t_", "tb_", "kh_", "yh_", "usr_", "user_",
    "cust_", "customer_", "emp_", "staff_", "org_", "corp_", "biz_", "sys_",
)

# High-frequency Chinese enterprise pinyin abbreviations -> canonical Chinese/English concepts.
PINYIN_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "sfz": ("身份证", "身份证号", "证件号码"),
    "sfzh": ("身份证", "身份证号", "证件号码"),
    "sfzhm": ("身份证", "身份证号", "证件号码"),
    "zjhm": ("证件号码", "身份证号"),
    "zjh": ("证件号码", "身份证号"),
    "sjh": ("手机号", "手机号码", "联系电话"),
    "sjhm": ("手机号", "手机号码", "联系电话"),
    "lxdh": ("联系电话", "手机号"),
    "yddh": ("手机号码", "联系电话"),
    "dh": ("联系电话",),
    "xm": ("姓名", "个人姓名"),
    "khxm": ("客户姓名", "姓名"),
    "zsxm": ("真实姓名", "姓名"),
    "yhxm": ("姓名", "客户姓名"),
    "jtdz": ("家庭地址", "居住地址", "住址"),
    "txdz": ("通讯地址", "居住地址", "住址"),
    "zzdz": ("居住地址", "住址"),
    "lxdz": ("通讯地址", "住址"),
    "dz": ("住址", "居住地址"),
    "yhkh": ("银行卡号", "银行账号"),
    "yhzh": ("银行账号", "银行卡号"),
    "dlmm": ("登录密码", "口令"),
    "kl": ("口令", "登录密码"),
    "zfmm": ("登录密码", "口令"),
    "mima": ("登录密码", "口令"),
    "rltz": ("人脸特征",),
    "rl": ("人脸特征",),
    "zhiwen": ("指纹",),
    "tz_zw": ("指纹",),
    "blh": ("病历", "就诊记录"),
    "jzjl": ("就诊记录", "病历"),
    "yizhu": ("医嘱",),
    "xzgj": ("行踪轨迹", "行程轨迹"),
    "dwgj": ("行踪轨迹", "连续定位"),
    "jdwd": ("连续定位", "行踪轨迹"),
    "tyshxydm": ("统一社会信用代码", "社会信用代码"),
    "shxydm": ("社会信用代码", "统一社会信用代码"),
    "dzyx": ("电子邮箱", "邮箱地址"),
    "yxdz": ("邮箱地址", "电子邮箱"),
    "cph": ("车牌号", "车牌"),
    "cphm": ("车牌号", "车牌"),
    "xtpz": ("系统配置", "配置参数"),
    "yxrz": ("运行日志",),
    "ygda": ("员工档案",),
    "ysje": ("预算信息",),
    "htbh": ("履约条款", "合同"),
}

_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_SPLIT_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff]+")
_TAG_PARSE_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9_]*):(0(?:\.\d+)?|1(?:\.0+)?)$")


@dataclass(frozen=True)
class Stage1Match:
    cat_code: str
    confidence: float
    judge_source: Literal["rule", "sample"]
    rationale: str


@dataclass(frozen=True)
class _CompiledClue:
    category: Category
    clue: DetectionClue
    regexes: tuple[re.Pattern[str], ...]
    keywords_lower: tuple[str, ...]
    excludes_lower: tuple[str, ...]
    sample_thresholds: dict[str, float]


class Stage1RuleEngine:
    """Fast local screener compiled once per RulePack."""

    def __init__(self, rule_pack: RulePack) -> None:
        self.rule_pack = rule_pack
        self.categories = {node.code: node for node in rule_pack.taxonomy}
        self._clues: list[_CompiledClue] = []
        for clue in rule_pack.detection_clues:
            cat = self.categories[clue.cat_code]
            compiled_regexes = tuple(re.compile(p) for p in clue.field_name_regex)
            kw_lower = tuple(k.strip().casefold() for k in clue.field_name_keywords if k.strip())
            ex_lower = tuple(k.strip().casefold() for k in clue.exclude_keywords if k.strip())
            sample_map = {sp.tag.casefold(): float(sp.threshold) for sp in clue.sample_value_regex}
            self._clues.append(
                _CompiledClue(
                    category=cat,
                    clue=clue,
                    regexes=compiled_regexes,
                    keywords_lower=kw_lower,
                    excludes_lower=ex_lower,
                    sample_thresholds=sample_map,
                )
            )

    @staticmethod
    def tokenize_identifier(name: str) -> tuple[list[str], list[str], list[str]]:
        """Return (raw_tokens, stripped_stems, pinyin_expanded_terms)."""
        raw = name.strip()
        if not raw:
            return [], [], []
        decamel = _CAMEL_RE.sub(r"\1_\2", raw)
        tokens = [t.casefold() for t in _SPLIT_RE.split(decamel) if t]
        lower_full = raw.casefold()
        stems = [lower_full]
        for prefix in _COMMON_PREFIXES:
            if lower_full.startswith(prefix) and len(lower_full) > len(prefix) + 1:
                stems.append(lower_full[len(prefix) :])
        if len(tokens) > 1:
            stems.append(tokens[-1])
            stems.append("_".join(tokens[1:]))

        expanded: list[str] = []
        for candidate in dict.fromkeys([*stems, *tokens]):
            for term in PINYIN_EXPANSIONS.get(candidate, ()):
                if term not in expanded:
                    expanded.append(term)
        return tokens, list(dict.fromkeys(stems)), expanded

    @staticmethod
    def parse_sample_tags(tags: list[str] | None) -> dict[str, float]:
        parsed: dict[str, float] = {}
        for item in tags or []:
            m = _TAG_PARSE_RE.fullmatch(str(item).strip())
            if m:
                parsed[m.group(1).casefold()] = float(m.group(2))
        return parsed

    @staticmethod
    def _is_excluded(
        excludes: tuple[str, ...],
        *,
        name_lower: str,
        tokens: set[str],
        comment_lower: str,
    ) -> bool:
        if not excludes:
            return False
        for ex in excludes:
            if ex.isascii():
                if "_" in ex or " " in ex or len(ex) >= 5:
                    if ex in name_lower or ex in comment_lower:
                        return True
                else:
                    # Short ASCII exclude words (e.g. "type", "url") match on token boundary
                    if ex in tokens or ex == name_lower or re.search(rf"(?<![a-z0-9]){re.escape(ex)}(?![a-z0-9])", comment_lower):
                        return True
            else:
                if ex in comment_lower or ex in name_lower:
                    return True
        return False

    def match_field(self, field: Mapping[str, Any]) -> Stage1Match | None:
        """Score a single relational field; return Stage1Match only when confidence >= 0.85."""
        col_name = str(field.get("column_name") or "").strip()
        col_comment = str(field.get("column_comment") or "").strip()
        if not col_name and not col_comment:
            return None

        name_lower = col_name.casefold()
        comment_lower = col_comment.casefold()
        tokens, stems, expanded = self.tokenize_identifier(col_name)
        token_set = set(tokens)
        stem_set = set(stems)
        expanded_lower = [e.casefold() for e in expanded]
        sample_tags = self.parse_sample_tags(field.get("sample_pattern_tags"))

        candidates: list[tuple[float, Literal["rule", "sample"], str, _CompiledClue]] = []

        for entry in self._clues:
            if self._is_excluded(
                entry.excludes_lower,
                name_lower=name_lower,
                tokens=token_set,
                comment_lower=comment_lower,
            ):
                continue

            score = 0.0
            source: Literal["rule", "sample"] = "rule"
            reasons: list[str] = []

            # 1) Sample feature tag hit (highest deterministic priority)
            best_sample: tuple[str, float] | None = None
            for tag, threshold in entry.sample_thresholds.items():
                ratio = sample_tags.get(tag)
                if ratio is not None and ratio >= threshold:
                    if best_sample is None or ratio > best_sample[1]:
                        best_sample = (tag, ratio)
            if best_sample is not None:
                score = 0.92 + min(0.04, (best_sample[1] - 0.85) * 0.25)
                source = "sample"
                reasons.append(f"抽样特征命中 {best_sample[0]}:{best_sample[1]:.2f}")

            # 2) Field-name regex hit (full name or prefix-stripped stem)
            regex_hit = False
            for rx in entry.regexes:
                if any(rx.search(cand) for cand in (col_name, *stems)):
                    regex_hit = True
                    break
            if regex_hit:
                if score > 0:
                    score = min(0.98, score + 0.05)
                else:
                    score = 0.90
                reasons.append(f"字段名命中规则正则（{col_name}）")

            # 3) Keyword match against comment, field tokens, stems, and Pinyin expansions
            kw_hit_comment: str | None = None
            kw_hit_name: str | None = None
            kw_hit_pinyin: str | None = None

            for kw in entry.keywords_lower:
                if not kw:
                    continue
                if comment_lower and len(kw) >= 2 and kw in comment_lower:
                    if kw_hit_comment is None or len(kw) > len(kw_hit_comment):
                        kw_hit_comment = kw
                if kw in stem_set or kw in token_set or kw == name_lower:
                    if kw_hit_name is None or len(kw) > len(kw_hit_name):
                        kw_hit_name = kw
                elif len(kw) >= 4 and kw.isascii() and kw in name_lower:
                    if kw_hit_name is None or len(kw) > len(kw_hit_name):
                        kw_hit_name = kw
                if any(kw == exp or (len(kw) >= 2 and kw in exp) for exp in expanded_lower):
                    if kw_hit_pinyin is None or len(kw) > len(kw_hit_pinyin):
                        kw_hit_pinyin = kw

            if kw_hit_comment:
                if score >= 0.90:
                    score = min(0.98, score + 0.04)
                else:
                    score = max(score, 0.89)
                reasons.append(f"字段注释命中关键词「{kw_hit_comment}」")

            if kw_hit_name:
                if score >= 0.89:
                    score = min(0.98, score + 0.03)
                else:
                    score = max(score, 0.87)
                reasons.append(f"字段名命中关键词「{kw_hit_name}」")
            elif kw_hit_pinyin:
                if score >= 0.89:
                    score = min(0.98, score + 0.03)
                else:
                    score = max(score, 0.86)
                reasons.append(f"拼音缩写归一化命中「{kw_hit_pinyin}」")

            if score > 0:
                basis = entry.category.basis
                rationale = f"{'；'.join(reasons)}。依据：{basis}"
                candidates.append((round(min(score, 0.98), 4), source, rationale, entry))

        if not candidates:
            return None

        candidates.sort(key=lambda c: (-c[0], 0 if c[1] == "sample" else 1, c[3].category.code))
        top_score, top_source, top_rationale, top_entry = candidates[0]

        # If two categories tie closely without sample evidence, defer to Stage 2 LLM table context
        if len(candidates) > 1 and top_source != "sample":
            second_score = candidates[1][0]
            if abs(top_score - second_score) <= 0.025 and top_score < 0.93:
                return None

        if top_score < STAGE1_CONFIDENCE_THRESHOLD:
            return None

        return Stage1Match(
            cat_code=top_entry.category.code,
            confidence=top_score,
            judge_source=top_source,
            rationale=top_rationale,
        )

    def match_fieldless_asset(self, table: Mapping[str, Any]) -> Stage1Match | None:
        """Screen fieldless assets (file / api / derived) using name, desc, and comment."""
        name = str(table.get("table_name") or "").strip()
        desc = str(table.get("asset_desc") or table.get("table_comment") or "").strip()
        combined = f"{name} {desc}".strip()
        if not combined:
            return None

        name_lower = name.casefold()
        desc_lower = desc.casefold()
        combined_lower = combined.casefold()
        tokens, stems, expanded = self.tokenize_identifier(name)
        token_set = set(tokens)
        expanded_lower = [e.casefold() for e in expanded]

        candidates: list[tuple[float, str, _CompiledClue]] = []
        for entry in self._clues:
            if self._is_excluded(
                entry.excludes_lower,
                name_lower=name_lower,
                tokens=token_set,
                comment_lower=desc_lower,
            ):
                continue

            matched_kws: list[str] = []
            for kw in entry.keywords_lower:
                if len(kw) >= 2 and (kw in combined_lower or any(kw in e for e in expanded_lower)):
                    matched_kws.append(kw)
            # Also match exact leaf category label (e.g. "证件号码", "客户合同", "电子邮箱")
            leaf_label = entry.category.path[-1].casefold()
            if len(leaf_label) >= 2 and leaf_label in combined_lower and leaf_label not in matched_kws:
                matched_kws.append(leaf_label)

            if not matched_kws:
                continue

            score = 0.86 if len(matched_kws) == 1 else min(0.94, 0.88 + 0.02 * len(matched_kws))
            rationale = f"资产名称/描述命中关键词「{'、'.join(matched_kws[:4])}」。依据：{entry.category.basis}"
            candidates.append((round(score, 4), rationale, entry))

        if not candidates:
            return None
        candidates.sort(key=lambda c: (-c[0], c[2].category.code))
        top_score, top_rationale, top_entry = candidates[0]
        if len(candidates) > 1 and abs(top_score - candidates[1][0]) <= 0.02 and top_score < 0.90:
            return None
        if top_score < STAGE1_CONFIDENCE_THRESHOLD:
            return None
        return Stage1Match(
            cat_code=top_entry.category.code,
            confidence=top_score,
            judge_source="rule",
            rationale=top_rationale,
        )
