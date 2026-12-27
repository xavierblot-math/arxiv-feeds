#!/usr/bin/env python3
"""
Personal arXiv feeds, built from arXiv's daily announcement RSS (v3).

Every run downloads the daily announcement feed of each category in
CATEGORIES (one request each, from rss.arxiv.org), keeps "new" and "cross"
announcements, and matches every announced paper against:
  - authors/<feed>.txt : "Full name | (ignored) | optional categories
                          | optional keywords, separated by commas"
    (with keywords, a paper is kept only if it contains at least one of them)
  - keywords/<feed>.txt: "expression | optional categories"
Matches are added to data/papers.json (the store, which accumulates over
time), and feeds/<feed>.xml is rebuilt from the store at every run.

data/days.json records which categories were downloaded for which day:
  - once today's announcements are complete, later runs download nothing;
  - weekdays missed in the last CATCHUP_DAYS days are recovered from
    https://arxiv.org/catchup/<category>/<day>.
Days are arXiv days, i.e. New York dates.

The arXiv search API (export.arxiv.org/api/query) is no longer used: since
mid-September 2026 it answers HTTP 406 to any query that misses its cache.
"""

import json
import re
import subprocess
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

# Categories whose daily announcements are downloaded.
CATEGORIES = [
    "math.AG", "math-ph", "math.CO", "hep-th",
    "math.QA", "nlin.SI", "math.SG", "math.DG",
]

# Announcement types kept: "new", "cross", "replace", "replace-cross".
ACCEPT_TYPES = {"new", "cross"}

# Categories kept by default (a line in authors/ or keywords/ can override).
DEFAULT_CATS = {
    "math.AG", "math-ph", "math.MP", "math.CO", "hep-th",
    "math.QA", "nlin.SI", "math.SG", "math.DG",
}

# Feed titles (file name without .txt -> title).
TITLES = {
    "ag": "arXiv – Algebraic Geometry",
    "mathphys": "arXiv – Mathematical Physics",
    "amplituhedron": "arXiv – Amplituhedron",
    "topics": "arXiv – Topics",
    "broad": "arXiv – Broad",
}

RSS_HOSTS = ["https://rss.arxiv.org/rss/", "https://export.arxiv.org/rss/"]
USER_AGENT = "personal-arxiv-feeds/2.0 (daily RSS reader)"
MAX_AGE_DAYS = 365     # papers older than this leave the feeds and the store
MAX_ITEMS = 300        # maximum number of items per feed
DELAY = 3.0            # seconds between RSS downloads

CATCHUP_DAYS = 30      # look for missed weekdays this far back (arXiv max: 90)
CATCHUP_DELAY = 15.0   # seconds between catchup pages (asked by arxiv.org/robots.txt)
CATCHUP_MAX_PAGES = 32 # per run; the rest waits for the next run

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "data" / "papers.json"
DAYS = ROOT / "data" / "days.json"
NEW_YORK = ZoneInfo("America/New_York")
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet",
        "août", "septembre", "octobre", "novembre", "décembre"]
DC = "{http://purl.org/dc/elements/1.1/}"
ARXIV = "{http://arxiv.org/schemas/atom}"


# ---------------------------------------------------------------- matching

