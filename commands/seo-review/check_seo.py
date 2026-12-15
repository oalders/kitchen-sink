#!/usr/bin/env python3
"""Run the mechanical SEO checks for /seo-review.

  check_seo.py [--html FILE]... [--fragment FILE]... [--noindex-ok FILE]...
               [--url PATH]... [--unlisted PATH]... [--removed PATH]...
               [--redirect FROM TO]... [--robots FILE]... [--sitemap FILE]...
               [--inputs FILE]...

Prints a JSON verdict {findings, counts}. Each finding is
{code, severity, target, line, text}: `target` is the file or URL path as it
was passed, `line` is 1-based or null, and `text` is the line to relay, built
only from the target (control characters replaced), line, counts and fixed
wording, never from page content. Severity is `critical`, `important` or
`minor`; findings are sorted in that order. CODES below lists every check the
script makes, as the code it reports.

The caller makes the judgement calls and passes them as inputs:

--html FILE       a whole page (rendered output or a standalone document), so
                  a missing <title>, description, <h1>, canonical, Open Graph
                  tag, twitter:card, viewport or lang is a finding.
--fragment FILE   a layout, partial or component: only what is present is
                  checked, nothing is reported missing.
--noindex-ok FILE a --html or --fragment file that is meant to carry noindex.
--url PATH        a URL path (or full URL) the change adds or renames to,
                  checked as a slug. Route placeholders (`:id`, `[slug]`, `{slug}`,
                  `<int:id>`, `*`) are skipped, except that a final
                  placeholder named like an id is reported `slug-opaque-id`.
--unlisted PATH   a --url path that is meant to stay out of the sitemap.
--removed PATH    a URL path the change renames away or deletes.
--redirect F T    a permanent redirect the change adds or already has. F is
                  one exact URL, matched to --removed by path (for a
                  wildcard rule, pass one pair per removed path it covers);
                  a T given as a full URL is taken to be on another site. A
                  pair that differs only by a trailing slash or a query is
                  a normalising redirect, not a loop.
--robots FILE     a robots.txt.
--sitemap FILE    an XML sitemap or sitemap index, in UTF-8.
--inputs FILE     a JSON object giving any of the inputs above without a
                  shell: keys `html`, `fragment`, `noindex_ok`, `url`,
                  `unlisted`, `removed`, `robots` and `sitemap` are lists of
                  strings, `redirect` a list of [FROM, TO] pairs. They add to
                  the flags. Use it for any value that comes from a diff or a
                  fetched page.

Inputs are also checked against each other. A root-relative link, or a
canonical, that points at a --removed path is reported. With a --sitemap, a
--removed path still listed is reported, and so is a --url path that is not
listed, unless it is --unlisted, holds a route placeholder, or any --sitemap
is an index or invalid (the listing is then incomplete). hreflang alternates
are checked for a return link between the pages given, matched by canonical.

A .jsx, .tsx, .js, .ts or .mdx page is read as JSX: any value holding `{` is
dynamic, <Link>, <Image>, <Head> and <Script> are read as <a>, <img>, <head>
and <script>, and JSON-LD is not checked. A page whose tags
come from a metadata API has nothing to check in source; pass its rendered
output instead.

A value that holds template syntax ({{ }}, {% %}, <% %>, ${ }, <? ?>, {name})
is dynamic: it counts as present, and its length, URL form and JSON validity
are not checked.

Exit 0 with no findings; 1 with findings; 2, with one line on stderr, when a
file can't be read, an --inputs FILE is not the object described above, an
input file is over 5 MB, a --noindex-ok FILE is not a --html or --fragment
file, or an --unlisted PATH is not a --url path.
"""

import argparse
import datetime
import json
import re
import sys
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import unquote

