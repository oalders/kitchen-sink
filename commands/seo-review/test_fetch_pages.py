#!/usr/bin/env python3
"""Tests for fetch_pages.py (stdlib unittest).

Run: python3 commands/seo-review/test_fetch_pages.py

Each test fetches from an http.server on 127.0.0.1 and reads the manifest and
the saved files.
"""

import contextlib
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import check_seo  # noqa: E402
import fetch_pages  # noqa: E402

PAGE = b"<!doctype html><html><head><title>Hello</title></head><body><h1>Hello</h1></body></html>"


class Handler(http.server.BaseHTTPRequestHandler):
    other = None  # origin of the second server, for the off-site redirect
    no_robots = False

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", location=None):
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def drip(self, data):
        with contextlib.suppress(OSError):
            for byte in data:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.1)

    def do_GET(self):
        self.server.seen.append(self.path)
        self.server.agents.append(self.headers.get("User-Agent"))
        if self.path in ("/", "/ok", "/blog/a-post", "/a/b", "/a_b"):
            self.reply(200, PAGE)
        elif self.path == "/robots.txt" and self.no_robots:
            self.reply(404)
        elif self.path == "/not-modified":
            self.reply(304)
        elif self.path == "/drip":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.drip(b"x" * 40)
        elif self.path == "/drip-headers":
            self.drip(b"HTTP/1.0 200 OK\r\nX-Padding: " + b"x" * 40)
        elif self.path == "/drip-chunks":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.drip(b"0" * 40)
        elif self.path == "/moved-with-slow-body":
            self.send_response(301)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.drip(b"x" * 40)
        elif self.path == "/moved-with-big-body":
            self.server.sent = 0
            self.send_response(301)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", str(64 * 1024 * 1024))
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(1024):
                    self.wfile.write(b"x" * 65536)
                    self.server.sent += 65536
        elif self.path == "/robots.txt":
            self.reply(200, b"User-agent: *\nAllow: /\n")
        elif self.path == "/sitemap.xml":
            self.reply(200, b"<urlset/>")
        elif self.path == "/moved":
            self.reply(301, location="/ok")
        elif self.path == "/off-site":
            self.reply(302, location=self.other + "/ok")
        elif self.path == "/loop":
            self.reply(302, location="/loop")
        elif self.path == "/big":
            self.reply(200, b"x" * (fetch_pages.MAX_BYTES + 1))
        elif self.path == "/slow":
            time.sleep(1.5)
            self.reply(200, PAGE)
        elif self.path == "/broken":
            self.reply(500, b"<h1>Server error</h1>")
        else:
            self.reply(404, b"<h1>Not found</h1>")


def serve():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.agents, server.sent = [], [], 0
    server.handle_error = lambda *args: None  # a client that timed out hangs up
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.elsewhere = serve(), serve()
        cls.site = f"http://127.0.0.1:{cls.server.server_port}"
        Handler.other = f"http://127.0.0.1:{cls.elsewhere.server_port}"

    @classmethod
    def tearDownClass(cls):
        for server in (cls.server, cls.elsewhere):
            server.shutdown()
            server.server_close()

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.out = os.path.join(self.dir, "pages")
        self.server.seen.clear()
        self.server.agents.clear()
        self.elsewhere.seen.clear()
        # A proxy in the environment must not sit between the test and its server.
        env = mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)

    def fetch(self, paths, *extra, site=None, raw=None):
        listing = os.path.join(self.dir, "paths.json")
        with open(listing, "w", encoding="utf-8") as handle:
            handle.write(raw if raw is not None else json.dumps(paths))
        argv = ["--site", site or self.site, "--out", self.out, "--paths", listing, *extra]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fetch_pages.main(argv)
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def reasons(self, manifest):
        return [(item["path"], item["reason"]) for item in manifest["failed"]]

    def saved(self, name):
        with open(os.path.join(self.out, name), "rb") as handle:
            return handle.read()


