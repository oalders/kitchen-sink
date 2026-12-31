#!/usr/bin/env python3
"""Route a diff to the /code-review-intense-flow reviewers.

  route_reviewers.py route [--base SHA --head SHA] [--scope FILE]
  route_reviewers.py summary FILE

route reads BASE..HEAD from git (renames detected; a rename or copy gives
both its old and new path to every path rule) and prints
{"reviewers": [...], "candidates": [...]}.

`reviewers` is in dispatch order (ORDER). Each entry is {reviewer, fires,
reason, extra_focus}: `fires` is true (dispatch), false (skip; `reason` is the
skip reason) or "candidate" (only heuristic hits: the caller judges that
reviewer's candidates). `reason` is fixed wording plus matched paths, for the
"Reviewers Run" line. `extra_focus` lists design-bundle dirs.

`candidates` are {reviewer, kind, file, line, text} heuristic hits: `line` is
1-based in HEAD for an added-line hit, else null; `text` is fixed wording,
never diff content. Line heuristics scan added lines only: route patterns in
any non-doc, non-test file; slug/permalink, slug-function and redirect
patterns in any non-test file (config, code and markdown included);
interaction, head/meta, Open Graph/Twitter Card and JSON-LD patterns in page,
template and JS files.

--scope FILE is a review_scope.py scope.json. `rebase-delta` routes over its
`files` (--base/--head unused) and fires only general, security and
agent-instructions; `full` and `incremental` route normally (pass the
incremental `since` as --base); any other mode is an error.

summary FILE reads a JSON list of {lens, severity, pre_existing?}, severity
critical|important|minor, and prints {critical, important, minor,
pre_existing}; a pre-existing finding counts only under pre_existing.

Exit 0 on success; 2, with one line on stderr, on bad input, a git error or
an empty diff.
"""

import argparse
import codecs
import importlib.util
import json
import os
import re
import sys
import tomllib

ORDER = ("security", "general", "frontend", "design-handoff", "seo", "geo", "playwright",
         "agent-instructions", "test-value", "embedded-script")
REBASE_DELTA = ("general", "security", "agent-instructions")


