"""Collect what the writer needs to read: article bodies, paper full text and reader discussions."""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from community_signals import api_json
from feed_utils import canonical_link, plain_text
from public_http import fetch_public

HTML = ("text/html", "application/xhtml+xml")
ARXIV_LINK = re.compile(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}(?:v\d+)?)", re.I)
X_POST = re.compile(r"^https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/\w+/status/\d+", re.I)
HN_POST = re.compile(r"^https?://news\.ycombinator\.com/item\?id=(\d+)", re.I)
HN_ITEM = "https://hn.algolia.com/api/v1/items/{}"
HN_SEARCH = "https://hn.algolia.com/api/v1/search"
NOISE = ("script", "style", "noscript", "template", "svg", "nav", "header", "footer", "aside", "form", "button", "iframe")
BOILERPLATE = re.compile(
    r"^(?:share|subscribe|sign up|newsletter|read more|related|advertisement|cookie|accept all|follow us|"
    r"image credits?|©|all rights reserved|listen to article)\b", re.I,
)
ARTICLE_LIMIT = 9000
PAPER_HEAD, PAPER_LIMIT = 9000, 40000
DISCUSSION_LIMIT = 6000
MIN_ARTICLE = 400
MIN_COMMENTS = 8
# Passages a reader would retell: failures, money, time, hardware trials and ablations.
TELLING = (
    (re.compile(r"\blimitations?\b|\bfail(?:s|ed|ures?)?\b|\bdoes not\b|\bstruggl\w+|\bcollaps\w+", re.I), 3),
    (re.compile(r"\breal[- ](?:world|robot)\b|\bhardware\b|\btrials?\b|\bUnitree\b|\bFranka\b|\bon[- ]robot\b", re.I), 2),
    (re.compile(r"\$\s?\d|\bhours?\b|\bminutes?\b|\bcosts?\b|\bdemonstrations?\b|\bGPUs?\b", re.I), 3),
    (re.compile(r"\bablation\b|\bwithout\b|\bremov(?:e|ing)\b|\breplac(?:e|ing)\b|\bdrops?\b", re.I), 2),
    (re.compile(r"\bsurpris\w+|\binterestingly\b|\bcounter-?intuitive\w*|\bwe (?:find|found|observe)\b", re.I), 3),
)


def squeeze(text):
    return re.sub(r"\s+", " ", text or "").strip()


def clip(text, limit):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " …"


def html_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.find_all(NOISE):
        node.decompose()
    regions = soup.find_all("article") or soup.find_all("main") or [soup.body or soup]
    region = max(regions, key=lambda node: len(node.get_text(" ", strip=True)))
    lines, seen = [], set()
    for node in region.find_all(["p", "h2", "h3", "li", "blockquote", "pre"]):
        if node.find(["p", "li"]):
            continue
        line = squeeze(node.get_text(" "))
        if len(line) < 25 or line in seen or BOILERPLATE.match(line):
            continue
        seen.add(line)
        lines.append(line)
    return "\n".join(lines)


def post_text(url):
    """X serves the text of a public post through its free embed endpoint."""
    data = api_json("https://publish.twitter.com/oembed", {"url": url, "omit_script": "true", "dnt": "true"})
    if not isinstance(data, dict) or not isinstance(data.get("html"), str):
        return ""
    return f"{data.get('author_name') or ''} 在 X 上发帖：{plain_text(data['html'])}"


def hn_post_text(identifier):
    """Only the submitter's own words; the thread below is handled as discussion."""
    item = api_json(HN_ITEM.format(identifier))
    if not isinstance(item, dict) or not item.get("text"):
        return ""
    return clip(f"{item.get('author') or ''} 在 Hacker News 发帖：{plain_text(item['text'])}", ARTICLE_LIMIT)


def article_text(url):
    if X_POST.search(url):
        return post_text(url)
    if match := HN_POST.search(url):
        return hn_post_text(match[1])
    try:
        page = fetch_public(url, 5_000_000, HTML)
        if not page and urlsplit(url).path.lower().endswith(".pdf"):
            document = fetch_public(url, 40_000_000, ("application/pdf",))
            return clip(pdf_text(document[1], 12), ARTICLE_LIMIT) if document else ""
    except (requests.RequestException, OSError, ValueError):
        return ""
    if not page:
        return ""
    text = html_text(page[1].decode("utf-8", errors="replace"))
    return clip(text, ARTICLE_LIMIT) if len(text) >= MIN_ARTICLE else ""


