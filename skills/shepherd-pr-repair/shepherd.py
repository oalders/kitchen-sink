#!/usr/bin/env python3
"""State machine for /shepherd-pr: carries the current branch's PR to merged.

Subcommands print exactly one JSON object on stdout (exit 0 for an action, 1
for a refused claim, 2 for a tool error):

  start --model VERSION
                       Check the branch and PR, then write a fresh state file.
                       Returns next, handoff, busy or stop.
  next                 Pass over the PR until the agent is needed or about 9
                       minutes are used. Returns any action.
  record EVENT         Report what only the agent knows: repair-pushed,
                       repair-stopped --resumable|--terminal, or
                       triage --verdict infra|not-infra.
  claim --head SHA --cause CAUSE
                       A repair subagent's step 1: claim the live run's pending,
                       unclaimed repair of that head and cause. Exit 0 with
                       {"ok":true} (claimed) or {"action":"busy"}; exit 1 with
                       {"ok":false,"reason":...} (refused, nothing written;
                       "already-claimed" when another subagent holds it).

A `next` or `record` on a run that a stop, tool error or `done` ended prints
that same object again.

State lives in `<git-dir>/kitchen-sink/shepherd/<n>.json`; see
docs/superpowers/specs/2026-11-12-shepherd-pr-script-design.md.
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # sibling module, however we're loaded
import shepherd_rules as rules  # noqa: E402

TIMEOUT_KEY = "kitchen-sink.shepherdTimeoutMinutes"
CI_LOG_KEY = "kitchen-sink.ciLogCommand"
CI_TRIGGER_KEY = "kitchen-sink.ciTriggerCommand"
TRUSTED_PUSHERS_KEY = "kitchen-sink.shepherdTrustedPushers"
CI_COMMAND_TIMEOUT = 300
CODEX_LOOP = os.path.join(HERE, "..", "codex-review-loop", "codex_loop.py")
CI_REMEDIATION = os.path.join(HERE, "ci_remediation.py")
BUDGET = 540  # seconds of work per `next`, under the Bash tool's 600 s cap
HARD_CAP = 580  # no subprocess outlives this, whatever the budget left it
CALL_TIMEOUT = 60
hard_end = None  # set by main()
RESUMABLE_WAIT = 120
POLL = 15
GH_WAIT_MARGIN = 35  # a `gh-wait` slice ends this long before the budget: its last poll and sleep run past --timeout
MIN_SLICE = 30
UNKNOWN_WAIT = 30
EVIDENCE_PREFIX = "shepherd-evidence-"
MAX_UNCLAIMED = 2  # hand-outs of one repair no subagent claimed (a compaction re-issues once); a third would loop
ALREADY_CLAIMED = "already-claimed"  # `claim`'s refusal for a held repair: a stable reason for the subagent's report
MATCH_TIMEOUT = 30  # the remediation regexes are user-supplied
LOG_LINES, LOG_BYTES = 300, 65536  # an evidence log's tail
REPORT_LOG_LINES = 20
FAILED_RUNS = ("failure", "timed_out", "startup_failure")  # runs with a `--log-failed`; cancelled-only queue evidence never passes
RUN_FIELDS = "databaseId,attempt,conclusion,name,event,headSha,workflowDatabaseId"
JOBS_JQ = '.jobs[] | select(.conclusion != "success" and .conclusion != "skipped") | .databaseId'
REGISTER_WAIT = 60  # checks register late
LATE_CHECK = 60  # the watch's look for a late Codex review of a head passed by codexTimeoutAction=proceed
SUITES_JQ = ".check_suites[].created_at"
ACTIVITY_JQ = r'.[] | "\(.before) \(.after) \(.activity_type) \(.actor.login)"'
STATUS_JQ = '.statuses[]|select(.state=="failure" or .state=="error")|"x"'
CHECK_RUNS_JQ = (
    '.check_runs[] | select(.conclusion != null and (.conclusion | IN("success","neutral","skipped") | not))'
    ' | "\\(.app.slug) \\(.name)"'
)
HIDDEN = ("Cc", "Cf", "Zl", "Zp")  # control, format (bidi overrides, zero-width), line and paragraph separators
# /fix-gh-issue step 11's sensitive surfaces, by path; the marks are for the record and block nothing.
SENSITIVE = re.compile(
    r"(^|/)(\.github/workflows/|(package(-lock)?|npm-shrinkwrap|composer)\.json$|yarn\.lock$|pnpm-lock\.yaml$"
    r"|Gemfile(\.lock)?$|go\.(mod|sum)$|Cargo\.(toml|lock)$|requirements[^/]*\.txt$|pyproject\.toml$|(poetry|uv|composer)\.lock$"
    r"|Pipfile(\.lock)?$|cpanfile(\.snapshot)?$|(Makefile|Build)\.PL$|dist\.ini$|\.env)|secret|credential|auth|permission|access",
    re.IGNORECASE,
)
DECISIONS = {
    "guard": "guard: a check failed after this run's repair, so auto-merge stays off and a draft stays draft",
    "keep-queue": "in the merge queue: keep it",
    "ready": "draft: the agent marks it ready, then auto-merge is enabled",
    "enable": "enable auto-merge",
    "keep": "auto-merge already on: keep it",
}
QUEUE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number)"
    "{isInMergeQueue mergeQueueEntry{position estimatedTimeToMerge}"
    " timelineItems(itemTypes:[ADDED_TO_MERGE_QUEUE_EVENT,REMOVED_FROM_MERGE_QUEUE_EVENT,AUTO_MERGE_DISABLED_EVENT],last:100)"
    "{nodes{__typename ... on AddedToMergeQueueEvent{createdAt}"
    " ... on RemovedFromMergeQueueEvent{reason createdAt beforeCommit{oid}} ... on AutoMergeDisabledEvent{createdAt}}}}}}"
)
PR_FIELDS = (
    "number,title,state,createdAt,isDraft,isCrossRepository,author,baseRefName,headRefName,headRefOid,"
    "autoMergeRequest,mergeStateStatus,reviewDecision"
)


class GhError(Exception):
    def __init__(self, cmd, returncode, stderr):
        super().__init__(f"{' '.join(cmd)} failed ({returncode}): {stderr.strip()}")
        self.cmd, self.returncode, self.stderr = cmd, returncode, stderr


class Busy(Exception):
    pass


class Stop(Exception):
    def __init__(self, code, terminal, report, fields=None):
        super().__init__(code)
        self.code, self.terminal, self.report = code, terminal, report
        self.fields = fields or {}  # extra validated stdout fields: automerge, queued


class Replay(Stop):
    """An ended run's stored `final` object, printed again as it was (its report file is the script's own)."""

    def __init__(self, final):
        super().__init__(final.get("code") or final["action"], True, [])  # `done` has no code
        self.final = final


class Resumable(Exception):
    """Wait RESUMABLE_WAIT and pass again; never reaches the agent."""


class OutOfBudget(Exception):
    """A wait would overrun this `next` call; return `next` and let the agent call again."""


class LateReview(Exception):
    """A late Codex review's repair, found mid-watch; `watch` returns its action."""

    def __init__(self, action):
        self.action = action


def run(cmd, check=True, timeout=CALL_TIMEOUT, **kw):
    """A hung call becomes a GhError ("timed out", resumable for `gh`) and never runs past HARD_CAP.

    A call cut short by HARD_CAP raises OutOfBudget instead: it is this process running out, not the
    command failing, so no caller that treats a failed command as a failed check may swallow it."""
    capped = hard_end is not None and hard_end - time.time() < timeout
    if capped:
        timeout = hard_end - time.time()
    try:
        if timeout <= 0:
            raise subprocess.TimeoutExpired(cmd, timeout)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        if capped:
            raise OutOfBudget() from None
        raise GhError(cmd, "timeout", "timed out") from None
    if check and proc.returncode != 0:
        raise GhError(cmd, proc.returncode, proc.stderr)
    return proc


def local_config(key, multi=False):
    """A `git config --local` key's value (with `multi`, the list of all its values), or None when it is unset."""
    proc = run(["git", "config", "--local", "--get-all" if multi else "--get", key], check=False)
    if proc.returncode not in (0, 1):  # 1 means the key is unset
        raise GhError(proc.args, proc.returncode, proc.stderr)
    if proc.returncode != 0:
        return None
    return proc.stdout.splitlines() if multi else proc.stdout.strip()


def trusted_pushers():
    """`TRUSTED_PUSHERS_KEY` as {login: {path, ...}}, each value `<login>:<path>[,<path>...]`; a terminal stop when one is malformed."""
    trusted = {}
    for value in local_config(TRUSTED_PUSHERS_KEY, multi=True) or []:
        login, sep, paths = value.partition(":")  # the first `:` only
        parts = [login, *paths.split(",")]
        if not sep or any(not p or p != p.strip() for p in parts):
            raise Stop("STOP_TRUSTED_PUSHERS", True, [f"{TRUSTED_PUSHERS_KEY} has a value that isn't `<login>:<path>[,<path>...]`: {value!r}; fix or unset the key."])
        trusted.setdefault(login, set()).update(parts[1:])
    return trusted


def ci_argv(key):
    """The argv of the CI command in `key`, or None when it is unset; a terminal stop when it isn't usable."""
    value = local_config(key)
    if value is None:
        return None
    try:
        argv = shlex.split(value)
    except ValueError as e:
        raise Stop("STOP_CI_COMMAND", True, [f"{key} can't be split into words ({e}); fix or unset the key."]) from None
    prog = shutil.which(argv[0]) if argv else None
    top = os.path.realpath(run(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
    chain = [os.path.abspath(prog)] if prog else []
    while chain and chain[-1] != os.path.dirname(chain[-1]):
        chain.append(os.path.dirname(chain[-1]))
    if prog is None or any(os.path.commonpath([os.path.realpath(p), top]) == top for p in chain):  # the PR's tree must not choose the program, by its target or by a symlink on its path
        raise Stop("STOP_CI_COMMAND", True, [f"{key} must name a program outside the checkout, by absolute path or on PATH; fix or unset the key."])
    return [os.path.abspath(prog), *argv[1:]]  # absolute: a `.` PATH entry can't reach the PR tree later; not realpath: venv, busybox and shims need their own name


def run_ci(key, cmd):
    """Run `key`'s command, no shell; a non-zero exit, a timeout or a missing program is a terminal stop."""
    try:
        proc = run(cmd, check=False, timeout=CI_COMMAND_TIMEOUT, stdin=subprocess.DEVNULL, errors="replace")  # a prompt fails at once; bad bytes still name the key
    except GhError:  # its own timeout (the hard end's cut is OutOfBudget)
        failure = f"timed out after {CI_COMMAND_TIMEOUT} s"
    except OSError as e:
        failure = str(e)
    else:
        if proc.returncode == 0:
            return
        out = proc.stderr if proc.stderr.strip() else proc.stdout  # some tools report only on stdout
        failure = f"exit {proc.returncode}\n" + "".join(out.splitlines(keepends=True)[-REPORT_LOG_LINES:])
    raise Stop("STOP_CI_COMMAND", True, [f"{key} failed (untrusted):", fence(failure)])


def gh_json(args):
    cmd = ["gh", *args]
    try:
        return json.loads(run(cmd).stdout)
    except ValueError as e:  # exit 0 with truncated stdout is a blip like a non-zero exit: let the classifier decide
        raise GhError(cmd, 0, f"unexpected EOF: stdout is not JSON ({e})") from None


# --- state and lock ----------------------------------------------------------


def state_dir():
    git_dir = run(["git", "rev-parse", "--git-dir"]).stdout.strip()
    path = os.path.join(git_dir, "kitchen-sink", "shepherd")
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)  # makedirs leaves an existing directory's mode alone
    return path


def _state_path(n):
    return os.path.join(state_dir(), f"{n}.json")


def load_state(n):
    try:
        with open(_state_path(n)) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _write_json(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))  # mkstemp creates 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())  # a crash after the rename must not leave an empty state file
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def save_state(n, state):
    _write_json(_state_path(n), state)