def norm(text):
    """Lowercase, strip accents and punctuation: 'Lewański' -> ['lewanski']."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return "".join(c if c.isalnum() else " " for c in text.lower()).split()


def name_matches(full_name, paper_author):
    """True if paper_author is the same person as full_name.

    Same surname, and:
      - if the paper spells a given name out, one of them must match the
        full name's given names ("Youjin Zhang" is not "Yong Zhang"),
      - if the paper only uses initials, the first one must match
        ("S. V. Shadrin" yes, "O. S. Shadrin" no).
    'Ran Tessler' matches 'Ran J. Tessler' and 'R. Tessler';
    'Melissa Liu' matches 'Chiu-Chu Melissa Liu'."""
    want, got = norm(full_name), norm(paper_author)
    if not want or not got:
        return False
    surname = want[-1]
    if surname not in got:
        return False
    want_given, got_given = want[:-1], got[:got.index(surname)]
    if not want_given or not got_given:
        return False
    spelled = [g for g in got_given if len(g) > 1]
    if not spelled:                       # the paper only has initials
        return got_given[0][0] == want_given[0][0]
    for g in spelled:
        for w in want_given:
            if g == w:
                return True
            if min(len(g), len(w)) >= 4 and (g.startswith(w) or w.startswith(g)):
                return True               # Jérémy / Jeremie-style variants
    return False


def starts_with_letter(expression):
    """True for 'r-spin', 'r-KdV'...: the first word is a single letter."""
    return len((norm(expression) or [""])[0]) == 1


def keyword_matches(expression, text):
    """Search expression in text (already normalized, words joined by spaces).
    Substring search, so 'KdV' catches 'mKdV'; but an expression starting with
    a single letter must start a word: 'r-spin' is not in 'four spin'."""
    want = " ".join(norm(expression))
    if starts_with_letter(expression):
        return f" {want}" in f" {text}"
    return want in text


def read_lines(path, kind):
    """Read an authors/ or keywords/ file -> [(label, categories, words), ...].
    words (authors only): the paper must contain one of them, if any."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        cats = DEFAULT_CATS
        # authors: "name | query | cats | words" (query is no longer used)
        # keywords: "expression | cats"
        cat_field = parts[2] if kind == "authors" and len(parts) > 2 else (
            parts[1] if kind == "keywords" and len(parts) > 1 else "")
        if cat_field:
            cats = {c.strip() for c in cat_field.split(",") if c.strip()}
        words = []
        if kind == "authors" and len(parts) > 3:
            words = [w.strip() for w in parts[3].split(",") if norm(w)]
        out.append((parts[0], cats, words))
    return out


# ---------------------------------------------------------------- download

def fetch(url, marker=b"<rss", attempts=3, wait=10):
    """Download one URL with curl (Python's urllib is refused by arXiv).
    The answer is accepted only if it contains marker."""
    for attempt in range(attempts):
        try:
            r = subprocess.run(
                ["curl", "-sS", "-L", "--compressed", "--max-time", "90",
                 "-A", USER_AGENT,
                 "-H", "Accept: application/rss+xml,application/xml;q=0.9,"
                       "text/html;q=0.9,*/*;q=0.8",
                 "-w", "\n%{http_code}", url],
                capture_output=True, timeout=120)
            body, _, code = r.stdout.rpartition(b"\n")
            if r.returncode == 0 and code.strip() == b"200" and marker in body:
                return body
            print(f"  {url}: HTTP {code.decode().strip() or '?'} "
                  f"{r.stderr.decode().strip()}", file=sys.stderr, flush=True)
        except Exception as e:
            print(f"  {url}: {e}", file=sys.stderr, flush=True)
        if attempt + 1 < attempts:
            time.sleep(wait * (attempt + 1))
    return None