def load_review_scope():
    """review_scope.py as a module, so git calls share its --literal-pathspecs, timeout and errors."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "skills", "shepherd-pr-repair",
                        "review_scope.py")
    spec = importlib.util.spec_from_file_location("review_scope", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rs = load_review_scope()


def git(*args):
    # surrogateescape: non-UTF-8 content must still route, and a non-UTF-8 path round-trips back into git show.
    return rs.git(*args, errors="surrogateescape")


DIFF = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M")

DOC_EXT = {".md", ".txt", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf"}  # no .svg: it can carry script
NOT_CODE_EXT = DOC_EXT | {".svg", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".csv", ".xml", ".lock", ".snap"}
FRONTEND_EXT = {".jsx", ".tsx", ".vue", ".svelte", ".html", ".css", ".scss"}
FRONTEND_DIRS = {"components", "pages", "app", "views", "templates"}
UI_EXT = FRONTEND_EXT | {".js", ".ts"}
JS_EXT = {".js", ".ts", ".jsx", ".tsx"}
CONTENT_EXT = {".md", ".mdx", ".markdown", ".html", ".htm", ".jsx", ".tsx", ".vue", ".svelte", ".astro"}
CONTENT_DIRS = {"content", "pages", "posts", "_posts", "blog"}
TEMPLATE_DIRS = {"templates", "layouts", "_layouts", "_includes"}
REDIRECT_FILES = {"_redirects", ".htaccess", "vercel.json", "netlify.toml"}
PLUGIN_DIRS = {"commands", "skills", "agents"}
TEST_DIRS = {"test", "tests", "spec", "__tests__"}
TOML_SCRIPT_KEYS = {"scripts", "script", "command", "commands", "run", "tasks"}

ROUTE_RES = [(re.compile(p), t) for p, t in (
    (r"app\.(get|post|put|delete|patch|all|use)\(", "Express/Koa route"),
    (r"@app\.route\(|@(get|post|put|delete|patch)\(", "Flask/FastAPI route"),
    (r"router\.(get|post|put|delete|patch)\(", "Express Router/Vue Router route"),
    (r"Route::(get|post|put|delete|patch|resource)", "Laravel route"),
    (r"^\s*(get|post|put|delete|patch)\s+['\"]/", "Sinatra/Rails/Dancer route"),
    (r"->(get|post|put|delete|patch|any|under)\(\s*['\"]/", "Mojolicious route"),
    (r"^\s*sub\s+\w+\s*:\s*(Path|Local|Global|Chained)\b", "Catalyst action"),
)]
# Case-insensitive so JSX's onClick= matches the on(click|...)= rule.
INTERACTION_RES = [(re.compile(p, re.I), t) for p, t in (
    (r"addEventListener\(\s*['\"](click|submit|change|input|keydown|keyup)", "DOM event handler"),
    (r"\.(onclick|onsubmit|onchange)\s*=|\bon(click|submit|change)=", "inline event handler"),
    (r"fetch\(|axios\.|XMLHttpRequest|\$\.(ajax|post|get)\(", "client-side request"),
    (r"data-action=|data-bs-toggle=", "data-attribute wiring"),
    (r"<button\b|<form\b[^>]*\bmethod=", "button or form control"),
    (r"<script\b", "script block"),
)]
SEO_RES = [(re.compile(p, re.I), t) for p, t in (
    (r"<head\b|<title\b|<meta\b|rel=['\"]?canonical", "head/meta tag"),
    (r"\b(og|twitter):\w", "Open Graph/Twitter Card tag"),
)]
URL_RES = [(re.compile(p, re.I), t) for p, t in (
    (r"^\s*(slug|permalink)\s*[:=]", "slug/permalink value"),
    (r"slugify|(def|function|sub)\s+\w*slug", "slug-generating function"),
    (r"redirect", "redirect rule"),
)]
JSONLD_RE = re.compile(r"application/ld\+json|\"@context\"")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class Error(Exception):
    """Bad input; exit 2 with this message."""


def ext(path):
    return os.path.splitext(path)[1].lower()


def dirs(path):
    return path.split("/")[:-1]


def base(path):
    return path.rsplit("/", 1)[-1]


def is_doc(path):
    if ext(path) in {".md", ".txt"} or (path.startswith("docs/") and ext(path) in DOC_EXT):
        return True
    return base(path).startswith(("CHANGELOG", "LICENSE", "README")) and ext(path) in DOC_EXT | {""}


def is_agent_instruction(path, trees):
    if base(path) in {"CLAUDE.md", "AGENTS.md", ".cursorrules"} or path == ".github/copilot-instructions.md":
        return True
    if path.startswith(".cursor/rules/") or (path.startswith(".claude/") and path.endswith(".md")):
        return True
    if not path.endswith(".md"):
        return False
    # Plugin markdown is an instruction only where its dir sits next to .claude-plugin/plugin.json.
    parts = dirs(path)
    return any(seg in PLUGIN_DIRS and "/".join(parts[:i] + [".claude-plugin", "plugin.json"]) in tree
               for i, seg in enumerate(parts) for tree in trees)


def is_test(path):
    if path.startswith("t/") and ext(path) == ".t":
        return True
    if ext(path) in NOT_CODE_EXT:
        return False
    name = base(path)
    return (path.startswith("xt/") or bool(TEST_DIRS & set(dirs(path)))
            or (name.startswith("test_") and name.endswith(".py"))
            or re.search(r"_test\.|\.(test|spec)\.", name) is not None)


def is_e2e(path):
    return bool({"e2e", "playwright"} & set(dirs(path))) and re.search(r"\.(spec|test)\.", base(path)) is not None


def is_content(path):
    return ext(path) in CONTENT_EXT and bool(CONTENT_DIRS & set(dirs(path)))


def is_ci_config(path):
    name = base(path)
    yaml = ext(path) in {".yml", ".yaml"}
    return (yaml and path.startswith((".github/workflows/", ".github/actions/", ".circleci/")))\
        or name in {".gitlab-ci.yml", ".pre-commit-config.yaml", "tox.ini", "dist.ini"}\
        or (yaml and name.startswith("docker-compose"))


def show(paths):
    """Up to three paths, control characters replaced, for a reason line."""
    paths = sorted(paths)
    text = ", ".join(CONTROL_RE.sub("?", p) for p in paths[:3])
    return text + (f", +{len(paths) - 3} more" if len(paths) > 3 else "")


def tree(rev):
    return set(git("ls-tree", "-r", "--name-only", "-z", rev).split("\0")) - {""}


def changes(base_sha, head_sha):
    """[(status letter, old path or None, new path or None)] for base..head."""
    out = git(*DIFF, "--name-status", "-z", base_sha, head_sha).split("\0")
    result, i = [], 0
    while i < len(out) - 1:
        status = out[i][0]
        if status in "RC":
            result.append((status, out[i + 1], out[i + 2]))
            i += 3
        else:
            result.append((status, None if status == "A" else out[i + 1], None if status == "D" else out[i + 1]))
            i += 2
    return result


def added_lines(base_sha, head_sha):
    """{path: [(line, text)]} of lines added in base..head."""
    out = git(*DIFF, "-U0", "--src-prefix=a/", "--dst-prefix=b/", base_sha, head_sha)
    result, path, header, lineno = {}, None, False, 0
    for line in out.split("\n"):
        if line.startswith("diff --git "):
            path, header = None, True
        elif header and line.startswith("+++ "):
            # git appends a tab to a name holding a space; an unquoted name never holds a tab itself.
            name = line[4:].rstrip("\t")
            if name.startswith('"'):
                name = codecs.escape_decode(name[1:-1].encode())[0].decode("utf-8", "surrogateescape")
            path = name[2:] if name.startswith("b/") else None
        elif line.startswith("@@"):
            header, lineno = False, int(HUNK_RE.match(line).group(1))
        elif not header and line.startswith("+") and path:
            result.setdefault(path, []).append((lineno, line[1:]))
            lineno += 1
    return result


def blob(rev, path, present):
    return git("show", f"{rev}:{path}") if path in present else None


def scripts_differ(old, new, parse, pick):
    """True/False whether the picked command entries differ; None when either side won't parse."""
    try:
        return pick(parse(old) if old is not None else {}) != pick(parse(new) if new is not None else {})
    except (ValueError, AttributeError, RecursionError):
        return None