CODES = {
    # slugs (--url)
    "slug-uppercase": "important",
    "slug-chars": "important",
    "slug-underscore": "minor",
    "slug-non-ascii": "minor",
    "slug-hyphens": "minor",
    "slug-long": "minor",
    "slug-date": "minor",
    "slug-opaque-id": "minor",
    "slug-extension": "minor",
    "slug-depth": "minor",
    "slug-query": "minor",
    "slug-trailing-slash-mixed": "minor",
    # renames (--removed, --redirect)
    "removed-no-redirect": "important",
    "redirect-loop": "critical",
    "redirect-to-removed": "important",
    "redirect-chain": "minor",
    "link-to-removed": "important",
    "link-to-redirect": "minor",
    "canonical-to-removed": "important",
    # pages (--html, --fragment)
    "noindex": "critical",
    "title-missing": "important",
    "title-empty": "important",
    "title-multiple": "important",
    "title-duplicate": "important",
    "title-long": "minor",
    "title-short": "minor",
    "description-missing": "important",
    "description-empty": "important",
    "description-duplicate": "important",
    "description-multiple": "minor",
    "description-long": "minor",
    "description-short": "minor",
    "canonical-multiple": "important",
    "canonical-missing": "minor",
    "canonical-relative": "minor",
    "h1-missing": "important",
    "h1-multiple": "minor",
    "heading-skip": "minor",
    "heading-empty": "minor",
    "og-image-missing": "important",
    "og-relative-url": "important",
    "og-missing": "minor",
    "og-url-mismatch": "minor",
    "twitter-card-missing": "minor",
    "jsonld-invalid": "important",
    "jsonld-no-context": "minor",
    "jsonld-no-type": "minor",
    "img-alt-missing": "minor",
    "anchor-generic": "minor",
    "html-lang-missing": "minor",
    "viewport-missing": "minor",
    "body-no-text": "important",
    "hreflang-relative": "important",
    "hreflang-duplicate": "important",
    "hreflang-no-return": "important",
    "hreflang-invalid": "minor",
    "hreflang-no-self": "minor",
    # robots.txt (--robots)
    "robots-disallow-all": "critical",
    "robots-disallow-searchbot": "critical",
    "robots-syntax": "minor",
    "robots-no-sitemap": "minor",
    # sitemaps (--sitemap)
    "sitemap-invalid": "important",
    "sitemap-loc-relative": "important",
    "sitemap-missing-url": "important",
    "sitemap-stale-url": "important",
    "sitemap-duplicate-loc": "minor",
    "sitemap-lastmod-format": "minor",
}
RANK = {"critical": 0, "important": 1, "minor": 2}

TITLE_MAX, TITLE_MIN = 60, 15
DESCRIPTION_MAX, DESCRIPTION_MIN = 160, 50
SLUG_MAX, DEPTH_MAX = 60, 4
BODY_MIN = 50

SCHEME_HOST = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*")
# A segment holding any route-parameter syntax: `:id`, `:id?`, `:name.:ext`,
# `[slug]`, `{slug}`, `<int:id>`, `*`.
PLACEHOLDER = re.compile(r"(?:^|[.\-]):\w|[\[{<*]")
PAGINATION = {"page", "p"}
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
XML_ENCODING = re.compile(r"^<\?xml[^>]*\bencoding\s*=\s*[\"']([^\"']*)[\"']")
ID_NAME = re.compile(r"^(id|uuid|\w*_id|\w*I[dD])$")
EXTENSION = re.compile(r"\.(html?|php|aspx?|jsp|cfm)$", re.I)
YEAR = re.compile(r"^(19|20)\d{2}$")
YEAR_IN = re.compile(r"(^|-)(19|20)\d{2}(-|$)")
OPAQUE = re.compile(r"^(\d+|[0-9a-f]{16,}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12})$", re.I)
SAFE = re.compile(r"^[A-Za-z0-9_.~-]*$")
# JSON-LD is full of single braces, so it gets the pattern without {name}.
TEMPLATE_STRICT = re.compile(r"\{\{|\{%|<%|\$\{|<\?")
TEMPLATE = re.compile(r"\{\{|\{%|<%|\$\{|<\?|\{[\w.]+\}")
JSX_DYNAMIC = re.compile(r"\{|<\?")
JSX_EXTENSIONS = (".jsx", ".tsx", ".js", ".ts", ".mdx")
JSX_TAGS = {"Link": "a", "Image": "img", "Head": "head", "Script": "script"}
JSX_TAG = re.compile(r"<(/?)(%s)\b" % "|".join(JSX_TAGS))
ABSOLUTE = re.compile(r"^https?://", re.I)
HREFLANG = re.compile(r"^([a-z]{2,3}(-[a-z0-9]{2,8})*|x-default)$")
LASTMOD = re.compile(
    r"^\d{4}(-\d{2}(-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2}))?)?)?$"
)


def valid_lastmod(value):
    if not LASTMOD.match(value):
        return False
    try:
        datetime.date(*(int(part) for part in (value[:10] + "-01-01").split("-")[:3]))
    except ValueError:
        return False
    return True