def _pointer_path():
    return os.path.join(state_dir(), "pointer.json")


def save_pointer(n, branch):
    """Which PR this branch's run is on, so `next` and `record` need no `gh` lookup. Left behind when the run ends:
    the state it names is then ended, and every `next` stops NO_RUN as before."""
    _write_json(_pointer_path(), {"branch": branch, "pr": n})


def load_pointer():
    try:
        with open(_pointer_path()) as f:
            pointer = json.load(f)
        if isinstance(pointer["branch"], str) and type(pointer["pr"]) is int and pointer["pr"] > 0:
            return pointer
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None  # missing or corrupt: the caller looks the PR up


@contextlib.contextmanager
def locked(n):
    fd = os.open(os.path.join(state_dir(), f"{n}.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy() from None
        yield


# --- output ------------------------------------------------------------------


def emit(action):
    print(json.dumps(action, separators=(",", ":")))
    return 0


def write_report(lines, name="report.txt"):
    path = os.path.join(tempfile.mkdtemp(), name)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    return path


def end_state(n):
    """Mark an existing state file ended; the caller holds the lock."""
    state = load_state(n)
    if state is not None:
        state.update(ended=True, final=None)  # an earlier run's `final` would replay over this stop
        save_state(n, state)


stop_context = {}  # what a stop's log line names, noted as it becomes known; main() clears it


def log_stop(stop):
    """Append one line per emitted stop to a local log, for counting stops by code and repo; never fails the call."""
    try:
        state = stop_context.get("state") or {}
        line = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time())),
            "repo": f"{state['owner']}/{state['repo']}" if state else stop_context.get("repo"),
            "pr": stop_context.get("pr"), "code": stop.code, "terminal": stop.terminal,
            "repairs": state.get("repairs"), "rerun": state.get("rerun"),
        }  # fmt: skip
        base = os.environ.get("XDG_STATE_HOME", "")
        path = os.path.join(base if os.path.isabs(base) else os.path.expanduser("~/.local/state"), "kitchen-sink")
        os.makedirs(path, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(path, "shepherd-stops.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(line) + "\n").encode())
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 - the log must never change the stop the agent sees
        pass


def stop_object(stop):
    log_stop(stop)
    report = write_report(stop.report)
    return {"action": "stop", "terminal": stop.terminal, "code": stop.code, "report": report, **stop.fields}


def emit_stop(stop):
    return emit(stop_object(stop))


def find_pr():
    """Return (n, None) for the branch's PR, or (None, gh's error) when there is none."""
    lookup = run(["gh", "pr", "view", "--json", "number", "-q", ".number"], check=False)
    if lookup.returncode != 0:
        return None, lookup.stderr.strip()
    if not rules.valid_id(lookup.stdout.strip()):
        raise Stop("STOP_BAD_PR", True, ["`gh pr view` returned a non-numeric PR number."])
    return int(lookup.stdout), None


def live_state(n):
    state = load_state(n)
    stop_context.update(pr=n, state=state)
    if state is not None and state["ended"] and state.get("final"):
        raise Replay(state["final"])  # e.g. `next` after a repair subagent's `record` ended the run
    if state is None or state["ended"]:
        raise Stop("STOP_NO_RUN", True, [f"No live /shepherd-pr run for PR #{n}; run /shepherd-pr."])
    return state


def claimed(state):
    return bool((state["pending"] or {}).get("claimed"))


def finish(state, keep_evidence=False, final=None):
    """End the run: every stop and done. `final` is the stop, tool error or done printed, which `live_state` replays."""
    if keep_evidence:
        state["evidence_dir"] = None  # a claimed repair's subagent may still read it: leave it in the temp dir
    drop_evidence(state)
    state.update(ended=True, final=final)
    save_state(state["pr"], state)


def end_on_failure(state, step, keep_claimed=False):
    """Run `step`; a stop or tool error ends the run with that object stored as `final`, then prints it."""
    try:
        return step()
    except Stop as stop:
        final = stop_object(stop)
    except Exception as e:  # noqa: BLE001 - a tool error ends the run too
        final = tool_error_object("CMD_FAILED", f"{type(e).__name__}: {e}")
    finish(state, keep_evidence=keep_claimed and claimed(state), final=final)
    raise Replay(final)


def drop_evidence(state):
    path = state.get("evidence_dir")
    if path and os.path.basename(path).startswith(EVIDENCE_PREFIX):  # never rm a path we didn't create
        shutil.rmtree(path, ignore_errors=True)
    state["evidence_dir"] = None


def new_evidence_dir(state):
    drop_evidence(state)
    state["evidence_dir"] = tempfile.mkdtemp(prefix=EVIDENCE_PREFIX)
    return state["evidence_dir"]


# --- start -------------------------------------------------------------------


def _first_failure(checks):
    """Return (code, message) for the first check whose `failed` flag is true, else None."""
    for failed, code, message in checks:
        if failed:
            return code, message
    return None


def _handoff(branch, pr_view_error):
    """No PR for the branch: hand a committed fix-NNN branch to /fix-gh-issue, else stop."""
    if re.fullmatch(r"fix-[0-9]+", branch) is None:
        raise Stop("STOP_NO_PR", True, [f"No PR for {branch!r} and it is not a fix-NNN branch.", fence(pr_view_error)])
    count = run(["gh", "pr", "list", "--head", branch, "--state", "all", "--json", "number", "-q", "length"]).stdout.strip()
    if count != "0":
        raise Stop("STOP_PR_EXISTS", True, [f"`gh pr view` did not pick a PR, but {count!r} exist for {branch}.", fence(pr_view_error)])
    default = run(["gh", "repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"]).stdout.strip()
    if not rules.valid_ref(default):
        raise Stop("STOP_BAD_DEFAULT", True, ["The default branch name is not a valid ref."])
    if run(["git", "status", "--porcelain"]).stdout.strip():
        raise Stop("STOP_DIRTY_TREE", True, ["The working tree has uncommitted changes; commit or stash them first."])
    if int(run(["git", "rev-list", "--count", f"origin/{default}..HEAD"]).stdout.strip()) == 0:
        raise Stop("STOP_NO_COMMITS", True, [f"{branch} has no commits ahead of origin/{default}."])
    return emit({"action": "handoff", "issue": int(branch.split("-", 1)[1])})


def _pr_failure(pr, viewer, repo, branch):
    """(code, message) for the first limit the PR breaks, else None; `start` and every pass check these."""
    n = pr["number"]
    owner, name, default = repo["owner"]["login"], repo["name"], repo["defaultBranchRef"]["name"]
    return _first_failure(
        [
            (pr["state"] != "OPEN", "STOP_CLOSED", "The PR is closed."),
            (pr["isCrossRepository"], "STOP_CROSS_REPO", "The PR is from a fork; only same-repo PRs are shepherded."),
            (pr["author"]["login"] != viewer, "STOP_NOT_AUTHOR", "The PR is not yours; only your own PRs are shepherded."),
            (pr["baseRefName"] != default, "STOP_BASE_NOT_DEFAULT", f"The PR is not based on {default}."),
            (not (rules.valid_name(owner) and rules.valid_name(name)), "STOP_BAD_REPO", "Owner or repo name is invalid."),
            (not rules.valid_sha(pr["headRefOid"]), "STOP_BAD_SHA", "headRefOid is not a 40-hex SHA."),
            (not (rules.valid_ref(default) and rules.valid_ref(pr["headRefName"])), "STOP_BAD_REF", "A branch name is invalid."),
            (
                pr["headRefName"] != branch,
                "STOP_BRANCH_MISMATCH",
                f"The PR's branch is {pr['headRefName']!r}; check it out (`gh pr checkout {n}`) and re-run /shepherd-pr.",
            ),
        ]
    )


def claimed_stop(n):
    """STOP_REPAIR_CLAIMED when PR n's live run has a claimed repair (a reset would hand out a second), else None."""
    old = load_state(n)
    if old and not old["ended"] and claimed(old):
        pending = old["pending"]
        stop_context.update(pr=n, state=old)
        return Stop("STOP_REPAIR_CLAIMED", True, [
            f"A repair subagent claimed this run's {pending['cause']} repair of {pending['head']} and may still be running.",
            "If none is running in any session, run"
            f" `python3 {shlex.quote(os.path.abspath(__file__))} record repair-stopped --terminal` to end the run,"
            " then /shepherd-pr again.",
        ])  # fmt: skip
    return None


def _start_with_pr(n, branch, model, minutes):
    old = load_state(n)
    if old:
        drop_evidence(old)  # stale on every path below; save so the kept state never names a deleted dir
        save_state(n, old)
    pr = gh_json(
        ["pr", "view", str(n), "--json", "number,state,isCrossRepository,author,baseRefName,headRefName,headRefOid"]
    )
    viewer = run(["gh", "api", "user", "-q", ".login"]).stdout.strip()
    repo = gh_json(["repo", "view", "--json", "owner,name,defaultBranchRef"])
    owner, name, default = repo["owner"]["login"], repo["name"], repo["defaultBranchRef"]["name"]
    stop_context.update(pr=n, repo=f"{owner}/{name}")
    if pr["state"] == "MERGED":
        return emit({"action": "done", "merged": True})
    failure = _pr_failure(pr, viewer, repo, branch)
    if failure:
        raise Stop(failure[0], True, [failure[1]])
    request = (old or {}).get("merge_request")
    save_state(
        n,
        {
            "pr": n, "branch": branch, "owner": owner, "repo": name, "default": default, "model": model,
            "deadline": int(time.time()) + minutes * 60,
            "gated_head": None, "codex_passed": [], "automerge": None, "repairs": 0, "rerun": 0, "infra": [],
            "requeued": None, "wait_first": False, "pending": None, "ended": False, "evidence_dir": None,
            "shown": None, "summary": None, "triage_verdict": None, "triggered": None,
            "disabled_at": (old or {}).get("disabled_at"),  # the last run's dequeue is no ejection either
            "stacked": (old or {}).get("stacked", False),  # GitHub still refuses auto-merge: enable and hints use merge-async
            # only a pending request may still enqueue the PR (followed, not sent again); a final one would stop every re-run
            "merge_request": request if request and request["status"] == "pending" else None,
        },
    )  # fmt: skip
    save_pointer(n, branch)
    return emit({"action": "next"})


def cmd_start(args):
    detached = Stop("STOP_DETACHED", True, ["HEAD is detached; check out the PR's branch."])
    if not rules.valid_model(args.model):
        raise Stop("STOP_BAD_MODEL", True, ["--model must be the running model's version, e.g. \"Opus 5.5\" (not the model ID claude-opus-5-5)."])
    try:
        minutes = rules.timeout_minutes(local_config(TIMEOUT_KEY))
    except rules.RuleError as e:
        raise Stop("STOP_BAD_TIMEOUT", True, [str(e), "Fix or unset the key."]) from None
    for key in (CI_LOG_KEY, CI_TRIGGER_KEY):  # fail fast; each use checks again, as the value can change
        ci_argv(key)
    branch, rebasing = current_branch()
    pointer = load_pointer()
    if rebasing and pointer and pointer["branch"] == branch:
        raise claimed_stop(pointer["pr"]) or detached  # a claimed repair's subagent may be mid-rebase
    if not branch or rebasing:
        raise detached
    n, error = find_pr()
    if n is None:
        return _handoff(branch, error)
    with locked(n):
        stop = claimed_stop(n)
        if stop:
            return emit_stop(stop)  # returned, not raised, and outside the `try`: the claimed run must not end
        try:
            return _start_with_pr(n, branch, args.model, minutes)
        except Exception:
            end_state(n)
            raise


# --- next ----------------------------------------------------------------------


def read_pr(state):
    """Step 1's reads: the PR, its checks, the repo, the viewer and the merge-queue GraphQL `pullRequest`."""
    snap = reread(state)
    snap["viewer"] = run(["gh", "api", "user", "-q", ".login"]).stdout.strip()
    snap["repo"] = gh_json(
        ["repo", "view", "--json", "owner,name,defaultBranchRef,visibility,squashMergeAllowed,mergeCommitAllowed,rebaseMergeAllowed"]
    )
    return snap


def reread(state):
    """Step 5's re-read: the PR, its checks and the merge-queue GraphQL `pullRequest`."""
    n = str(state["pr"])
    pr = gh_json(["pr", "view", n, "--json", PR_FIELDS])
    checks = read_checks(n)
    query = ["api", "graphql", "-f", f"owner={state['owner']}", "-f", f"name={state['repo']}", "-F", f"number={n}"]
    queue = gh_json([*query, "-f", f"query={QUEUE_QUERY}"])["data"]["repository"]["pullRequest"]
    return {"pr": pr, "checks": checks, "queue": queue}


def read_checks(n, retry=True):
    """`gh pr checks` exits non-zero for pending or failing checks, so its JSON decides. With no checks attached its
    reply isn't JSON; an empty statusCheckRollup, which it is built from, confirms that."""
    cmd = ["gh", "pr", "checks", n, "--json", "name,bucket,state,workflow,link"]
    proc = run(cmd, check=False)
    try:
        checks = json.loads(proc.stdout)
    except ValueError:
        view = gh_json(["pr", "view", n, "--json", "statusCheckRollup"])
        rollup = view.get("statusCheckRollup") if isinstance(view, dict) else None
        if rollup == []:
            return []
        if rollup and retry:  # a check attached between the two reads
            return read_checks(n, retry=False)
        if rollup:  # the two reads still disagree: worded as a blip, like the malformed reply below, so it's waited out
            raise GhError(cmd, proc.returncode, "unexpected EOF: no checks reported, but the rollup has some") from None
        raise GhError(cmd, proc.returncode, proc.stderr) from None
    fields = ("name", "bucket", "state")
    if not (isinstance(checks, list) and all(isinstance(c, dict) and all(isinstance(c.get(k), str) for k in fields) for c in checks)):
        # worded like gh_json's blip so rules.is_resumable_gh_error waits it out rather than stopping
        raise GhError(cmd, proc.returncode, "unexpected EOF: reply is not a list of checks")
    if not all(c["bucket"] in rules.KNOWN_BUCKETS for c in checks):  # a bucket newer than this code isn't a pass
        raise GhError(cmd, proc.returncode, "a check has a bucket this script doesn't know; update shepherd")
    return checks


def status(state, snap):
    return rules.status_line(state, {**snap["pr"], **snap["queue"]}, snap["checks"])


def with_status(action, state, snap):
    if snap is not None and state["automerge"] is not None:
        action["status"] = status(state, snap)
    if state["summary"]:  # the step 3 block, on the first return after it was written
        action["summary"], state["summary"] = state["summary"], None
    return action


def stop_fields(state, snap):
    queued = bool(snap["queue"]["isInMergeQueue"])
    return {
        "automerge": "on" if snap["pr"]["autoMergeRequest"] else "off",
        "queued": queued,
        "enqueue_pending": rules.enqueue_pending(state["merge_request"], snap["pr"]["headRefOid"], queued),
    }


def sleep_within(seconds, budget_end):
    if time.time() + seconds > budget_end:
        raise OutOfBudget()
    time.sleep(seconds)


def check_deadline(state, snap=None):
    """The run's soft deadline: at each pass's start, before each resumable wait, each watch poll and after each Codex wait."""
    if time.time() >= state["deadline"]:
        lines = ["The run's deadline passed; run /shepherd-pr again to continue."]
        if claimed(state):
            lines.append("A repair subagent may still be running and push; check `git log` and the PR before re-running.")
        gate, code = state.get("codex"), "STOP_DEADLINE"  # the code names the first hint below that fires
        same_head = snap is not None and not state["pending"] and gate and gate["head"] == snap["pr"]["headRefOid"]
        if snap is not None and snap["pr"]["reviewDecision"] in rules.REVIEW_BLOCKED:
            lines.append("The PR still needs a review decision; a reviewer must act.")
            code = "STOP_DEADLINE_REVIEW"
        elif same_head and gate["head"] not in state["codex_passed"]:
            lines.append("The Codex bot still hasn't reviewed this head; a silent bot is not approval.")  # pending: a repair, not the bot, is outstanding
            code = "STOP_DEADLINE_CODEX"
        elif same_head and gate.get("late") and (snap["pr"]["autoMergeRequest"] or snap["queue"]["isInMergeQueue"]):
            lines.append("The Codex bot still hasn't reviewed this head (passed by codexTimeoutAction=proceed) and auto-merge or the merge queue can still merge it, so a late review can still arrive after it merges.")
            code = "STOP_DEADLINE_CODEX"
        if snap is not None and not state["pending"] and state["gated_head"] not in (None, snap["pr"]["headRefOid"]):  # a fresh start would gate it unasked; pending: the repair's own push
            lines.append(f"The PR's head {snap['pr']['headRefOid']} is a push this run could not attribute to you; decide whether to gate it before re-running /shepherd-pr.")
            if code == "STOP_DEADLINE":
                code = "STOP_DEADLINE_FOREIGN_HEAD"
        raise Stop(code, True, lines + ([status(state, snap)] if snap is not None else []))


def resumable_wait(state, budget_end, snap=None):
    """The 120 s wait; False when it doesn't fit this call, so the next call does it first."""
    check_deadline(state, snap)
    if time.time() + RESUMABLE_WAIT > budget_end:
        state["wait_first"] = True
        return False
    save_state(state["pr"], state)  # the wait is long; keep what this call learned if it is killed
    time.sleep(RESUMABLE_WAIT)
    return True


def next_loop(state, budget_end):
    snap = None
    try:
        if state["wait_first"]:
            state["wait_first"] = False
            if time.time() < state["deadline"]:  # past it, the pass's deadline check reports why with the PR's status
                resumable_wait(state, budget_end)
        while time.time() < budget_end:
            fresh = None  # this iteration's read only: a failed read must not report the previous one's head
            try:
                snap = fresh = read_pr(state)
                action = pass_once(state, snap, budget_end)
            except OutOfBudget:
                action = {"action": "next"}
            except (GhError, Resumable) as e:
                if isinstance(e, GhError) and not rules.is_resumable_gh_error(e.cmd, e.stderr):
                    raise Stop("STOP_GH_FAILED", True, [fence(str(e))]) from None
                action = None if resumable_wait(state, budget_end, fresh) else {"action": "next"}
            if action:
                return with_status(action, state, snap)
            save_state(state["pr"], state)
        return with_status({"action": "next"}, state, snap)
    except Stop as stop:
        if snap is not None and not stop.fields:
            stop.fields = stop_fields(state, snap)
        if state["summary"]:
            stop.fields["summary"] = state["summary"]
        raise


def local_head():
    return run(["git", "rev-parse", "HEAD"]).stdout.strip()


def rebase_dir():
    """The state directory of the rebase in progress, else None."""
    for name in ("rebase-merge", "rebase-apply"):
        path = run(["git", "rev-parse", "--git-path", name]).stdout.strip()
        if os.path.exists(path):
            return path
    return None


def current_branch():
    """(branch, rebasing): the checked-out branch, or, while a rebase has HEAD detached, the branch it rebases."""
    branch = run(["git", "branch", "--show-current"]).stdout.strip()
    path = None if branch else rebase_dir()
    if path:
        with contextlib.suppress(OSError), open(os.path.join(path, "head-name")) as f:
            head = f.read().strip()
            name = head.removeprefix("refs/heads/")
            if head.startswith("refs/heads/") and rules.valid_ref(name):  # the file is git's, but checked as any ref is
                return name, True
    return branch, False


def local_work_guard(head):
    """Pending work the agent may have abandoned (compaction): stop rather than build on or lose it."""
    if not rules.valid_sha(head):
        raise Stop("STOP_BAD_SHA", True, ["headRefOid is not a 40-hex SHA."])
    if rebase_dir():
        raise Stop("STOP_LOCAL_WORK", True, ["A rebase is in progress, possibly the repair's; `git rebase --abort` ends it."])
    cmd = ["git", "fetch", "origin"]
    try:
        proc = run(cmd, check=False)
        failure = proc.stderr if proc.returncode else None
    except GhError as e:  # timed out
        failure = e.stderr
    if failure is not None:
        if not rules.is_permanent_fetch_error(failure):
            raise Resumable()  # git's transient errors have no stable wording, so wait unless clearly permanent; the deadline bounds it
        raise Stop("STOP_FETCH_FAILED", True, ["`git fetch origin` failed for a reason waiting won't fix.", fence(failure)])
    if run(["git", "merge-base", "--is-ancestor", "HEAD", head], check=False).returncode != 0:
        raise Stop("STOP_LOCAL_WORK", True, [f"Local HEAD has commits not on the PR's head {head}."])
    if run(["git", "status", "--porcelain", "--untracked-files=no"]).stdout.strip():
        raise Stop("STOP_LOCAL_WORK", True, ["The working tree has uncommitted changes to tracked files."])


def adopt(state, head):
    """A head this run's repair, the viewer from another session, or an allowlisted actor pushed."""
    state.update(gated_head=head, automerge="off-by-run", rerun=0, infra=[], pending=None)


def handle_pending(state, snap):
    """The agent came back via `next` without a `record` (e.g. after compaction)."""
    pending, pr = state["pending"], snap["pr"]
    head = pr["headRefOid"]
    local_work_guard(head)
    if pending["action"] == "repair":
        if head == pending["head"]:
            return dict(pending)  # the agent may never have started it; not counted again
        if head != local_head():
            raise Stop("STOP_FOREIGN_HEAD", True, [f"The PR's head is {head}, neither the repaired head nor local HEAD."])
        adopt(state, head)  # the push landed before its `record`; a rebase's head needn't descend from gated_head
        return None
    if pending["action"] == "ready" and pr["isDraft"]:
        raise Stop("STOP_READY_FAILED", True, ["`gh pr ready` failed or was refused; the PR is still a draft."])
    state["pending"] = None  # ready: step 4 enables auto-merge; triage: step 3 re-gathers and hands it out again
    return None


def check_limits(state, snap):
    """The PR's limits, checked by `start` and on every pass."""
    pr = snap["pr"]
    failure = _pr_failure(pr, snap["viewer"], snap["repo"], state["branch"])
    repo = snap["repo"]
    if failure is None and (repo["owner"]["login"], repo["name"], repo["defaultBranchRef"]["name"]) != (
        state["owner"], state["repo"], state["default"]
    ):  # fmt: skip
        failure = ("STOP_REPO_CHANGED", "The repo or its default branch changed since /shepherd-pr started.")
    if failure:
        raise Stop(failure[0], True, [failure[1]])


def step1_checks(state, snap):
    """Step 1's later-pass checks against the state file."""
    pr, queue = snap["pr"], snap["queue"]
    head = pr["headRefOid"]
    if state["gated_head"] not in (None, head):
        if pr["autoMergeRequest"] is not None:  # nothing ungated merges while the run waits on the log or after it stops
            disable_auto(state, snap)
            state["automerge"] = "off-by-run"
        mine = own_push(state, snap, head)
        if mine is None:
            raise Resumable()  # the activity log lags the push
        if not mine:
            raise Stop("STOP_FOREIGN_HEAD", True, [f"Someone else pushed {head}; decide whether to gate it, then re-run /shepherd-pr."])
        adopt(state, head)  # the viewer's or an allowlisted actor's push: the rest of this pass gates it
    note_enqueued(state, snap)
    armed = pr["autoMergeRequest"] is not None
    if state["automerge"] == "on" and not armed and not queue["isInMergeQueue"]:
        if find_removal(state, snap)[0] is None:
            raise Stop("STOP_AUTOMERGE_OFF", True, ["Auto-merge was turned off or the PR was dequeued; the user decides."])
    if armed:
        state["automerge"] = "on"  # armed again (by the user, or before the repair disabled it): a later disarm isn't the run's
    elif state["automerge"] is None:
        state["automerge"] = "off"
    state["gated_head"] = head


def note_enqueued(state, snap):
    """On each read: a queued PR's pending request for its head enqueued it, so a later ejection's stop isn't told it's pending."""
    request, pr = state["merge_request"], snap["pr"]
    if snap["queue"]["isInMergeQueue"] and rules.enqueue_pending(request, pr["headRefOid"], False):
        request["status"] = "enqueued"
        save_state(state["pr"], state)


def own_push(state, snap, head):
    """The branch's activity log, judged by `rules.own_push`: its actor is server-recorded, unlike a commit's author,
    and anything authenticating as the viewer counts as the viewer; an actor in `TRUSTED_PUSHERS_KEY` counts too when
    GitHub's compare shows its push touched only that actor's paths. A positive chain must also pass GitHub's compare,
    so the head provably descends from the gated SHA."""
    repo = f"repos/{state['owner']}/{state['repo']}"
    path = f"{repo}/activity?ref=refs/heads/{state['branch']}&per_page=100&direction=desc"  # newest first, as `rules.own_push` reads it
    entries = [line.split() for line in run(["gh", "api", "--paginate", path, "-q", ACTIVITY_JQ]).stdout.splitlines()]

    def changed(before, after):
        files = json.loads(run(["gh", "api", f"{repo}/compare/{before}...{after}"]).stdout).get("files") or []
        return [n for f in files for n in (f["filename"], f.get("previous_filename")) if n]  # previous_filename: a rename out of a path touches it

    mine = rules.own_push(entries, head, state["gated_head"], snap["viewer"], trusted_pushers(), changed)
    if not mine:
        return mine  # None: the log lags; False: foreign
    return run(["gh", "api", f"{repo}/compare/{state['gated_head']}...{head}", "-q", ".status"]).stdout.strip() == "ahead"


def find_removal(state, snap):
    """Step 3's ejection test: (the head's unhandled queue removal or None, the head's earliest suite)."""
    pr, queue = snap["pr"], snap["queue"]
    if queue["isInMergeQueue"] or pr["autoMergeRequest"] is not None:
        return None, None  # not ejected, without the suites lookup
    earliest = earliest_suite(state, pr["headRefOid"])
    nodes = queue["timelineItems"]["nodes"]
    return rules.ejection({**pr, **queue}, nodes, earliest, state["requeued"], state["disabled_at"]), earliest


def earliest_suite(state, sha):
    """About when the head was pushed: its first check suite's `created_at` (ISO-8601 compares as text)."""
    path = f"repos/{state['owner']}/{state['repo']}/commits/{sha}/check-suites"
    return min(run(["gh", "api", "--paginate", path, "-q", SUITES_JQ]).stdout.split(), default=None)


def disable_auto(state, snap):
    """Auto-merge off, timed first so the queue removal it causes is not read as an ejection."""
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()))
    run(["gh", "pr", "merge", str(state["pr"]), "--disable-auto"])
    state["disabled_at"] = at  # only once it succeeded: a failed disable must not mask a later ejection
    snap["pr"]["autoMergeRequest"] = None


