#!/usr/bin/env python3
"""Fetch a site's rendered pages for /seo-review, without a shell in the loop.

Usage:
  fetch_pages.py --site URL --out DIR --paths FILE [--site-files]
                 [--timeout SECONDS] [--user-agent NAME]

--site URL     the origin to fetch from: `http://` or `https://`, a host, an
               optional port, and nothing else (no user, path, query).
--out DIR      where to save; created if missing.
--paths FILE   a JSON list of URL paths to fetch, such as ["/", "/about"].
               Write it with a file tool, so a path taken from a diff never
               passes through a shell.
--site-files   also fetch /robots.txt and /sitemap.xml.
--timeout N    seconds allowed for one whole fetch: connection, headers,
               redirects and body (default 20, at most 3600). The limit is
               a Unix alarm, so call `fetch` from the main thread only.
--user-agent NAME
               fetch as one of the crawlers in AGENTS below (`GPTBot`,
               `ClaudeBot`, `PerplexityBot`) instead of as this script.

A path is fetched only if it is `/` followed by letters, digits and
`. _ ~ % / -`, with no empty, `.` or `..` segment, percent-encoded or not; so
it carries no query, no host and nothing a shell or a URL parser reads
specially. A redirect is followed only to the same scheme, host and port, at
most 5 times, and the body sent with it is not read. A response over 5 MB, or
one that is not a 2xx, is not saved.

Pages are saved as `page-NNN.html`, numbered by position in the list, never
named from the path. Two files describe the result:

  manifest.json  {"site": URL,
                  "pages": [{"path", "file", "status", "redirected"}, ...],
                  "failed": [{"index", "path", "reason"}, ...]}
                 `redirected` is true when the saved page is the one the
                 path redirects to. `path` is null for a path that was
                 refused, so the refused text is never repeated; a failed
                 --site-files fetch has a null `index`. `reason` is one of
                 REASONS below, or `http-NNN`.
  inputs.json    the saved files as `html`, `robots` and `sitemap` lists, in
                 the form `check_seo.py --inputs` reads.

The manifest is also printed on stdout.

Exit status: 0 every path was saved, 1 some were not (see `failed`), 2 the
arguments are unusable or a file can't be read or written.
"""

import argparse
import http.client
import json
import math
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
MAX_PATHS = 200
MAX_TIMEOUT = 3600
PATH = re.compile(r"^/[A-Za-z0-9._~%/-]*$")
SITE_FILES = (("robots", "/robots.txt", "robots.txt"), ("sitemap", "/sitemap.xml", "sitemap.xml"))
REASONS = ("invalid-path", "redirect-off-site", "too-many-redirects", "too-large", "timeout", "error")
DEFAULT_PORTS = {"http": 80, "https": 443}
AGENTS = {
    "default": "seo-review-fetch",
    "GPTBot": "GPTBot/1.2 (+https://openai.com/gptbot)",
    "ClaudeBot": "ClaudeBot/1.0 (+claudebot@anthropic.com)",
    "PerplexityBot": "PerplexityBot/1.0 (+https://perplexity.ai/perplexitybot)",
}


class Refused(Exception):
    """A fetch that stopped for one of REASONS."""


def valid_path(path):
    if not isinstance(path, str) or not PATH.fullmatch(path):
        return False
    segments = [urllib.parse.unquote(seg) for seg in path.split("/")[1:]]
    middle = segments[:-1] if segments[-1] == "" else segments
    return path == "/" or all(
        seg not in ("", ".", "..") and "/" not in seg and "\\" not in seg for seg in middle
    )


