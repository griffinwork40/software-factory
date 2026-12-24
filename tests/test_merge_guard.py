"""Tests for the pr-triage merge guard. They use a stub gh and never reach GitHub.

Run: python3 -m unittest discover -s tests
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

GUARD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "skills", "pr-triage", "scripts", "merge_guard.py")
HEAD, BASE, MOVED = "a" * 40, "b" * 40, "c" * 40

STUB = r'''
import json, os, subprocess, sys, time
root = os.environ["STUB_DIR"]
args = sys.argv[1:]
conf = json.load(open(os.path.join(root, "conf.json")))
def log(event):
    with open(os.path.join(root, "log"), "a") as handle:
        handle.write(json.dumps([event, time.time(), os.getpid(), args]) + "\n")
merged = os.path.join(root, "merged")
if args[0] == "api" and "/git/ref/" in args[1]:
    tip = conf["tip"]
    if os.path.exists(merged):
        with open(os.path.join(root, "tips"), "a+") as handle:
            handle.seek(0)
            if len(handle.readlines()) >= conf["stale_tip_reads"]:
                tip = conf["new_tip"]
            handle.write(tip + "\n")
    print(tip)
elif args[0] == "api":
    print(conf["names"].get(args[1][len("repos/"):], args[1][len("repos/"):]))
elif args[:2] == ["pr", "view"]:
    if conf["view_fails"] or (conf["view_fails_after"] and os.path.exists(os.path.join(root, "log"))):
        sys.exit("stub: view failed")
    done = os.path.exists(merged)
    print(json.dumps({"state": "MERGED" if done else conf["state"], "headRefOid": conf["head"],
                      "baseRefName": conf["base"], "mergeCommit": {"oid": "d" * 40} if done else None}))
elif args[:2] == ["pr", "merge"]:
    log("start")
    if conf["orphan"]:
        subprocess.Popen(["sleep", "20"], close_fds=False, start_new_session=True)
    time.sleep(conf["merge_seconds"])
    if conf["merges"]:
        open(merged, "w").close()
    log("end")
    sys.exit(conf["merge_exit"])
else:
    sys.exit("stub: unexpected call %r" % (args,))
'''


class MergeGuardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        self.locks = os.path.join(self.root, "locks")
        self.bin = os.path.join(self.root, "bin")
        os.mkdir(self.bin)
        stub = os.path.join(self.root, "stub.py")
        with open(stub, "w") as handle:
            handle.write(STUB)
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as handle:
            handle.write('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, stub))
        os.chmod(gh, 0o755)

    def world(self, name, **changes):
        """One fake GitHub: a directory holding its answers and its merge log."""
        conf = dict(state="OPEN", head=HEAD, base="main", tip=BASE, new_tip=MOVED, names={},
                    view_fails=False, view_fails_after=False, orphan=False,
                    merge_seconds=0, merges=True, merge_exit=0, stale_tip_reads=0)
        conf.update(changes)
        path = os.path.join(self.root, name)
        os.mkdir(path)
        with open(os.path.join(path, "conf.json"), "w") as handle:
            json.dump(conf, handle)
        return path

    @staticmethod
    def change(world, **changes):
        path = os.path.join(world, "conf.json")
        with open(path) as handle:
            conf = json.load(handle)
        conf.update(changes)
        with open(path + ".new", "w") as handle:
            json.dump(conf, handle)
        os.replace(path + ".new", path)

    def start(self, world, *extra, **options):
        values = {"--repo": "o/r", "--pr": "7", "--head-sha": HEAD, "--base": "main",
                  "--base-sha": BASE, "--strategy": "merge", "--lock-dir": self.locks}
        values.update(options.get("values", {}))
        command = [sys.executable, GUARD]
        for flag, value in values.items():
            command += [flag, value]
        env = dict(os.environ, STUB_DIR=world, PATH=self.bin + os.pathsep + os.environ["PATH"])
        env.update(options.get("env", {}))
        process = subprocess.Popen(command + list(extra), env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, universal_newlines=True)
        self.addCleanup(self.reap, process)
        return process

    @staticmethod
    def reap(process):
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()

    def finish(self, process):
        out, err = process.communicate(timeout=40)
        return process.returncode, out, err

    def run_guard(self, world, *extra, **options):
        return self.finish(self.start(world, *extra, **options))

    @staticmethod
    def events(world):
        path = os.path.join(world, "log")
        if not os.path.exists(path):
            return []
        with open(path) as handle:
            return [json.loads(line) for line in handle]

    def wait_for_merge_start(self, world):
        deadline = time.time() + 15
        while not self.events(world):
            self.assertLess(time.time(), deadline, "merge never started")
            time.sleep(0.02)

    def test_merges_exact_head_in_named_repo(self):
        world = self.world("w")
        code, out, _ = self.run_guard(world)
        self.assertEqual((code, out), (0, "merged #7 as %s\n" % ("d" * 40)))
        self.assertEqual(self.events(world)[0][3], [
            "pr", "merge", "7", "--repo", "o/r", "--merge", "--delete-branch",
            "--match-head-commit", HEAD])

    def test_message_files_are_passed_without_shell_expansion(self):
        world = self.world("w")
        subject, body = os.path.join(self.root, "s"), os.path.join(self.root, "b")
        for path, text in ((subject, "Fix `x` $(touch pwned) \"it's\" (#7)\n"), (body, "body\n")):
            with open(path, "w") as handle:
                handle.write(text)
        code, _, _ = self.run_guard(world, "--subject-file", subject, "--body-file", body,
                                    values={"--strategy": "squash"})
        self.assertEqual(code, 0)
        self.assertEqual(self.events(world)[0][3][-2:], [
            "--subject=Fix `x` $(touch pwned) \"it's\" (#7)", "--body-file=" + body])

    def test_same_repo_merges_never_overlap(self):
        # Separate worlds, so only the lock (not a changed base) can order them.
        worlds = [self.world("w%d" % i, merge_seconds=0.7) for i in range(3)]
        names = ["Owner/Repo", "owner/repo", "OWNER/REPO"]
        runs = [self.start(w, values={"--repo": n}) for w, n in zip(worlds, names)]
        self.assertEqual([self.finish(run)[0] for run in runs], [0, 0, 0])
        spans = sorted((e[0][1], e[1][1]) for e in map(self.events, worlds))
        for (_, end), (start, _) in zip(spans, spans[1:]):
            self.assertGreaterEqual(start, end)

    def test_waiter_refuses_after_sibling_moved_the_base(self):
        world = self.world("w", merge_seconds=1)
        first = self.start(world)
        self.wait_for_merge_start(world)
        # The second PR is still open, so only the base tip can stop it.
        second_code, _, err = self.run_guard(self.world("w2", tip=MOVED), values={"--pr": "8"})
        self.assertEqual(self.finish(first)[0], 0)
        self.assertEqual(second_code, 76)
        self.assertIn("base tip changed", err)

    def test_base_that_moves_during_the_lock_wait_is_refused(self):
        # The tip is still the validated one when the waiter starts, so a check
        # made before taking the lock would pass and the stale merge would run.
        holder, waiter = self.world("w", merge_seconds=3), self.world("w2")
        first = self.start(holder)
        self.wait_for_merge_start(holder)
        run = self.start(waiter, values={"--pr": "8"})
        self.assertIn("waiting", run.stderr.readline())
        self.change(waiter, tip=MOVED)
        self.assertIsNone(first.poll(), "the holder must still have the lock")
        code, _, err = self.finish(run)
        self.assertEqual(code, 76, err)
        self.assertIn("base tip changed", err)
        self.assertEqual(self.events(waiter), [])
        self.assertEqual(self.finish(first)[0], 0)

    def test_merge_waits_until_the_new_tip_is_visible(self):
        world = self.world("w", stale_tip_reads=1)
        code, _, err = self.run_guard(world)
        self.assertEqual(code, 0, err)
        path = os.path.join(world, "tips")
        self.assertTrue(os.path.exists(path), "base tip never read after the merge")
        with open(path) as handle:
            self.assertEqual(handle.read().split(), [BASE, MOVED])

    def test_renamed_repo_shares_the_lock(self):
        holder = self.world("w", merge_seconds=2)
        run = self.start(holder)
        self.wait_for_merge_start(holder)
        other = self.world("w2", names={"old/name": "O/R"})
        code, _, _ = self.run_guard(other, "--wait", "0", values={"--repo": "old/name"})
        self.assertEqual(code, 75)
        self.assertEqual(self.finish(run)[0], 0)

    def test_different_repos_do_not_block(self):
        holder = self.world("w", merge_seconds=3)
        run = self.start(holder)
        self.wait_for_merge_start(holder)
        code, _, _ = self.run_guard(self.world("w2"), "--wait", "0", values={"--repo": "o/other"})
        self.assertEqual(code, 0)
        self.assertIsNone(run.poll())

    def test_timeout_is_bounded_and_does_not_merge(self):
        holder, waiter = self.world("w", merge_seconds=5), self.world("w2")
        self.start(holder)
        self.wait_for_merge_start(holder)
        began = time.time()
        code, _, err = self.run_guard(waiter, "--wait", "1")
        self.assertEqual(code, 75, err)
        self.assertTrue(0.9 < time.time() - began < 4)
        self.assertEqual(self.events(waiter), [])

    def test_kill_9_of_holder_frees_the_lock(self):
        # gh outlives the guard here, so this also proves gh did not inherit it.
        holder = self.world("w", merge_seconds=5)
        run = self.start(holder)
        self.wait_for_merge_start(holder)
        run.kill()
        run.wait()
        code, _, err = self.run_guard(self.world("w2"), "--wait", "1")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.events(holder)), 1, "gh should still have been running")

    def test_process_left_behind_by_gh_does_not_hold_the_lock(self):
        world = self.world("w", orphan=True)
        first = self.start(world)
        self.assertEqual(first.wait(timeout=15), 0)
        self.assertEqual(self.run_guard(self.world("w2"), "--wait", "0")[0], 0)

    def test_sigterm_while_waiting_stops_without_merging(self):
        holder, waiter = self.world("w", merge_seconds=4), self.world("w2")
        self.start(holder)
        self.wait_for_merge_start(holder)
        run = self.start(waiter)
        self.assertIn("waiting", run.stderr.readline())
        run.send_signal(signal.SIGTERM)
        self.assertEqual(self.finish(run)[0], 128 + signal.SIGTERM)
        self.assertEqual(self.events(waiter), [])

    def test_sigterm_during_merge_still_reports_the_result(self):
        world = self.world("w", merge_seconds=1)
        run = self.start(world)
        self.wait_for_merge_start(world)
        run.send_signal(signal.SIGTERM)
        self.assertEqual(self.finish(run)[0], 0)

    def test_changed_pr_or_base_is_refused(self):
        for i, change in enumerate((dict(state="MERGED"), dict(state="CLOSED"), dict(head=MOVED),
                                    dict(base="release"), dict(tip=MOVED))):
            with self.subTest(change=change):
                world = self.world("w%d" % i, **change)
                self.assertEqual(self.run_guard(world)[0], 76)
                self.assertEqual(self.events(world), [])

    def test_failed_read_is_refused(self):
        for i, change in enumerate((dict(view_fails=True), dict(tip="null"))):
            with self.subTest(change=change):
                world = self.world("w%d" % i, **change)
                self.assertEqual(self.run_guard(world)[0], 74)
                self.assertEqual(self.events(world), [])

    def test_gh_exit_code_passes_through_when_not_merged(self):
        for code in (1, 4):
            world = self.world("w%d" % code, merges=False, merge_exit=code)
            self.assertEqual(self.run_guard(world)[0], code)

    def test_gh_exit_code_cannot_imitate_a_guard_code(self):
        self.assertEqual(self.run_guard(self.world("w", merges=False, merge_exit=75))[0], 1)

    def test_gh_failure_after_a_real_merge_is_success(self):
        code, out, err = self.run_guard(self.world("w", merge_exit=1))
        self.assertEqual(code, 0)
        self.assertIn("merged #7", out)
        self.assertIn("reported a failure", err)

    def test_unconfirmed_outcomes(self):
        for i, change in enumerate((dict(merges=False), dict(view_fails_after=True))):
            with self.subTest(change=change):
                self.assertEqual(self.run_guard(self.world("w%d" % i, **change))[0], 77)

    def test_invalid_input_runs_nothing(self):
        world = self.world("w")
        for flag, value in (("--repo", "o"), ("--repo", "o/r/x"), ("--repo", "../r"),
                            ("--repo", "o/.."), ("--repo", "o/r;id"), ("--repo", "o/r\n"),
                            ("--pr", "0"), ("--pr", "7x"), ("--pr", "https://x/7"),
                            ("--head-sha", "abc"), ("--base-sha", "B" * 40),
                            ("--base", "a b"), ("--base", "a..b"), ("--base", ""),
                            ("--strategy", "yolo"), ("--wait", "601"), ("--wait", "nan"),
                            ("--subject-file", "/nonexistent"), ("--body-file", "-"),
                            ("--unknown", "1")):
            with self.subTest(flag=flag, value=value):
                self.assertEqual(self.run_guard(world, values={flag: value})[0], 64)
        self.assertEqual(self.events(world), [])

    def test_base_name_with_shell_metacharacters_is_refused(self):
        world = self.world("bad")
        for character in "\"'`$&|;<>(){}!#*?[\\~ \n":
            with self.subTest(character=character):
                self.assertEqual(self.run_guard(world, values={"--base": "a%sb" % character})[0], 64)
        self.assertEqual(self.events(world), [])
        for i, name in enumerate(("release/1.2_x-y+z@w=v", "função/日本")):
            with self.subTest(name=name):
                code, _, err = self.run_guard(self.world("ok%d" % i, base=name),
                                              values={"--base": name})
                self.assertEqual(code, 0, err)

    def test_missing_arguments(self):
        result = subprocess.run([sys.executable, GUARD, "--repo", "o/r"], stderr=subprocess.PIPE)
        self.assertEqual(result.returncode, 64)

    def test_unavailable_environment_fails_closed(self):
        world = self.world("w")
        self.assertEqual(self.run_guard(world, env={"PATH": self.root})[0], 69)
        blocked = os.path.join(self.root, "file")
        open(blocked, "w").close()
        self.assertEqual(self.run_guard(world, values={"--lock-dir": blocked})[0], 69)
        self.assertEqual(self.events(world), [])

    def test_check(self):
        code, out, _ = self.run_guard(self.world("w"), "--check")
        self.assertEqual(code, 0)
        self.assertIn("ready", out)


if __name__ == "__main__":
    unittest.main()
