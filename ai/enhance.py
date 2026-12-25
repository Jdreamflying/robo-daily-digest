import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from math import log1p
from urllib.parse import urlsplit

import requests

from ai.checks import problems
from ai.materials import abstract_only, combine, gather_all, writable
from digest_common import DATA, RAW, ROOT, config, date_parser, load_env, read_json, read_jsonl, recent_items, write_json
from daily_arxiv.fetch_arxiv import published_ids, unversioned
from feed_utils import matches_keyword, normalized_words

PROMPTS = ROOT / "ai" / "prompts"
ALIASES = {
    "VLA": ("vision language action", "vision-language-action", "VLAs"),
    "Embodied AI": ("embodied intelligence", "physical AI"),
    "Manipulation": ("grasping", "bimanual", "dexterous", "manipulator"),
    "Whole-Body Control": ("whole-body controller", "whole body control"),
    "Sim-to-Real": ("simulation to real", "sim to real"),
    "Humanoid": ("humanoids",),
    "机器人": ("robot", "robots", "robotics"), "灵巧手": ("dexterous hand", "dexterous hands"),
    "世界模型": ("world model", "world models"), "Isaac": ("isaaclab", "isaac sim"),
    "Robot Learning": ("robot learning", "robotic learning"),
}
LABELS = {
    "Humanoid": "人形机器人", "Humanoids": "人形机器人", "VLA": "VLA", "VLAs": "VLA",
    "Embodied AI": "具身智能", "Manipulation": "机器人操作", "Whole-Body Control": "全身控制",
    "Sim-to-Real": "仿真到现实", "Artificial Intelligence": "人工智能", "Investments": "投融资",
    "Financial": "投融资", "Logistics": "物流自动化", "Manufacturing": "智能制造",
    "Mobile Robots": "移动机器人", "Autonomous Vehicles": "自动驾驶", "Industrial Robots": "工业机器人",
    "Robotics": "机器人研究", "robotics": "机器人研究", "AI": "人工智能",
    "Robot": "机器人", "Robots": "机器人", "Robot Learning": "机器人学习",
    "Embodied Intelligence": "具身智能", "Vision-Language-Action": "VLA", "World Model": "世界模型",
}
LABELS_EN = {
    "人形机器人": "Humanoid", "具身智能": "Embodied AI", "机器人操作": "Manipulation",
    "全身控制": "Whole-body control", "仿真到现实": "Sim-to-real", "人工智能": "AI",
    "投融资": "Funding", "机器人研究": "Robotics", "移动机器人": "Mobile robots",
    "机器人": "Robot", "机器人学习": "Robot learning", "灵巧手": "Dexterous hands",
    "世界模型": "World models", "物流自动化": "Logistics automation", "智能制造": "Manufacturing",
    "自动驾驶": "Autonomous vehicles", "工业机器人": "Industrial robots", "机器人产业": "Robotics industry",
    "行业资讯": "Industry news", "RSS 摘要": "RSS summary", "论文摘要": "Paper abstract",
}
LABELS = {key.casefold(): value for key, value in LABELS.items()}


def keyword_hits(text, keywords):
    normalized = normalized_words(text)
    return [key for key in keywords if any(
        matches_keyword(normalized, term)
        for term in (key, *ALIASES.get(key, ()))
    )]


def entry_topics(row, keywords, title_only=False):
    text = row["title"] if title_only else " ".join([row["title"], row["summary"], *row["tags"]])
    return localized_tags(keyword_hits(text, keywords))


FIRST_HAND_SOURCES = {"official", "release"}
NEWS_SOFT_TITLE = re.compile(
    r"\b(?:press release|sponsored|advertorial|opinion|commentary|job openings?|hiring|"
    r"hobby project|personal project|toy robot|WLED|LED strips?|pre[- ]orders?|concept robot|"
    r"plans? to (?:ship|launch|deliver)|could (?:ship|launch)|what.s next)\b|"
    r"^how to\b|\bbeginner.s guide\b|软文|招聘|概念机|预计交付",
    re.I,
)
FUTURE_DELIVERY = re.compile(
    r"\b(?:expected|scheduled|planned|aims?)\s+to\s+(?:ship|launch|deliver)\b|"
    r"\b(?:ship(?:ping|s)?|deliver(?:y|ies)?|available)\s+(?:in|by|from)\s+"
    r"(?:[\w-]+\s+){0,6}20\d{2}\b",
    re.I,
)
FUNDING = re.compile(
    r"(?:\b(?:raises|raised|secures|secured|closes|closed)\s+(?:[\w-]+\s+){0,4}|(?:完成|获得?)融资\s*)"
    r"[$€£]\s*(\d[\d,]*(?:\.\d+)?)\s*(billion|million|[bm])\b",
    re.I,
)
NEWS_MILESTONE = re.compile(
    r"\b(?:deployed|roll(?:ed|s) out|(?:began|begun|started) rolling out|mass production|production line|(?:beg(?:an|ins?|un)|start(?:ed|s)) shipping|"
    r"acquir(?:es|ed|ing)|acquisition|closed (?:the |a )?deal|(?:completed|ran|passed) real[- ]world (?:trials?|tests?))\b|"
    r"已部署|投入使用|启动量产|开始交付|完成收购",
    re.I,
)
NEWS_PROGRESS = re.compile(
    r"\b(?:releas(?:es?|ed)|launch(?:es|ed)|available now|open[- ]sourc(?:es?|ed)|"
    r"announc(?:es?|ed)|introduc(?:es?|ed)|present(?:s|ed)|published|"
    r"demonstrat(?:es?|ed)|benchmarks?|datasets?|validated|(?:built|developed) a prototype|"
    r"flies without|tested on|robot trials?|(?:crash(?:es|ed)|damages?|struck) (?:into |a |an )?|"
    r"can now|adds? support for)\b|发布|开源|数据集|基准测试|真机|实测|验证",
    re.I,
)
RESEARCH_PROGRESS = re.compile(
    r"\b(?:developed|demonstrated|tested|designed|built)\b.{0,85}"
    r"\b(?:robots?|exosuits?|exoskeletons?|prototypes?|systems?|devices?)\b|"
    r"\b(?:robots?|exosuits?|exoskeletons?|prototypes?)\s+"
    r"(?:was |were )?(?:developed|demonstrated|tested|designed|built)\b|"
    r"\b(?:published|posted)\b.{0,55}\b(?:paper|study|results)\b",
    re.I,
)
RESEARCH_PROJECT = re.compile(r"^[\w.-]+:\s+.{0,120}\b(?:real[- ]world|tracking|simulation|manipulation|locomotion)\b", re.I)
INDUSTRY_DEVELOPMENT = re.compile(
    r"\b(?:investment|financing|funding|capex|chip supply|compute capacity|data cent(?:er|re)s?|"
    r"export controls?|export restrictions?|licen[cs]ing rules?|blacklist|production contract|deployment|"
    r"AI chips?|AI accelerators?|GPUs?|AI models?|AI agents?)\b"
    r".{0,100}\b(?:signed|approved|adopted|banned|blocked|restricted|won|secures?|secured|"
    r"reinstated|invested|invests?|shipped|deploys?|deployed|sold|sells?|went live|entered production)\b"
    r"|\b(?:signed|secured|approved|adopted|banned|blocked|reinstated|restricted|invested|invests?|"
    r"shipped|deploys?|deployed|sells?|sold|closed|closes?)\b.{0,100}\b"
    r"(?:funding|financing|investment|AI chips?|AI accelerators?|GPUs?|data cent(?:er|re)s?|export controls?|"
    r"export restrictions?|licen[cs]ing rules?|AI agents?|AI models?|compute capacity|production contract)\b",
    re.I,
)


