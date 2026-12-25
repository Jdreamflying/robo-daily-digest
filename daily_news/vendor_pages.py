"""Extract dated articles from official AI vendor indexes."""
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

DATE = re.compile(r"^[A-Za-z]{3,9} \d{1,2}, \d{4}$")


def parse_cards(html, url):
    soup = BeautifulSoup(html, "html.parser")
    if urlsplit(url).hostname == "developers.openai.com":
        today = datetime.now(timezone.utc).date()
        year, month = today.year, today.month
        for card in soup.select('main a[href^="/blog/"]'):
            label = card.find(string=re.compile(r"^[A-Za-z]{3} [0-9]{1,2}$"))
            if label:
                # The developer archive omits years and runs newest first.
                current = datetime.strptime(label[:3], "%b").month
                if current > month:
                    year -= 1
                month = current
                label.replace_with(f"{label}, {year}")
    entries = {}
    for stamp in soup.find_all(string=DATE):
        try:
            date = datetime.strptime(stamp[:3] + stamp[stamp.index(" "):], "%b %d, %Y")
        except ValueError:
            continue
        for card in stamp.parents:
            if len(card.find_all(string=DATE, limit=2)) > 1:
                break
            links = [card] if card.name == "a" else card.select("a[href]")
            candidates = []
            for a in links:
                link = urljoin(url, a.get("href", ""))
                parts = urlsplit(link)
                if parts.hostname not in (urlsplit(url).hostname, "institute.anthropic.com"):
                    continue
                if parts.path.rstrip("/") in ("", "/research", "/news", "/engineering", "/blog") or parts.path.startswith("/research/team/"):
                    continue
                if a.find_parent("header"):
                    continue
                heading = a.select_one("h2,h3,h4,.line-clamp-2")
                title = (heading or a).get_text(" ", strip=True)
                if stamp in title:
                    title = title.split(stamp, 1)[1].strip()
                title = re.sub(r"^Read post\s*:\s*|\s+More .*", "", title)
                if title.lower() in ("learn more", "read more", "featured", ""):
                    heading = card.select_one("h2,h3,h4")
                    title = heading.get_text(" ", strip=True) if heading else ""
                if len(title) >= 8:
                    candidates.append((title, link))
            if candidates:
                title, link = max(candidates, key=lambda pair: len(pair[0]))
                summary = max(card.select("p"), key=lambda p: len(p.text), default=None)
                entries.setdefault(link, dict(link=link, title=title, published_parsed=date.timetuple(),
                                              summary=summary.get_text(" ", strip=True) if summary else ""))
                break
    if not entries:
        raise ValueError("No dated articles found")
    return list(entries.values())


def fetch_cards(url):
    response = requests.get(url, timeout=(10, 20))
    response.raise_for_status()
    return parse_cards(response.content.decode("utf-8", "replace"), url)