def toml_commands(doc, path=()):
    """Leaves of a TOML document whose key path holds a TOML_SCRIPT_KEYS key."""
    if not isinstance(doc, dict):
        return {path: doc} if TOML_SCRIPT_KEYS & set(path) else {}
    return {k: v for key, val in doc.items() for k, v in toml_commands(val, path + (key,)).items()}


def route(files, renames_deleted, added, trees, read, only=None):
    """The routing verdict; `read(old, new)` gives both sides' file text, None where absent."""
    cands = []

    def cand(reviewer, kind, file, line, text):
        cands.append({"reviewer": reviewer, "kind": kind, "file": file, "line": line, "text": text})

    paths = {p for c in files for p in c[1:] if p}
    hits = {name: set() for name in ORDER}
    skips = dict(SKIPS)
    if not all(is_doc(p) for p in paths):
        hits["security"] = {p for p in paths if not is_doc(p)}
    hits["agent-instructions"] = {p for p in paths if is_agent_instruction(p, trees)}
    extra = []
    if only is None:
        hits["frontend"] = {p for p in paths if ext(p) in FRONTEND_EXT or FRONTEND_DIRS & set(dirs(p))}
        ui = {p for p in paths if ext(p) in UI_EXT or "templates" in dirs(p)}
        head_tree = trees[-1]
        strong, weak = set(), set()
        for p in head_tree:
            parts = p.split("/")
            if p.endswith(".card.html"):
                strong.add("/".join(parts[:-1]) or ".")
            for i, seg in enumerate(parts[:-1]):
                if "handoff" in seg:
                    (strong if seg.startswith("design_handoff_") else weak).add("/".join(parts[:i + 1]))
                    break
        if ui and strong:
            hits["design-handoff"], extra = ui, sorted(strong)
        elif not ui:
            skips["design-handoff"] = "skipped: no UI files changed"
        else:
            # A dir merely named *handoff* may be code, not a bundle: the caller judges.
            for d in sorted(weak):
                cand("design-handoff", "design-bundle", d, None, "directory named like a design-handoff bundle")
        hits["seo"] = {p for p in paths if re.match(r"sitemap\.", base(p)) or base(p) == "robots.txt"}
        hits["seo"] |= {p for p in renames_deleted if is_content(p)}
        hits["geo"] = {p for p in paths if base(p) in {"llms.txt", "llms-full.txt", "robots.txt"}}
        hits["playwright"] = {p for p in paths if is_e2e(p)}
        hits["test-value"] = {p for p in paths if is_test(p)}
        for status, old, new in files:
            p = new or old
            if TEMPLATE_DIRS & set(dirs(p)) or base(p) in REDIRECT_FILES:
                cand("seo", "seo", p, None, "template or redirect file changed")
            if new and is_content(new):
                cand("seo", "seo", new, None, "content page changed")
                cand("geo", "geo", new, None, "content page changed")
            if re.match(r"about\b", base(p), re.I) or any("author" in s.lower() for s in p.split("/")):
                cand("geo", "geo", p, None, "About page or author bio changed")
            if status == "A" and ("pages/api/" in p or "routes" in dirs(p)
                                  or re.search(r"(^|/)app/api/(.+/)?route\.(ts|js)$", p)):
                cand("playwright", "route", p, None, "new route file")
            if p == "config/routes.rb":
                cand("playwright", "route", p, None, "Rails routes changed")
            if new and ext(new) in JS_EXT and not is_test(new):
                cand("playwright", "interaction", new, None, "JS/TS module changed: check for new or changed handlers")
            if base(p) == "package.json":
                differ = scripts_differ(*read(old, new), json.loads, lambda d: d.get("scripts"))
                if differ:
                    hits["embedded-script"].add(p)
                elif differ is None:
                    cand("embedded-script", "embedded-script", p, None, "package.json unparsable")
            elif ext(p) == ".toml":
                differ = scripts_differ(*read(old, new), tomllib.loads, toml_commands)
                if differ:
                    hits["embedded-script"].add(p)
                elif differ is None:
                    cand("embedded-script", "embedded-script", p, None, "TOML file unparsable")
            elif is_ci_config(p):
                cand("embedded-script", "embedded-script", p, None, "CI/tool config changed: check for command-string edits")
        for p, lines in sorted(added.items()):
            code = not is_doc(p) and not is_test(p)
            # Head tags, JSON-LD and browser interactions live in markup, pages and JS, not backend code.
            page = (code or is_content(p)) and (ext(p) in UI_EXT | CONTENT_EXT or TEMPLATE_DIRS & set(dirs(p)))
            for n, text in lines:
                # Slugs, permalinks and redirects also live in config, code and front matter.
                for rx, label in URL_RES if not is_test(p) else ():
                    if rx.search(text):
                        cand("seo", "seo", p, n, f"added line matches a {label}")
                for rx, label in ROUTE_RES if code else ():
                    if rx.search(text):
                        cand("playwright", "route", p, n, f"added line matches a {label}")
                        cand("seo", "seo", p, n, f"added line matches a {label}")
                for rx, label in INTERACTION_RES if page else ():
                    if rx.search(text):
                        cand("playwright", "interaction", p, n, f"added line matches a {label}")
                for rx, label in SEO_RES if page else ():
                    if rx.search(text):
                        cand("seo", "seo", p, n, f"added line matches a {label}")
                if page and JSONLD_RE.search(text):
                    cand("geo", "geo", p, n, "added line holds JSON-LD")
    return verdict(hits, skips, cands, extra, only)