PROMOTION = re.compile(
    r"\b(?:press release|sponsored|advertorial|job openings?|hiring|WLED|LED strips?)\b|软文|招聘", re.I,
)


def weak_news(row):
    return bool(
        NEWS_SOFT_TITLE.search(row["title"])
        or (
            FUTURE_DELIVERY.search(f"{row['title']} {row['summary']}")
            and not NEWS_MILESTONE.search(row["title"])
        )
    )


def news_rule_score(row, keywords, source_type):
    if weak_news(row):
        return 1
    if source_type == "release":
        return 4
    text = f"{row['title']} {row['summary']}"
    amount = FUNDING.search(text)
    if amount:
        millions = float(amount[1].replace(",", "")) * (1000 if amount[2].lower().startswith("b") else 1)
        if millions >= 20:
            return 5 if source_type == "official" else 4
    if NEWS_MILESTONE.search(text):
        return 5 if source_type == "official" else 3
    if source_type in FIRST_HAND_SOURCES | {"specialist_media"} and INDUSTRY_DEVELOPMENT.search(text):
        return 3
    if source_type == "official" and (
        NEWS_PROGRESS.search(text) or (row.get("category") == "robotics" and RESEARCH_PROJECT.search(row["title"]))
    ):
        return 4
    if source_type in {"community", "specialist_media"} and (
        NEWS_PROGRESS.search(text) or RESEARCH_PROGRESS.search(text)
    ):
        return 3
    if row.get("category") == "ai_frontier" and source_type == "official":
        return 3
    if row.get("discussion_url") and NEWS_PROGRESS.search(text) and engagement_weight(row.get("engagement", {})) >= 0.3:
        return 3
    return 2 if entry_topics(row, keywords) else 1