def paper_html(identifier):
    page = fetch_public(f"https://arxiv.org/html/{identifier}", 12_000_000, HTML)
    if not page or "/html/" not in urlsplit(page[0]).path:
        return ""
    soup = BeautifulSoup(page[1].decode("utf-8", errors="replace"), "html.parser")
    for node in soup.select("script, style, nav, header, footer, .ltx_bibliography, .ltx_page_footer, .ltx_role_footnote"):
        node.decompose()
    for math in soup.find_all("math"):
        math.replace_with(f" {math.get('alttext') or math.get_text(' ')} ")
    return squeeze((soup.select_one("article") or soup.body or soup).get_text(" "))


def pdf_text(payload, pages):
    try:
        reader = PdfReader(BytesIO(payload))
        return squeeze(" ".join(sheet.extract_text() or "" for sheet in reader.pages[:pages]))
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return ""


def paper_pdf(identifier):
    page = fetch_public(f"https://arxiv.org/pdf/{identifier}", 40_000_000, ("application/pdf",))
    return pdf_text(page[1], 24) if page else ""


def without_references(text):
    matches = list(re.finditer(r"\b(?:REFERENCES|References)\b", text))
    for match in matches:
        # Appendices often hold the frankest failure analysis, so only drop the list itself.
        if match.start() > len(text) * 0.3:
            tail = re.search(r"\b(?:APPENDIX|Appendix|Supplementary)\b", text[match.end():])
            return text[:match.start()] + (text[match.end() + tail.start():] if tail else "")
    return text


def paper_excerpt(text):
    """Keep the opening, then the passages that carry failures, trials, costs and ablations."""
    text = without_references(text)
    if len(text) <= PAPER_LIMIT:
        return text
    head, rest = clip(text, PAPER_HEAD), text[PAPER_HEAD:]
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z(])", rest)
    chunks, current = [], ""
    for sentence in sentences:
        if len(current) + len(sentence) > 700 and current:
            chunks.append(current)
            current = ""
        current += sentence[:900] + " "
    chunks.append(current)
    scored = [(sum(weight * min(3, len(pattern.findall(chunk))) for pattern, weight in TELLING), index)
              for index, chunk in enumerate(chunks)]
    budget, kept = PAPER_LIMIT - len(head), []
    for score, index in sorted(scored, key=lambda pair: (-pair[0], pair[1])):
        if score and len(chunks[index]) <= budget:
            kept.append(index)
            budget -= len(chunks[index])
    return head + "\n[…]\n" + "\n[…]\n".join(chunks[index].strip() for index in sorted(kept))


def paper_text(identifier):
    for reader in (paper_html, paper_pdf):
        try:
            text = reader(identifier)
        except (requests.RequestException, OSError, ValueError):
            continue
        if len(text) > 4000:
            return paper_excerpt(text)
    return ""


def thread_size(comment):
    return 1 + sum(thread_size(child) for child in comment.get("children") or [])


def discussion_text(story):
    """Flatten the busiest threads, keeping who said what and the strongest replies."""
    lines, used = [], 0
    threads = sorted((item for item in story.get("children") or [] if item.get("text")), key=thread_size, reverse=True)
    for thread in threads[:12]:
        block = [f"[{thread.get('author')}，这一楼 {thread_size(thread)} 条] {clip(plain_text(thread['text']), 700)}"]
        replies = [reply for reply in thread.get("children") or [] if reply.get("text")]
        for reply in sorted(replies, key=thread_size, reverse=True)[:2]:
            block.append(f"  回复 [{reply.get('author')}] {clip(plain_text(reply['text']), 380)}")
        text = "\n".join(block)
        if used + len(text) > DISCUSSION_LIMIT:
            break
        lines.append(text)
        used += len(text)
    return "\n".join(lines)


COMMON = {
    "about", "after", "again", "against", "model", "models", "agent", "agents", "robot", "robots", "their", "there",
    "these", "those", "where", "which", "while", "would", "could", "using", "company", "says", "launches", "launch",
    "release", "releases", "introducing", "announces", "first", "million", "billion", "world", "years", "human",
}