SKIPS = {
    "security": "skipped: doc-only diff", "frontend": "skipped: no UI files changed",
    "design-handoff": "skipped: no handoff bundle detected", "seo": "skipped: no SEO-relevant changes",
    "geo": "skipped: no GEO-relevant changes", "playwright": "skipped: no e2e tests, routes or interactions changed",
    "agent-instructions": "skipped: no agent-instruction files changed",
    "test-value": "skipped: no test files changed", "embedded-script": "skipped: no config command strings changed",
}


def verdict(hits, skips, cands, extra, only):
    reviewers = []
    for name in ORDER:
        own = [c for c in cands if c["reviewer"] == name]
        if only is not None and name not in only:
            fires, reason = False, "skipped: rebase-delta scope"
        elif name == "general":
            fires, reason = True, "always runs"
        elif hits[name]:
            fires, reason = True, f"changed: {show(hits[name])}"
        elif own:
            fires, reason = "candidate", f"{len(own)} heuristic hit(s) to judge"
        else:
            fires, reason = False, skips[name]
        reviewers.append({"reviewer": name, "fires": fires, "reason": reason,
                          "extra_focus": extra if name == "design-handoff" and fires is True else []})
    return {"reviewers": reviewers, "candidates": cands}


def load_scope(path):
    try:
        with open(path, encoding="utf-8") as fh:
            scope = json.load(fh)
    except (OSError, ValueError) as exc:
        raise Error(f"can't read scope {path}: {exc}") from None
    mode = scope.get("mode") if isinstance(scope, dict) else None
    if mode not in ("rebase-delta", "full", "incremental"):
        raise Error(f"scope mode {mode!r} has nothing to route")
    if mode == "rebase-delta":
        files = scope.get("files")
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            raise Error("rebase-delta scope has no `files` list")
        return files
    return None