def parse_announcements(xml_bytes):
    """Parse one daily announcement feed -> (day or None, list of papers)."""
    root = ET.fromstring(xml_bytes)
    try:
        day = (parsedate_to_datetime(root.findtext("channel/pubDate"))
               .astimezone(NEW_YORK).date())
    except Exception:
        day = None
    papers = []
    for item in root.iter("item"):
        guid = (item.findtext("guid") or "")
        link = (item.findtext("link") or "")
        arxiv_id = ""
        if ":" in guid:
            arxiv_id = guid.rsplit(":", 1)[1]
        elif "/abs/" in link:
            arxiv_id = link.split("/abs/")[1]
        arxiv_id = arxiv_id.split("v")[0] if arxiv_id[:1].isdigit() else arxiv_id
        if not arxiv_id:
            continue

        description = item.findtext("description") or ""
        announce = item.findtext(f"{ARXIV}announce_type") or ""
        if not announce and "Announce Type:" in description:
            announce = description.split("Announce Type:")[1].split("\n")[0]
        announce = announce.strip().lower()

        summary = description
        if "Abstract:" in summary:
            summary = summary.split("Abstract:", 1)[1]
        summary = " ".join(summary.split())

        authors = [a.strip() for a in
                   (item.findtext(f"{DC}creator") or "").split(",") if a.strip()]
        cats = []
        for c in item.findall("category"):
            cats += [t.strip() for t in (c.text or "").split() if t.strip()]

        papers.append({
            "id": arxiv_id,
            "title": " ".join((item.findtext("title") or "").split()),
            "summary": summary,
            "authors": authors,
            "cats": cats,
            "announce": announce,
            "link": link or f"https://arxiv.org/abs/{arxiv_id}",
        })
    return day, papers


class CatchupParser(HTMLParser):
    """Reads a page https://arxiv.org/catchup/<category>/<day>?abs=True."""

    KINDS = (("new", "new"), ("cross", "cross"), ("replace", "replace"))
    FIELDS = {"list-title": "title", "list-authors": "authors",
              "list-subjects": "subjects"}

    def __init__(self):
        super().__init__()
        self.papers, self.text, self.heading = [], "", ""
        self.kind, self.field, self.in_h, self.in_desc = "", None, False, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "h3":
            self.in_h, self.heading = True, ""
        elif tag == "a" and a.get("title") == "Abstract" and a.get("id"):
            self.papers.append({"id": a["id"], "title": "", "summary": "",
                                "authors": [], "subjects": "",
                                "announce": self.kind,
                                "link": f"https://arxiv.org/abs/{a['id']}"})
        elif not self.papers:
            return
        elif tag == "div":
            self.field = next((f for c, f in self.FIELDS.items()
                               if c in classes), None)
        elif tag == "p" and "mathjax" in classes:
            self.field = "summary"
        elif tag == "span" and "descriptor" in classes:
            self.in_desc = True
        elif tag == "a" and self.field == "authors":
            self.papers[-1]["authors"].append("")
        elif tag == "br" and self.field == "summary":
            self.papers[-1]["summary"] += " "

    def handle_endtag(self, tag):
        if tag == "h3":
            self.in_h = False
            head = self.heading.strip().lower()
            self.kind = next((k for start, k in self.KINDS
                              if head.startswith(start)), "")
        elif tag == "span":
            self.in_desc = False
        elif tag in ("div", "p", "dd"):
            self.field = None

    def handle_data(self, data):
        self.text += data
        if self.in_h:
            self.heading += data
        elif self.field and self.papers and not self.in_desc:
            paper = self.papers[-1]
            if self.field == "authors":
                if paper["authors"] and data.strip(" ,\n\t"):
                    paper["authors"][-1] += data
            else:
                paper[self.field] += data


def parse_catchup(html_bytes, day):
    """Parse one catchup page -> list of papers; raises if it looks wrong."""
    parser = CatchupParser()
    parser.feed(html_bytes.decode("utf-8", "replace"))
    parser.close()
    if day.strftime("%d %b %Y") not in parser.text:
        raise ValueError("page is not for the requested day")
    total = re.search(r"Total of (\d+) entries", parser.text)
    if not total or int(total[1]) != len(parser.papers):
        raise ValueError(f"{len(parser.papers)} entries read, "
                         f"{total[1] if total else '?'} expected")
    for p in parser.papers:
        for key in ("title", "summary"):
            p[key] = " ".join(p[key].split())
        p["authors"] = [" ".join(a.split()) for a in p["authors"] if a.strip()]
        p["cats"] = re.findall(r"\(([a-z-]+(?:\.[A-Za-z-]+)?)\)\s*(?:;|$)",
                               p.pop("subjects").strip())
        if p["announce"] != "replace" and not (
                p["title"] and p["authors"] and p["cats"] and p["announce"]):
            raise ValueError(f"incomplete entry {p['id']}")
    return parser.papers