GENERIC_ANCHORS = {"click here", "here", "read more", "more", "learn more", "link", "this"}
SEARCH_BOTS = {"googlebot", "bingbot"}
OG_REQUIRED = ("og:title", "og:description", "og:url", "og:type")
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
CAPTURED = HEADINGS | {"title", "a", "body"}


def finding(code, target, text, line=None):
    shown = CONTROL.sub("?", target)
    where = f"{shown}:{line}" if line else shown
    return {
        "code": code,
        "severity": CODES[code],
        "target": target,
        "line": line,
        "text": f"{where}: {text}",
    }


# --- slugs -----------------------------------------------------------------


def url_path(raw):
    """Return (path, has_query) for a URL path or a full URL."""
    path = SCHEME_HOST.sub("", raw).partition("#")[0]
    path, _, query = path.partition("?")
    return path, bool(query)


def path_key(url):
    """The path of a URL or URL path, for comparing one input with another."""
    return url_path(url)[0].rstrip("/") or "/"


def has_placeholder(raw):
    return any(PLACEHOLDER.search(s) for s in url_path(raw)[0].split("/") if s)


def check_slug(raw):
    out = []

    def add(code, text):
        out.append(finding(code, raw, text))

    path, has_query = url_path(raw)
    if has_query:
        add("slug-query", "query string in a content URL; use a path segment")
    segments = [s for s in path.split("/") if s]
    if len(segments) > DEPTH_MAX:
        add("slug-depth", f"{len(segments)} path segments; more than {DEPTH_MAX} buries the page")
    if not segments:
        return out
    last_is_word = not PLACEHOLDER.search(segments[-1])
    words = [unquote(s) for s in segments if not PLACEHOLDER.search(s)]
    if last_is_word and EXTENSION.search(words[-1]):
        add("slug-extension", "file extension in the URL; serve the page without it")
        words[-1] = EXTENSION.sub("", words[-1])
    if any(c.isupper() for w in words for c in w):
        add("slug-uppercase", "uppercase letters; URLs are case-sensitive, so this can split into duplicates")
    if any(w.isascii() and not SAFE.match(w) for w in words):
        add("slug-chars", "spaces or punctuation that must be percent-encoded; use lowercase words and hyphens")
    if any(not w.isascii() for w in words):
        add("slug-non-ascii", "non-ASCII characters; they are percent-encoded when shared")
    if any("_" in w for w in words):
        add("slug-underscore", "underscores; search engines split words on hyphens, not underscores")
    if any(w.startswith("-") or w.endswith("-") or "--" in w for w in words):
        add("slug-hyphens", "leading, trailing or doubled hyphens")
    if any(len(w) > SLUG_MAX for w in words):
        add("slug-long", f"a segment longer than {SLUG_MAX} characters")
    if any(YEAR.match(w) for w in words) or (last_is_word and YEAR_IN.search(words[-1])):
        add("slug-date", "a year in the URL; it goes stale when the page is updated")
    elif last_is_word and OPAQUE.match(words[-1]) and not (
        words[-1].isdigit() and len(segments) > 1 and segments[-2].lower() in PAGINATION
    ):
        add("slug-opaque-id", "the last segment is an opaque id; add descriptive words")
    elif not last_is_word and any(
        ID_NAME.match(n) for n in re.findall(r"[A-Za-z_]\w*", segments[-1])
    ):
        add("slug-opaque-id", "the route ends in an id parameter; use a descriptive slug")
    return out


def check_trailing_slashes(urls):
    paths = [(raw, url_path(raw)[0]) for raw in urls]
    paths = [(raw, p) for raw, p in paths if p.strip("/") and not EXTENSION.search(p)]
    with_slash = [raw for raw, p in paths if p.endswith("/")]
    without = [raw for raw, p in paths if not p.endswith("/")]
    if not with_slash or not without:
        return []
    odd, rest = (with_slash, without) if len(with_slash) <= len(without) else (without, with_slash)
    return [
        finding(
            "slug-trailing-slash-mixed",
            raw,
            f"trailing slash differs from the other {len(rest)} URL(s) given; pick one form",
        )
        for raw in odd
    ]


# --- renames ---------------------------------------------------------------


def norm(url):
    return url.partition("#")[0].partition("?")[0].rstrip("/") or "/"