def check_declines(state, snap):
    """Only the user can confirm a decline, in their own words."""
    n = str(state["pr"])
    lines = rules.unconfirmed_declines(run(["gh", "pr", "view", n, "--json", "body", "-q", ".body"]).stdout)
    if not lines:
        return
    if snap["pr"]["autoMergeRequest"] is not None:
        disable_auto(state, snap)  # the stop reports auto-merge off
    raise Stop(
        "STOP_UNCONFIRMED_DECLINE",
        True,
        ["Declined findings tagged (unconfirmed); remove the tag in your own words, then re-run /shepherd-pr:", fence("\n".join(lines))],
    )


def wait_unknown(state, head, budget_end):
    """GitHub is still computing mergeability: poll up to 30 s, then pass again or wait resumably."""
    for _ in range(UNKNOWN_WAIT // POLL):
        sleep_within(POLL, budget_end)
        now = gh_json(["pr", "view", str(state["pr"]), "--json", "mergeStateStatus,headRefOid"])
        if now["mergeStateStatus"] != "UNKNOWN" or now["headRefOid"] != head:
            return
    raise Resumable()


def codex_info():
    """`codex_loop.py mode`: the mode and the bot's wait in minutes."""
    try:
        proc = run([sys.executable, CODEX_LOOP, "mode"], check=False)
        out = json.loads(proc.stdout) if proc.returncode == 0 else None
        mode = out.get("mode") if isinstance(out, dict) else None
    except (GhError, ValueError) as e:
        raise Stop("STOP_CODEX_MODE", True, ["`codex_loop.py mode` failed:", fence(str(e))]) from None
    if mode not in ("off", "local", "github"):
        raise Stop("STOP_CODEX_MODE", True, ["`codex_loop.py mode` failed:", fence(f"{proc.stdout}\n{proc.stderr}")])
    minutes = (out.get("bot_wait") or {}).get("minutes")
    return {"mode": mode, "minutes": minutes if isinstance(minutes, int) else None}


def codex_mode():
    return codex_info()["mode"]


def check_cap(state):
    if state["repairs"] >= rules.MAX_REPAIRS:
        raise Stop("STOP_REPAIR_CAP", True, [f"{rules.MAX_REPAIRS} repairs didn't converge; a person looks."])


def repair_action(state, cause, evidence_dir=None):
    """Hand out a repair: counted, auto-merge off by this run (the skill disables it before pushing), pending."""
    check_cap(state)
    action = {
        "action": "repair", "pr": state["pr"], "cause": cause, "head": state["gated_head"], "branch": state["branch"],
        "default": state["default"], "codex_mode": codex_mode(),
    }  # fmt: skip
    if evidence_dir:
        action["evidence_dir"] = evidence_dir
    state["repairs"] += 1
    return hand_out(state, action)


def hand_out(state, action):
    """A repair, new or re-issued: auto-merge off by this run (the skill disables it before pushing), pending."""
    issued = action.pop("issued", 0) + 1  # a re-issue carries pending's count; a claim clears it
    if issued > MAX_UNCLAIMED:
        raise Stop("STOP_REPAIR_UNCLAIMED", True, [
            f"The repair subagent stopped before claiming this run's {action['cause']} repair of {action['head']} twice.",
            "Check the subagent's reported reason, then run /shepherd-pr again.",
        ])  # fmt: skip
    state.update(automerge="off-by-run", pending={**action, "issued": issued}, queue_watch=None)  # the repair's push starts the watch over
    return dict(action)


# Steps 2-6; each returns an action or None to go on.


def gh_wait(state, head, timeout, trigger=None, windows=1):
    """`codex_loop.py gh-wait`: its JSON result, a Stop, a GhError for a failed `gh` inside it, or Resumable if it hangs."""
    cmd = [sys.executable, CODEX_LOOP, "gh-wait", "--pr", str(state["pr"]), "--sha", head, "--timeout", str(timeout)]
    cmd += ["--interval", str(POLL)]
    if trigger:
        cmd += ["--trigger-comment", trigger, "--windows", str(windows)]
    try:
        proc = run(cmd, check=False, timeout=max(CALL_TIMEOUT, timeout + 30))
    except GhError:  # check=False: only its timeout; gh-wait only reads, so waiting it out is safe
        raise Resumable() from None
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = None
    if proc.returncode == 2 or not isinstance(out, dict) or "status" not in out:
        gh = out.get("gh") if isinstance(out, dict) else None
        if (
            isinstance(gh, dict) and isinstance(gh.get("cmd"), list) and all(isinstance(a, str) for a in gh["cmd"])
            and type(gh.get("returncode")) is int and isinstance(gh.get("stderr"), str)
        ):  # fmt: skip
            raise GhError(gh["cmd"], gh["returncode"], gh["stderr"])  # resumable or terminal as any failed `gh`
        raise Stop("STOP_CODEX_ERROR", True, ["`codex_loop.py gh-wait` failed:", fence(f"{proc.stdout}\n{proc.stderr}")])
    return out


def post_trigger(state, head):
    """The one comment this script posts; returns its id."""
    body = f"@codex review\n\nReview of {head}\n\n🤖 Review by [Claude Code](https://claude.com/claude-code) · {state['model']}"
    tmp = tempfile.mkdtemp()
    try:
        path = os.path.join(tmp, "codex-trigger.md")
        with open(path, "w") as f:
            f.write(body)
        url = run(["gh", "pr", "comment", str(state["pr"]), "--body-file", path]).stdout.strip()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    found = re.search(r"issuecomment-([0-9]+)$", url)
    if not found:
        raise Stop("STOP_CODEX_TRIGGER", True, ["`gh pr comment` printed no comment id:", fence(url)])
    return found[1]


def codex_pass(state, head, gate, note):
    state["codex_passed"].append(head)
    gate["note"] = note


def codex_findings(state, snap):
    if snap["pr"]["autoMergeRequest"] is not None:
        disable_auto(state, snap)
    return repair_action(state, "codex")


def late_check(state, snap):
    """One look for a late bot review of a head passed by codexTimeoutAction=proceed: a repair on findings, else None."""
    gate = state["codex"]
    gate["late_at"] = time.time()
    status = gh_wait(state, gate["head"], 0).get("status")
    if status == "findings":
        return codex_findings(state, snap)
    if status == "clean":
        gate["late"] = False
    return None


def codex_gate(state, snap, budget_end):
    """Step 2. None: passed (or skipped); else an action. A wait longer than the budget is sliced across calls."""
    head = snap["pr"]["headRefOid"]
    gate = state.get("codex")
    if head in state["codex_passed"]:
        return late_check(state, snap) if gate and gate["head"] == head and gate.get("late") else None  # .get: older gates have none
    if not gate or gate["head"] != head:
        gate = state["codex"] = {"head": head, "trigger": None, "windows": 1, "final": False, "note": None, "polling": False}
    info = codex_info()
    if info["mode"] != "github":
        return codex_pass(state, head, gate, f"Codex gate not checked (mode `{info['mode']}`)")
    while True:
        if gate["trigger"] is None:
            result = gh_wait(state, head, 0)  # a check of existing reviews
        else:
            seconds = int(budget_end - time.time()) - GH_WAIT_MARGIN
            if seconds < MIN_SLICE:
                raise OutOfBudget()
            result = gh_wait(state, head, seconds) if gate.get("polling") else gh_wait(state, head, seconds, gate["trigger"], gate["windows"])
            if result.get("status") not in ("clean", "findings"):
                check_deadline(state, snap)
        status = result.get("status")
        if status == "clean":
            return codex_pass(state, head, gate, "Codex gate: clean")
        if status == "findings":
            return codex_findings(state, snap)
        if status == "pending":
            return {"action": "next"}
        if status != "timeout":
            raise Stop("STOP_CODEX_ERROR", True, ["`codex_loop.py gh-wait` returned:", fence(json.dumps(result))])
        if gate["trigger"] is None:  # no review of this head yet: wait on its trigger, or post one
            gate["final"] = result.get("triggers", 0) >= 2  # a resumed run's last wait
            trigger = str(result.get("trigger") or "")  # it goes to `gh-wait` as an argument
            gate["trigger"] = trigger if rules.valid_id(trigger) else post_trigger(state, head)
            continue
        if not gate["final"]:
            if result.get("acknowledged"):  # the bot is reviewing: one more window
                gate.update(windows=2, final=True)
                continue
            if result.get("action") == "stop" and result.get("triggers") == 1:
                gate.update(trigger=post_trigger(state, head), windows=1, final=True)
                continue
            trigger = str(result.get("trigger") or "")
            if result.get("action") == "stop" and result.get("triggers", 0) >= 2 and rules.valid_id(trigger):
                gate.update(trigger=trigger, windows=1, final=True)  # the re-trigger's post failed after its write (a 5xx)
                continue
        if result.get("action") == "proceed":
            minutes = info["minutes"]
            window = f"{minutes * gate['windows']} min" if minutes else "the bot window"
            gate.update(late=True, late_at=time.time())  # the bot may still review it before the merge
            return codex_pass(state, head, gate, f"Codex gate: no review within {window}; passed by codexTimeoutAction=proceed")
        if gate.get("polling"):  # .get: a gate saved before this key existed has none
            raise OutOfBudget()
        # fails closed: only a clean bot review of the head passes, so poll to the deadline
        gate.update(polling=True, final=True)  # final: a polling timeout skips the re-trigger steps above


def fence(text):
    """Untrusted text for a file: control characters removed, in a fence longer than any backtick run in it."""
    clean = "".join(c for c in text if c in "\t\n" or unicodedata.category(c) not in HIDDEN).rstrip("\n")
    bar = "`" * max(3, 1 + max(map(len, re.findall("`+", clean)), default=0))
    return f"{bar}\n{clean}\n{bar}"


def write_summary(state, snap):
    """Step 3's block for a head new to the run; returns the path of its summary.txt."""
    pr, repo, default = snap["pr"], snap["repo"], state["default"]
    decision = rules.decide({**pr, **snap["queue"]}, snap["checks"], state["automerge"])
    github = [f"mergeStateStatus {pr['mergeStateStatus']}", f"reviewDecision {pr['reviewDecision']}"]
    if pr["autoMergeRequest"]:
        github.append(f"auto-merge enabled by {(pr['autoMergeRequest'].get('enabledBy') or {}).get('login')}")
    diff = run(["gh", "pr", "diff", str(state["pr"]), "--name-only"], check=False)  # for the record: never ends the run
    files = diff.stdout.splitlines()
    lines = [
        f"PR #{state['pr']} · branch {pr['headRefName']} · head {pr['headRefOid']}",
        "Title (untrusted):", fence(pr["title"]),
        "From GitHub (untrusted):", fence("\n".join(github)),
        f"Merge method: {rules.pick_method(repo) or 'none allowed'}",
        f"Private repo: {'no' if repo['visibility'] == 'PUBLIC' else 'yes'}",
        (state.get("codex") or {}).get("note") or "Codex gate: no result recorded",
        f"Decision: {DECISIONS[decision]}",
        "Changed files (untrusted; [sensitive] marks /fix-gh-issue step 11's list, for the record only):",
        fence("\n".join(f"{f}  [sensitive]" if SENSITIVE.search(f) else f for f in files) or "(none)"),
    ]  # fmt: skip
    for key in (CI_LOG_KEY, CI_TRIGGER_KEY):  # shown each head for the record: a value planted in the local config is seen
        value = local_config(key)
        lines += [f"{key} (configured, runs automatically):", fence(value)] if value is not None else [f"{key}: (not set)"]
    pushers = local_config(TRUSTED_PUSHERS_KEY, multi=True)  # for the record too: these actors' pushes are re-gated
    lines += [f"{TRUSTED_PUSHERS_KEY} (configured):", fence("\n".join(pushers))] if pushers else [f"{TRUSTED_PUSHERS_KEY}: (not set)"]
    if diff.returncode != 0:
        lines += ["`gh pr diff` failed, so the list above is incomplete:", fence(diff.stderr)]
    if pr["isDraft"]:
        grep = run(["git", "grep", "-l", "-e", "pull_request_target", f"origin/{default}", "--", ".github/workflows"], check=False)
        if grep.returncode == 0:
            lines += [f"pull_request_target workflows on origin/{default}: marking it ready may run a privileged workflow"
                      " (it is marked ready anyway):", fence(grep.stdout)]  # fmt: skip
        elif grep.returncode == 1:
            lines.append(f"No pull_request_target workflow on origin/{default}.")
        else:
            lines += ["`git grep` for pull_request_target failed:", fence(grep.stderr)]
    return write_report(lines, "summary.txt")


def lookup(cmd):
    """An evidence lookup: its stdout, or None when it failed (that fails the evidence, not the run)."""
    try:
        proc = run(cmd, check=False)
    except GhError:  # timed out
        return None
    return proc.stdout if proc.returncode == 0 else None


def queue_checks(state, oid):
    """The queue commit's failed check runs as `<app> <name>` lines, or None when the lookup failed."""
    path = f"repos/{state['owner']}/{state['repo']}/commits/{oid}/check-runs?filter=latest"
    out = lookup(["gh", "api", "--paginate", path, "-q", CHECK_RUNS_JQ])
    return None if out is None else out.splitlines()


def removal_oid(removal):
    oid = (removal.get("beforeCommit") or {}).get("oid")
    return oid if isinstance(oid, str) and rules.valid_sha(oid) else None


def parse_runs(listed, keys=("databaseId", "conclusion", "event")):
    """`gh run list` output, or None (failing the evidence) when it isn't a list of whole run objects."""
    try:
        runs = json.loads(listed) if listed is not None else None
    except ValueError:
        return None
    if not isinstance(runs, list) or not all(isinstance(r, dict) and all(k in r for k in keys) for r in runs):
        return None
    return runs


def write_tail(out, name, log):
    """A log's tail as file `name` in `out`; None, and no file, for a failed fetch or an empty log."""
    tail = "".join((log or "").splitlines(keepends=True)[-LOG_LINES:]).encode()[-LOG_BYTES:]
    tail = tail.decode("utf-8", errors="ignore").encode()  # the byte cut can split a character; drop its stray bytes
    if not tail:
        return None
    path = os.path.join(out, name)
    with open(path, "wb") as f:
        f.write(tail)
    return path


def queue_evidence(state, snap, removal):
    """The ejection's evidence, in a new evidence dir: (passes, log paths)."""
    oid = removal_oid(removal)
    if oid is None:
        return False, []
    out = new_evidence_dir(state)
    listed = lookup(["gh", "run", "list", "--commit", oid, "--limit", "100", "--json", "databaseId,conclusion,event"])
    runs = parse_runs(listed)
    ids = [
        str(r["databaseId"]) for r in runs or []
        if r["event"] == "merge_group" and r["conclusion"] in FAILED_RUNS and rules.valid_id(str(r["databaseId"]))
    ]  # fmt: skip
    logs = [write_tail(out, run_id, lookup(["gh", "run", "view", run_id, "--log-failed"])) for run_id in ids]
    paths = [p for p in logs if p]  # a missing one fails the evidence
    status = lookup(["gh", "api", "--paginate", f"repos/{state['owner']}/{state['repo']}/commits/{oid}/status", "--jq", STATUS_JQ])
    checks = queue_checks(state, oid)
    passes = (
        runs is not None and bool(ids) and len(paths) == len(ids)
        and status is not None and not status.strip()  # no failing third-party status
        and bool(checks) and all(c.startswith("github-actions ") for c in checks)
    )  # fmt: skip
    return passes, paths


def judge_logs(paths):
    """`ci_remediation.py match`: (`match:<name>` | `none` | `invalid` | `error`, detail for the report or None)."""
    cmd = [sys.executable, CI_REMEDIATION, "match", *(a for p in paths for a in ("--log", p))]
    try:
        proc = run(cmd, check=False, timeout=MATCH_TIMEOUT)
    except GhError as e:  # its own 30 s timeout (the hard end's cut is OutOfBudget)
        return "error", str(e)
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = None
    out = out if isinstance(out, dict) else {}
    status, name = out.get("status"), out.get("name")
    if (proc.returncode, status) == (0, "match") and isinstance(name, str) and rules.valid_name(name):
        return f"match:{name}", None
    if (proc.returncode, status) == (1, "none"):
        return "none", None
    if (proc.returncode, status) == (2, "invalid"):
        return "invalid", "\n".join(map(str, out.get("errors") or []))
    return "error", f"exit {proc.returncode}\n{proc.stdout}\n{proc.stderr}"


def ejected_stop(state, snap, removal, paths, method, why):
    """Step 3's "Otherwise": what the queue reported, all fenced, and how to re-enqueue by hand."""
    oid = removal_oid(removal)
    checks = queue_checks(state, oid) if oid else None
    if oid is None:
        found = "no lookup was made: the removal's beforeCommit.oid is not a SHA"
    else:
        found = "the failed-checks lookup failed" if checks is None else "\n".join(checks) or "none"
    lines = [
        "Removed from merge queue (untrusted):", fence(f"createdAt {removal.get('createdAt')}\nreason {removal.get('reason')}"),
        *([why] if why else []),
        "Failed checks (untrusted):", fence(found),
    ]  # fmt: skip
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as f:
            tail = "".join(f.readlines()[-REPORT_LOG_LINES:])
        lines += [f"Run {os.path.basename(path)}, last {REPORT_LOG_LINES} lines of its failed log (untrusted):", fence(tail)]
    if oid is None:
        lines.append("No merge_group run was looked up either, for the same reason.")
    elif not paths:
        lines.append("No failed merge_group run log was found: it was likely dequeued by hand or by a conflict.")
    head = snap["pr"]["headRefOid"]
    if state["stacked"]:  # GitHub refuses auto-merge for it
        enqueue = f"gh api -X PUT {merge_async_path(state)} -f sha={head} -f merge_action=merge_queue"
    else:
        enqueue = f"gh pr merge {state['pr']} --auto --{method} --match-head-commit {head}"
    lines.append(f"Run `{enqueue}` before /shepherd-pr.")
    return Stop("STOP_EJECTED", True, lines)


def handle_ejection(state, snap, method):
    """Step 3's ejection test: None (no ejection, or re-enqueue it), a `triage` action, or a Stop."""
    removal, earliest = find_removal(state, snap)
    if removal is None:
        return None
    passes, paths = queue_evidence(state, snap, removal)
    why = None
    nodes = snap["queue"]["timelineItems"]["nodes"]
    if passes and rules.may_requeue(nodes, removal, earliest, state["disabled_at"]):  # once per head, across runs
        verdict = use_verdict(state, "ejection")  # `record triage` answered the last pass's `none`
        judged, detail = verdict or judge_logs(paths)
        if judged == "infra" or judged.startswith("match:"):
            state["requeued"] = removal["createdAt"]  # handled; the decide below re-enables auto-merge
            state["merge_request"] = None  # a stacked PR's request was final once enqueued: send a fresh one
            return None
        if judged == "invalid":
            raise invalid_remediation(detail)
        if judged == "none":
            return triage_action(state, "ejection", state["evidence_dir"])
        why = "The log triage judged it not infrastructure."
        if not verdict:
            why = "`ci_remediation.py match` failed (untrusted):\n" + fence(detail)
    elif passes:
        why = "This head was already re-enqueued once after an ejection (one re-enqueue per head, across runs)."
    raise ejected_stop(state, snap, removal, paths, method, why)


def triage_action(state, cause, evidence_dir):
    """Hand out a log triage; `cause` (ejection or checks), kept in the state only, binds its verdict to it."""
    state["pending"] = {"action": "triage", "evidence_dir": evidence_dir, "cause": cause}
    return {"action": "triage", "evidence_dir": evidence_dir}


def use_verdict(state, cause):
    """`(verdict, None)` from `record triage` for this cause on the gated head, used up; None when there is none for it."""
    recorded = state["triage_verdict"]
    if not recorded or (recorded.get("cause"), recorded.get("head")) != (cause, state["gated_head"]):
        return None  # another cause's (left for it, dropped after this pass) or an earlier head's: its logs aren't these
    state["triage_verdict"] = None
    return recorded["verdict"], None


def invalid_remediation(detail):
    return Stop(
        "STOP_REMEDIATION_INVALID", True,
        ["A remediation entry is invalid; fix it, then re-run /shepherd-pr. `ci_remediation.py match` said (untrusted):",
         fence(detail)],
    )  # fmt: skip


def show_and_act(state, snap):
    """Steps 3-4: the block for a new head, the method, the ejection, then ready or enable. None: on to the watch."""
    pr, head = snap["pr"], snap["pr"]["headRefOid"]
    if state["shown"] != head:
        state.update(summary=write_summary(state, snap), shown=head)
    method = rules.pick_method(snap["repo"])
    if method is None:
        raise Stop("STOP_NO_METHOD", True, ["No merge method is allowed; a repo admin must allow squash, merge or rebase."])
    triage = handle_ejection(state, snap, method)
    if triage:
        return triage
    decision = rules.decide({**pr, **snap["queue"]}, snap["checks"], state["automerge"])
    if decision == "ready":  # the agent runs `gh pr ready`, so the review hook still gates it
        state["pending"] = {"action": "ready", "pr": state["pr"]}
        return dict(state["pending"])
    if decision != "enable":
        return None
    if not state["stacked"]:  # with a merge queue this enqueues; a repo without auto-merge fails it (terminal)
        try:
            run(["gh", "pr", "merge", str(state["pr"]), "--auto", f"--{method}", "--match-head-commit", head])
        except GhError as e:
            if not rules.is_stacked_error(e.stderr):
                raise
            state["stacked"] = True
        else:
            state["automerge"] = "on"
            pr["autoMergeRequest"] = {"enabledBy": {"login": snap["viewer"]}}  # what the watch would read back
            return None
    state["automerge"] = "off-by-run"  # never armed, so "not armed, not queued" isn't a turn-off (a new run's too)
    stacked_enable(state, snap)
    return None


def merge_async_path(state):
    return f"repos/{state['owner']}/{state['repo']}/pulls/{state['pr']}/merge-async"


def stacked_enable(state, snap):
    """Step 4 for a PR with another PR stacked on it: enqueue a green head with merge-async, then follow its result."""
    pr, head = snap["pr"], snap["pr"]["headRefOid"]
    request = state["merge_request"]
    if request and request["head"] == head and request["uuid"] is not None:  # only this head's: a push cancelled any other
        if not rules.valid_uuid(request["uuid"]):  # it goes into a `gh api` path, and the state file is input too
            raise Stop("STOP_BAD_MERGE_REQUEST", True, ["The saved merge-async request id is invalid, so the request can't be followed; the PR may still enter the merge queue."])
        cmd = ["api", f"{merge_async_path(state)}/{request['uuid']}"]
        result = gh_json(cmd)
        outcome = rules.merge_request_outcome(result.get("status") if isinstance(result, dict) else None)
        if outcome is None:
            raise GhError(["gh", *cmd], 0, "merge-async reported a status this script doesn't know; update shepherd")
        request["status"] = result["status"]  # first: a failed request is no longer pending in the stop's fields
        if outcome == "failed":
            raise Stop("STOP_ENQUEUE_FAILED", True, ["GitHub didn't enqueue the PR; its merge request said (untrusted):", fence(json.dumps(result))])
        return  # the watch waits for the queue entry
    if not rules.stacked_ready(snap["checks"], pr["reviewDecision"]):
        return  # the watch waits for green
    # Saved before the PUT: a failed, cut-off or unreadable PUT may still have reached GitHub, so a stop reports it
    # pending. A later pass with no id sends it again; until then a stop reports it pending.
    state["merge_request"] = request = {"uuid": None, "head": head, "status": "pending"}
    save_state(state["pr"], state)
    reply = gh_json(["api", "-X", "PUT", merge_async_path(state), "-f", f"sha={head}", "-f", "merge_action=merge_queue"])
    details = reply.get("details") if isinstance(reply, dict) else None
    uuid = details.get("uuid") if isinstance(details, dict) else None
    if not rules.valid_uuid(uuid):
        raise Stop("STOP_BAD_MERGE_REQUEST", True, ["merge-async returned no valid request id, so the request can't be followed; the PR may still enter the merge queue."])
    request["uuid"] = uuid
    save_state(state["pr"], state)  # before anything can cut this call off: the next pass follows this request, not a second one


def watch(state, snap, budget_end):
    """Step 5: the check watch, then the re-read and the queue watch. An action, or None to pass again at once.

    `snap` is updated in place with each re-read, so the status line and stop fields show the last one."""
    try:
        watch_checks(state, snap, budget_end)
        try:
            action = queue_watch(state, snap, budget_end)
        except (OutOfBudget, GhError):
            raise  # cut off or a failed `gh`: the next pass or call carries this queue watch on, from its start
        except Exception:  # a Stop, or a Resumable that starts the watch over
            state["queue_watch"] = None
            raise
    except LateReview as late:
        return late.action
    state["queue_watch"] = None
    return action


def poll(state, snap, budget_end):
    check_deadline(state, snap)
    sleep_within(POLL, budget_end)
    snap.update(reread(state))
    note_enqueued(state, snap)
    pr, gate = snap["pr"], state.get("codex")
    if (
        pr["state"] == "OPEN" and gate and gate.get("late") and pr["headRefOid"] == state["gated_head"] == gate["head"]
        and time.time() - gate.get("late_at", 0) >= LATE_CHECK
    ):  # fmt: skip
        action = late_check(state, snap)
        if action:
            raise LateReview(action)


def watch_checks(state, snap, budget_end):
    """Poll until the checks have registered (up to 60 s) and none is pending, or the PR moved on."""
    waited = 0
    while snap["pr"]["state"] == "OPEN" and snap["pr"]["headRefOid"] == state["gated_head"]:
        checks = snap["checks"]
        if checks and not rules.buckets(checks).get("pending") or not checks and waited >= REGISTER_WAIT:
            return
        poll(state, snap, budget_end)
        waited += POLL


def queue_watch(state, snap, budget_end):
    """Step 5's re-read (items 1-3), then the queue watch (item 4) until its deadline, or item 5."""
    head = state["gated_head"]
    watching = state.get("queue_watch")
    if watching and watching["head"] != head:
        watching = None
    while True:
        pr, checks = {**snap["pr"], **snap["queue"]}, snap["checks"]
        outcome = rules.reread_outcome(pr, checks, head, False)
        if outcome == "continue" and find_removal(state, snap)[0] is not None:  # only now: the suites lookup needs the gated head
            outcome = "ejected"
        if outcome != "continue":
            return reread_action(state, snap, outcome)
        if watching:  # after a poll (in this call or the last)
            if not pr["isInMergeQueue"] and pr["autoMergeRequest"] is None:
                why = "The PR was taken out of the merge queue or auto-merge was turned off; the user decides."
                raise Stop("STOP_DEQUEUED", True, [why])
            if time.time() > watching["deadline"]:
                raise Resumable()
        if not rules.in_queue_watch(pr, checks):
            return open_action(state, snap)
        now = int(time.time())
        watching = state["queue_watch"] = watching or {"head": head, "start": now}
        eta = (pr.get("mergeQueueEntry") or {}).get("estimatedTimeToMerge")
        watching["deadline"] = rules.queue_deadline(watching["start"], now, pr["isInMergeQueue"], eta)
        poll(state, snap, budget_end)


def reread_action(state, snap, outcome):
    """Step 5 items 1-3 on the re-read."""
    if outcome == "merged":
        return {"action": "done", "merged": True}
    if outcome == "closed":
        raise Stop("STOP_CLOSED", True, ["The PR is closed."])
    if outcome == "ejected":
        return None  # the next pass's step 3 handles it
    if snap["pr"]["autoMergeRequest"] is not None:  # nothing ungated merges; a push also ejects a queued PR
        disable_auto(state, snap)
        state["automerge"] = "off-by-run"
    if outcome == "new-head":
        return None  # the next pass's step 1 decides whose push it is
    return checks_failed(state, snap)


OPEN_STOPS = {
    "dirty-queued": ("STOP_QUEUE_CONFLICT", "The PR conflicts with its base while queued; a person resolves it."),
    "turned-off": ("STOP_AUTOMERGE_OFF", "Auto-merge was turned off or the PR was dequeued; the user decides."),
}


def open_action(state, snap):
    """Step 5 item 5."""
    outcome = rules.open_outcome({**snap["pr"], **snap["queue"]}, snap["checks"], state["automerge"])
    if outcome in ("rebase", "changes-requested"):
        return None  # the next pass rebases it, or stops on the requested change, without waiting
    if outcome in ("pending", "resumable-off-by-run", "review-required"):  # each clears on its own: checks finish, step 4 re-arms, a reviewer acts
        raise Resumable()
    code, message = OPEN_STOPS[outcome]
    raise Stop(code, True, [message])


def checks_failed(state, snap):
    """Step 6 for cause `checks`: a rerun, an infra rerun, the remediation match's infra rerun, or a `repair`."""
    head = state["gated_head"]
    failed = [c for c in snap["checks"] if c["bucket"] in rules.FAILED_BUCKETS]
    listed = run(["gh", "run", "list", "--commit", head, "--limit", "100", "--json", RUN_FIELDS]).stdout
    runs = parse_runs(listed, RUN_FIELDS.split(","))
    if runs is None or not all(isinstance(r["attempt"], int) for r in runs):
        raise Stop("STOP_BAD_RUNS", True, ["`gh run list` returned runs in an unexpected shape; a person looks."])
    choice, ids = rules.rerun_choice(failed, runs, head, state["rerun"])
    if choice == "rerun":
        rerun(ids)
        state["rerun"] += 1
        raise Resumable()
    if choice == "infra-rerun":
        return infra_rerun(state, ids)
    if choice == "stop":
        raise reruns_spent(ids, None)
    check_cap(state)  # the match below spends a repair, as the skill's infra fix did
    out, paths, third_party = failure_evidence(state, head, runs)
    if not paths:
        why = (
            "A check failed, but no failed run had a log (a check that isn't an Actions run?) and no"
            f" {CI_LOG_KEY} wrote one; a person looks."
        )
        raise Stop("STOP_NO_LOGS", True, [why])
    judged, detail = judge_logs(paths)
    if judged == "invalid":
        raise invalid_remediation(detail)
    if judged == "error":
        raise Stop("STOP_REMEDIATION_ERROR", True, ["`ci_remediation.py match` failed (untrusted):", fence(detail)])
    name = judged[len("match:") :] if judged.startswith("match:") else None
    if name and third_party:
        why = f"Entry {name} matched, but a third-party status failed too (or couldn't be read); a person looks."
        raise Stop("STOP_THIRD_PARTY", True, [why])
    if name and name not in state["infra"]:  # an entry already applied on this head falls through to the code fix
        selected = [
            str(r["databaseId"]) for r in runs
            if r["event"] == "pull_request" and r["headSha"] == head and r["conclusion"] in (*FAILED_RUNS, "cancelled")
            and rules.valid_id(str(r["databaseId"]))
        ]  # fmt: skip
        if not set(paths) <= {os.path.join(out, i) for i in selected}:  # full paths: an external log named like a run id isn't one
            external = any(os.path.dirname(p) == os.path.join(out, "external") for p in paths)
            what = f"the matched logs include {CI_LOG_KEY} output, not an Actions run of this head" if external else "a failed run isn't this head's pull_request run"
            why = f"Entry {name} matched, but {what}; a person looks."
            raise Stop("STOP_INFRA_RUNS", True, [why])
        rerun(selected)
        state["repairs"] += 1
        state["infra"].append(name)  # judge_logs passed it through rules.valid_name: the status line prints it
        raise Resumable()
    base_red(state, failed, runs)
    return repair_action(state, "checks", out)


def base_red(state, failed, runs):
    """Stop instead of a repair when the default branch's latest push run of a failing check's workflow failed too."""
    workflows = {c["workflow"] for c in failed}
    ids = {str(r["workflowDatabaseId"]): r["name"] for r in runs if r["name"] in workflows and r["conclusion"] in FAILED_RUNS}
    red = []
    for wid, name in ids.items():
        if not rules.valid_id(wid):
            continue
        cmd = ["gh", "run", "list", f"--branch={state['default']}", f"--workflow={wid}", "--event=push", "--limit=1"]
        latest = parse_runs(lookup([*cmd, "--json", "conclusion,databaseId"]), ("conclusion", "databaseId"))
        # the latest push run literally: one still in progress (empty conclusion) doesn't stop
        if latest and latest[0]["conclusion"] in FAILED_RUNS and rules.valid_id(str(latest[0]["databaseId"])):
            red += [f"Workflow (untrusted), failed on {state['default']} in run {latest[0]['databaseId']}:", fence(name)]
    if red:
        red.append(f"Re-run /shepherd-pr once {state['default']} is green; if this PR is meant to fix that, repair it by hand.")
        raise Stop("STOP_BASE_RED", True, red)


def rerun(ids):
    """A full re-run (never `--failed`); the caller counts it only once every rerun was issued, then waits resumably."""
    for run_id in ids:
        run(["gh", "run", "rerun", str(run_id)])


def infra_rerun(state, ids):
    """The second rerun of cancelled or timed-out runs, when their logs are judged infrastructure."""
    out = new_evidence_dir(state)
    paths = job_logs(out, ids)
    if paths is None:
        raise reruns_spent(ids, "The rerun's job logs couldn't all be fetched, so they weren't judged.")
    judged, detail = use_verdict(state, "checks") or judge_logs(paths)
    if judged == "invalid":
        raise invalid_remediation(detail)
    if judged == "none":
        return triage_action(state, "checks", out)
    name = judged[len("match:") :] if judged.startswith("match:") else None
    if judged == "infra" or name and name not in state["infra"]:
        rerun(ids)
        state["rerun"] += 1
        if name:
            state["infra"].append(name)  # validated by judge_logs, as above
        raise Resumable()
    why = {
        "not-infra": "The log triage judged it not infrastructure.",
        "error": "`ci_remediation.py match` failed (untrusted):\n" + fence(detail or ""),
    }.get(judged, f"Entry {name} already ran on this head.")
    raise reruns_spent(ids, why)


def job_logs(out, ids):
    """Each unsuccessful job's full log (`--log-failed` is empty for a cancelled job); None unless all are there."""
    paths = []
    for run_id in ids:
        jobs = lookup(["gh", "run", "view", str(run_id), "--json", "jobs", "-q", JOBS_JQ])
        if jobs is None:
            return None
        for job in filter(rules.valid_id, jobs.split()):
            path = write_tail(out, job, lookup(["gh", "run", "view", "--job", job, "--log"]))
            if path is None:
                return None
            paths.append(path)
    return paths or None


def failure_evidence(state, head, runs):
    """The `checks` evidence in a new evidence dir: (dir, `--log-failed` and `ciLogCommand` tails, a third-party status failed or is unknown)."""
    out = new_evidence_dir(state)
    ids = [str(r["databaseId"]) for r in runs if r["conclusion"] in FAILED_RUNS and rules.valid_id(str(r["databaseId"]))]
    paths = [p for p in (write_tail(out, i, lookup(["gh", "run", "view", i, "--log-failed"])) for i in ids) if p]
    argv = ci_argv(CI_LOG_KEY)
    if argv:
        external = os.path.join(out, "external")
        os.mkdir(external)
        run_ci(CI_LOG_KEY, [*argv, str(state["pr"]), head, external])
        for name in sorted(os.listdir(external)):
            path = os.path.join(external, name)
            if stat.S_ISREG(os.lstat(path).st_mode):  # no symlink or subdirectory: the tail is written over the file
                with open(path, "rb") as f:  # only the end: write_tail keeps at most LOG_BYTES of it
                    f.seek(max(0, os.fstat(f.fileno()).st_size - LOG_BYTES))
                    log = f.read(LOG_BYTES).decode("utf-8", errors="ignore")  # drop a character the seek split
                if write_tail(external, name, log):  # an empty file is no evidence
                    paths.append(path)
    status = lookup(["gh", "api", "--paginate", f"repos/{state['owner']}/{state['repo']}/commits/{head}/status", "--jq", STATUS_JQ])
    return out, paths, status is None or bool(status.strip())


def reruns_spent(ids, why):
    lines = [
        *([why] if why else []),
        "The reruns didn't help and the logs weren't judged infrastructure (or couldn't be), or a check isn't an Actions run.",
    ]
    if ids:
        lines += ["Re-run these first:", *(f"gh run rerun {i}" for i in ids)]
    return Stop("STOP_RERUNS_SPENT", True, lines)


def pass_once(state, snap, budget_end):
    """One pass of today's steps 1-6: an action for the agent, or None to pass again."""
    pr = snap["pr"]
    if pr["state"] == "MERGED":
        return {"action": "done", "merged": True}
    check_deadline(state, snap)
    check_limits(state, snap)
    if claimed(state):  # its subagent reads evidence_dir and leaves local work: touch neither
        return {"action": "repairing"}  # until its `record`, whatever the PR's head
    reissue = handle_pending(state, snap) if state["pending"] else None  # may adopt a pushed head first
    step1_checks(state, snap)
    check_declines(state, snap)
    if reissue:
        return hand_out(state, reissue)  # step 1 may have re-synced automerge from the still-armed PR
    drop_evidence(state)  # after a re-issue's return: its repair still reads that directory
    if pr["reviewDecision"] == "CHANGES_REQUESTED":  # before the Codex gate, check watch, repairs and auto-merge: none clears it
        if snap["pr"]["autoMergeRequest"] is not None:
            disable_auto(state, snap)  # the stop reports auto-merge off
        raise Stop("STOP_CHANGES_REQUESTED", True, ["A reviewer requested changes; the user decides."])
    if pr["mergeStateStatus"] == "UNKNOWN":
        wait_unknown(state, pr["headRefOid"], budget_end)
        return None
    if pr["mergeStateStatus"] in ("DIRTY", "BEHIND") and not snap["queue"]["isInMergeQueue"]:
        return repair_action(state, "rebase")  # in the queue: the queue tests against the base itself
    action = codex_gate(state, snap, budget_end)
    if action:
        return action
    head = state["gated_head"]
    argv = state.get("triggered") != head and ci_argv(CI_TRIGGER_KEY)  # .get: a state saved before this key existed has none
    if argv:
        run_ci(CI_TRIGGER_KEY, [*argv, str(state["pr"]), head])
        state["triggered"] = head  # only after it succeeded: a failed or cut-off trigger runs again
    # A verdict serves only the first pass after its `record` to reach step 3 or its watch; a cut-off or failed `gh` keeps it, a Resumable drops it.
    try:
        action = show_and_act(state, snap) or watch(state, snap, budget_end)
    except Resumable:
        state["triage_verdict"] = None
        raise
    state["triage_verdict"] = None
    return action


def _pr_or_stop():
    pointer = load_pointer()
    if pointer and pointer["branch"] == current_branch()[0]:  # mid-rebase too: a claimed repair's subagent may be in one
        return pointer["pr"]  # `check_limits` re-checks the PR's headRefName against the branch every pass
    n, error = find_pr()
    if n is None:
        raise Stop("STOP_NO_PR", True, ["No PR for this branch; run /shepherd-pr.", fence(error)])
    return n


def cmd_next(_args):
    n = _pr_or_stop()
    with locked(n):
        state = live_state(n)
        action = end_on_failure(state, lambda: next_loop(state, time.time() + BUDGET), keep_claimed=True)
        if action["action"] == "done":
            finish(state, keep_evidence=claimed(state), final=action)  # a lost `done` replays, not STOP_NO_RUN
        else:
            save_state(n, state)
        return emit(action)


# --- record --------------------------------------------------------------------


def record_repair_pushed(state, _args):
    if (state["pending"] or {}).get("action") != "repair":
        return {"action": "next"}  # nothing handed out (or `next` already adopted it): the pass re-reads
    state["pending"].pop("claimed", None)  # its subagent is done: a deferred adopt below falls to the next pass
    for lag in range(3):  # GitHub's headRefOid can trail a push by a moment; `next` would re-issue the repair
        try:
            snap, local = read_pr(state), local_head()
        except GhError as e:
            if not rules.is_resumable_gh_error(e.cmd, e.stderr):
                raise Stop("STOP_GH_FAILED", True, [fence(str(e))]) from None
            state["wait_first"] = True  # `pending` stays, so the next pass adopts the push
            return {"action": "next"}
        head = snap["pr"]["headRefOid"]
        if head != state["pending"]["head"] or local == state["pending"]["head"]:  # local HEAD unmoved: no push to wait for
            break
        if lag < 2:
            try:
                sleep_within(5, hard_end)
            except OutOfBudget:  # `pending` stays, so the next pass adopts the push
                state["wait_first"] = True
                return {"action": "next"}
    if head == state["pending"]["head"]:  # the skill said it pushed, but GitHub has no new head
        raise Stop("STOP_NO_NEW_HEAD", True, [f"The PR's head is still {head}; the repair's push didn't land."], stop_fields(state, snap))
    if head != local:  # never take a SHA from the agent
        raise Stop("STOP_PUSH_MISMATCH", True, [f"The PR's head {head} is not local HEAD."], stop_fields(state, snap))
    adopt(state, head)
    return with_status({"action": "next"}, state, snap)


def record_repair_stopped(state, args):
    pending = state["pending"] if (state["pending"] or {}).get("action") == "repair" else None
    if args.resumable:
        if pending:
            state.update(repairs=max(0, state["repairs"] - 1), pending=None)
        state["wait_first"] = True
        return {"action": "next"}
    lines, fields = ["The repair stopped; run /shepherd-pr once its report is dealt with."], {}
    # The hints and fields are extras: no failure may keep this stop from ending the run.
    try:
        if pending and pending["cause"] == "checks" and local_head() == state["gated_head"]:
            lines += rerun_hints(state["gated_head"])
    except Exception:  # noqa: BLE001
        pass
    try:
        fields = stop_fields(state, read_pr(state))
    except Exception:  # noqa: BLE001
        pass
    raise Stop("STOP_REPAIR_STOPPED", True, lines, fields)


def rerun_hints(sha):
    """Runs the user can re-run first; a failed lookup leaves them out."""
    proc = run(["gh", "run", "list", "--commit", sha, "--limit", "100", "--json", "databaseId,conclusion"], check=False)
    try:
        runs = json.loads(proc.stdout) if proc.returncode == 0 else []
    except ValueError:
        runs = []
    failed = ("failure", "timed_out", "startup_failure", "cancelled")
    ids = [str(r["databaseId"]) for r in runs if r.get("conclusion") in failed and rules.valid_id(str(r.get("databaseId")))]
    return ["Re-run these first:", *(f"gh run rerun {i}" for i in ids)] if ids else []


def record_triage(state, args):
    if (state["pending"] or {}).get("action") == "triage":
        verdict = {"cause": state["pending"].get("cause"), "head": state["gated_head"], "verdict": args.verdict}
        state.update(triage_verdict=verdict, pending=None)  # no pass ran since the hand-out, so gated_head is the triaged head
    return {"action": "next"}


RECORDERS = {"repair-pushed": record_repair_pushed, "repair-stopped": record_repair_stopped, "triage": record_triage}


def cmd_record(args):
    if (args.event == "repair-stopped") != (args.resumable or args.terminal) or (args.event == "triage") != bool(args.verdict):
        raise ValueError("repair-stopped takes --resumable or --terminal; triage takes --verdict")
    n = _pr_or_stop()
    with locked(n):
        state = live_state(n)
        action = end_on_failure(state, lambda: RECORDERS[args.event](state, args))
        save_state(n, state)
        return emit(action)


def cmd_claim(args):
    """A repair subagent's step 1: it can't see the conversation that dispatched it, so the state is the check, and
    claiming under the lock lets only one subagent take a handed-out repair."""
    if not rules.valid_sha(args.head):
        emit({"ok": False, "reason": "--head is not a 40-hex SHA"})
        return 1
    try:
        n = _pr_or_stop()
        with locked(n):
            state = live_state(n)
            pending = state["pending"] or {}
            want = {"action": "repair", "head": args.head, "cause": args.cause}
            if {k: pending.get(k) for k in want} != want:
                reason = "no pending repair for this head and cause"
            elif pending.get("claimed"):
                reason = ALREADY_CLAIMED
            else:
                pending.pop("issued", None)  # claimed: only hand-outs since a claim count toward MAX_UNCLAIMED
                pending["claimed"] = True
                save_state(n, state)
                return emit({"ok": True})
    except Stop as stop:
        reason = stop.code
    emit({"ok": False, "reason": reason})
    return 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start")
    s.add_argument("--model", required=True)
    s.set_defaults(func=cmd_start)
    sub.add_parser("next").set_defaults(func=cmd_next)
    r = sub.add_parser("record")
    r.add_argument("event", choices=sorted(RECORDERS))
    how = r.add_mutually_exclusive_group()
    how.add_argument("--resumable", action="store_true")
    how.add_argument("--terminal", action="store_true")
    r.add_argument("--verdict", choices=("infra", "not-infra"))
    r.set_defaults(func=cmd_record)
    c = sub.add_parser("claim")
    c.add_argument("--head", required=True)
    c.add_argument("--cause", required=True, choices=("checks", "codex", "rebase"))
    c.set_defaults(func=cmd_claim)
    args = p.parse_args(argv)
    global hard_end
    hard_end = time.time() + HARD_CAP
    stop_context.clear()
    try:
        return args.func(args)
    except Busy:
        return emit({"action": "busy"})
    except Replay as replay:
        emit(replay.final)
        return 0 if "action" in replay.final else 2
    except Stop as stop:
        return emit_stop(stop)
    except Exception as e:  # noqa: BLE001 - every call must print one JSON object
        return _tool_error("CMD_FAILED", f"{type(e).__name__}: {e}")


def tool_error_object(code, detail):
    return {"code": code, "report": write_report([fence(detail)])}


def _tool_error(code, detail):
    emit(tool_error_object(code, detail))
    return 2


if __name__ == "__main__":
    sys.exit(main())
