#!/usr/bin/env python3
"""Collect head baseball coach contacts for California community colleges (CCCAA).

Two steps, run separately so the program list can be checked first:

    python scraper.py programs   # CCCAA site -> programs.csv
    python scraper.py coaches    # programs.csv -> coaches.csv
    python scraper.py all        # both

Every page is cached under cache/, so a rerun fetches only what is missing.
Emails are recorded only when they appear on a page (mailto links, written-out
text, "name [at] school [dot] edu", Cloudflare-protected addresses, Sidearm's
script-split addresses). Nothing is built from name patterns.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import re
import sys
import time
import urllib.robotparser
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

HERE = Path(__file__).resolve().parent
CACHE_DIR = HERE / "cache"
PROGRAMS_CSV = HERE / "programs.csv"
COACHES_CSV = HERE / "coaches.csv"
LOG_FILE = HERE / "scrape.log"

CCCAA_BASE = "https://cccaa.prestosports.com"
CCCAA_BASEBALL_INDEX = CCCAA_BASE + "/sports/bsb/index"

USER_AGENT = (
    "CA-JUCO-Baseball-Coach-Directory/1.0 "
    "(one-off contact list for coaching outreach; 1-2s between requests)"
)
DELAY_RANGE = (1.0, 2.0)  # seconds between network requests
TIMEOUT = 25

CONFERENCES = [
    "Bay Valley",
    "Big 8",
    "Central Valley",
    "Coast-North",
    "Coast-South",
    "Golden Valley",
    "Inland Empire Athletic",
    "Orange Empire",
    "Pacific Coast",
    "South Coast",
    "Western State-North",
    "Western State-South",
]

PROGRAM_FIELDS = ["college", "conference", "athletics_url", "cccaa_team_url"]
COACH_FIELDS = [
    "college", "conference", "head_coach", "email", "phone",
    "source_url", "status", "notes",
]

log = logging.getLogger("juco")


# --------------------------------------------------------------------------
# Polite, cached fetching
# --------------------------------------------------------------------------

class Blocked(Exception):
    """The site refused us (e.g. a Cloudflare block page)."""


@dataclass
class Page:
    url: str          # final URL after redirects
    status: int
    text: str
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def soup(self) -> BeautifulSoup:
        return BeautifulSoup(self.text, "lxml")


class Fetcher:
    def __init__(self, cache_dir: Path = CACHE_DIR, refresh: bool = False,
                 delay_range=DELAY_RANGE, offline: bool = False):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.refresh = refresh
        self.offline = offline
        self.delay_range = delay_range
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8",
        })
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last_request = 0.0
        self.network_requests = 0

    # -- cache -------------------------------------------------------------
    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{key}.html", self.cache_dir / f"{key}.json"

    def _read_cache(self, url: str) -> Page | None:
        body, meta = self._cache_paths(url)
        if self.refresh or not meta.exists():
            return None
        info = json.loads(meta.read_text())
        if not _cacheable(info["status"]):
            return None  # an error page saved by an older version: fetch again
        text = body.read_text(encoding="utf-8", errors="replace") if body.exists() else ""
        return Page(info["final_url"], info["status"], text, from_cache=True)

    def _write_cache(self, url: str, page: Page) -> None:
        body, meta = self._cache_paths(url)
        body.write_text(page.text, encoding="utf-8")
        meta.write_text(json.dumps({
            "url": url, "final_url": page.url, "status": page.status,
            "fetched": time.strftime("%Y-%m-%d %H:%M:%S"),
        }))

    # -- network -----------------------------------------------------------
    def _wait(self) -> None:
        import random
        delay = random.uniform(*self.delay_range)
        elapsed = time.monotonic() - self._last_request
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last_request = time.monotonic()

    def _raw_get(self, url: str) -> requests.Response:
        """GET with one retry on network error or 5xx/429."""
        last_exc: Exception | None = None
        for attempt in (1, 2):
            self._wait()
            self.network_requests += 1
            try:
                resp = self.session.get(url, timeout=TIMEOUT, allow_redirects=True)
                if resp.status_code >= 500 or resp.status_code == 429:
                    if attempt == 1:
                        log.info("  %s -> HTTP %s, retrying once", url, resp.status_code)
                        continue
                return resp
            except requests.RequestException as exc:
                last_exc = exc
                if attempt == 1:
                    log.info("  %s -> %s, retrying once", url, exc.__class__.__name__)
                    continue
        if last_exc:
            raise last_exc
        return resp  # type: ignore[possibly-undefined]

    def allowed(self, url: str) -> bool:
        parts = urlparse(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self._robots:
            robots_url = root + "/robots.txt"
            rp = urllib.robotparser.RobotFileParser()
            page = self._read_cache(robots_url)
            if page is None and not self.offline:
                try:
                    resp = self._raw_get(robots_url)
                    page = Page(resp.url, resp.status_code, resp.text)
                    if _cacheable(page.status):
                        self._write_cache(robots_url, page)
                except requests.RequestException as exc:
                    log.info("  robots.txt for %s unreachable (%s); assuming allowed", root, exc)
                    page = None
            if page is None:
                self._robots[root] = None
            elif page.status in (401, 403, 429, 503) and _looks_blocked(page.text):
                raise Blocked(f"{root} returned a block page for robots.txt (HTTP {page.status})")
            elif page.ok:
                rp.parse(page.text.splitlines())
                self._robots[root] = rp
            else:  # 404 etc: no rules
                self._robots[root] = None
        rp = self._robots[root]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def get(self, url: str) -> Page | None:
        """Return the page (from cache if possible), or None if disallowed/failed."""
        cached = self._read_cache(url)
        if cached is not None:
            return cached
        if self.offline:
            return None
        if not self.allowed(url):
            log.info("  robots.txt disallows %s; skipped", url)
            return None
        try:
            resp = self._raw_get(url)
        except requests.RequestException as exc:
            log.info("  %s failed: %s", url, exc)
            return None
        ctype = resp.headers.get("Content-Type", "")
        text = resp.text if ("html" in ctype or "text" in ctype or not ctype) else ""
        page = Page(resp.url, resp.status_code, text)
        if resp.status_code in (401, 403, 429, 503) and _looks_blocked(text):
            raise Blocked(f"{url} returned a block page (HTTP {resp.status_code}: "
                          f"{page_title(text) or 'no title'})")
        if _cacheable(resp.status_code):
            self._write_cache(url, page)
        else:
            log.info("  %s -> HTTP %s (%s)", url, resp.status_code, page_title(text) or "no title")
        return page


def _cacheable(status: int) -> bool:
    """Cache successes and definite misses; refetch anything else next run."""
    return 200 <= status < 300 or status in (404, 410)


def page_title(text: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", text[:20000], re.I | re.S)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _looks_blocked(text: str) -> bool:
    """Cloudflare block pages and bot challenges ("Just a moment...")."""
    t = text[:30000].lower()
    return any(k in t for k in ("you have been blocked", "attention required! | cloudflare",
                                "just a moment...", "challenge-platform", "cf-chl",
                                "enable javascript and cookies to continue")) \
        or "access denied" in t[:2000]


# --------------------------------------------------------------------------
# Text helpers: emails, phones, names
# --------------------------------------------------------------------------

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# "jsmith [at] college [dot] edu", "jsmith(at)college(dot)edu", "jsmith AT college DOT edu"
_AT = r"\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|<\s*at\s*>|\s+at\s+)\s*"
_DOT = r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|<\s*dot\s*>|\s+dot\s+|\.)\s*"
OBFUSCATED_RE = re.compile(
    r"([A-Za-z0-9._%+-]+)" + _AT + r"([A-Za-z0-9-]+(?:" + _DOT + r"[A-Za-z0-9-]+)*"
    + _DOT + r"(?:edu|com|org|net|gov|us))\b",
    re.IGNORECASE,
)
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?([2-9]\d{2})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})(?!\d)"
                      r"(?:\s*(?:x|ext\.?|extension)\s*(\d{1,6}))?", re.IGNORECASE)
SIDEARM_SPLIT_RE = re.compile(
    r"firstHalf\s*=\s*['\"]([^'\"]+)['\"].{0,300}?secondHalf\s*=\s*['\"]([^'\"]+)['\"]",
    re.DOTALL)

JUNK_EMAIL_DOMAINS = ("example.com", "sentry.io", "prestosports.com", "sidearmsports.com",
                      "wixpress.com", "domain.com", "email.com")


def clean_email(e: str) -> str | None:
    e = e.strip().strip(".,;:()[]<>\"'").lower()
    if not EMAIL_RE.fullmatch(e):
        return None
    if any(e.endswith("@" + d) or e.endswith("." + d) for d in JUNK_EMAIL_DOMAINS):
        return None
    if re.search(r"\.(png|jpe?g|gif|svg|webp)$", e):
        return None
    return e


def decode_cfemail(hexstr: str) -> str | None:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return None


def emails_in(node: Tag | BeautifulSoup) -> list[str]:
    """All emails that appear in this element, in document order, deduplicated."""
    found: list[str] = []

    def add(e: str | None):
        e = clean_email(e) if e else None
        if e and e not in found:
            found.append(e)

    for a in node.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("mailto:"):
            addr = unquote(href[7:].split("?")[0])
            for part in addr.split(","):
                add(part)
        elif "/cdn-cgi/l/email-protection#" in href:
            add(decode_cfemail(href.split("#", 1)[1]))
    for el in node.find_all(attrs={"data-cfemail": True}):
        add(decode_cfemail(el["data-cfemail"]))
    for script in node.find_all("script"):
        for first, second in SIDEARM_SPLIT_RE.findall(script.string or ""):
            add(f"{first}@{second}")
    text = visible_text(node)
    for m in EMAIL_RE.finditer(text):
        add(m.group(0))
    for m in OBFUSCATED_RE.finditer(text):
        user, domain = m.group(1), m.group(2)
        domain = re.sub(_DOT, ".", domain, flags=re.IGNORECASE)
        add(f"{user}@{domain}")
    return found


def phones_in(text: str) -> list[str]:
    out = []
    for m in PHONE_RE.finditer(text):
        p = f"({m.group(1)}) {m.group(2)}-{m.group(3)}"
        if m.group(4):
            p += f" x{m.group(4)}"
        if p not in out:
            out.append(p)
    return out


def visible_text(node: Tag | BeautifulSoup, sep: str = " ") -> str:
    parts = []
    for s in node.find_all(string=True):
        if s.parent and s.parent.name in ("script", "style", "noscript", "template"):
            continue
        parts.append(str(s))
    return re.sub(r"\s+", " ", sep.join(parts)).strip()


def text_lines(node: Tag) -> list[str]:
    lines = []
    for s in node.find_all(string=True):
        if s.parent and s.parent.name in ("script", "style", "noscript", "template"):
            continue
        t = re.sub(r"\s+", " ", str(s)).strip(" \t|:-–—•")
        if t:
            lines.append(t)
    return lines


TITLE_WORDS = re.compile(
    r"\b(coach|coaches|director|coordinator|trainer|manager|assistant|associate|dean|"
    r"specialist|technician|secretary|baseball|athletics?|head|staff|email|phone|office|"
    r"fax|bio|biography|roster|schedule|interim|volunteer|pitching|hitting|recruiting|"
    r"president|faculty|professor|instructor|kinesiology|department|college|university|"
    r"contact|more|view|full|read|men'?s|women'?s|sports?|information|position|name|title)\b",
    re.IGNORECASE)
NAME_RE = re.compile(r"^[A-Z][A-Za-z'’.\-]+(?:\s+(?:[A-Z][A-Za-z'’.\-]*|de|del|la|van|von|da|di|le)){1,4}$")


def as_name(s: str) -> str | None:
    s = re.sub(r"\s+", " ", s).strip(" ,:-–—|•")
    s = re.sub(r"^(coach)\s+", "", s, flags=re.IGNORECASE)
    if not s or len(s) > 45 or any(ch.isdigit() for ch in s) or "@" in s:
        return None
    if "," in s:  # "Last, First" (directory style)
        bits = [b.strip() for b in s.split(",")]
        if len(bits) == 2 and bits[0] and bits[1] and " " not in bits[0].strip():
            s = f"{bits[1]} {bits[0]}"
        else:
            return None
    if TITLE_WORDS.search(s):
        return None
    return s if NAME_RE.match(s) else None


# --------------------------------------------------------------------------
# Finding a person's record on a page
# --------------------------------------------------------------------------

HEAD_COACH_RE = re.compile(r"\bhead\s+(?:(?:men'?s\s+)?baseball\s+)?coach\b", re.IGNORECASE)
NOT_HEAD_RE = re.compile(r"\b(assistant|associate|asst\.?|volunteer|pitching|hitting|"
                         r"softball|football|basketball|soccer|volleyball|"
                         r"water polo|wrestling|track|swim|golf|tennis|"
                         r"cross country|women'?s)\b", re.IGNORECASE)
AD_PATTERNS = [  # (regex, rank) lower rank = better
    (re.compile(r"\b(?:director of athletics|athletics? director)\b", re.I), 0),
    (re.compile(r"\bdean\b.{0,40}\bathletics\b", re.I), 1),
    (re.compile(r"\bathletics?\b.{0,40}\b(?:director|dean|supervisor|manager)\b", re.I), 2),
]
NOT_AD_RE = re.compile(r"\b(assistant|asst\.?|secretary|administrative|clerk|to the|"
                       r"technician|specialist|sports information|compliance|"
                       r"equipment|trainer|coordinator)\b", re.I)
PEOPLE_RE = re.compile(r"\b(coach|director|coordinator|trainer|manager|dean|specialist|"
                       r"technician|secretary|supervisor)\b", re.I)


@dataclass
class Person:
    name: str | None
    title: str
    emails: list[str]
    phones: list[str]
    container: Tag | None = field(default=None, repr=False)
    bio_url: str | None = None


def _record_container(node: Tag) -> Tag:
    """Smallest ancestor that looks like this one person's record."""
    tr = node.find_parent("tr")
    if tr is not None:
        return tr
    cur = node
    for _ in range(7):
        parent = cur.parent
        if parent is None or parent.name in ("body", "html", "[document]", "table", "tbody"):
            break
        ptext = visible_text(parent)
        if len(PEOPLE_RE.findall(ptext)) > 2 or len(ptext) > 1500:
            break
        cur = parent
        if emails_in(cur) and len(text_lines(cur)) >= 2:
            # Has contact info: one more level only if it adds a name, not another person.
            break
    return cur