def rule_score(row, kind, keywords, source_type=""):
    """Offline stand-in for the model filter, on the same 1-10 scale."""
    if kind == "news":
        return 2 * news_rule_score(row, keywords, source_type)
    generic = {"机器人", "机器人研究"}
    title_hits = set(entry_topics(row, keywords, title_only=True)) - generic
    all_hits = set(entry_topics(row, keywords)) - generic
    weight = len(all_hits) + len(title_hits)
    return 2 * min(5, 2 + (weight + 1) // 2)


LATEX_WRAPPER = re.compile(r"\\(?:text|textnormal|textbf|textit|mathrm|mathbf|mathit|mathcal|emph|operatorname)\s*\{([^{}]*)\}")
LATEX_MATH = re.compile(
    r"\\\((.*?)\\\)|\\\[(.*?)\\\]|(?<!\\)\$\$(.+?)(?<!\\)\$\$"
    r"|(?<![\\$])\$(?![\s$])([^$\r\n]+?)(?<![\s\\])\$(?![\w$])",
    re.S,
)
LATEX_SYMBOLS = dict(zip(
    "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega".split(),
    "αβγδεζηθικλμνξοπρστυφχψω",
))
LATEX_SYMBOLS.update({name.title(): symbol.upper() for name, symbol in LATEX_SYMBOLS.items()})
LATEX_SYMBOLS.update({
    "varepsilon": "ϵ", "vartheta": "ϑ", "varphi": "ϕ", "varrho": "ϱ", "varsigma": "ς",
    "times": "×", "cdot": "·", "pm": "±", "leq": "≤", "geq": "≥", "infty": "∞",
})
SUBSCRIPT_DIGITS = str.maketrans("0123456789+-", "₀₁₂₃₄₅₆₇₈₉₊₋")
NUMERIC_SCRIPT = r"(?:\{([+-]?\d+(?:\.\d+)?)\}|([+-]?\d+(?:\.\d+)?)(?!\w|\.\d))"
MATH_SUBSCRIPT = re.compile(r"(?<=[\w)])\\?_" + NUMERIC_SCRIPT)
GREEK_SUBSCRIPT = re.compile(r"(?<=[\u0370-\u03ff])\\?_" + NUMERIC_SCRIPT)
LATEX_SUBSCRIPT_SYMBOL = re.compile(r"\\([A-Za-z]+)(?=\\?_[{\d+-])")


def numeric_subscript(match):
    return (match[1] or match[2]).translate(SUBSCRIPT_DIGITS)


def clean_text(text):
    value = str(text or "")
    while LATEX_WRAPPER.search(value):
        value = LATEX_WRAPPER.sub(r"\1", value)

    def render_math(match):
        math = next(group for group in match.groups() if group is not None)
        if match.group(4) is not None and re.match(r"\s*\d[\d,.]*\s?(?:[KMBT]\b|[A-Za-z]{2,}\b)", math, re.I):
            return match[0]
        math = re.sub(r"\\([A-Za-z]+)", lambda command: LATEX_SYMBOLS.get(command[1], command[0]), math)
        math = MATH_SUBSCRIPT.sub(numeric_subscript, math)
        return re.sub(r"([_^])\{([^{}]*)\}", r"\1\2", math)

    value = LATEX_MATH.sub(render_math, value)
    value = LATEX_SUBSCRIPT_SYMBOL.sub(lambda command: LATEX_SYMBOLS.get(command[1], command[0]), value)
    value = GREEK_SUBSCRIPT.sub(numeric_subscript, value)
    value = re.sub(r"\\([$%&_#])", r"\1", value)
    return re.sub(r"\s+", " ", value).strip()


def shorten(text, limit):
    text = clean_text(text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    before, sep, _ = cut.rpartition(" ")
    return (before if sep and len(before) >= limit - 12 else cut) + "…"


def split_sentences(text):
    return [part.strip() for part in re.split(r"(?<=[.!?。！？])\s+", clean_text(text)) if part.strip()]


def paper_sections(summary):
    sentences = split_sentences(summary)
    joined = " ".join(sentences[:4])
    background = sentences[0] if sentences else "The paper states the robotics problem and its practical motivation."
    method = next((sentence for sentence in sentences if re.search(
        r"\b(we propose|we introduce|we present|we develop|we design)\b|提出|引入", sentence, re.I
    )), joined or "See the paper for details of the approach.")
    results = [sentence for sentence in sentences if re.search(
        r"\b(outperform\w*|achiev\w*|improv\w*|success rate|percentage points)\b|\d\s*%|提升|成功率", sentence, re.I
    )]
    conclusion = " ".join(results[-2:]) or (sentences[-1] if sentences else "See the paper for the reported results.")
    return {
        "background": shorten(background, 420),
        "conclusion": shorten(conclusion, 520),
        "method": shorten(method, 520),
        "takeaways": "Check the evaluation setup, baselines, and deployment conditions before transferring the method.",
    }


def localized_tags(tags, english=False):
    values = []
    for tag in tags:
        value = LABELS.get(tag.casefold(), tag)
        if english:
            value = LABELS_EN.get(value, value)
        if not any(value.casefold() == previous.casefold() for previous in values):
            values.append(value)
    return values


def rule_editor(row, kind, keywords):
    hits = keyword_hits(f"{row['title']} {row['summary']}", keywords)
    fallback = ["机器人研究", "论文摘要", "arXiv"] if kind == "papers" else ["机器人产业", "行业资讯", "RSS 摘要"]
    source_tags = [tag for tag in row["tags"] if tag not in {"News", "Featured", "Markets / Industries"} and " / " not in tag]
    topics = localized_tags(hits)
    specific = [topic for topic in topics if topic not in {"机器人", "机器人研究"}]
    terms = [*specific, *source_tags, *topics, *fallback, "研究进展"]
    tags = localized_tags(terms)[:3]
    en_tags = localized_tags(terms, True)[:3]
    title = clean_text(row["title"]) or row["title"]
    summary = shorten(row["summary"] or row["title"], 480)
    lede = shorten(row["title"].split(": ", 1)[0], 46)
    if kind == "papers":
        sections = paper_sections(row["summary"])
        zh_sections = {
            "background": f"摘要给出的研究背景。{sections['background']}",
            "conclusion": f"以下为摘要摘录，实验指标与比较条件以原论文为准。{sections['conclusion']}",
            "method": f"摘要中的方法描述。{sections['method']}",
            "takeaways": "可结合原文核对实验设定、对照基线和部署条件，判断方法能否迁移到其他平台。",
        }
        zh = {"title": title, "summary": summary, "sections": zh_sections, "tags": tags, "lede": lede}
        en = {"title": title, "summary": clean_text(row["summary"]) or title,
              "sections": sections, "tags": en_tags, "lede": lede}
        return {**zh, "i18n": {"zh": zh, "en": en}}
    followup = f"后续可关注「{tags[0]}」相关的实施范围和验证依据。"
    zh = {"title": title, "summary": summary, "analysis": [summary, followup], "tags": tags, "lede": lede}
    en = {"title": title, "summary": summary,
          "analysis": [summary, "Check the scope and supporting evidence in the source."],
          "tags": en_tags, "lede": lede}
    return {**zh, "i18n": {"zh": zh, "en": en}}


def valid_score(value):
    return type(value) is int and 1 <= value <= 10


def paper_assessment(value):
    if not isinstance(value, dict) or not valid_score(value.get("score")):
        return None
    hook = value.get("hook")
    return {"score": value["score"], "hook": hook.strip()[:120] if isinstance(hook, str) else ""}


def news_assessment(value):
    assessment = paper_assessment(value)
    if assessment is None:
        return None
    status = value.get("history_status")
    if status not in ("new", "duplicate", "update"):
        return None
    category = value.get("category")
    if category not in ("robotics", "ai_frontier"):
        return None
    progress = value.get("new_progress")
    if status == "update" and (not isinstance(progress, str) or not progress.strip()):
        return None
    return {
        **assessment, "history_status": status, "category": category,
        "new_progress": progress.strip()[:350] if status == "update" else "",
    }


ASSESS = {"news": news_assessment, "papers": paper_assessment}


def filter_result(result, ids, kind="papers"):
    scores = {}
    for item in result.get("scores", []):
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] in ids:
            assessment = ASSESS[kind](item)
            if assessment is not None:
                scores[item["id"]] = assessment
    if not scores:
        raise ValueError("no valid scores")
    return scores


def ranking_result(result, ids):
    """Read the ranking top down; every story ends up in exactly one place."""
    listed = {}
    for item in result.get("ranking", []) if isinstance(result, dict) else []:
        if isinstance(item, dict) and item.get("id") in ids and item["id"] not in listed:
            why, merge = item.get("why"), item.get("merge")
            listed[item["id"]] = (
                why.strip()[:120] if isinstance(why, str) else "",
                [other for other in merge if other in ids and other != item["id"]] if isinstance(merge, list) else [],
            )
    ranking, home = {}, {}
    for identifier, (why, merge) in listed.items():
        # Already folded into a higher story, or says it repeats one: its reports go there.
        host = home.get(identifier) or next((home[other] for other in merge if other in home), None)
        if not host:
            host = identifier
            ranking[host] = {"why": why, "merge": []}
        for other in (identifier, *merge):
            if other not in home:
                home[other] = host
                if other != host:
                    ranking[host]["merge"].append(other)
    if not ranking:
        raise ValueError("no valid ranking")
    return ranking


HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
TECH_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,29}(?: [A-Za-z0-9][A-Za-z0-9._+-]{0,29})?")
NOTE_LABEL = re.compile(r"^(?:要打的折扣|折扣|争论|讨论|caveat|debate|discussion)\s*[：:]\s*", re.I)