def check_redirects(removed, redirects):
    out = []
    # Sources and removed URLs are this site's, so they match by path; a target
    # keeps its host, so one on another site never matches a path here.
    # A pair such as `/a` -> `/a/` normalises one URL; it is no hop in a chain.
    table = {
        path_key(src): norm(dst)
        for src, dst in redirects
        if src == dst or path_key(src) != norm(dst)
    }
    sources = {path_key(src) for src, _ in redirects}
    gone = {path_key(p) for p in removed}
    for raw in removed:
        if path_key(raw) not in sources:
            out.append(
                finding("removed-no-redirect", raw, "URL removed or renamed with no permanent redirect")
            )
    for raw_src, _ in redirects:
        src = path_key(raw_src)
        if src not in table:
            continue
        dst = table[src]
        seen, cur, loop = {src}, dst, False
        while True:
            if cur in seen:
                loop = True
                break
            if cur not in table:
                break
            seen.add(cur)
            cur = table[cur]
        if loop:
            out.append(finding("redirect-loop", raw_src, "redirect loops back on itself"))
        elif dst in table:
            out.append(
                finding("redirect-chain", raw_src, "redirect target is itself redirected; point it at the final URL")
            )
        elif dst in gone:
            out.append(finding("redirect-to-removed", raw_src, "redirect target is a removed URL"))
    return out


# --- pages -----------------------------------------------------------------


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.metas, self.links, self.no_alt = [], [], []
        self.open, self.done = [], []
        self.html_seen, self.lang = False, ""
        self.skip = self.svg = self.scripts = self.noscript = 0

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        line = self.getpos()[0]
        if tag == "html":
            self.html_seen, self.lang = True, a.get("lang", "").strip()
        elif tag == "meta":
            self.metas.append((line, a))
        elif tag == "link":
            self.links.append((line, a))
        elif tag == "img":
            if "alt" not in a:
                self.no_alt.append(line)
            else:
                self.handle_data(a["alt"])
        elif tag == "svg":
            self.svg += 1
        elif tag == "noscript":
            self.noscript += 1
        kind = a.get("type", "").partition(";")[0].strip().lower()
        jsonld = tag == "script" and kind == "application/ld+json"
        if tag in ("script", "style") and not jsonld:
            self.skip += 1
            self.scripts += tag == "script"
        if jsonld or (tag in CAPTURED and not (tag == "title" and self.svg)):
            if not jsonld:
                # None of these elements nests in itself, so a new one ends the
                # last; that also keeps the open list short on unclosed tags.
                self.end_capture(tag)
            self.open.append({"tag": tag, "line": line, "parts": [], "dynamic": False, "attrs": a})

    def handle_endtag(self, tag):
        if tag == "svg" and self.svg:
            self.svg -= 1
        if tag == "noscript" and self.noscript:
            self.noscript -= 1
        if self.end_capture(tag):
            return
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def end_capture(self, tag):
        for i in range(len(self.open) - 1, -1, -1):
            if self.open[i]["tag"] == tag:
                self.done.append(self.open.pop(i))
                return True
        return False

    def handle_data(self, data):
        if self.skip:
            return
        if self.open and self.open[-1]["tag"] == "script":
            self.open[-1]["parts"].append(data)  # JSON-LD is not page text
            return
        for cap in self.open:
            # <noscript> text is not what a crawler that runs scripts indexes.
            if not (self.noscript and cap["tag"] == "body"):
                cap["parts"].append(data)

    def handle_pi(self, data):
        for cap in self.open:
            cap["dynamic"] = True

    def captured(self, *tags):
        caps = [c for c in self.done + self.open if c["tag"] in tags]
        return sorted(caps, key=lambda c: c["line"])

    def meta(self, *names):
        return [
            (line, a.get("content", ""))
            for line, a in self.metas
            if (a.get("name") or a.get("property") or "").strip().lower() in names
        ]


def raw_text(cap):
    return "".join(cap["parts"])


def text_of(cap):
    return " ".join(raw_text(cap).split())


def is_dynamic(cap, pattern):
    return cap["dynamic"] or bool(pattern.search(raw_text(cap)))


def literal(value, pattern):
    """The stripped value, or None when it is empty or holds template syntax."""
    value = value.strip()
    return None if not value or pattern.search(value) else value


def check_length(out, target, kind, line, value, most, least):
    if len(value) > most:
        out.append(finding(f"{kind}-long", target, f"{kind} is {len(value)} characters; over {most} is truncated in results", line))
    elif len(value) < least:
        out.append(finding(f"{kind}-short", target, f"{kind} is {len(value)} characters; under {least} says little", line))