def origin(url):
    """Return (scheme, host, port) for an http(s) URL, or None."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in DEFAULT_PORTS or not parts.hostname:
        return None
    return parts.scheme, parts.hostname.lower(), port or DEFAULT_PORTS[parts.scheme]


def parse_site(url):
    """Return the site as `scheme://host[:port]`, or None if it is more than that."""
    if not re.fullmatch(r"[A-Za-z0-9.\-\[\]:/]+", url):  # urlsplit drops stray whitespace
        return None
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if origin(url) is None or parts.username is not None or parts.password is not None:
        return None
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    if not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", parts.netloc):
        return None
    return f"{parts.scheme}://{parts.netloc}"


class SameOrigin(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(self, site, deadline):
        self.site, self.deadline = origin(site), deadline

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()  # urllib would otherwise read the whole 3xx body, however large or slow
        if origin(newurl) != self.site:
            raise Refused("redirect-off-site")
        if time.monotonic() > self.deadline:
            raise Refused("timeout")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def out_of_time(signum, frame):
    raise Refused("timeout")


def fetch(site, path, timeout, agent="default"):
    """Return (status, body, redirected) for a 2xx response; raise Refused otherwise."""
    # The socket timeout bounds one recv, and the status line, the headers and
    # chunk sizes are read over many; the alarm bounds the fetch as a whole.
    alarm = hasattr(signal, "setitimer")
    if alarm:
        previous = signal.signal(signal.SIGALRM, out_of_time)
    try:
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, timeout)
        return fetch_within(site, path, timeout, agent)
    finally:
        if alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def fetch_within(site, path, timeout, agent):
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(SameOrigin(site, deadline))
    request = urllib.request.Request(site + path, headers={"User-Agent": AGENTS[agent]})
    try:
        with opener.open(request, timeout=timeout) as response:
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise Refused("timeout")
                chunk = response.read1(65536)  # returns after one recv, so the deadline is seen
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise Refused("too-large")
                chunks.append(chunk)
            return response.status, b"".join(chunks), response.url != site + path
    except urllib.error.HTTPError as error:
        if SameOrigin.inf_msg in str(error.reason):
            raise Refused("too-many-redirects") from None
        raise Refused(f"http-{error.code}") from None
    except TimeoutError:
        raise Refused("timeout") from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise Refused("timeout") from None
        raise Refused("error") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise Refused("error") from None


def save(out, name, body):
    path = os.path.join(out, name)
    with open(path, "wb") as handle:
        handle.write(body)
    return path


def run(args):
    site = parse_site(args.site)
    if site is None:
        print("fetch_pages: --site must be http(s)://host[:port] and nothing more", file=sys.stderr)
        return 2
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= MAX_TIMEOUT:
        print(f"fetch_pages: --timeout must be above 0 and at most {MAX_TIMEOUT}", file=sys.stderr)
        return 2
    try:
        with open(args.paths, encoding="utf-8-sig") as handle:
            paths = json.load(handle)
    except (OSError, ValueError, RecursionError):
        paths = None
    if not isinstance(paths, list) or len(paths) > MAX_PATHS:
        print(f"fetch_pages: --paths file must be a JSON list of at most {MAX_PATHS} paths", file=sys.stderr)
        return 2

    pages, failed = [], []
    inputs = {"html": [], "robots": [], "sitemap": []}
    try:
        os.makedirs(args.out, exist_ok=True)
        for index, path in enumerate(paths):
            if not valid_path(path):
                failed.append({"index": index, "path": None, "reason": "invalid-path"})
                continue
            try:
                status, body, redirected = fetch(site, path, args.timeout, args.user_agent)
            except Refused as refused:
                failed.append({"index": index, "path": path, "reason": str(refused)})
                continue
            file = save(args.out, f"page-{index:03d}.html", body)
            pages.append({"path": path, "file": file, "status": status, "redirected": redirected})
            inputs["html"].append(file)
        if args.site_files:
            for key, path, name in SITE_FILES:
                try:
                    _, body, _ = fetch(site, path, args.timeout, args.user_agent)
                except Refused as refused:
                    failed.append({"index": None, "path": path, "reason": str(refused)})
                    continue
                inputs[key].append(save(args.out, name, body))
        manifest = {"site": site, "pages": pages, "failed": failed}
        save(args.out, "manifest.json", json.dumps(manifest, indent=2).encode())
        save(args.out, "inputs.json", json.dumps(inputs, indent=2).encode())
    except OSError:
        print("fetch_pages: cannot write to --out directory", file=sys.stderr)
        return 2
    json.dump(manifest, sys.stdout, indent=2)
    print()
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--site", required=True, metavar="URL")
    parser.add_argument("--out", required=True, metavar="DIR")
    parser.add_argument("--paths", required=True, metavar="FILE")
    parser.add_argument("--site-files", action="store_true")
    parser.add_argument("--timeout", type=float, default=20.0, metavar="SECONDS")
    parser.add_argument("--user-agent", choices=sorted(AGENTS), default="default", metavar="NAME")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
