#!/usr/bin/env python3
"""Tests for route_reviewers.py (stdlib unittest).

Run: python3 commands/code-review-intense-flow/test_route_reviewers.py

Each test builds a git repo in a temp dir ($TMPDIR honoured), commits a base
and a head, and checks the routing verdict.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "route_reviewers.py")
PLUGIN = '{"name": "p"}'


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=self.dir,
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files=None, remove=(), rename=None):
        """Write files ({path: str or bytes}), delete paths, rename (old, new); commit and return the SHA."""
        for path, text in (files or {}).items():
            full = os.path.join(self.dir, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(text if isinstance(text, bytes) else text.encode())
        for path in remove:
            self.git("rm", "-q", path)
        if rename:
            self.git("mv", *rename)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def run_script(self, *args, ok=True):
        proc = subprocess.run([sys.executable, SCRIPT, *args], cwd=self.dir, capture_output=True, text=True)
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        return json.loads(proc.stdout) if ok else proc

    def route(self, base_files, head_files=None, remove=(), rename=None):
        base = self.commit(base_files)
        head = self.commit(head_files, remove, rename)
        return self.run_script("route", "--base", base, "--head", head)

    def fires(self, verdict):
        return {r["reviewer"]: r["fires"] for r in verdict["reviewers"]}

    def entry(self, verdict, name):
        return next(r for r in verdict["reviewers"] if r["reviewer"] == name)

    def kinds(self, verdict, reviewer):
        return {(c["kind"], c["file"], c["line"]) for c in verdict["candidates"] if c["reviewer"] == reviewer}


class RouteTest(Case):
    def test_doc_only_skips_security_but_general_runs(self):
        v = self.route({"x": "1"}, {"README.md": "hi", "docs/guide.rst": "g", "CHANGELOG": "c"})
        f = self.fires(v)
        self.assertIs(f["security"], False)
        self.assertIs(f["general"], True)
        self.assertEqual([r["reviewer"] for r in v["reviewers"]][:2], ["security", "general"])

    def test_code_under_docs_is_not_doc(self):
        v = self.route({"x": "1"}, {"docs/build.py": "print(1)\n"})
        self.assertIs(self.fires(v)["security"], True)
        self.assertIn("docs/build.py", self.entry(v, "security")["reason"])

    def test_agent_instruction_fires_while_security_skips(self):
        f = self.fires(self.route({"x": "1"}, {"CLAUDE.md": "rule", ".cursorrules": "r"}))
        self.assertIs(f["agent-instructions"], True)
        self.assertIs(f["security"], True)  # .cursorrules matches no doc pattern
        f = self.fires(self.route({"y": "1"}, {"sub/AGENTS.md": "rule"}))
        self.assertEqual((f["agent-instructions"], f["security"]), (True, False))

    def test_plugin_markdown_needs_sibling_plugin_json(self):
        f = self.fires(self.route({"x": "1"}, {"skills/a/SKILL.md": "s"}))
        self.assertIs(f["agent-instructions"], False)
        f = self.fires(self.route({"plugins/p/.claude-plugin/plugin.json": PLUGIN},
                                  {"plugins/p/commands/c.md": "c"}))
        self.assertIs(f["agent-instructions"], True)

    def test_plugin_json_deleted_in_head_still_counts_via_base(self):
        f = self.fires(self.route({".claude-plugin/plugin.json": PLUGIN, "agents/a.md": "a"},
                                  {"agents/a.md": "b"}, remove=[".claude-plugin/plugin.json"]))
        self.assertIs(f["agent-instructions"], True)

    def test_rename_code_to_doc_fires_security(self):
        v = self.route({"foo.py": "x = 1\n" * 20}, rename=("foo.py", "foo.md"))
        self.assertIs(self.fires(v)["security"], True)
        self.assertIn("foo.py", self.entry(v, "security")["reason"])

    def test_non_ascii_path_matched(self):
        v = self.route({"x": "1"}, {"pages/café.html": '<button onclick="go()">x</button>\n'})
        self.assertIs(self.fires(v)["frontend"], True)
        self.assertIn(("interaction", "pages/café.html", 1), self.kinds(v, "playwright"))

    def test_spaced_path_keeps_its_added_lines(self):
        # git ends a "+++ " name holding a space with a tab, quoted or not.
        v = self.route({"x": "1"}, {"pages/my dir/a b.html": "<button>x</button>\n",
                                    "pages/my dir/café b.html": "<button>y</button>\n"})
        self.assertLessEqual({("interaction", "pages/my dir/a b.html", 1), ("interaction", "pages/my dir/café b.html", 1)},
                             self.kinds(v, "playwright"))

    def test_non_utf8_content_still_routes(self):
        toml = os.fsdecode(b"caf\xe9.toml")  # a Latin-1 name must round-trip into git show
        v = self.route({"x": "1"}, {"pages/a.html": "caf\xe9 <p>\n".encode("latin-1") + b"<button>x</button>\n",
                                    toml: '[tool.x]\nrun = "a"\n'})
        self.assertIs(self.fires(v)["embedded-script"], True)
        self.assertIn(("interaction", "pages/a.html", 2), self.kinds(v, "playwright"))

    def test_deeply_nested_package_json_is_a_candidate(self):
        v = self.route({"x": "1"}, {"package.json": "[" * 100000 + "]" * 100000})
        self.assertEqual(self.fires(v)["embedded-script"], "candidate")

    def test_slug_in_code_and_permalink_in_config_are_seo_candidates(self):
        v = self.route({"x": "1"}, {"lib/text.py": "def slugify(s):\n    return s\n", "_config.yml": "permalink: /:title/\n"})
        self.assertLessEqual({("seo", "lib/text.py", 1), ("seo", "_config.yml", 1)}, self.kinds(v, "seo"))

    def test_empty_diff_exits_nonzero(self):
        sha = self.commit({"x": "1"})
        proc = self.run_script("route", "--base", sha, "--head", sha, ok=False)
        self.assertIn("empty diff", proc.stderr)

    def test_design_bundle_sets_extra_focus(self):
        v = self.route({"design_handoff_home/spec.md": "s"}, {"src/app.css": "a{}"})
        e = self.entry(v, "design-handoff")
        self.assertEqual((e["fires"], e["extra_focus"]), (True, ["design_handoff_home"]))
        v = self.route({"x": "1"}, {"src/b.css": "b{}"}, remove=["design_handoff_home/spec.md"])
        e = self.entry(v, "design-handoff")
        self.assertEqual((e["fires"], e["reason"]), (False, "skipped: no handoff bundle detected"))

    def test_loosely_named_handoff_dir_is_a_candidate(self):
        v = self.route({"lib/handoff/x.py": "x"}, {"src/app.css": "a{}"})
        self.assertEqual(self.fires(v)["design-handoff"], "candidate")
        self.assertEqual(self.kinds(v, "design-handoff"), {("design-bundle", "lib/handoff", None)})

    def test_route_line_is_a_playwright_candidate(self):
        v = self.route({"server.js": "const app = 1;\n"},
                       {"server.js": "const app = 1;\napp.post('/save', h);\n"})
        self.assertEqual(self.fires(v)["playwright"], "candidate")
        self.assertIn(("route", "server.js", 2), self.kinds(v, "playwright"))

    def test_perl_route_line_is_a_candidate(self):
        v = self.route({"x": "1"}, {"lib/App.pm": "$r->get('/items')->to('items#list');\n"})
        self.assertIn(("route", "lib/App.pm", 1), self.kinds(v, "playwright"))

    def test_interaction_in_template_is_a_candidate(self):
        v = self.route({"templates/a.html": "<p>x</p>\n"},
                       {"templates/a.html": "<p>x</p>\n<form method=\"post\" data-action=\"save\">\n"})
        self.assertIn(("interaction", "templates/a.html", 2), self.kinds(v, "playwright"))

    def test_e2e_test_fires_playwright(self):
        f = self.fires(self.route({"x": "1"}, {"tests/e2e/login.spec.ts": "test('x', () => {});\n"}))
        self.assertIs(f["playwright"], True)

    def test_workflow_run_edit_is_embedded_script_candidate(self):
        wf = "jobs:\n  t:\n    steps:\n      - run: |\n          make {}\n"
        v = self.route({".github/workflows/ci.yml": wf.format("a")}, {".github/workflows/ci.yml": wf.format("b")})
        self.assertEqual(self.fires(v)["embedded-script"], "candidate")

    def test_package_json_scripts_change_fires_version_change_does_not(self):
        pkg = '{{"version": "{}", "scripts": {{"test": "{}"}}}}'
        f = self.fires(self.route({"package.json": pkg.format("1", "jest")}, {"package.json": pkg.format("1", "vitest")}))
        self.assertIs(f["embedded-script"], True)
        f = self.fires(self.route({"package.json": pkg.format("2", "jest")}, {"package.json": pkg.format("3", "jest")}))
        self.assertIs(f["embedded-script"], False)

    def test_toml_command_change_fires_dependency_change_does_not(self):
        doc = '[project]\ndependencies = ["{}"]\n[tool.poe.tasks]\nlint = "{}"\n'
        f = self.fires(self.route({"pyproject.toml": doc.format("a", "ruff")}, {"pyproject.toml": doc.format("a", "flake8")}))
        self.assertIs(f["embedded-script"], True)
        f = self.fires(self.route({"pyproject.toml": doc.format("a", "ruff")}, {"pyproject.toml": doc.format("b", "ruff")}))
        self.assertIs(f["embedded-script"], False)

    def test_test_value_ignores_spec_yaml(self):
        f = self.fires(self.route({"x": "1"}, {"api.spec.yaml": "openapi: 3"}))
        self.assertIs(f["test-value"], False)
        f = self.fires(self.route({"y": "1"}, {"t/basic.t": "ok 1;\n", "src/test_x.py": "pass\n"}))
        self.assertIs(f["test-value"], True)

    def test_seo_fires_on_deleted_content_page(self):
        f = self.fires(self.route({"content/post.md": "p"}, remove=["content/post.md"]))
        self.assertIs(f["seo"], True)


class ScopeTest(Case):
    def scope(self, data):
        path = os.path.join(self.dir, "scope.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path

    def test_rebase_delta_routes_scope_files_to_three_reviewers(self):
        self.commit({".claude-plugin/plugin.json": PLUGIN})
        path = self.scope({"mode": "rebase-delta", "files": ["skills/a/SKILL.md", "src/app.css"]})
        v = self.run_script("route", "--scope", path)
        f = self.fires(v)
        self.assertEqual((f["general"], f["security"], f["agent-instructions"], f["frontend"]), (True, True, True, False))
        self.assertEqual(self.entry(v, "frontend")["reason"], "skipped: rebase-delta scope")

    def test_rebase_delta_with_no_files_exits_nonzero(self):
        self.commit({"x": "1"})
        proc = self.run_script("route", "--scope", self.scope({"mode": "rebase-delta", "files": []}), ok=False)
        self.assertIn("empty diff: the scope lists no files", proc.stderr)

    def test_reviewed_mode_exits_nonzero(self):
        base, head = self.commit({"x": "1"}), self.commit({"x": "2"})
        proc = self.run_script("route", "--base", base, "--head", head, "--scope", self.scope({"mode": "reviewed"}),
                               ok=False)
        self.assertIn("scope mode 'reviewed' has nothing to route", proc.stderr)


class SummaryTest(Case):
    def summary(self, findings, ok=True):
        path = os.path.join(self.dir, "f.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(findings, fh)
        return self.run_script("summary", path, ok=ok)

    def test_counts_keep_pre_existing_apart(self):
        counts = self.summary([
            {"lens": "security", "severity": "critical"}, {"lens": "general", "severity": "important"},
            {"lens": "general", "severity": "important"}, {"lens": "seo", "severity": "minor"},
            {"lens": "security", "severity": "important", "pre_existing": True},
        ])
        self.assertEqual(counts, {"critical": 1, "important": 2, "minor": 1, "pre_existing": 1})

    def test_bad_severity_exits_nonzero(self):
        proc = self.summary([{"lens": "general", "severity": "high"}], ok=False)
        self.assertIn("bad finding:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