def check_jsonld(out, target, cap, jsx):
    raw = raw_text(cap)
    line = cap["line"]
    if jsx or cap["dynamic"] or TEMPLATE_STRICT.search(raw):
        return
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        out.append(finding("jsonld-invalid", target, "JSON-LD block is not valid JSON", line))
        return
    nodes = data if isinstance(data, list) else [data]
    if not nodes or any(not isinstance(n, dict) for n in nodes):
        out.append(finding("jsonld-invalid", target, "JSON-LD block is not an object or a list of objects", line))
        return
    if any("@context" not in n for n in nodes):
        out.append(finding("jsonld-no-context", target, "JSON-LD object has no @context", line))
    items = []
    for n in nodes:
        graph = n.get("@graph")
        items += graph if isinstance(graph, list) else [n]
    if any(isinstance(i, dict) and "@type" not in i for i in items):
        out.append(finding("jsonld-no-type", target, "JSON-LD object has no @type", line))


def check_page(target, source, full, noindex_ok, jsx=False):
    """Return (findings, info), info holding what the cross-page checks need."""
    pattern = JSX_DYNAMIC if jsx else TEMPLATE
    if jsx:
        source = JSX_TAG.sub(lambda m: f"<{m.group(1)}{JSX_TAGS[m.group(2)]}", source)
    page = Page()
    page.feed(source)
    page.close()
    out = []

    def is_dyn(cap):
        return is_dynamic(cap, pattern)

    def lit(value):
        return literal(value, pattern)

    def add(code, text, line=None):
        out.append(finding(code, target, text, line))

    # robots meta
    if not noindex_ok:
        for line, content in page.meta("robots", "googlebot", "bingbot"):
            directives = {d.strip().lower() for d in content.split(",")}
            if directives & {"noindex", "none"}:
                add("noindex", "noindex on this page; pass --noindex-ok if that is intended", line)

    # title
    title = None
    titles = page.captured("title")
    if full and not titles:
        add("title-missing", "no <title>")
    if len(titles) > 1:
        add("title-multiple", f"{len(titles)} <title> elements", titles[1]["line"])
    if titles and not is_dyn(titles[0]):
        title = text_of(titles[0])
        if not title:
            add("title-empty", "<title> is empty", titles[0]["line"])
            title = None
        else:
            check_length(out, target, "title", titles[0]["line"], title, TITLE_MAX, TITLE_MIN)

    # description
    description = None
    descriptions = page.meta("description")
    if full and not descriptions:
        add("description-missing", "no meta description")
    if len(descriptions) > 1:
        add("description-multiple", f"{len(descriptions)} meta descriptions", descriptions[1][0])
    if descriptions:
        line, content = descriptions[0]
        if not content.strip():
            add("description-empty", "meta description is empty", line)
        elif lit(content):
            description = " ".join(content.split())
            check_length(out, target, "description", line, description, DESCRIPTION_MAX, DESCRIPTION_MIN)

    # canonical
    canonicals = [
        (line, a.get("href", ""))
        for line, a in page.links
        if "canonical" in a.get("rel", "").lower().split()
    ]
    if full and not canonicals:
        add("canonical-missing", "no canonical link")
    if len(canonicals) > 1:
        add("canonical-multiple", f"{len(canonicals)} canonical links; search engines ignore them all", canonicals[1][0])
    canonical = lit(canonicals[0][1]) if canonicals else None
    if canonical and not ABSOLUTE.match(canonical):
        add("canonical-relative", "canonical URL is not absolute", canonicals[0][0])

    # headings
    headings = page.captured(*HEADINGS)
    h1s = [h for h in headings if h["tag"] == "h1"]
    if full and not h1s:
        add("h1-missing", "no <h1>")
    if len(h1s) > 1:
        add("h1-multiple", f"{len(h1s)} <h1> elements", h1s[1]["line"])
    previous = None
    for h in headings:
        level = int(h["tag"][1])
        if previous and level > previous + 1:
            add("heading-skip", f"<h{level}> follows <h{previous}>, skipping a level", h["line"])
        previous = level
        if not is_dyn(h) and not text_of(h):
            add("heading-empty", f"<{h['tag']}> has no text", h["line"])

    # Open Graph and Twitter
    if full:
        if not page.meta("og:image"):
            add("og-image-missing", "no og:image; shared links get no preview image")
        for name in OG_REQUIRED:
            if not page.meta(name):
                add("og-missing", f"no {name}")
        if not page.meta("twitter:card"):
            add("twitter-card-missing", "no twitter:card")
    for name in ("og:image", "og:url"):
        for line, content in page.meta(name):
            value = lit(content)
            if value and not ABSOLUTE.match(value):
                add("og-relative-url", f"{name} is not an absolute URL; scrapers will not resolve it", line)
    og_urls = page.meta("og:url")
    og_url = lit(og_urls[0][1]) if og_urls else None
    if og_url and canonical and og_url.rstrip("/") != canonical.rstrip("/"):
        add("og-url-mismatch", "og:url differs from the canonical URL", og_urls[0][0])

    # structured data
    for cap in page.captured("script"):
        check_jsonld(out, target, cap, jsx)

    # hreflang
    alternates = [
        (line, a.get("hreflang", "").strip().lower(), a.get("href", ""))
        for line, a in page.links
        if "alternate" in a.get("rel", "").lower().split() and "hreflang" in a
    ]
    languages = set()
    for line, language, href in alternates:
        if lit(language):
            if not HREFLANG.match(language):
                add("hreflang-invalid", "hreflang value is not a language code or x-default", line)
            if language in languages:
                add("hreflang-duplicate", "a second alternate for the same hreflang value", line)
            languages.add(language)
        value = lit(href)
        if value and not ABSOLUTE.match(value):
            add("hreflang-relative", "hreflang alternate is not an absolute URL", line)
    alternate_urls = {lit(href).rstrip("/") for _, _, href in alternates if lit(href)}
    all_literal = len(alternate_urls) == len({href for _, _, href in alternates})
    own = canonical.rstrip("/") if canonical and ABSOLUTE.match(canonical) else None
    if alternates and own and all_literal and own not in alternate_urls:
        add("hreflang-no-self", "no hreflang alternate points at this page's canonical URL", alternates[0][0])

    # images and links
    if page.no_alt:
        add("img-alt-missing", f"{len(page.no_alt)} <img> without an alt attribute", page.no_alt[0])
    links = []
    for a in page.captured("a"):
        if not is_dyn(a) and text_of(a).lower().strip(" .!>»→") in GENERIC_ANCHORS:
            add("anchor-generic", "link text says nothing about its target", a["line"])
        href = lit(a["attrs"].get("href", ""))
        if href and href.startswith("/") and not href.startswith("//"):
            links.append((a["line"], href))

    # document
    if full:
        if page.html_seen and not page.lang:
            add("html-lang-missing", "<html> has no lang attribute")
        if not page.meta("viewport"):
            add("viewport-missing", "no viewport meta tag; the page fails mobile-friendly checks")
        bodies = page.captured("body")
        if bodies and page.scripts and not jsx and not is_dyn(bodies[0]):
            if len(text_of(bodies[0])) < BODY_MIN:
                add(
                    "body-no-text",
                    f"under {BODY_MIN} characters of text in the HTML; the content is likely rendered by JavaScript",
                    bodies[0]["line"],
                )
    info = {
        "target": target,
        "full": full,
        "title": title,
        "description": description,
        "canonical": canonical,
        "canonical_line": canonicals[0][0] if canonicals else None,
        "own": own,
        "alternates": alternate_urls,
        "links": links,
    }
    return out, info