# ------------------------------------------------------------------- store

def load_store():
    if STORE.exists():
        try:
            return json.loads(STORE.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"store unreadable ({e}), starting a new one", file=sys.stderr)
    return {}


def save_store(store):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    STORE.write_text(json.dumps(store, ensure_ascii=False, indent=1,
                                sort_keys=True), encoding="utf-8")


def line_matches(kind, line, paper, text):
    """True if paper (text = its normalized title + abstract) matches line."""
    label, cats, words = line
    if not set(paper["cats"]) & cats:
        return False
    if kind == "keywords":
        return keyword_matches(label, text)
    return (any(name_matches(label, a) for a in paper["authors"])
            and (not words or any(keyword_matches(w, text) for w in words)))


def paper_text(paper):
    return " ".join(norm(paper["title"] + " " + paper["summary"]))


def clean_store(store, rules):
    """Re-check stored matches of the strict lines: single-letter keywords
    ('r-spin') and authors with keywords. Papers left without any match leave
    the store. Returns the number of matches removed."""
    removed = 0
    for paper_id, entry in list(store.items()):
        text = paper_text(entry)
        for feed, (kind, lines) in rules.items():
            stored = entry["feeds"].get(feed, [])
            strict = {l[0] for l in lines if l[0] in stored and
                      (l[2] or (kind == "keywords" and starts_with_letter(l[0])))}
            bad = {label for label in strict
                   if not any(line_matches(kind, l, entry, text)
                              for l in lines if l[0] == label)}
            if not bad:
                continue
            removed += len(bad)
            entry["feeds"][feed] = [l for l in stored if l not in bad]
            if not entry["feeds"][feed]:
                del entry["feeds"][feed]
            entry["matched"] = sorted({l for ls in entry["feeds"].values()
                                       for l in ls})
        if not entry["feeds"]:
            del store[paper_id]
    return removed


def load_days(store):
    """data/days.json: {"2026-12-02": ["hep-th", "math.AG", ...], ...}.
    First run: a day on which papers were stored counts as downloaded."""
    if DAYS.exists():
        try:
            return {d: set(c) for d, c in
                    json.loads(DAYS.read_text(encoding="utf-8")).items()}
        except Exception as e:
            print(f"days.json unreadable ({e}), rebuilding it", file=sys.stderr)
    return {entry_day(e): set(CATEGORIES) for e in store.values()}


def entry_day(entry):
    """arXiv day of a stored paper."""
    return entry.get("announced") or datetime.fromisoformat(
        entry["seen"]).astimezone(NEW_YORK).date().isoformat()


def save_days(days, today):
    oldest = (today - timedelta(days=100)).isoformat()
    DAYS.parent.mkdir(parents=True, exist_ok=True)
    DAYS.write_text(json.dumps({d: sorted(c) for d, c in sorted(days.items())
                                if d >= oldest and c}, indent=1) + "\n",
                    encoding="utf-8")


def missing_pages(days, today):
    """[(day, category)] for past weekdays not completely downloaded."""
    out = []
    for n in range(CATCHUP_DAYS, 0, -1):
        day = today - timedelta(days=n)
        if day.weekday() < 5:
            out += [(day, c) for c in CATEGORIES
                    if c not in days.get(day.isoformat(), set())]
    return out


# ------------------------------------------------------------------- feeds

