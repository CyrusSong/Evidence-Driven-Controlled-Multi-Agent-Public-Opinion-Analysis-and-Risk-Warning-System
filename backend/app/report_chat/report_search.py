"""Bounded lexical matching for evidence already in a report snapshot."""

import re
from dataclasses import dataclass
from functools import lru_cache

SEARCH_TRANSLATION = {
    **{code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)},
    **{ord(char): '-' for char in '‐‑‒–—−'},
    ord('\u3000'): ' ',
}
TERM_PATTERN = re.compile(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*|[\u4e00-\u9fff]{2,}")
QUESTION_WORDS = re.compile(
    r"请问|请核对|请查找|请摘录|请定位|请找|逐字引用|给我看看|给我|能否|能不能|能帮我|帮我|查找|告诉我|"
    r"在哪一?页|是哪一?页|第几页|在哪里|在何处|是什么|的是|是多少|有多少|什么时候|何时|有哪些|是否|有没有|"
    r"本版(?:的)?|报告[中里内]?|材料[中里内]?|公告[中里内]?|证据[中里内]?|官方|召回|"
    r"关于|涉及|提到|原文|逐字|摘录|引用|片段|显示|查看|查询|应该|可以|如何|以及|怎么|内容|依据|记录|对应|图[里中内]|"
    r"[的了吗呢和与在将把]"
)
ENGLISH_STOP = frozenset(
    "a an the and or in on at to of it this is are for with from that show find does do what when where which how be i me "
    "page pages pdf report evidence notice list lists describe describes mention mentions summary position location official".split()
)
TEMPERATURE_VALUE = re.compile(r"(?<![\d-])[+-]?\d+(?:[.,]\d+)?\s*(?:°\s*[CF]|[℃℉]|摄氏度|华氏度|[CF]\b)", re.IGNORECASE)
TEMPERATURE_QUESTION = re.compile(r"at what temperature|how (?:hot|cold)|(?:温度|temperature).*(?:多少|几度|数值)", re.IGNORECASE)
CONCEPTS = (
    ("退回截止日期", "退回期限", "截止日期", "截止时间", "最后期限", "最晚", "deadline", "cutoff", "cut-off", "due date"),
    ("更换", "换新", "换货", "替换", "replacement", "replace", "exchange"),
    ("维修", "修理", "检修", "repair"),
    ("序列号", "serial number", "serial no", "serials", "serial"),
    ("生产批号", "批次", "批号", "lot number", "lot", "batch"),
    ("火灾", "起火", "着火", "fire hazard", "fire risk", "fire"),
    ("退款", "退费", "refund", "reimbursement"),
    ("关机温度", "断电温度", "停机温度", "shutoff temperature", "shutdown temperature",
     "automatically power off", "automatic power off", "auto shutoff", "thermal cutoff"),
    ("电池鼓包", "外壳鼓包", "壳体隆起", "电池膨胀", "battery swelling", "swollen battery"),
)


@dataclass(frozen=True)
class SearchTerm:
    pattern: re.Pattern[str]
    identifier: bool = False
    ocr_pattern: re.Pattern[str] | None = None
    partial_pattern: re.Pattern[str] | None = None


@dataclass(frozen=True)
class MatchedText:
    score: int = 0
    start: int = 0
    length: int = 0


def search_form(value: str) -> str:
    return value if value.isascii() else value.translate(SEARCH_TRANSLATION)


@lru_cache(maxsize=512)
def _term_pattern(words: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = []
    for word in sorted(words, key=len, reverse=True):
        if word.isascii():
            alternatives.append(rf"(?<![A-Za-z0-9_/-]){re.escape(word)}(?![A-Za-z0-9_/-])")
        else:
            alternatives.append(re.escape(word))
    return re.compile("|".join(alternatives), re.IGNORECASE)


CONCEPT_PATTERNS = tuple(_term_pattern(aliases) for aliases in CONCEPTS)
LOOKUP_VERBS = re.compile(r"\b(?:look\s+up|point\s+me\s+to|pull\s+up)\b", re.IGNORECASE)
RULE_TEXT_QUERY = re.compile(
    r"正式条款|法规正文|生效条款|\b(?:codified|operative)\s+(?:[a-z]+\s+)?"
    r"(?:rule|provision|requirements?)\b|\bfinal\s+rule\s+text\b", re.IGNORECASE,
)
DISCUSSION_QUERY = re.compile(
    r"征求意见|提案讨论|\b(?:proposal\s+discussion|public\s+comments?|preamble)\b", re.IGNORECASE,
)
RULE_TEXT_START = re.compile(
    r"\bfor\s+the\s+reasons\s+(?:discussed|stated|set\s+forth)\s+in\s+the\s+preamble\b"
    r"|\bfor\s+the\s+reasons\s+stated\s+above,?\s+the\s+[A-Z][A-Za-z]+\s+amends\b",
    re.IGNORECASE,
)
RULE_TEXT_END = re.compile(r"\[FR\s+Doc\b|\bBILLING\s+CODE\b", re.IGNORECASE)
RULE_BODY = re.compile(
    r"\b(?:shall|must|means|exempt|manufactured\s+after)\b"
    r"|(?:^|[.!?]\s+)\(?[a-z]\)\s+[^\n]{5,}", re.IGNORECASE,
)
DISCUSSION_BODY = re.compile(
    r"\b(?:comments?|commenters?|propos(?:ed|al)|NPR(?:M)?|preamble|response\s+[0-9]+)\b", re.IGNORECASE,
)
CLAUSE_SEPARATOR = re.compile(r"[;；\n]+|[,，]?\s*(?:以及|并且|此外|同时|另外|和|与)\s*|\band\b", re.IGNORECASE)


@lru_cache(maxsize=256)
def _ocr_pattern(words: tuple[str, ...], identifier: bool) -> re.Pattern[str] | None:
    alternatives = [r"\s*".join(re.escape(part) for part in word.split())
                    for word in words if word.isascii() and len(word) >= 4]
    if not alternatives:
        return None
    body = "(?:" + "|".join(alternatives) + ")"
    if identifier:
        body = (r"(?:(?<![A-Za-z0-9_/-])|(?<=batch)|(?<=model)|(?<=serial)|(?<=lot)|(?<=code))"
                + body + r"(?:(?![A-Za-z0-9_/-])|(?=batch|model|serial|lot|tray|code))")
    return re.compile(body, re.IGNORECASE)


def query_terms(question: str, *, keep_section_words: bool = False) -> list[SearchTerm]:
    remaining = LOOKUP_VERBS.sub(" ", search_form(question))
    if not keep_section_words:
        remaining = DISCUSSION_QUERY.sub(" ", RULE_TEXT_QUERY.sub(" ", remaining))
    terms = []
    for aliases, pattern in zip(CONCEPTS, CONCEPT_PATTERNS, strict=True):
        if pattern.search(remaining):
            terms.append(SearchTerm(pattern, ocr_pattern=_ocr_pattern(aliases, False)))
            remaining = pattern.sub(" ", remaining)
    words = dict.fromkeys(TERM_PATTERN.findall(QUESTION_WORDS.sub(" ", remaining).lower()))
    for word in words:
        if word in ENGLISH_STOP or len(word) < 2:
            continue
        identifier = word.isascii() and any(char.isalpha() for char in word) and any(char.isdigit() for char in word)
        suffix = _term_pattern((word[-6:],)) if len(word) > 6 and not word.isascii() else None
        terms.append(SearchTerm(_term_pattern((word,)), identifier, _ocr_pattern((word,), identifier), suffix))
    return terms[:48]


def regulatory_intent(question: str) -> str | None:
    rule = RULE_TEXT_QUERY.search(question)
    discussion = DISCUSSION_QUERY.search(question)
    if bool(rule) == bool(discussion):
        return None
    return "rule" if rule else "discussion"


def preferred_passages(passages: list[dict], intent: str | None) -> set[str]:
    """Favor a document's text or its discussions when the question asks for that part."""
    if not intent:
        return set()
    native_text = [item for item in passages if item.get("extraction", "pdf_text") == "pdf_text"]
    if not any(RULE_TEXT_START.search(item["text"]) for item in native_text):
        return set()
    preferred = set()
    in_rule = False
    seen_start = False
    for item in native_text:
        text = item["text"]
        if RULE_TEXT_START.search(text):
            in_rule = seen_start = True
        if RULE_TEXT_END.search(text):
            in_rule = False
        if ((intent == "rule" and in_rule and RULE_BODY.search(text))
                or (intent == "discussion" and not seen_start and DISCUSSION_BODY.search(text))):
            preferred.add(item["passage_id"])
    return preferred


def explicit_reference(question: str, value: str) -> bool:
    return bool(value and _term_pattern((search_form(value),)).search(search_form(question)))


def question_clauses(question: str) -> list[tuple[str, list[SearchTerm]]]:
    parts = [part.strip(" ，,。?？") for part in CLAUSE_SEPARATOR.split(question)]
    clauses = [(part, query_terms(part)) for part in parts if part]
    return [(part, terms) for part, terms in clauses if terms]


def match_text(
    text: str, terms: list[SearchTerm], source_identifiers: str = "", *,
    from_ocr: bool = False, strict_coverage: bool = False,
) -> MatchedText:
    searchable = search_form(text)
    topical = []
    identifiers = []
    topical_terms = 0
    exact_topics = 0
    for term in terms:
        hit = term.pattern.search(searchable)
        if not hit and from_ocr and term.ocr_pattern:
            hit = term.ocr_pattern.search(searchable)
        if term.identifier:
            if not hit and not term.pattern.search(source_identifiers):
                return MatchedText()
            if hit:
                identifiers.append(hit)
        else:
            topical_terms += 1
            if hit:
                exact_topics += 1
                topical.append(hit)
            elif term.partial_pattern and (partial := term.partial_pattern.search(searchable)):
                topical.append(partial)
    required_topics = (2 * topical_terms + 2) // 3 if strict_coverage else (topical_terms + 1) // 2
    if len(topical) < required_topics:
        return MatchedText()
    anchor = max(topical or identifiers, key=lambda hit: len(hit[0]), default=None)
    score = len(topical) * 5 + exact_topics * 5 + len(identifiers) * 8
    if anchor:
        return MatchedText(score + min(len(anchor[0]), 8), anchor.start(), len(anchor[0]))
    return MatchedText(1 if terms else 0)