def check_duplicates(code, label, values):
    """values: [(target, literal value or None)] for whole pages, in input order."""
    out, first = [], {}
    for target, value in values:
        if value is None:
            continue
        if value in first:
            out.append(finding(code, target, f"same {label} as {first[value]}"))
        else:
            first[value] = target
    return out


def check_hreflang_returns(infos):
    by_url = {}
    for info in infos:
        if info["own"]:
            by_url.setdefault(info["own"], info)
    out = []
    for info in infos:
        if not info["own"]:
            continue
        for url in sorted(info["alternates"] - {info["own"]}):
            other = by_url.get(url)
            if other and info["own"] not in other["alternates"]:
                out.append(
                    finding(
                        "hreflang-no-return",
                        info["target"],
                        f"hreflang alternate {other['target']} has no alternate pointing back",
                    )
                )
    return out


def check_links_to_removed(infos, removed, redirects):
    gone = {path_key(p) for p in removed}
    redirected = {path_key(src) for src, _ in redirects}
    out = []
    for info in infos:
        target = info["target"]
        for line, href in info["links"]:
            key = path_key(href)
            if key in redirected:
                out.append(finding("link-to-redirect", target, "link to a redirected URL; link to its target instead", line))
            elif key in gone:
                out.append(finding("link-to-removed", target, "link to a removed URL", line))
        if info["canonical"] and path_key(info["canonical"]) in gone | redirected:
            out.append(finding("canonical-to-removed", target, "canonical points at a removed or redirected URL", info["canonical_line"]))
    return out


