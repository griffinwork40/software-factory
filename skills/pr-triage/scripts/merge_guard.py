#!/usr/bin/env python3
"""Merge one GitHub PR while holding a per-repository lock on this machine.

Takes an OS advisory lock keyed by the canonical owner/repo, checks that the PR
state, head and base are still what the caller validated, runs `gh pr merge`
with --match-head-commit, and confirms the result from GitHub. Never wrap it
around a CI wait: it holds the lock for one merge only.

Exit codes:
  0   merged, confirmed by reading the PR back
  64  invalid input; nothing was run
  69  guard cannot run here (Python, lock directory or gh unavailable)
  70  unexpected internal error before the merge command
  74  a GitHub read failed before the merge command; not merged
  75  another process held the lock for the whole wait; not merged
  76  PR state, head, base branch or base tip changed; not merged
  77  merge command ran, but its outcome could not be confirmed
  129, 130, 143  stopped by SIGHUP, SIGINT or SIGTERM before the merge command;
      not merged. Once the merge command may be running, these are ignored
  other  exit code of `gh pr merge`, with the PR confirmed still unmerged. A gh
      code equal to one of 64, 69, 70, 74, 75, 76 or 77 is reported as 1

A signal the guard cannot or does not handle, such as SIGKILL (137 in a shell),
can end it at any point. gh runs in its own session and can still finish the
merge, so read the PR back before deciding anything.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

USAGE, UNAVAILABLE, INTERNAL, READ_FAILED = 64, 69, 70, 74
LOCK_TIMEOUT, CHANGED, UNCONFIRMED = 75, 76, 77
RESERVED = {USAGE, UNAVAILABLE, INTERNAL, READ_FAILED, LOCK_TIMEOUT, CHANGED, UNCONFIRMED}

READ_SECONDS = 30
MERGE_SECONDS = 120
CONFIRM_READS = 4

merging = False


class Stop(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Stop(USAGE, message)


def on_signal(signum, _frame):
    # Once the merge request may be in flight, stopping would only lose its
    # result. Every step after that point is bounded, so finish and report.
    if merging:
        print("merge-guard: signal %d received, finishing this merge" % signum,
              file=sys.stderr, flush=True)
        return
    raise Stop(128 + signum, "stopped by signal %d before merging" % signum)


def matching(pattern, what):
    def check(value):
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError("invalid %s: %r" % (what, value))
        return value
    return check


def repo_name(value):
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+", value)
            or value.split("/")[1] in (".", "..")):
        raise argparse.ArgumentTypeError("expected owner/repo, got %r" % value)
    return value


def branch_name(value):
    if (not value or value[0] in "-/" or value[-1] in "/." or ".." in value
            or "//" in value or "@{" in value
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", value)
            # Legal in git, but callers put this name in shell commands.
            or re.search(r"[\"'`$&|;<>(){}!#]", value)):
        raise argparse.ArgumentTypeError("invalid branch name: %r" % value)
    return value


def wait_seconds(value):
    if not re.fullmatch(r"[0-9]{1,3}", value) or int(value) > 600:
        raise argparse.ArgumentTypeError("expected 0 to 600 seconds, got %r" % value)
    return int(value)


def parse(argv):
    parser = Parser(description=__doc__, allow_abbrev=False,
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    sha = matching(r"[0-9a-f]{40}", "40 character lowercase SHA")
    parser.add_argument("--check", action="store_true",
                        help="only verify that the guard can run on this machine")
    parser.add_argument("--repo", type=repo_name, help="owner/repo")
    parser.add_argument("--pr", type=matching(r"[1-9][0-9]*", "PR number"))
    parser.add_argument("--head-sha", type=sha, help="reviewed PR head")
    parser.add_argument("--base", type=branch_name, help="base branch name")
    parser.add_argument("--base-sha", type=sha, help="base tip whose checks were validated")
    parser.add_argument("--strategy", choices=("merge", "squash", "rebase"))
    parser.add_argument("--subject-file", help="file holding a one line merge subject")
    parser.add_argument("--body-file", help="file holding the merge body")
    parser.add_argument("--wait", type=wait_seconds, default=120,
                        help="seconds to wait for the lock (default 120)")
    parser.add_argument("--lock-dir", help="for tests only; every real run must share the default")
    args = parser.parse_args(argv)
    if args.check:
        return args
    for name in ("repo", "pr", "head_sha", "base", "base_sha", "strategy"):
        if getattr(args, name) is None:
            parser.error("--%s is required" % name.replace("_", "-"))
    args.message = []
    if args.strategy == "rebase" and (args.subject_file or args.body_file):
        parser.error("a rebase merge takes no subject or body")
    if args.subject_file is not None:
        try:
            with open(args.subject_file, encoding="utf-8") as handle:
                subject = handle.read().strip()
        except (OSError, ValueError) as error:
            parser.error("cannot read --subject-file: %s" % error)
        if not subject or "\n" in subject or "\0" in subject:
            parser.error("--subject-file must hold exactly one nonempty line")
        args.message.append("--subject=" + subject)
    if args.body_file is not None:
        path = os.path.abspath(args.body_file)
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            parser.error("--body-file is not a readable file: %r" % args.body_file)
        args.message.append("--body-file=" + path)
    return args


def lock_directory(override):
    # The account's home, not $HOME or an XDG variable: those can differ
    # between sessions, and two directories would mean two locks.
    if override:
        path = override
    else:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
        path = os.path.join(home, ".local", "state", "software-factory", "merge-locks")
    os.makedirs(path, mode=0o700, exist_ok=True)
    if not os.access(path, os.W_OK | os.X_OK):
        raise OSError("lock directory is not writable: %s" % path)
    return path


def acquire(directory, repo, wait):
    """Return the locked descriptor. The kernel frees it when this process ends."""
    import fcntl
    # "@" cannot occur in an owner or repository name, so names cannot collide.
    path = os.path.join(directory, repo.lower().replace("/", "@") + ".lock")
    # O_CLOEXEC keeps gh and anything it starts from holding the lock after us.
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    deadline = time.monotonic() + wait
    announced = False
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return descriptor
        except BlockingIOError:
            pass
        left = deadline - time.monotonic()
        if left <= 0:
            raise Stop(LOCK_TIMEOUT, "another merge into %s held the lock for %d s" % (repo, wait))
        if not announced:
            print("merge-guard: waiting up to %d s for another merge into %s" % (wait, repo),
                  file=sys.stderr, flush=True)
            announced = True
        time.sleep(min(0.2, left))


def run_gh(arguments, seconds, stdout, stderr):
    """Run gh and return its exit code, or None if it had to be killed."""
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    # A separate session, so a Ctrl-C meant for the caller cannot cut off a merge.
    process = subprocess.Popen(["gh"] + arguments, stdin=subprocess.DEVNULL, stdout=stdout,
                               stderr=stderr, env=env, start_new_session=True)
    try:
        return process.wait(timeout=seconds)
    except BaseException as error:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        process.wait()
        if isinstance(error, subprocess.TimeoutExpired):
            return None
        raise


def read_gh(arguments):
    # Files, not pipes: a helper left behind by gh could keep a pipe open.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        code = run_gh(arguments, READ_SECONDS, out, err)
        out.seek(0)
        err.seek(0)
        if code != 0:
            detail = err.read().decode("utf-8", "replace").strip()
            raise Stop(READ_FAILED, "gh %s failed (%s): %s" % (
                " ".join(arguments[:2]), "timeout" if code is None else "exit %d" % code, detail))
        return out.read().decode("utf-8", "replace").strip()


def read_pr(args):
    text = read_gh(["pr", "view", args.pr, "--repo", args.repo,
                    "--json", "state,headRefOid,baseRefName,mergeCommit"])
    try:
        data = json.loads(text)
        return {key: data[key] for key in ("state", "headRefOid", "baseRefName", "mergeCommit")}
    except (ValueError, KeyError, TypeError):
        raise Stop(READ_FAILED, "unreadable PR data for #%s" % args.pr)


def read_base_tip(args):
    tip = read_gh(["api", "repos/%s/git/ref/heads/%s" % (args.repo, quote(args.base, safe="/")),
                   "--jq", ".object.sha"])
    if not re.fullmatch(r"[0-9a-f]{40}", tip):
        raise Stop(READ_FAILED, "unreadable tip for base branch %s" % args.base)
    return tip


def revalidate(args):
    pr = read_pr(args)
    for what, now, expected in (
            ("state", pr["state"], "OPEN"),
            ("head", pr["headRefOid"], args.head_sha),
            ("base branch", pr["baseRefName"], args.base),
            ("base tip", read_base_tip(args), args.base_sha)):
        if now != expected:
            raise Stop(CHANGED, "#%s %s changed: expected %s, found %s" % (
                args.pr, what, expected, now))


def merge(args):
    code = run_gh(["pr", "merge", args.pr, "--repo", args.repo, "--" + args.strategy,
                   "--delete-branch", "--match-head-commit", args.head_sha] + args.message,
                  MERGE_SECONDS, None, None)
    # gh can fail after GitHub merged (branch deletion, lost response), and can
    # succeed without merging (merge queue). Only the PR itself settles it.
    pr = None
    for attempt in range(CONFIRM_READS):
        if attempt:
            time.sleep(1)
        try:
            pr = read_pr(args)
        except Stop as error:
            pr = None
            print("merge-guard: %s" % error, file=sys.stderr, flush=True)
            continue
        if pr["state"] == "MERGED":
            break
    if pr is not None and pr["state"] == "MERGED":
        if code != 0:
            print("merge-guard: gh reported a failure (%s), but #%s is merged" % (
                "timeout" if code is None else "exit %d" % code, args.pr),
                file=sys.stderr, flush=True)
        wait_for_new_tip(args)
        print("merged #%s as %s" % (args.pr, (pr["mergeCommit"] or {}).get("oid", "unknown")),
              flush=True)
        return 0
    if pr is None or code is None or code <= 0:
        raise Stop(UNCONFIRMED, "merge of #%s not confirmed: gh %s, PR state %s" % (
            args.pr, "timed out" if code is None else "exit %d" % code,
            "unreadable" if pr is None else pr["state"]))
    return 1 if code in RESERVED else code


def wait_for_new_tip(args):
    # Keep the lock until GitHub serves the new base tip, so the next holder
    # does not validate against the old one. Bounded, and never changes the result.
    for attempt in range(CONFIRM_READS):
        if attempt:
            time.sleep(1)
        try:
            if read_base_tip(args) != args.base_sha:
                return
        except Stop:
            pass
    print("merge-guard: new tip of %s not visible yet" % args.base, file=sys.stderr, flush=True)


def main(argv):
    global merging
    try:
        if sys.version_info < (3, 7):
            raise Stop(UNAVAILABLE, "Python 3.7 or later is required")
        args = parse(argv)
        for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            # Under nohup or a background job the caller chose to ignore these.
            if signal.getsignal(signum) != signal.SIG_IGN:
                signal.signal(signum, on_signal)
        try:
            directory = lock_directory(args.lock_dir)
            import fcntl  # noqa: F401  (absent on Windows)
        except (ImportError, KeyError, OSError) as error:
            raise Stop(UNAVAILABLE, "cannot use the lock directory: %s" % error)
        if shutil.which("gh") is None:
            raise Stop(UNAVAILABLE, "gh is not on PATH")
        if args.check:
            print("merge-guard ready: %s" % directory)
            return 0
        # GitHub answers for old names after a rename, so ask for the current one.
        name = read_gh(["api", "repos/" + args.repo, "--jq", ".full_name"])
        try:
            args.repo = repo_name(name)
        except argparse.ArgumentTypeError as error:
            raise Stop(READ_FAILED, "unreadable repository name: %s" % error)
        try:
            descriptor = acquire(directory, args.repo, args.wait)
        except OSError as error:
            raise Stop(UNAVAILABLE, "cannot lock: %s" % error)
        try:
            revalidate(args)
            merging = True
            return merge(args)
        finally:
            os.close(descriptor)
    except Stop as stop:
        print("merge-guard: %s" % stop, file=sys.stderr, flush=True)
        return stop.code
    except Exception as error:
        print("merge-guard: unexpected %s: %s" % (type(error).__name__, error),
              file=sys.stderr, flush=True)
        return UNCONFIRMED if merging else INTERNAL


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