class TestFetch(Case):
    def test_saves_each_page_under_its_index(self):
        code, manifest, _ = self.fetch(["/", "/blog/a-post"])
        self.assertEqual(code, 0)
        self.assertEqual(
            manifest["pages"],
            [
                {"path": "/", "file": os.path.join(self.out, "page-000.html"), "status": 200, "redirected": False},
                {"path": "/blog/a-post", "file": os.path.join(self.out, "page-001.html"), "status": 200,
                 "redirected": False},
            ],
        )
        self.assertEqual(self.saved("page-001.html"), PAGE)
        self.assertEqual(json.loads(self.saved("manifest.json")), manifest)

    def test_paths_that_differ_only_in_punctuation_get_their_own_files(self):
        _, manifest, _ = self.fetch(["/a/b", "/a_b"])
        self.assertEqual(len({page["file"] for page in manifest["pages"]}), 2)

    def test_error_page_is_not_saved(self):
        code, manifest, _ = self.fetch(["/ok", "/gone", "/broken"])
        self.assertEqual(code, 1)
        self.assertEqual(self.reasons(manifest), [("/gone", "http-404"), ("/broken", "http-500")])
        self.assertEqual(sorted(os.listdir(self.out)), ["inputs.json", "manifest.json", "page-000.html"])

    def test_same_site_redirect_is_followed(self):
        code, manifest, _ = self.fetch(["/moved"])
        self.assertEqual(code, 0)
        self.assertEqual(self.saved("page-000.html"), PAGE)
        self.assertTrue(manifest["pages"][0]["redirected"])

    def test_redirect_to_another_origin_is_refused(self):
        code, manifest, _ = self.fetch(["/off-site"])
        self.assertEqual(code, 1)
        self.assertEqual(self.reasons(manifest), [("/off-site", "redirect-off-site")])
        self.assertEqual(self.elsewhere.seen, [])

    def test_redirect_loop_stops(self):
        _, manifest, _ = self.fetch(["/loop"])
        self.assertEqual(self.reasons(manifest), [("/loop", "too-many-redirects")])
        self.assertLessEqual(len(self.server.seen), fetch_pages.MAX_REDIRECTS + 1)

    def test_oversized_body_is_not_saved(self):
        _, manifest, _ = self.fetch(["/big"])
        self.assertEqual(self.reasons(manifest), [("/big", "too-large")])
        self.assertFalse(os.path.exists(os.path.join(self.out, "page-000.html")))

    def test_slow_response_times_out(self):
        _, manifest, _ = self.fetch(["/slow"], "--timeout", "0.3")
        self.assertEqual(self.reasons(manifest), [("/slow", "timeout")])

    def test_slow_body_is_cut_off_at_the_timeout(self):
        started = time.monotonic()
        _, manifest, _ = self.fetch(["/drip"], "--timeout", "0.5")
        self.assertEqual(self.reasons(manifest), [("/drip", "timeout")])
        self.assertLess(time.monotonic() - started, 2.5)

    def test_slow_headers_and_chunk_sizes_are_cut_off_at_the_timeout(self):
        for path in ("/drip-headers", "/drip-chunks"):
            with self.subTest(path=path):
                started = time.monotonic()
                _, manifest, _ = self.fetch([path], "--timeout", "0.5")
                self.assertEqual(self.reasons(manifest), [(path, "timeout")])
                self.assertLess(time.monotonic() - started, 2.5)

    def test_slow_redirect_body_is_not_waited_for(self):
        # The body drips for 4 seconds, so a fetch that waited for it would time out.
        code, manifest, _ = self.fetch(["/moved-with-slow-body"], "--timeout", "3")
        self.assertEqual(code, 0)
        self.assertEqual(self.saved("page-000.html"), PAGE)

    def test_big_redirect_body_is_not_read(self):
        code, manifest, _ = self.fetch(["/moved-with-big-body"])
        self.assertEqual(code, 0)
        self.assertEqual(self.saved("page-000.html"), PAGE)
        # What the server got out is what the socket buffers took, far short of the 64 MiB body.
        self.assertLess(self.server.sent, 32 * 1024 * 1024)

    def test_user_agent_is_one_of_the_named_crawlers(self):
        self.fetch(["/ok"])
        self.fetch(["/ok"], "--user-agent", "GPTBot")
        self.assertEqual(self.server.agents[0], "seo-review-fetch")
        self.assertTrue(self.server.agents[1].startswith("GPTBot/"))
        with self.assertRaises(SystemExit):
            self.fetch(["/ok"], "--user-agent", "Mozilla/5.0 $(id)")
        self.assertEqual(len(self.server.seen), 2)

    def test_3xx_that_is_not_a_redirect_keeps_its_status(self):
        _, manifest, _ = self.fetch(["/not-modified"])
        self.assertEqual(self.reasons(manifest), [("/not-modified", "http-304")])

    def test_unreachable_site(self):
        closed = serve()
        port = closed.server_port
        closed.shutdown()
        closed.server_close()
        code, manifest, _ = self.fetch(["/"], site=f"http://127.0.0.1:{port}")
        self.assertEqual(code, 1)
        self.assertEqual(self.reasons(manifest), [("/", "error")])