def build_rss(title, papers):
    rss = ET.Element("rss", version="2.0")
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = title
    ET.SubElement(ch, "link").text = "https://arxiv.org"
    ET.SubElement(ch, "description").text = "arXiv announcements (personal feed)"
    ET.SubElement(ch, "lastBuildDate").text = format_datetime(
        datetime.now(timezone.utc))
    for p in papers:
        url = p.get("link") or f"https://arxiv.org/abs/{p['id']}"
        it = ET.SubElement(ch, "item")
        ET.SubElement(it, "title").text = p["title"]
        ET.SubElement(it, "link").text = url
        ET.SubElement(it, "guid", isPermaLink="true").text = url
        ET.SubElement(it, "pubDate").text = format_datetime(
            datetime.fromisoformat(p["seen"]))
        ET.SubElement(it, "author").text = ", ".join(p["authors"])
        matched = ", ".join(p.get("matched", []))
        late = ""
        if p.get("late"):
            y, m, d = map(int, p["announced"].split("-"))
            late = f" · annoncé le {d} {MOIS[m - 1]} {y}"
        ET.SubElement(it, "description").text = (
            f"<p><b>{escape(', '.join(p['authors']))}</b></p>"
            f"<p><i>Matched: {escape(matched)}"
            f" · {escape(', '.join(p['cats']))}"
            f" · {escape(p.get('announce', ''))}{late}</i></p>"
            f"<p>{escape(p['summary'])}</p>"
            f"<p><a href=\"https://arxiv.org/pdf/{p['id']}\">PDF</a></p>"
        )
    ET.indent(rss)
    return ET.tostring(rss, encoding="unicode", xml_declaration=True)


# -------------------------------------------------------------------- main