def _section_heading(node: Tag) -> str:
    """Nearest preceding section label: a header row in the same table, or a heading."""
    tr = node.find_parent("tr")
    if tr is not None:
        for prev in tr.find_previous_siblings("tr"):
            cells = prev.find_all(["td", "th"], recursive=False)
            is_header = (prev.find("th") is not None and not prev.find("td")) or len(cells) == 1 \
                or any("head" in " ".join(c.get("class", [])) or c.get("colspan") for c in cells) \
                or "head" in " ".join(prev.get("class", []))
            if is_header:
                return visible_text(prev)
        tbl = tr.find_parent("table")
        if tbl is not None:
            cap = tbl.find("caption")
            if cap:
                return visible_text(cap)
            node = tbl
    h = node.find_previous(["h1", "h2", "h3", "h4", "h5", "h6", "caption"])
    return visible_text(h) if h else ""


def _name_from_container(c: Tag, title: str) -> str | None:
    # Links to bios usually carry the name.
    for a in c.find_all("a", href=True):
        href = a["href"].lower()
        if href.startswith("mailto:") or "email-protection" in href:
            continue
        n = as_name(visible_text(a))
        if n:
            return n
    for el in c.find_all(class_=re.compile(r"name", re.I)):
        n = as_name(visible_text(el))
        if n:
            return n
    # "Head Coach: John Smith" / "John Smith, Head Coach"
    m = re.search(r"(?:head\s+(?:baseball\s+)?coach)\s*[:\-–—]\s*([A-Z][\w'’.\- ]{3,40})", title, re.I)
    if m:
        n = as_name(m.group(1))
        if n:
            return n
    m = re.search(r"^([A-Z][\w'’.\- ]{3,40}?)\s*[,\-–—]\s*head\s", title, re.I)
    if m:
        n = as_name(m.group(1))
        if n:
            return n
    for line in text_lines(c):
        n = as_name(line)
        if n:
            return n
    return None