# --- robots.txt ------------------------------------------------------------


def check_robots(target, source):
    out, groups = [], []
    group, in_agents, has_sitemap = None, False, False
    for number, raw in enumerate(source.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if not sep:
            out.append(finding("robots-syntax", target, "line is not a `field: value` pair", number))
        elif key == "user-agent":
            if not in_agents:
                group = {"agents": set(), "rules": []}
                groups.append(group)
            group["agents"].add(value.lower())
            in_agents = True
        elif key == "sitemap":
            has_sitemap = True
        else:
            in_agents = False
            if key in ("allow", "disallow"):
                if group is None:
                    out.append(finding("robots-syntax", target, "rule before any User-agent line", number))
                else:
                    group["rules"].append((key, value, number))
    # Groups naming the same crawler are one group (RFC 9309).
    by_agent = {}
    for group in groups:
        for agent in group["agents"]:
            by_agent.setdefault(agent, []).extend(group["rules"])
    for agent in ["*"] + sorted(SEARCH_BOTS):
        rules = by_agent.get(agent, [])
        blocked = [n for key, value, n in rules if key == "disallow" and value in ("/", "/*")]
        if not blocked or any(key == "allow" and value == "/" for key, value, _ in rules):
            continue
        if agent == "*":
            out.append(finding("robots-disallow-all", target, "Disallow: / for every crawler blocks the whole site", blocked[0]))
        else:
            out.append(finding("robots-disallow-searchbot", target, f"Disallow: / for {agent} blocks the whole site", blocked[0]))
    if not has_sitemap:
        out.append(finding("robots-no-sitemap", target, "no Sitemap line"))
    return out


# --- sitemaps --------------------------------------------------------------


def check_sitemap(target, data):
    """Return (findings, locs), locs being None for an index or an invalid file."""

    def invalid(text):
        return [finding("sitemap-invalid", target, text)], None

    # Refuse entity declarations rather than expand them. The check reads the
    # text the parser will see, so only UTF-8 is accepted.
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return invalid("sitemap is not UTF-8")
    declared = XML_ENCODING.match(text)
    if "\x00" in text or (declared and declared.group(1).lower() not in ("utf-8", "utf8")):
        return invalid("sitemap is not UTF-8")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.I):
        return invalid("sitemap declares a DOCTYPE or entities")
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except (ET.ParseError, ValueError, RecursionError):
        return invalid("sitemap is not well-formed XML")
    namespace, _, name = root.tag.rpartition("}")
    if name not in ("urlset", "sitemapindex"):
        return invalid("root element is neither <urlset> nor <sitemapindex>")
    prefix = namespace + "}" if namespace else ""
    locs = [(e.text or "").strip() for e in root.iter(prefix + "loc")]
    lastmods = [(e.text or "").strip() for e in root.iter(prefix + "lastmod")]
    out = []
    relative = sum(1 for loc in locs if not ABSOLUTE.match(loc))
    if relative:
        out.append(finding("sitemap-loc-relative", target, f"{relative} <loc> value(s) are not absolute URLs"))
    duplicates = len(locs) - len(set(locs))
    if duplicates:
        out.append(finding("sitemap-duplicate-loc", target, f"{duplicates} duplicate <loc> value(s)"))
    bad = sum(1 for value in lastmods if not valid_lastmod(value))
    if bad:
        out.append(finding("sitemap-lastmod-format", target, f"{bad} <lastmod> value(s) are not W3C datetimes (YYYY-MM-DD)"))
    return out, locs if name == "urlset" else None


def check_sitemap_urls(listings, urls, unlisted, removed):
    """listings: one list of <loc> values per --sitemap, None when it can't be read as a full list."""
    listed = {path_key(loc) for locs in listings if locs is not None for loc in locs}
    out = []
    for raw in removed:
        if path_key(raw) in listed:
            out.append(finding("sitemap-stale-url", raw, "removed URL is still in the sitemap"))
    if not listings or any(locs is None for locs in listings):
        return out
    skip = {path_key(raw) for raw in unlisted}
    for raw in urls:
        key = path_key(raw)
        if key not in listed and key not in skip and not has_placeholder(raw):
            out.append(finding("sitemap-missing-url", raw, "not in the sitemap; add it, or pass --unlisted if it should stay out"))
    return out