def main():
    now = datetime.now(timezone.utc)
    today = now.astimezone(NEW_YORK).date()
    cutoff = now - timedelta(days=MAX_AGE_DAYS)
    store = load_store()
    days = load_days(store)

    # 1. the rules: feed name -> (kind, [(label, categories, words)])
    rules = {}
    for kind in ("authors", "keywords"):
        for path in sorted((ROOT / kind).glob("*.txt")):
            rules[path.stem] = (kind, read_lines(path, kind))
            print(f"{path}: {len(rules[path.stem][1])} lines")

    before = len(store)
    cleaned = clean_store(store, rules)
    if cleaned:
        print(f"Cleaning: {cleaned} stored matches removed,"
              f" {before - len(store)} papers dropped")

    todo = [c for c in CATEGORIES if c not in days.get(today.isoformat(), set())]
    if not todo and not missing_pages(days, today) and not cleaned:
        print(f"Announcements of {today} already downloaded: nothing to do.")
        if not DAYS.exists():
            save_days(days, today)
        return

    # 2a. today's announcements (RSS)
    announced, failures, fetched = [], 0, []
    for cat in todo:
        parsed = None
        for host in RSS_HOSTS:
            data = fetch(host + cat)
            if data:
                try:
                    parsed = parse_announcements(data)
                    break
                except ET.ParseError as e:
                    print(f"  {host + cat}: {e}", file=sys.stderr, flush=True)
        time.sleep(DELAY)
        if parsed is None:
            failures += 1
            print(f"== {cat}: FAILED", flush=True)
            continue
        day, papers = parsed
        day = (day or today).isoformat()
        fetched.append((cat, day, len(papers)))
        papers = [dict(p, announced=day) for p in papers
                  if p["announce"] in ACCEPT_TYPES]
        announced += papers
        print(f"== {cat}: {len(papers)} new/cross announcements ({day})",
              flush=True)

    if failures == len(CATEGORIES):
        sys.exit("All category feeds failed; store and feeds left unchanged.")

    # A day counts as announced once at least one category is not empty
    # (weekends, holidays and late announcements give empty feeds).
    active = {day for _, day, n in fetched if n} | {d for d, c in days.items() if c}
    for cat, day, _ in fetched:
        if day in active:
            days.setdefault(day, set()).add(cat)

    # 2b. missed days (catchup pages); two failures stop the attempt
    late, late_failures, caught = [], 0, {}
    for day, cat in missing_pages(days, today)[:CATCHUP_MAX_PAGES]:
        time.sleep(CATCHUP_DELAY)
        url = f"https://arxiv.org/catchup/{cat}/{day}?abs=True"
        data = fetch(url, marker=b"Catchup results for", attempts=2,
                     wait=CATCHUP_DELAY)
        try:
            if data is None:
                raise ValueError("download failed")
            papers = [dict(p, announced=day.isoformat(), late=True)
                      for p in parse_catchup(data, day)
                      if p["announce"] in ACCEPT_TYPES]
        except Exception as e:
            late_failures += 1
            print(f"== catchup {day} {cat}: FAILED ({e})", flush=True)
            if late_failures == 2:
                break
            continue
        late += papers
        days.setdefault(day.isoformat(), set()).add(cat)
        caught[day.isoformat()] = caught.get(day.isoformat(), 0) + len(papers)
        print(f"== catchup {day} {cat}: {len(papers)} new/cross announcements",
              flush=True)

    # 3. match against the rules, merge into the store
    added, per_feed_new = 0, {}
    for paper in {p["id"]: p for p in late + announced}.values():
        hits = {}
        text = paper_text(paper)
        for feed, (kind, lines) in rules.items():
            for line in lines:
                if line_matches(kind, line, paper, text):
                    hits.setdefault(feed, []).append(line[0])
        if not hits:
            continue
        entry = store.get(paper["id"])
        if entry is None:
            entry = dict(paper, seen=now.isoformat(), feeds={}, matched=[])
            added += 1
        for feed, labels in hits.items():
            entry["feeds"][feed] = sorted(set(entry["feeds"].get(feed, []))
                                          | set(labels))
            per_feed_new[feed] = per_feed_new.get(feed, 0) + 1
        entry["matched"] = sorted({l for ls in entry["feeds"].values() for l in ls})
        store[paper["id"]] = entry

    # 4. drop old papers, save, rebuild every feed
    store = {i: e for i, e in store.items()
             if datetime.fromisoformat(e["seen"]) >= cutoff}
    save_store(store)
    save_days(days, today)

    out_dir = ROOT / "feeds"
    out_dir.mkdir(exist_ok=True)
    report = [f"Last run: {now.strftime('%Y-%m-%d %H:%M UTC')}",
              f"Announcements downloaded: {len(announced)}"
              f" ({failures} category feeds failed)",
              f"New papers stored this run: {added}"]
    for day, count in sorted(caught.items()):
        report.append(f"Caught up: {day} ({count} announcements)")
    if cleaned:
        report.append(f"Cleaned: {cleaned} stored matches removed")
    still = sorted({d.isoformat() for d, _ in missing_pages(days, today)})
    report.append(f"Missed days still to catch up: {', '.join(still) or 'none'}"
                  + (f" ({late_failures} catchup pages failed)"
                     if late_failures else ""))
    report.append("")
    for feed in sorted(rules):
        papers = sorted((e for e in store.values() if feed in e["feeds"]),
                        key=lambda e: e["seen"], reverse=True)[:MAX_ITEMS]
        xml = build_rss(TITLES.get(feed, f"arXiv – {feed}"),
                        [dict(p, matched=p["feeds"][feed]) for p in papers])
        (out_dir / f"{feed}.xml").write_text(xml, encoding="utf-8")
        report.append(f"{feed:14} | {len(papers):4} items"
                      f" | {per_feed_new.get(feed, 0):3} new this run")
        print(f"-> feeds/{feed}.xml ({len(papers)} items)", flush=True)

    # which lines matched something today (helps tuning)
    if added:
        report += ["", "Matched this run:"]
        for entry in sorted(store.values(), key=lambda e: e["seen"],
                            reverse=True)[:60]:
            if entry["seen"] == now.isoformat():
                report.append(f"  {', '.join(entry['matched']):40} | "
                              f"{entry['title'][:70]}")
    (out_dir / "report.txt").write_text("\n".join(report) + "\n",
                                        encoding="utf-8")


if __name__ == "__main__":
    main()