def space_mixed(text):
    """Put a thin gap between Chinese and Latin words or figures, consistently."""
    text = re.sub(r"(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9%])(?=[\u4e00-\u9fff])", " ", text)
    return text


def check_language(text, lang, field):
    han = sum("\u4e00" <= char <= "\u9fff" for char in text)
    if lang == "en":
        if HAN.search(text) or not re.search(r"[A-Za-z]", text):
            raise ValueError(f"English {field} contains untranslated text or lacks English")
    elif field == "tags" and TECH_TAG.fullmatch(text):
        return
    elif field in {"title", "lede"}:
        # A short Chinese phrase can legitimately be surrounded by long model names.
        minimum = 3 if field == "title" else 2
        model_name = re.search(r"[A-Za-z]-?\d|\d[A-Za-z]", text)
        if han < minimum and not (field == "title" and han == 2 and model_name):
            raise ValueError(f"Chinese {field} is missing sufficient Chinese text")
        if re.search(r"\b(?:[A-Za-z]+\s+){5}[A-Za-z]+\b", text):
            raise ValueError(f"Chinese {field} contains an untranslated English phrase")
    else:
        minimum = 4 if field == "summary" else 1
        letters = sum(char.isalpha() for char in text)
        if han < minimum or han / letters < 0.35:
            raise ValueError(f"Chinese {field} is missing sufficient Chinese text")


def valid_locale(value, kind, lang):
    required = ("title", "summary", "lede")
    if not isinstance(value, dict) or any(not isinstance(value.get(key), str) or not value[key].strip() for key in required):
        raise ValueError("invalid locale fields")
    tags = value.get("tags")
    if not isinstance(tags, list) or len(tags) != 3 or any(not isinstance(tag, str) or not tag.strip() for tag in tags):
        raise ValueError("expected three locale tags")
    tags = [tag.strip() for tag in tags]
    if len({tag.casefold() for tag in tags}) != 3:
        raise ValueError("expected distinct locale tags")
    clean = {key: value[key].strip() for key in required}
    clean["tags"] = tags
    language_fields = [(key, clean[key]) for key in required] + [("tags", tag) for tag in tags]
    if kind == "papers" and "sections" in value:
        sections = value["sections"]
        keys = ("background", "conclusion", "method", "takeaways")
        if not isinstance(sections, dict) or any(not isinstance(sections.get(key), str) or not sections[key].strip()
                                                   for key in keys):
            raise ValueError("invalid paper sections")
        clean["sections"] = {key: sections[key].strip() for key in keys}
        language_fields.extend(clean["sections"].items())
    else:
        analysis = value.get("analysis")
        if not isinstance(analysis, list) or not 1 <= len(analysis) <= 5 or any(
            not isinstance(part, str) or not part.strip() for part in analysis
        ):
            raise ValueError("invalid analysis")
        clean["analysis"] = [part.strip() for part in analysis]
        language_fields.extend(("analysis", part) for part in clean["analysis"])
        for key in ("debate", "caveat"):
            note = value.get(key) or ""
            if not isinstance(note, str):
                raise ValueError(f"invalid {key}")
            if note.strip():
                clean[key] = note.strip()
                language_fields.append((key, clean[key]))
    for field, content in language_fields:
        check_language(content, lang, field)
    for key in ("debate", "caveat"):
        # The page prints its own heading above these notes.
        if clean.get(key):
            clean[key] = NOTE_LABEL.sub("", clean[key])
    if lang == "zh":
        for key in ("title", "summary", "lede", "debate", "caveat"):
            if key in clean:
                clean[key] = space_mixed(clean[key])
        if "analysis" in clean:
            clean["analysis"] = [space_mixed(part) for part in clean["analysis"]]
    return clean


def editor_result(result, kind):
    if not isinstance(result, dict):
        raise ValueError("expected an object")
    locales = result.get("i18n")
    if not isinstance(locales, dict):
        raise ValueError("missing i18n")
    zh = valid_locale(locales.get("zh"), kind, "zh")
    en = valid_locale(locales.get("en"), kind, "en")
    selected = zh.copy()
    selected["i18n"] = {"zh": zh, "en": en}
    return selected


def brief_result(result, ids):
    """Validate one-line items independently so a bad one does not sink the batch."""
    briefs = {}
    for item in result.get("items", []) if isinstance(result, dict) else []:
        if not isinstance(item, dict) or item.get("id") not in ids or item["id"] in briefs:
            continue
        locales = {}
        for lang in ("zh", "en"):
            locale = item.get(lang)
            if isinstance(locale, dict) and isinstance(locale.get("summary"), str):
                locales[lang] = {**locale, "lede": locale["summary"], "analysis": [locale["summary"]]}
        try:
            briefs[item["id"]] = editor_result({"i18n": locales}, "news")
        except ValueError as exc:
            print(f"Dropped brief {item['id']}: {exc}", file=sys.stderr)
    if not briefs:
        raise ValueError("no valid briefs")
    return briefs


THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.I | re.S)


def extract_json_object(content):
    text = THINK_BLOCK.sub("", content)
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            result, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        return result
    raise ValueError("no complete JSON object in model reply")


class AccountError(RuntimeError):
    """The key is rejected or the balance is used up; no later call can succeed."""