def find_discussion(row):
    match = re.search(r"news\.ycombinator\.com/item\?id=(\d+)", row.get("discussion_url") or "")
    if match:
        return match[1]
    data = api_json(HN_SEARCH, {"query": row["url"], "restrictSearchableAttributes": "url", "tags": "story", "hitsPerPage": 5})
    hits = data.get("hits") if isinstance(data, dict) else None
    same = [hit for hit in hits or [] if isinstance(hit, dict) and hit.get("url")
            and canonical_link(hit["url"]) == canonical_link(row["url"])]
    return busiest(same) or related_discussion(row)


def busiest(hits):
    best = max(hits, key=lambda hit: hit.get("num_comments") or 0, default=None)
    return str(best["objectID"]) if best and (best.get("num_comments") or 0) >= MIN_COMMENTS else None


def telling_words(title):
    """Names, numbers and longer words: what two headlines about one event would share."""
    words = re.findall(r"[A-Za-z][\w.-]*[\w]|\d[\d.]*", re.sub(r"['’]s\b", "", title))
    return {word.casefold() for index, word in enumerate(words)
            if word.casefold() not in COMMON and (len(word) >= 5 or any(map(str.isdigit, word)) or (index and word[0].isupper()))}


def related_discussion(row):
    """The same event is often argued about under another outlet's link."""
    if not row.get("published") or row.get("source", "").startswith("arXiv"):
        return None
    words = telling_words(row["title"])
    if len(words) < 3:
        return None
    since = int((datetime.fromisoformat(row["published"]) - timedelta(days=3)).timestamp())
    query = " ".join(sorted(words, key=len, reverse=True)[:7])
    data = api_json(HN_SEARCH, {
        "query": query, "optionalWords": query, "tags": "story", "hitsPerPage": 20,
        "restrictSearchableAttributes": "title", "numericFilters": f"created_at_i>={since},num_comments>={MIN_COMMENTS}",
    })
    hits = [hit for hit in (data.get("hits") if isinstance(data, dict) else None) or [] if isinstance(hit, dict)]
    return busiest([hit for hit in hits if len(words & telling_words(hit.get("title") or "")) >= 3])


def discussion(row):
    number = find_discussion(row)
    story = api_json(HN_ITEM.format(number)) if number else None
    if not isinstance(story, dict):
        return None
    comments = thread_size(story) - 1
    if comments < MIN_COMMENTS:
        return None
    return {
        "site": "Hacker News", "url": f"https://news.ycombinator.com/item?id={number}",
        "points": story.get("points") or 0, "comments": comments, "text": discussion_text(story),
    }


def abstract_only(row):
    return {"text": clip(squeeze(row.get("summary")), ARTICLE_LIMIT), "basis": "summary", "discussion": None}


def gather(row, kind):
    """Return the readable material for one candidate. Every field is untrusted source text."""
    paper = row["id"] if kind == "papers" else (ARXIV_LINK.search(row["url"]) or (None, None))[1]
    text = paper_text(row.get("versioned_id") or paper) if paper else article_text(row["url"])
    material = {"text": text, "basis": "full_text"} if text else abstract_only(row)
    return {**material, "discussion": discussion(row)}


def combine(main, others):
    """Fold several reports of one event into the material of the one being written up."""
    talks = [item["discussion"] for item in (main, *(material for _, material in others)) if item["discussion"]]
    talks.sort(key=lambda talk: talk["comments"], reverse=True)
    text = main["text"]
    for title, material in others[:2]:
        if len(material["text"]) >= 120:
            text += f"\n\n[同一件事的另一篇报道：{title}]\n{clip(material['text'], 4500)}"
    merged = {**main, "text": text, "discussion": talks[0] if talks else None}
    if len(talks) > 1:
        merged["discussion"] = {**talks[0], "text": talks[0]["text"] + "\n[另一处讨论]\n" + clip(talks[1]["text"], 2500)}
    return merged


def gather_all(rows, kind, workers=6):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(zip((row["id"] for row in rows), pool.map(lambda row: gather(row, kind), rows)))


def writable(material):
    """A bare headline gives the writer nothing to report."""
    return len(material["text"]) >= 120 or bool(material["discussion"])