class TestPathsAreValidated(Case):
    def test_unsafe_paths_are_never_requested_or_repeated(self):
        unsafe = [
            "/a; rm -rf ~",
            "/$(id)",
            "/a b",
            "/a?x=1",
            "/a#b",
            "//evil.example/x",
            "@evil.example/x",
            "http://evil.example/x",
            "/a/../../etc/passwd",
            "/a/./b",
            "/a//b",
            "/a/..",
            "/%2e%2e/%2E%2e/etc/passwd",
            "/a%2f..%2fb/c",
            "/ok\n",
            "/a\nb",
            "/café",
            "",
            7,
        ]
        code, manifest, _ = self.fetch(unsafe)
        self.assertEqual(code, 1)
        self.assertEqual(self.server.seen, [])
        self.assertEqual(
            manifest["failed"],
            [{"index": i, "path": None, "reason": "invalid-path"} for i in range(len(unsafe))],
        )

    def test_ordinary_paths_are_accepted(self):
        for path in ("/", "/a", "/a/", "/a/b-c_d.html", "/caf%C3%A9", "/~user/x"):
            with self.subTest(path=path):
                self.assertTrue(fetch_pages.valid_path(path))


class TestSiteFilesAndInputs(Case):
    def test_site_files_are_fetched_only_on_request(self):
        self.fetch(["/"])
        self.assertEqual(self.server.seen, ["/"])
        self.assertEqual(
            json.loads(self.saved("inputs.json")),
            {"html": [os.path.join(self.out, "page-000.html")], "robots": [], "sitemap": []},
        )

    def test_missing_site_file_is_reported_and_left_out(self):
        with mock.patch.object(Handler, "no_robots", True):
            code, manifest, _ = self.fetch(["/"], "--site-files")
        self.assertEqual(code, 1)
        self.assertEqual(manifest["failed"], [{"index": None, "path": "/robots.txt", "reason": "http-404"}])
        inputs = json.loads(self.saved("inputs.json"))
        self.assertEqual((inputs["robots"], len(inputs["sitemap"])), ([], 1))

    def test_site_files_land_in_inputs(self):
        code, _, _ = self.fetch(["/"], "--site-files")
        self.assertEqual(code, 0)
        inputs = json.loads(self.saved("inputs.json"))
        self.assertEqual(inputs["robots"], [os.path.join(self.out, "robots.txt")])
        self.assertEqual(inputs["sitemap"], [os.path.join(self.out, "sitemap.xml")])
        self.assertEqual(self.saved("robots.txt"), b"User-agent: *\nAllow: /\n")

    def test_inputs_file_is_one_check_seo_accepts(self):
        self.fetch(["/"], "--site-files")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = check_seo.main(["--inputs", os.path.join(self.out, "inputs.json")])
        self.assertEqual(code, 1)
        targets = {finding["target"] for finding in json.loads(out.getvalue())["findings"]}
        self.assertIn(os.path.join(self.out, "page-000.html"), targets)


class TestArguments(Case):
    def test_site_must_be_a_bare_origin(self):
        for site in (
            "ftp://example.com",
            "file:///etc/passwd",
            "example.com",
            "http://user:pw@example.com",
            "http://example.com/app",
            "http://example.com?x=1",
            "http://",
            "http://example.com:notaport",
            "http://exa mple.com",
        ):
            with self.subTest(site=site):
                code, manifest, err = self.fetch(["/"], site=site)
                self.assertEqual((code, manifest), (2, None))
                self.assertIn("--site", err)
        self.assertEqual(self.server.seen, [])

    def test_site_with_trailing_whitespace_is_refused(self):
        for tail in ("\n", " ", "\t"):
            code, manifest, _ = self.fetch(["/"], site=self.site + tail)
            self.assertEqual((code, manifest), (2, None))
        self.assertEqual(self.server.seen, [])

    def test_paths_file_must_be_a_json_list(self):
        for raw in ("not json", '{"paths": ["/"]}', '"/"'):
            with self.subTest(raw=raw):
                code, manifest, _ = self.fetch(None, raw=raw)
                self.assertEqual((code, manifest), (2, None))

    def test_too_many_paths(self):
        code, _, _ = self.fetch(["/"] * (fetch_pages.MAX_PATHS + 1))
        self.assertEqual(code, 2)
        self.assertEqual(self.server.seen, [])

    def test_timeout_must_be_a_usable_number_of_seconds(self):
        for value in ("0", "-1", "nan", "inf", "1e10"):
            with self.subTest(value=value):
                code, manifest, err = self.fetch(["/"], "--timeout", value)
                self.assertEqual((code, manifest), (2, None))
                self.assertIn("--timeout", err)
        self.assertEqual(self.server.seen, [])

    def test_out_that_cannot_be_a_directory(self):
        blocker = os.path.join(self.dir, "file")
        open(blocker, "w").close()
        self.out = os.path.join(blocker, "pages")
        code, manifest, _ = self.fetch(["/"])
        self.assertEqual((code, manifest), (2, None))

    def test_missing_paths_file(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fetch_pages.main(["--site", self.site, "--out", self.out, "--paths", os.path.join(self.dir, "none")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