def run_route(args):
    files = load_scope(args.scope) if args.scope else None
    if files is not None:
        if not files:
            raise Error("empty diff: the scope lists no files")
        return route([("M", f, f) for f in files], set(), {}, [tree("HEAD")], None, only=REBASE_DELTA)
    if not (args.base and args.head):
        raise Error("route needs --base and --head")
    b, h = rs.commit(args.base), rs.commit(args.head)
    files = changes(b, h)
    if not files:
        raise Error(f"empty diff: {b}..{h} changes no files")
    trees = [tree(b), tree(h)]
    renames_deleted = {old for status, old, new in files if status in "RD"}
    return route(files, renames_deleted, added_lines(b, h), trees,
                 lambda old, new: (blob(b, old, trees[0]), blob(h, new, trees[1])))


def summary(path):
    try:
        with open(path, encoding="utf-8") as fh:
            findings = json.load(fh)
    except (OSError, ValueError) as exc:
        raise Error(f"can't read {path}: {exc}") from None
    counts = {"critical": 0, "important": 0, "minor": 0, "pre_existing": 0}
    if not isinstance(findings, list):
        raise Error("findings must be a JSON list")
    for f in findings:
        if not (isinstance(f, dict) and isinstance(f.get("lens"), str)
                and f.get("severity") in ("critical", "important", "minor")
                and f.get("pre_existing", False) in (True, False)):
            raise Error(f"bad finding: {json.dumps(f)[:200]}")
        counts["pre_existing" if f.get("pre_existing") else f["severity"]] += 1
    return counts


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("route")
    r.add_argument("--base")
    r.add_argument("--head")
    r.add_argument("--scope")
    s = sub.add_parser("summary")
    s.add_argument("file")
    args = ap.parse_args()
    try:
        result = run_route(args) if args.cmd == "route" else summary(args.file)
    except (Error, rs.Full) as exc:
        print(f"route_reviewers: {exc}", file=sys.stderr)
        sys.exit(2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