# --- main ------------------------------------------------------------------


MAX_FILE = 5 * 1024 * 1024


class Unreadable(Exception):
    pass


def read(path):
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE + 1)
    except OSError:
        raise Unreadable(path) from None
    if len(data) > MAX_FILE:
        raise Unreadable(f"{path} (over 5 MB)")
    return data


INPUT_LISTS = ("html", "fragment", "noindex_ok", "url", "unlisted", "removed", "robots", "sitemap")


class BadInputs(Exception):
    pass


def load_inputs(args, path):
    """Add an --inputs file's values to the parsed flags."""
    try:
        data = json.loads(read(path).decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise BadInputs(path) from None
    if not isinstance(data, dict) or set(data) - set(INPUT_LISTS) - {"redirect"}:
        raise BadInputs(path)
    for key in INPUT_LISTS:
        values = data.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise BadInputs(path)
        getattr(args, key).extend(values)
    pairs = data.get("redirect", [])
    if not isinstance(pairs, list) or not all(
        isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) for v in p) for p in pairs
    ):
        raise BadInputs(path)
    args.redirect.extend(pairs)


def run(args):
    try:
        for path in args.inputs:
            load_inputs(args, path)
    except Unreadable as error:
        print(f"check_seo: cannot read {error}", file=sys.stderr)
        return 2
    except BadInputs:
        print("check_seo: --inputs file is not a JSON object of the documented keys", file=sys.stderr)
        return 2
    # A file named twice is one page, not two with the same title.
    pages = list(dict([(p, False) for p in args.fragment] + [(p, True) for p in args.html]).items())
    known = {p for p, _ in pages}
    for path in args.noindex_ok:
        if path not in known:
            print(f"check_seo: --noindex-ok {CONTROL.sub('?', path)} is not a --html or --fragment file", file=sys.stderr)
            return 2
    for raw in args.unlisted:
        if raw not in args.url:
            print(f"check_seo: --unlisted {CONTROL.sub('?', raw)} is not a --url path", file=sys.stderr)
            return 2
    findings = []
    try:
        infos = []
        for path, full in pages:
            source = read(path).decode("utf-8-sig", errors="replace")
            jsx = path.lower().endswith(JSX_EXTENSIONS)
            found, info = check_page(path, source, full, path in args.noindex_ok, jsx)
            findings += found
            infos.append(info)
        whole = [info for info in infos if info["full"]]
        findings += check_duplicates("title-duplicate", "<title>", [(i["target"], i["title"]) for i in whole])
        findings += check_duplicates(
            "description-duplicate", "meta description", [(i["target"], i["description"]) for i in whole]
        )
        findings += check_hreflang_returns(infos)
        findings += check_links_to_removed(infos, args.removed, args.redirect)
        for raw in args.url:
            findings += check_slug(raw)
        findings += check_trailing_slashes(args.url)
        findings += check_redirects(args.removed, args.redirect)
        for path in args.robots:
            findings += check_robots(path, read(path).decode("utf-8-sig", errors="replace"))
        listings = []
        for path in args.sitemap:
            found, locs = check_sitemap(path, read(path))
            findings += found
            listings.append(locs)
        findings += check_sitemap_urls(listings, args.url, args.unlisted, args.removed)
    except Unreadable as error:
        print(f"check_seo: cannot read {error}", file=sys.stderr)
        return 2
    findings.sort(key=lambda f: RANK[f["severity"]])
    counts = {severity: 0 for severity in RANK}
    for f in findings:
        counts[f["severity"]] += 1
    json.dump({"findings": findings, "counts": counts}, sys.stdout, indent=2)
    print()
    return 1 if findings else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for flag in ("--html", "--fragment", "--noindex-ok", "--robots", "--sitemap", "--inputs"):
        parser.add_argument(flag, action="append", default=[], metavar="FILE")
    for flag in ("--url", "--unlisted", "--removed"):
        parser.add_argument(flag, action="append", default=[], metavar="PATH")
    parser.add_argument("--redirect", action="append", default=[], nargs=2, metavar=("FROM", "TO"))
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