class EditorAPI:
    def __init__(self, writing=None):
        writing = writing or {}
        self.base = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.filter_model = os.getenv("FILTER_MODEL") or "gpt-4o-mini"
        self.editor_model = os.getenv("EDITOR_MODEL") or "gpt-4o-mini"
        self.editor_max_tokens = int(os.getenv("EDITOR_MAX_TOKENS") or "3072")
        if self.editor_max_tokens <= 0:
            raise ValueError("EDITOR_MAX_TOKENS must be positive")
        self.delay = max(0, float(os.getenv("API_DELAY_SECONDS") or "1"))
        self.json_mode = os.getenv("OPENAI_JSON_MODE", "").casefold() in {"1", "true", "yes", "on"}
        self.deepseek = (urlsplit(self.base).hostname or "").endswith("deepseek.com")
        self.efforts = {stage: writing.get(f"{stage}_effort") for stage in ("filter", "chief", "editor", "proof", "brief")}
        self.parallel = max(1, int(writing.get("parallel", 1)))
        self.usage = Counter()
        self.stage_output = Counter()
        self.lock = threading.Lock()
        self.next_call = 0.0
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {os.environ['OPENAI_API_KEY'].strip()}"

    def wait_turn(self):
        """Space request starts by the configured delay, across worker threads."""
        with self.lock:
            now = time.monotonic()
            start = max(now, self.next_call)
            self.next_call = start + self.delay
        time.sleep(start - now)

    def request_body(self, model, prompt, payload, max_tokens, effort):
        request = {"model": model, "temperature": 0.2, "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]}
        if self.json_mode:
            request["response_format"] = {"type": "json_object"}
        if self.deepseek:
            # DeepSeek thinks by default and counts its reasoning against max_tokens.
            request["thinking"] = {"type": "enabled" if effort else "disabled"}
            if effort:
                request["reasoning_effort"] = effort
                max_tokens = max(max_tokens or 0, 24000)
        if max_tokens is not None:
            request["max_tokens"] = max_tokens
        return request

    def record_usage(self, usage, stage="other"):
        if not isinstance(usage, dict):
            return
        with self.lock:
            self.usage["calls"] += 1
            if type(usage.get("completion_tokens")) is int:
                self.stage_output[stage] += usage["completion_tokens"]
            for key in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens"):
                if type(usage.get(key)) is int:
                    self.usage[key] += usage[key]

    def ask(self, model, prompt, payload, validate, label, *, max_tokens=None, stage=None):
        error = "unknown error"
        attempt = 0
        effort = self.efforts.get(stage)
        while attempt < 3:
            self.wait_turn()
            retry_delay = 2 ** attempt
            request = self.request_body(model, prompt, payload, max_tokens, effort)
            try:
                response = self.session.post(
                    f"{self.base}/chat/completions", json=request, timeout=(10, 300 if effort else 90),
                )
                response.raise_for_status()
                reply = response.json()
                self.record_usage(reply.get("usage"), stage)
                content = reply["choices"][0]["message"]["content"]
                return validate(extract_json_object(content))
            except requests.HTTPError as exc:
                status = exc.response.status_code
                error = f"HTTP {status}"
                if status in {401, 402}:
                    reason = "the API key was rejected" if status == 401 else "the account balance is used up"
                    raise AccountError(f"Stopped at {label}: {reason} (HTTP {status}). No edition was written.") from exc
                if status == 400 and "response_format" in request:
                    self.json_mode = False
                    print("Model endpoint returned HTTP 400 with JSON mode; retrying without response_format.", file=sys.stderr)
                    continue
                if status not in {408, 429} and status < 500:
                    break
                retry_after = exc.response.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    retry_delay = max(retry_delay, int(retry_after))
            except ValueError as exc:
                error = str(exc) or type(exc).__name__
            except (requests.RequestException, KeyError, IndexError, TypeError, AttributeError) as exc:
                error = type(exc).__name__
            attempt += 1
            if attempt < 3:
                time.sleep(retry_delay)
        print(f"Skipped {label}: {error}", file=sys.stderr)
        return None

    def cache_path(self, stage, model, prompt, payload):
        encoded = json.dumps([self.base, model, prompt, payload], ensure_ascii=False, sort_keys=True)
        return DATA / "cache" / stage / (hashlib.sha256(encoded.encode()).hexdigest() + ".json")


def safe_cache_read(path, validator):
    try:
        return validator(read_json(path))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def article_payload(row):
    return {key: row.get(key, "") for key in ("id", "title", "summary", "tags", "published")}


def byline(row):
    """Who did it: the first and senior authors plus the lab, when known."""
    authors = row.get("authors") or []
    shown = authors if len(authors) <= 7 else [*authors[:4], "…", *authors[-2:]]
    return {key: value for key, value in (("authors", shown), ("org", row.get("org", ""))) if value}


def pooled(api, function, values):
    with ThreadPoolExecutor(max_workers=api.parallel) as pool:
        return list(pool.map(function, values))


def model_scores(api, rows, kind, keywords, batch_size, source_types=None, *, history=()):
    prompt = (PROMPTS / "filter.txt").read_text(encoding="utf-8")
    scores, pending = {}, []
    for row in rows:
        article = {**article_payload(row), **byline(row)}
        if kind == "news":
            article["summary"] = shorten(row["summary"], 900)
            article.update(
                source=row["source"], url=row["url"],
                source_type=(source_types or {}).get(row["source"], ""),
                category=row.get("category", "robotics"),
            )
        for field in ("attention", "engagement"):
            if row.get(field):
                article[field] = row[field]
        cache_input = [kind, keywords, article]
        if kind == "news":
            cache_input.append(history)
        path = api.cache_path("filter", api.filter_model, prompt, cache_input)
        score = safe_cache_read(path, ASSESS[kind]) if path.is_file() else None
        if score is not None:
            scores[row["id"]] = score
        else:
            pending.append((article, path))

    def ask_for_scores(articles, label):
        ids = {article["id"] for article in articles}
        # The shared prefix goes first so providers with prompt caching can reuse it.
        payload = {"kind": kind, "keywords": keywords}
        if kind == "news":
            payload["recent_coverage"] = history
        payload["items"] = articles
        return api.ask(
            api.filter_model, prompt, payload, lambda result: filter_result(result, ids, kind), label,
            stage="filter",
        ) or {}

    def score_batch(start):
        batch = pending[start:start + batch_size]
        result = ask_for_scores([article for article, _ in batch], f"{kind} batch {start // batch_size + 1}")
        found = {}
        for article, path in batch:
            identifier = article["id"]
            score = result.get(identifier)
            if score is None and len(batch) > 1:
                score = ask_for_scores([article], f"{kind} filter {identifier}").get(identifier)
            if score is not None:
                write_json(path, score)
                found[identifier] = score
        return found

    for found in pooled(api, score_batch, range(0, len(pending), batch_size)):
        scores.update(found)
    return scores


def chief_ranking(api, rows, kind, limit, materials):
    """Compare the shortlist side by side; batch scores alone are not comparable across batches."""
    prompt = (PROMPTS / "chief.txt").read_text(encoding="utf-8")
    items = []
    for row in rows:
        material = materials.get(row["id"], {})
        item = {
            "id": row["id"], "title": row["title"], **byline(row), "published": row.get("published", ""),
            "score": row["score"], "hook": row.get("hook", ""),
            "excerpt": shorten(material.get("text") or row["summary"], 1100),
        }
        if kind == "news":
            item.update(source=origin(row), category=row.get("category", "robotics"))
        for field in ("attention", "engagement"):
            if row.get(field):
                item[field] = row[field]
        if material.get("discussion"):
            item["discussion"] = shorten(material["discussion"]["text"], 700)
        items.append(item)
    ids = {row["id"] for row in rows}
    return api.ask(
        api.editor_model, prompt, {"kind": kind, "limit": limit, "items": items},
        lambda result: ranking_result(result, ids), f"{kind} ranking",
        max_tokens=api.editor_max_tokens, stage="chief",
    )


def origin(row):
    """Name the publisher of a link, not the aggregator that surfaced it."""
    host = (urlsplit(row["url"]).hostname or "").removeprefix("www.")
    if row.get("source") == "Hacker News" and host and host != "news.ycombinator.com":
        return host
    return row["source"]


def writing_payload(row, kind, material):
    payload = {
        "id": row["id"], "title": row["title"], **byline(row), "published": row.get("published", ""),
        "tags": row.get("tags", []), "hook": row.get("hook", ""),
    }
    if kind == "news":
        payload["source"] = origin(row)
        if row.get("new_progress"):
            payload["new_progress"] = row["new_progress"]
    if material["basis"] == "full_text" and row.get("summary"):
        payload["summary"] = shorten(row["summary"], 1800)
    payload["text"] = material["text"]
    if material["discussion"]:
        payload["discussion"] = {key: material["discussion"][key] for key in ("site", "points", "comments", "text")}
    return payload


def body_length(article):
    return sum(map(len, article["i18n"]["zh"].get("analysis", [])))


def model_article(api, prompt, row, kind, material):
    """Draft from the full material, then proofread the draft against that same material."""
    payload = writing_payload(row, kind, material)
    proof = (PROMPTS / "proof.txt").read_text(encoding="utf-8")
    path = api.cache_path("editor", api.editor_model, prompt + proof, [kind, api.efforts["editor"], api.efforts["proof"], payload])
    cached = safe_cache_read(path, lambda value: editor_result(value, kind)) if path.is_file() else None
    if cached:
        return cached
    source = json.dumps(payload, ensure_ascii=False)

    def write(instructions, request, stage):
        return api.ask(
            api.editor_model, instructions, request, lambda value: editor_result(value, kind), f"{stage} {row['id']}",
            max_tokens=api.editor_max_tokens, stage=stage,
        )

    result = write(prompt, payload, "editor")
    notes = problems(result, source) if result else []
    if result:
        revised = write(proof, {**payload, "draft": result["i18n"], "revise": notes}, "proof")
        left = problems(revised, source) if revised else notes
        # Proofreading may tighten a piece, not gut it.
        if revised and len(left) <= len(notes) and body_length(revised) >= 0.65 * body_length(result):
            result, notes = revised, left
    if notes:
        print(f"Check by hand {row['id']}: {'；'.join(notes)}", file=sys.stderr)
    if result:
        write_json(path, result)
    return result


def model_briefs(api, rows, kind, materials):
    if not rows:
        return {}
    prompt = (PROMPTS / "brief_editor.txt").read_text(encoding="utf-8")
    items = []
    for row in rows:
        payload = writing_payload(row, kind, materials[row["id"]])
        payload["text"] = shorten(payload["text"], 2600)
        payload.pop("summary", None)
        if "discussion" in payload:
            payload["discussion"]["text"] = shorten(payload["discussion"]["text"], 900)
        items.append(payload)
    ids = {row["id"] for row in rows}
    path = api.cache_path("editor", api.editor_model, prompt, [kind, items])
    cached = safe_cache_read(path, lambda value: value if set(value) <= ids else None) if path.is_file() else None
    if cached:
        return cached
    briefs = api.ask(
        api.editor_model, prompt, {"kind": kind, "items": items}, lambda result: brief_result(result, ids),
        f"{kind} briefs", max_tokens=max(api.editor_max_tokens, 6000), stage="brief",
    ) or {}
    sources = {item["id"]: json.dumps(item, ensure_ascii=False) for item in items}
    for identifier in list(briefs):
        # A one-line item has no room for a doubtful figure.
        if notes := [note for note in problems(briefs[identifier], sources[identifier]) if "找不到" in note]:
            print(f"Dropped brief {identifier}: {notes[0]}", file=sys.stderr)
            del briefs[identifier]
    if briefs:
        write_json(path, briefs)
    return briefs


def engagement_weight(metrics):
    def scaled(key, ceiling):
        value = metrics.get(key, 0)
        return min(1, log1p(value) / log1p(ceiling)) if type(value) is int and value >= 0 else 0

    return (
        0.34 * max(scaled("points", 250), scaled("hn_points", 250), scaled("hf_upvotes", 100))
        + 0.14 * max(scaled("comments", 100), scaled("hn_comments", 100), scaled("hf_comments", 30))
        + 0.07 * max(scaled("likes", 30), scaled("views", 2000))
        + 0.15 * scaled("github_stars", 3000)
    )


def diversity_rank(rows, scores, keywords):
    topics = {row["id"]: set(entry_topics(row, keywords)) - {"机器人"} for row in rows}
    attention = {row["id"]: engagement_weight(row.get("attention", {})) for row in rows}
    seen = set()
    remaining = list(rows)
    while remaining:
        index = max(range(len(remaining)), key=lambda i: (
            scores[remaining[i]["id"]] + 3 * attention[remaining[i]["id"]]
            + min(3, len(topics[remaining[i]["id"]] - seen)) * 0.16,
            remaining[i].get("published", ""),
        ))
        row = remaining.pop(index)
        seen.update(topics[row["id"]])
        yield row


def cleanup_cache(max_age_days=14):
    cutoff = time.time() - max_age_days * 86400
    for path in (DATA / "cache").rglob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


def rank_rows(rows, scores, kind, keywords, source_types):
    if kind == "papers":
        return diversity_rank(rows, scores, keywords)
    return sorted(rows, key=lambda row: (
        scores[row["id"]] + 2 * engagement_weight(row.get("engagement", {})),
        source_types.get(row["source"]) in FIRST_HAND_SOURCES,
        row["published"],
    ), reverse=True)


def within_source_quota(rows, quotas, default):
    admitted = Counter()
    for row in rows:
        source = row["source"]
        if admitted[source] < quotas.get(source, default):
            admitted[source] += 1
            yield row


def lay_out(ranked, kind, limit, deep, quotas=None, default_quota=3, target_ai=4, max_ai=6):
    """Choose rows in ranked order within source and topic limits, best stories first."""
    if kind == "papers":
        return list(ranked)[:limit]
    ranked = list(within_source_quota(ranked, quotas or {}, default_quota))
    robots = sum(row.get("category") != "ai_frontier" for row in ranked)
    ai_cap = min(max_ai, max(min(target_ai, limit), limit - robots))
    robot_cap = limit - min(ai_cap, len(ranked) - robots)
    chosen, counts = [], Counter()
    for row in ranked:
        ai = row.get("category") == "ai_frontier"
        if len(chosen) < limit and counts[ai] < (ai_cap if ai else robot_cap):
            counts[ai] += 1
            chosen.append(row)
    leads = chosen[:deep]
    if leads and all(row.get("category") == "ai_frontier" for row in leads):
        # This is a robotics digest, so one long read is always about robots when there is a candidate.
        robot = next((row for row in chosen[deep:] if row.get("category") != "ai_frontier"), None)
        if robot:
            chosen.remove(robot)
            chosen.insert(deep - 1, robot)
    return chosen


def shortlist(day, kind, rows, settings, api, limit, candidate_limit, sample, source_types, quotas):
    """Score every candidate and return the ones worth comparing, best first."""
    keywords, selection = settings["keywords"], settings["selection"]
    default_quota = settings["news"].get("default_max_per_source", 3)
    max_ai = selection.get("max_ai_news", 6)
    minimum = selection.get("min_news_score" if kind == "news" else "min_paper_score", 6 if kind == "news" else 5)
    if not valid_score(minimum):
        raise ValueError(f"selection.min_{kind}_score must be an integer between 1 and 10")

    def score_by_rules(row):
        return rule_score(row, kind, keywords, source_types.get(row["source"], ""))

    candidates = rows if limit else []
    if candidates and (sample or candidate_limit is not None):
        cap = candidate_limit if candidate_limit is not None else max(limit * 3, 12)
        rule_scores = {row["id"]: score_by_rules(row) for row in candidates}
        ranked = rank_rows(candidates, rule_scores, kind, keywords, source_types)
        if kind == "news":
            # Keep room for alternative stories when the editor rejects a result.
            ranked = within_source_quota(ranked, {key: value * 3 for key, value in quotas.items()}, default_quota * 3)
            ranked = list(ranked)
            robotics = [row for row in ranked if row.get("category") != "ai_frontier"][:max(0, cap - max_ai)]
            reserved = {row["id"] for row in robotics}
            candidates = robotics + list(islice((row for row in ranked if row["id"] not in reserved), cap - len(robotics)))
        else:
            candidates = list(islice(ranked, cap))
    duplicates = 0
    if api:
        history = [
            {
                "date": day_published,
                "title": item.get("original_title") or item["title"],
                "summary": (item.get("summary") or item.get("original_summary") or "")[:240],
            }
            for day_published, item in recent_items(day, "news.json")
        ] if kind == "news" else []
        assessments = model_scores(
            api, candidates, kind, keywords, max(1, selection["filter_batch_size"]), source_types, history=history,
        )
        scores = {}
        for row in candidates:
            assessment = assessments.get(row["id"])
            if assessment is None:
                continue
            scores[row["id"]] = assessment["score"]
            row["hook"] = assessment["hook"]
            if kind == "papers":
                continue
            row["category"] = assessment["category"]
            if assessment["history_status"] == "duplicate":
                duplicates += 1
                scores[row["id"]] = 0
            elif PROMOTION.search(row["title"]):
                scores[row["id"]] = min(3, assessment["score"])
            if assessment["new_progress"]:
                row["new_progress"] = assessment["new_progress"]
    else:
        scores = {row["id"]: score_by_rules(row) for row in candidates}
    qualified = [row for row in candidates if scores.get(row["id"], 0) >= minimum]
    for row in qualified:
        row["score"] = scores[row["id"]]
    ranked = list(rank_rows(qualified, scores, kind, keywords, source_types))
    return ranked, {"candidates": candidates, "scored_count": len(scores), "event_duplicate_count": duplicates}


def compose(api, kind, chosen, spare, deep, materials):
    """Write the long reads and one-liners. A failed long read falls back to a one-liner."""
    prompt = (PROMPTS / ("paper_editor.txt" if kind == "papers" else "news_editor.txt")).read_text(encoding="utf-8")
    long_rows = chosen[:deep]
    materials.update(gather_all([row for row in long_rows if row["id"] not in materials], kind))
    # One-liners on papers need only the abstract; news rows were read before ranking.
    for row in [*chosen[deep:], *spare]:
        materials.setdefault(row["id"], abstract_only(row))
    drafts = pooled(api, lambda row: model_article(api, prompt, row, kind, materials[row["id"]]), long_rows)
    written = [(row, draft, "deep") for row, draft in zip(long_rows, drafts) if draft]
    short_rows = [row for row, draft in zip(long_rows, drafts) if not draft] + chosen[deep:]
    briefs = model_briefs(api, short_rows, kind, materials)
    if len(briefs) < len(short_rows) and spare:
        extra = [row for row in spare if writable(materials[row["id"]])][:len(short_rows) - len(briefs)]
        briefs = {**briefs, **model_briefs(api, extra, kind, materials)}
        short_rows = short_rows + extra
    return written + [(row, briefs[row["id"]], "brief") for row in short_rows if row["id"] in briefs]


def issue_item(row, draft, depth, kind, material):
    item = {
        **draft, "id": row["id"], "original_title": row["title"], "original_summary": row["summary"],
        "url": row["url"], "source": row["source"], "published": row["published"],
        "authors": row.get("authors", []), "score": row["score"], "depth": depth,
    }
    if kind == "papers":
        item.update(versioned_id=row.get("versioned_id", row["id"]), figure=None)
    else:
        item["category"] = row.get("category", "robotics")
    talk = (material or {}).get("discussion")
    if talk:
        item["discussion"] = {key: talk[key] for key in ("site", "url", "points", "comments")}
    if material:
        item["basis"] = material["basis"]
    for field in ("attention", "engagement", "discussion_url", "new_progress", "hook", "org", "also"):
        if row.get(field):
            item[field] = row[field]
    return item


def previous_edition(output, meta, kind, limit):
    """An edition already on disk beats an empty one when every model call failed."""
    saved = safe_cache_read(output, lambda value: value if isinstance(value, dict) else None)
    items = (saved or {}).get("items") or []
    try:
        for item in items:
            editor_result(item, kind)
    except (ValueError, TypeError, AttributeError):
        return False
    same_source = kind == "news" or saved.get("paper_source_date") == meta.get("paper_source_date")
    return bool(items) and len(items) <= limit and same_source


def publish_issue(day, kind, source, settings, api, limit=None, candidate_limit=None):
    raw = RAW / f"{day}_{source}.jsonl"
    rows, meta = read_jsonl(raw), read_json(raw.with_suffix(".meta.json"))
    if kind == "papers":
        already_published = published_ids(day)
        rows = [row for row in rows if unversioned(row["id"]) not in already_published]
    keywords, selection, news = settings["keywords"], settings["selection"], settings["news"]
    sample = limit is not None
    limit = selection[kind] if limit is None else limit
    if kind == "news":
        limit = min(limit, 10)
    deep = min(limit, selection.get(f"deep_{kind}", 3))
    news_sources = [*news["rss"], *filter(None, [news.get("hacker_news")])]
    quotas = {feed["name"]: feed["max_items"] for feed in news_sources if "max_items" in feed}
    source_types = {feed["name"]: feed.get("source_type", "") for feed in news_sources}
    ranked, stats = shortlist(day, kind, rows, settings, api, limit, candidate_limit, sample, source_types, quotas)
    materials = {}
    qualified = len(ranked)
    if api and ranked:
        pool = ranked[:max(limit, selection.get("shortlist", 18))]
        if kind == "news":
            materials = gather_all(pool, kind)
            pool = [row for row in pool if writable(materials[row["id"]])]
        order = chief_ranking(api, pool, kind, min(len(pool), limit + 4), materials) if pool else None
        if order:
            by_id = {row["id"]: row for row in pool}
            for identifier, choice in order.items():
                row = by_id[identifier]
                row["hook"] = choice["why"] or row.get("hook", "")
                others = [(by_id[other]["title"], materials[other]) for other in choice["merge"] if other in materials]
                if others:
                    row["also"] = [by_id[other]["url"] for other in choice["merge"] if other in materials]
                    materials[identifier] = combine(materials[identifier], others)
            ranked = [by_id[identifier] for identifier in order]
        else:
            ranked = pool
    layout = {
        "quotas": quotas, "default_quota": news.get("default_max_per_source", 3),
        "target_ai": max(0, selection.get("target_ai_news", 4)), "max_ai": min(10, max(0, selection.get("max_ai_news", 6))),
    }
    chosen = lay_out(ranked, kind, limit, deep, **layout)
    picked = {row["id"] for row in chosen}
    spare = [row for row in ranked if row["id"] not in picked]
    if api:
        written = compose(api, kind, chosen, spare, deep, materials)
    else:
        written = [(row, rule_editor(row, kind, keywords), "deep" if index < deep else "brief")
                   for index, row in enumerate(chosen)]
    items = [issue_item(row, draft, depth, kind, materials.get(row["id"])) for row, draft, depth in written]
    output = DATA / day / f"{kind}.json"
    if api and stats["candidates"] and not items and (qualified or not stats["scored_count"]) and output.is_file():
        if previous_edition(output, meta, kind, limit):
            print(f"{kind}: keeping previously validated items; all requested edits failed", file=sys.stderr)
            return
    if api and stats["candidates"] and not items and (qualified or not stats["scored_count"]):
        # An empty page would replace yesterday's edition; failing keeps it online.
        raise RuntimeError(f"{kind}: every model call failed, so no edition was written")
    issue_meta = {key: meta[key] for key in (
        "total_scanned", "total_new", "total_unique", "window_count", "window_hours", "cutoff", "window_end",
        "paper_target_date", "paper_source_date", "paper_category", "previously_published", "trending_count",
    ) if key in meta}
    write_json(output, {
        "date": day, **issue_meta, "scored_count": stats["scored_count"], "qualified_count": qualified,
        **({"event_duplicate_count": stats["event_duplicate_count"]} if kind == "news" else {}),
        "mode": "api" if api else "rules", "items": items,
    })
    long_reads = sum(item["depth"] == "deep" for item in items)
    print(f"{kind}: {stats['scored_count']}/{len(stats['candidates'])} candidates scored, {qualified} met the cutoff, "
          f"{long_reads} long reads + {len(items) - long_reads} briefs -> {output.name}")


def report_usage(api, budget):
    """Print what the run cost against the monthly budget in config.yaml."""
    usage = api.usage
    cached = usage["prompt_cache_hit_tokens"]
    print(f"Model usage: {usage['calls']} calls, {usage['prompt_tokens']:,} input ({cached:,} cached), "
          f"{usage['completion_tokens']:,} output tokens")
    print("Output tokens by step: " + ", ".join(f"{stage} {count:,}" for stage, count in api.stage_output.most_common()))
    if not budget:
        return
    cost = ((usage["prompt_tokens"] - cached) * budget["input_per_million"]
            + cached * budget.get("cached_input_per_million", 0)
            + usage["completion_tokens"] * budget["output_per_million"]) / 1_000_000
    month = cost * 30
    print(f"Estimated cost: ${cost:.3f} today, about ${month:.2f} a month (budget ${budget['monthly_usd']:.2f})")
    if month > budget["monthly_usd"]:
        print("Warning: this pace would exceed the monthly model budget.", file=sys.stderr)


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def main():
    parser = date_parser("Score feed entries and edit the top results.")
    parser.add_argument("--dry-run", action="store_true", help="use rules even when an API key is set")
    parser.add_argument("--limit-papers", type=nonnegative, help="maximum papers to pick and enable a small candidate pool")
    parser.add_argument("--limit-news", type=nonnegative, help="maximum news items to pick and enable a small candidate pool")
    parser.add_argument("--max-filter-candidates", type=nonnegative, help="override the candidate cap per content type")
    args = parser.parse_args()
    load_env()
    settings = config()
    use_api = os.getenv("OPENAI_API_KEY", "").strip() and not args.dry_run
    api = EditorAPI(settings.get("writing")) if use_api else None
    print(f"Enhancement mode: {'API' if api else 'rules (no API calls)'}")
    try:
        publish_issue(args.date, "papers", "arxiv", settings, api, args.limit_papers, args.max_filter_candidates)
        publish_issue(args.date, "news", "news", settings, api, args.limit_news, args.max_filter_candidates)
    except AccountError as exc:
        sys.exit(str(exc))
    finally:
        if api:
            api.session.close()
            report_usage(api, settings.get("budget"))
        cleanup_cache()


if __name__ == "__main__":
    main()