def _bio_link(c: Tag, base_url: str) -> str | None:
    for a in c.find_all("a", href=True):
        href = a["href"]
        if href.lower().startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        if re.search(r"coach|staff|bio|roster", href, re.I) and as_name(visible_text(a)):
            return urljoin(base_url, href)
    return None


def find_people(soup: BeautifulSoup, base_url: str, title_ok, require_baseball_ctx: bool,
                page_is_baseball: bool) -> list[Person]:
    """Find records whose title text satisfies title_ok(text) -> bool."""
    for bad in soup.find_all(["script", "style", "noscript"]):
        if not (bad.name == "script" and SIDEARM_SPLIT_RE.search(bad.string or "")):
            bad.decompose()
    people: list[Person] = []
    seen: set[int] = set()
    for s in soup.find_all(string=True):
        if not isinstance(s, NavigableString):
            continue
        txt = re.sub(r"\s+", " ", str(s)).strip()
        if not txt or len(txt) > 200 or not title_ok(txt):
            continue
        parent = s.parent
        if parent is None or parent.name in ("option", "title", "script", "style") \
                or parent.name in ("nav", "header", "footer") \
                or parent.find_parent(["nav", "header", "footer"]) is not None:
            continue
        c = _record_container(parent)
        if id(c) in seen:
            continue
        if require_baseball_ctx:
            ctx = visible_text(c) + " " + _section_heading(parent)
            if not page_is_baseball and "baseball" not in ctx.lower():
                continue
        seen.add(id(c))
        people.append(Person(
            name=_name_from_container(c, txt),
            title=txt,
            emails=emails_in(c),
            phones=phones_in(visible_text(c)),
            container=c,
            bio_url=_bio_link(c, base_url),
        ))
    return people


def is_head_coach_title(t: str) -> bool:
    """'Head Coach', 'Head Baseball Coach', not 'Associate Head Coach' or 'Head Softball Coach'."""
    m = HEAD_COACH_RE.search(t)
    return bool(m) and not NOT_HEAD_RE.search(t[:m.end()])


def ad_rank(t: str) -> int | None:
    if len(t) > 90 or NOT_AD_RE.search(t):
        return None
    for rx, rank in AD_PATTERNS:
        if rx.search(t):
            return rank
    return None


# --------------------------------------------------------------------------
# Step 1: programs.csv from the CCCAA site
# --------------------------------------------------------------------------

SOCIAL = ("facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com", "tiktok.com",
          "linkedin.com", "prestosports.com/", "google.com", "apple.com", "hudl.com",
          "flickr.com", "snapchat.com", "vimeo.com", "presto", "sidearm", "stretchinternet",
          "boxscore", "maxpreps", "ncsasports", "fieldlevel")


def _norm_college(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()


def _team_links(soup: BeautifulSoup, base: str) -> list[tuple[str, str]]:
    """(team name, cccaa team page URL) for every team-page link on a page."""
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        if urlparse(href).netloc != urlparse(CCCAA_BASE).netloc:
            continue
        m = re.search(r"/sports/bsb/(?:[^/]+/)?teams/([^/?#]+)", href)
        if not m or m.group(1) in ("index", "teams"):
            continue
        name = visible_text(a)
        if not name or len(name) > 80 or name.lower() in ("roster", "schedule", "stats", "team"):
            continue
        href = href.split("?")[0].split("#")[0]
        if href not in seen:
            seen.add(href)
            out.append((_norm_college(name), href))
    return out


def _links_matching(soup: BeautifulSoup, base: str, text_re: str, href_re: str = "") -> list[str]:
    out = []
    for a in soup.find_all("a", href=True):
        t = visible_text(a)
        href = urljoin(base, a["href"])
        if re.search(text_re, t, re.I) and (not href_re or re.search(href_re, href, re.I)):
            if href not in out:
                out.append(href)
    return out


def _conference_of(table: Tag) -> str | None:
    labels = []
    cap = table.find("caption")
    if cap:
        labels.append(visible_text(cap))
    th = table.find("th")
    if th:
        labels.append(visible_text(th))
    prev = table.find_previous(["h1", "h2", "h3", "h4", "h5", "h6", "caption", "div"],
                               string=re.compile(r"\S"))
    if prev:
        labels.append(visible_text(prev))
    for el in table.find_all_previous(["h2", "h3", "h4", "h5"], limit=2):
        labels.append(visible_text(el))
    for label in labels:
        conf = match_conference(label)
        if conf:
            return conf
    return None


def _conf_key(s: str) -> str:
    s = re.sub(r"\b(conference|athletic association|standings|baseball)\b", " ", s.lower())
    return " ".join(re.findall(r"[a-z0-9]+", s))


CONF_ALIASES = {"inland empire": "Inland Empire Athletic", "pcac": "Pacific Coast",
                "oec": "Orange Empire", "ieac": "Inland Empire Athletic"}


def match_conference(label: str) -> str | None:
    """'Western State Conference - North' -> 'Western State-North'."""
    key = f" {_conf_key(label)} "
    for conf in sorted(CONFERENCES, key=len, reverse=True):
        if f" {_conf_key(conf)} " in key:
            return conf
    for alias, conf in CONF_ALIASES.items():
        if f" {alias} " in key:
            return conf
    return None


def external_site(page: Page, college: str = "") -> str | None:
    """The college's athletics website as linked from its CCCAA team page."""
    soup = page.soup()
    tokens = [w for w in re.findall(r"[a-z]+", college.lower())
              if w not in ("college", "city", "of", "the", "valley", "san", "santa", "los", "mt")
              and len(w) > 2]
    best = None
    for a in soup.find_all("a", href=True):
        href = urljoin(page.url, a["href"])
        p = urlparse(href)
        if p.scheme not in ("http", "https") or "cccaa" in p.netloc:
            continue
        if any(s in href.lower() for s in SOCIAL):
            # A school's own *.prestosports.com site is fine; the vendor's page is not.
            if not re.match(r"https?://[a-z0-9-]+\.prestosports\.com", href, re.I) \
                    or p.netloc.startswith(("www.", "cccaa.")):
                continue
        label = (visible_text(a) + " " + " ".join(a.get("class", [])) + " "
                 + (a.get("title") or "")).lower()
        if re.search(r"website|athletics site|official site|visit|home ?page|web", label):
            return f"{p.scheme}://{p.netloc}/"
        # Otherwise only accept an unlabeled link that plainly belongs to the college.
        host = p.netloc.lower()
        if best is None and a.find_parent(["nav", "header", "footer"]) is None and \
                (host.endswith(".edu") or any(t[:5] in host for t in tokens)):
            best = f"{p.scheme}://{p.netloc}/"
    return best


def _name_key(s: str) -> str:
    s = s.lower().replace("&", " and ").replace("mt.", "mount").replace("mt ", "mount ")
    words = re.findall(r"[a-z0-9]+", s)
    return " ".join(w for w in words if w not in ("college", "community", "the", "of", "cc",
                                                  "athletics", "baseball", "district"))


def same_college(a: str, b: str) -> bool:
    ka, kb = _name_key(a), _name_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    return len(short) > 4 and f" {short} " in f" {long_} "


def _row_external_site(a: Tag, base: str) -> str:
    """A website link next to a team link (same table row / list item), if any."""
    row = a.find_parent(["tr", "li"])
    if row is None:
        return ""
    page = Page(base, 200, str(row))
    return external_site(page, visible_text(a)) or ""


def _external_links(soup: BeautifulSoup, base: str) -> list[tuple[str, str]]:
    """(link text, site root) for links leaving the CCCAA site (Member Institutions page)."""
    out = []
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        p = urlparse(href)
        if p.scheme not in ("http", "https") or "cccaa" in p.netloc \
                or any(x in p.netloc for x in ("facebook", "twitter", "x.com", "instagram",
                                                "youtube", "tiktok", "google", "apple.com")):
            continue
        text = visible_text(a) or a.get("title") or ""
        if text:
            out.append((text, f"{p.scheme}://{p.netloc}/"))
    return out


def _fill_from_member_links(rows, links: list[tuple[str, str]]) -> None:
    for r in rows:
        if r["athletics_url"]:
            continue
        for text, site in links:
            if same_college(r["college"], text):
                r["athletics_url"] = site
                break


def _collect_teams(soup: BeautifulSoup, base: str, teams: dict, use_tables: bool) -> None:
    if use_tables:
        for table in soup.find_all("table"):
            conf = _conference_of(table)
            for name, team_url in _team_links(table, base):
                row = _team_row(teams, name, team_url)
                if conf and not row["conference"]:
                    row["conference"] = conf
    for a in soup.find_all("a", href=True):
        for name, team_url in _team_links(BeautifulSoup(str(a), "lxml"), base):
            row = _team_row(teams, name, team_url)
            if not row["athletics_url"]:
                row["athletics_url"] = _row_external_site(a, base)


def _team_row(teams: dict, name: str, team_url: str) -> dict:
    # The same team can appear under several season URLs; key on the team slug.
    slug = team_url.rstrip("/").rsplit("/", 1)[-1]
    return teams.setdefault(slug, {"college": name, "conference": "", "athletics_url": "",
                                   "cccaa_team_url": team_url})


def programs_from_saved(folder: Path) -> list[dict]:
    """Build the program list from CCCAA pages saved from a web browser."""
    files = sorted([*folder.glob("*.htm"), *folder.glob("*.html")])
    if not files:
        raise SystemExit(f"No .html files in {folder}")
    teams: dict[str, dict] = {}
    links: list[tuple[str, str]] = []
    for f in files:
        soup = BeautifulSoup(f.read_text(encoding="utf-8", errors="replace"), "lxml")
        before = len(teams)
        _collect_teams(soup, CCCAA_BASE, teams, use_tables=True)
        links += _external_links(soup, CCCAA_BASE)
        log.info("%s: %d team links (%d new)", f.name,
                 len(_team_links(soup, CCCAA_BASE)), len(teams) - before)
    rows = list(teams.values())
    _fill_from_member_links(rows, links)
    if not rows:
        raise SystemExit("Found no CCCAA baseball team links in the saved pages. Save the "
                         "baseball Standings and All Teams pages (not only the index page).")
    return sorted(rows, key=lambda r: (r["conference"] or "zzz", r["college"]))


def build_programs(fetcher: Fetcher) -> list[dict]:
    log.info("Fetching CCCAA baseball index: %s", CCCAA_BASEBALL_INDEX)
    index = fetcher.get(CCCAA_BASEBALL_INDEX)
    if index is None or not index.ok:
        status = index.status if index else "no response"
        title = page_title(index.text) if index else ""
        raise SystemExit(
            f"Could not load {CCCAA_BASEBALL_INDEX} (HTTP {status}"
            f"{', page title: ' + repr(title) if title else ''}).\n"
            "The CCCAA site is refusing scripted requests. Save its pages from your browser "
            "and build the list from those instead:\n"
            "  python scraper.py programs --saved-pages saved\n"
            "(see README: 'If the CCCAA site refuses the script')")
    isoup = index.soup()

    teams: dict[str, dict] = {}  # team URL -> row

    # 1. Conference standings: gives the conference of each team.
    standings = _links_matching(isoup, index.url, r"standings", r"/sports/bsb/")
    for url in standings[:3]:
        page = fetcher.get(url)
        if not page or not page.ok:
            continue
        _collect_teams(page.soup(), page.url, teams, use_tables=True)
        if teams:
            break
    log.info("Standings: %d teams", len(teams))

    # 2. All Teams page: catches anyone missing from standings.
    all_teams = _links_matching(isoup, index.url, r"all teams|^teams$", r"/sports/bsb/")
    for url in all_teams[:2]:
        page = fetcher.get(url)
        if not page or not page.ok:
            continue
        _collect_teams(page.soup(), page.url, teams, use_tables=False)
    if not all_teams:
        log.warning("No 'All Teams' link found on %s", index.url)
    log.info("After All Teams page: %d teams", len(teams))

    # 3. Team pages: the athletics website link.
    for row in sorted(teams.values(), key=lambda r: r["college"]):
        if row["athletics_url"]:
            continue
        page = fetcher.get(row["cccaa_team_url"])
        if page and page.ok:
            row["athletics_url"] = external_site(page, row["college"]) or ""
        if not row["athletics_url"]:
            log.warning("No athletics website link on team page for %s", row["college"])

    # 4. Member Institutions page (under About) as a second source of website links.
    missing = [r for r in teams.values() if not r["athletics_url"]]
    if missing:
        home = fetcher.get(CCCAA_BASE + "/")
        if home and home.ok:
            for url in _links_matching(home.soup(), home.url, r"member institutions|members")[:1]:
                page = fetcher.get(url)
                if not page or not page.ok:
                    continue
                _fill_from_member_links(missing, _external_links(page.soup(), page.url))

    if not teams:
        body, _ = fetcher._cache_paths(CCCAA_BASEBALL_INDEX)
        raise SystemExit(
            "Found no team links on the CCCAA pages, so the site's layout is not what this "
            f"script expects. The downloaded pages are in {fetcher.cache_dir} (index: {body.name}); "
            "send them over so the parser can be adjusted, or fill in programs.csv by hand.")
    rows = sorted(teams.values(), key=lambda r: (r["conference"] or "zzz", r["college"]))
    return rows


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def read_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------
# Step 2-3: coach lookup per program
# --------------------------------------------------------------------------

COACH_PATH_GUESSES = [
    "/sports/bsb/coaches/index",
    "/sports/baseball/coaches",
    "/sports/bsb/coaches",
]
DIRECTORY_PATH_GUESSES = [
    "/information/directory/index",
    "/athletics/directory/index",
    "/staff-directory",
    "/staff.aspx",
    "/information/directory",
]


def _same_site(url: str, base: str) -> bool:
    a, b = urlparse(url).netloc.lower(), urlparse(base).netloc.lower()
    strip = lambda h: h[4:] if h.startswith("www.") else h  # noqa: E731
    return strip(a) == strip(b)


def candidate_pages(home: Page | None, base: str) -> tuple[list[str], list[str]]:
    """(baseball coach/roster pages, staff directory pages), best first."""
    coach, directory, roster = [], [], []
    if home is not None and home.ok:
        soup = home.soup()
        for a in soup.find_all("a", href=True):
            href = urljoin(home.url, a["href"]).split("#")[0]
            if not _same_site(href, base):
                continue
            t = visible_text(a).lower()
            h = href.lower()
            baseball = "baseball" in h or "/bsb/" in h
            if baseball and "coach" in h:
                coach.append(href)
            elif baseball and "roster" in h:
                roster.append(href)
            elif re.search(r"staff directory|^directory$|^staff$", t) or \
                    re.search(r"directory|staff\.aspx|staff-directory", h):
                directory.append(href)
    root = f"{urlparse(base).scheme}://{urlparse(base).netloc}"
    coach += [root + p for p in COACH_PATH_GUESSES]
    directory += [root + p for p in DIRECTORY_PATH_GUESSES]

    def dedupe(xs):
        out = []
        for x in xs:
            if x not in out:
                out.append(x)
        return out
    return dedupe(coach + roster), dedupe(directory)


def is_baseball_page(page: Page) -> bool:
    u = page.url.lower()
    if "baseball" in u or "/bsb/" in u:
        return True
    t = page.soup().find("title")
    return bool(t and "baseball" in t.get_text().lower())


def _pick_email(emails: list[str], name: str | None) -> tuple[str, str]:
    """Choose among emails found in a record; returns (email, note)."""
    if not emails:
        return "", ""
    if len(emails) == 1 or not name:
        return emails[0], ("" if len(emails) == 1 else f"other emails in record: {', '.join(emails[1:])}")
    last = name.split()[-1].lower().replace("'", "")
    for e in emails:
        if last[:4] and last[:4] in e.split("@")[0]:
            return e, ""
    return emails[0], f"other emails in record: {', '.join(emails[1:])}"


def email_from_bio(fetcher: Fetcher, url: str, name: str | None) -> tuple[str, str]:
    page = fetcher.get(url)
    if not page or not page.ok:
        return "", ""
    soup = page.soup()
    for el in soup.find_all(["nav", "header", "footer", "aside"]):
        el.decompose()
    main = soup.find("main") or soup.find(id=re.compile("content|main", re.I)) or soup
    emails = emails_in(main)
    if not emails:
        return "", ""
    if len(emails) == 1:
        return emails[0], page.url
    if name:
        last = name.split()[-1].lower()
        hits = [e for e in emails if last[:4] in e.split("@")[0]]
        if len(hits) == 1:
            return hits[0], page.url
    return "", ""  # ambiguous: don't record


def main_phone(pages: list[Page]) -> tuple[str, str]:
    """A main athletics office phone from labelled text, else the first footer phone."""
    for page in pages:
        text = visible_text(page.soup())
        for m in re.finditer(r"(athletic[s]?(?: department| office| dept\.?)?|main office|"
                             r"main line|office)\W{0,15}(?:phone\W{0,5})?" + PHONE_RE.pattern,
                             text, re.I):
            return phones_in(m.group(0))[0], page.url
    for page in pages:
        footer = page.soup().find("footer")
        if footer:
            ps = phones_in(visible_text(footer))
            if ps:
                return ps[0], page.url
    return "", ""


@dataclass
class Result:
    head_coach: str = ""
    email: str = ""
    phone: str = ""
    source_url: str = ""
    status: str = "not_found"
    notes: list[str] = field(default_factory=list)


def scrape_program(fetcher: Fetcher, program: dict) -> Result:
    res = Result()
    base = (program.get("athletics_url") or "").strip()
    if not base:
        res.notes.append("no athletics site URL in programs.csv")
        return res
    if not base.startswith("http"):
        base = "https://" + base

    home = fetcher.get(base)
    if home is None or not home.ok:
        res.notes.append(f"athletics home page unavailable ({home.status if home else 'no response'})")
    coach_urls, dir_urls = candidate_pages(home, base)

    coach_name, coach_title_src = "", ""
    visited: list[Page] = [home] if home is not None and home.ok else []

    def check(urls: list[str], directory: bool) -> bool:
        nonlocal coach_name, coach_title_src
        for url in urls:
            page = fetcher.get(url)
            if page is None or not page.ok or not page.text:
                continue
            if any(p.url == page.url for p in visited[1:]):
                continue
            visited.append(page)
            baseball_page = is_baseball_page(page)
            if not directory and not baseball_page:
                continue  # a guessed coaches URL that redirected somewhere generic
            people = find_people(page.soup(), page.url, is_head_coach_title,
                                 require_baseball_ctx=True, page_is_baseball=baseball_page)
            for p in people:
                if p.name and not coach_name:
                    coach_name, coach_title_src = p.name, page.url
                email, note = _pick_email(p.emails, p.name)
                if email:
                    res.head_coach = p.name or coach_name
                    res.email = email
                    res.phone = p.phones[0] if p.phones else ""
                    res.source_url = page.url
                    res.status = "found"
                    if note:
                        res.notes.append(note)
                    return True
                if p.bio_url:
                    email, src = email_from_bio(fetcher, p.bio_url, p.name)
                    if email:
                        res.head_coach = p.name or coach_name
                        res.email = email
                        res.phone = p.phones[0] if p.phones else ""
                        res.source_url = src
                        res.status = "found"
                        res.notes.append("email from coach bio page")
                        return True
        return False

    if check(coach_urls, directory=False) or check(dir_urls, directory=True):
        return res

    # Step 3: fallback -> athletic director email + main athletics phone.
    if coach_name:
        res.head_coach = coach_name
        res.notes.append(f"head coach listed without email at {coach_title_src}")
    best: tuple[int, Person, Page] | None = None
    for page in visited:
        people = find_people(page.soup(), page.url, lambda t: ad_rank(t) is not None,
                             require_baseball_ctx=False, page_is_baseball=False)
        for p in people:
            if not p.emails:
                continue
            rank = ad_rank(p.title)
            if rank is not None and (best is None or rank < best[0]):
                best = (rank, p, page)
    phone, phone_src = main_phone(visited)
    if best:
        _, p, page = best
        res.email = p.emails[0]
        res.source_url = page.url
        res.notes.append(f"email is athletic director's ({p.name or 'name not parsed'}, {p.title})")
    if phone:
        res.phone = phone
        res.notes.append(f"phone is main athletics line ({phone_src})")
        res.source_url = res.source_url or phone_src
    if best or phone:
        res.status = "fallback"
    else:
        res.source_url = visited[-1].url if visited else base
        res.notes.append("no head coach email, AD email, or athletics phone found")
    return res


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def setup_logging(verbose: bool) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    log.setLevel(logging.DEBUG)
    sh = logging.StreamHandler(sys.stdout)
    sh.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh.setFormatter(logging.Formatter("%(message)s"))
    fh = logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    log.addHandler(sh)
    log.addHandler(fh)


def cmd_programs(fetcher: Fetcher, saved: Path | None = None) -> list[dict]:
    rows = programs_from_saved(saved) if saved else build_programs(fetcher)
    write_csv(PROGRAMS_CSV, rows, PROGRAM_FIELDS)
    log.info("Wrote %d programs to %s", len(rows), PROGRAMS_CSV)
    no_conf = [r["college"] for r in rows if not r["conference"]]
    no_url = [r["college"] for r in rows if not r["athletics_url"]]
    if no_conf:
        log.warning("No conference for: %s", ", ".join(no_conf))
    if no_url:
        log.warning("No athletics site URL for: %s (fill these in by hand)", ", ".join(no_url))
    return rows


def cmd_coaches(fetcher: Fetcher, only: str | None = None,
                programs_csv: Path = PROGRAMS_CSV, out_csv: Path = COACHES_CSV) -> list[dict]:
    if not programs_csv.exists():
        raise SystemExit(f"{programs_csv} not found; run `python scraper.py programs` first")
    programs = read_csv(programs_csv)
    if only:
        programs = [p for p in programs if only.lower() in p["college"].lower()]
    out = []
    for i, prog in enumerate(programs, 1):
        log.info("[%d/%d] %s (%s)", i, len(programs), prog["college"], prog.get("athletics_url"))
        try:
            res = scrape_program(fetcher, prog)
        except Blocked as exc:
            res = Result(status="not_found", source_url=prog.get("athletics_url", ""),
                         notes=[f"blocked: {exc}"])
        except Exception as exc:  # keep going; one bad site shouldn't stop the run
            log.exception("  error on %s", prog["college"])
            res = Result(status="not_found", source_url=prog.get("athletics_url", ""),
                         notes=[f"error: {exc.__class__.__name__}: {exc}"])
        row = {"college": prog["college"], "conference": prog.get("conference", ""),
               "head_coach": res.head_coach, "email": res.email, "phone": res.phone,
               "source_url": res.source_url, "status": res.status,
               "notes": "; ".join(res.notes)}
        log.info("  -> %s %s %s", res.status, res.head_coach, res.email)
        if res.status == "not_found":
            log.warning("NOT FOUND: %s (%s) %s", prog["college"], prog.get("athletics_url"),
                        row["notes"])
        out.append(row)
        if not only:
            write_csv(out_csv, out, COACH_FIELDS)  # save progress as we go
    if only:
        for r in out:
            print(r)
        return out
    write_csv(out_csv, out, COACH_FIELDS)

    counts = {s: sum(r["status"] == s for r in out) for s in ("found", "fallback", "not_found")}
    print("\n=== Summary ===")
    print(f"programs:  {len(out)}")
    for s, n in counts.items():
        print(f"{s:10} {n}")
    print(f"network requests this run: {fetcher.network_requests}")
    print(f"results: {out_csv}   log: {LOG_FILE}")
    missing = [r for r in out if r["status"] == "not_found"]
    if missing:
        print("\nNot found (look these up by hand):")
        for r in missing:
            print(f"  - {r['college']} [{r['conference']}] {r['source_url']}  {r['notes']}")
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["programs", "coaches", "all"])
    ap.add_argument("--refresh", action="store_true", help="ignore the cache and refetch pages")
    ap.add_argument("--only", help="scrape just the colleges whose name contains this text")
    ap.add_argument("--programs", type=Path, default=PROGRAMS_CSV,
                    help="program list to read for the coaches step (default programs.csv)")
    ap.add_argument("--out", type=Path, default=COACHES_CSV,
                    help="coaches step: where to write results (default coaches.csv)")
    ap.add_argument("--saved-pages", type=Path, metavar="DIR",
                    help="programs step: read CCCAA pages saved from a browser instead of fetching")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    setup_logging(args.verbose)
    fetcher = Fetcher(refresh=args.refresh)
    try:
        if args.step in ("programs", "all"):
            cmd_programs(fetcher, args.saved_pages)
        if args.step in ("coaches", "all"):
            cmd_coaches(fetcher, args.only, args.programs, args.out)
    except Blocked as exc:
        raise SystemExit(f"Blocked by the site: {exc}\n"
                         "For the program list, use --saved-pages (see README).")


if __name__ == "__main__":
    main()
