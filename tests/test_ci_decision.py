import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'skills/pr-triage/scripts/ci_decision.py'
spec = importlib.util.spec_from_file_location('ci_decision', SCRIPT)
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)
HEAD, BASE, OLD = 'a' * 40, 'b' * 40, 'c' * 40
PR = ['--pr', '7', '--head', HEAD]
TIP = ['--base', BASE]


def evidence(sha, *results, status=None):
    rows = [dict(id=i, head_sha=sha, status='completed' if r else 'queued', conclusion=r)
            for i, r in enumerate(results)]
    return [dict(total_count=len(rows), check_runs=rows),
            dict(sha=sha, state=status or 'pending', total_count=int(bool(status)))]


def meta(head=HEAD, base=OLD, ref='main'):
    # GitHub can leave base.sha at an older commit while the branch moves on.
    return dict(number=7, state='open', head=dict(sha=head), base=dict(sha=base, ref=ref))


def tip(sha=BASE, ref='main', kind='commit'):
    return dict(ref='refs/heads/' + ref, object=dict(type=kind, sha=sha))


class Decisions(unittest.TestCase):
    def classify(self, args, replies):
        output = io.StringIO()
        with patch.object(ci, 'get', side_effect=replies), contextlib.redirect_stdout(output):
            code = ci.main(['--repo', 'owner/repo'] + args)
        data = json.loads(output.getvalue())
        self.assertEqual(code, int(data['decision'] == 'BLOCKED_UNKNOWN'))
        self.assertEqual(data['repo'], 'owner/repo')
        return data['decision']

    def test_pending_then_ready_is_not_a_sticky_decision(self):
        for results, expected in [(['success', None], 'DEFER_HEAD_CI'),
                                  ([], 'DEFER_HEAD_CI'), (['success', 'skipped'], 'CLEAR')]:
            self.assertEqual(self.classify(PR, evidence(HEAD, *results) + [meta()]), expected)

    def test_neutral_is_not_a_success_or_a_veto(self):
        for rows, expected in [(['neutral'], 'BLOCKED_UNKNOWN'),
                               (['neutral', 'success'], 'CLEAR'),
                               (['neutral', 'success', None], 'DEFER_HEAD_CI')]:
            self.assertEqual(self.classify(PR, evidence(HEAD, *rows) + [meta()]), expected)

    def test_wait_is_explicit(self):
        self.assertEqual(self.classify(PR + ['--wait-ci'], evidence(HEAD) + [meta()]), 'WAIT_HEAD_CI')
        self.assertEqual(self.classify(TIP + ['--wait-ci'], evidence(BASE, None)), 'WAIT_BASE_CI')

    def test_base_first(self):
        for result, expected in [(None, 'DEFER_BASE_CI'), ('failure', 'BLOCKED_BASE')]:
            self.assertEqual(self.classify(PR + TIP, evidence(BASE, result) + [meta(), tip()]),
                             expected)

    def test_changed_refs(self):
        both = evidence(BASE, 'success') + evidence(HEAD, 'success')
        for last, expected in [([meta(base=BASE), tip(sha=OLD)], 'BASE_MOVED'),
                               ([meta(head=BASE)], 'REVIEW_REQUIRED')]:
            self.assertEqual(self.classify(PR + TIP, both + last), expected)

    def test_pr_behind_unmoved_base_is_clear(self):
        both = evidence(BASE, 'success') + evidence(HEAD, 'success')
        self.assertEqual(self.classify(PR + TIP, both + [meta(base=OLD), tip()]), 'CLEAR')

    def test_malformed_base_ref_fails_closed(self):
        both = evidence(BASE, 'success') + evidence(HEAD, 'success')
        for last in [[meta(), {}], [meta(), OSError()], [meta(), tip(sha=None)],
                     [meta(), tip(sha='b' * 7)], [meta(), tip(ref='other')],
                     [meta(), tip(kind='tag')], [meta(), dict(ref='refs/heads/main', object=None)],
                     [meta(ref=None), tip()], [meta(ref=''), tip(ref='')]]:
            with self.subTest(last=last):
                self.assertEqual(self.classify(PR + TIP, both + last), 'BLOCKED_UNKNOWN')

    def test_failure_over_pending(self):
        for rows in [evidence(HEAD, 'failure', None), evidence(HEAD, None, status='error')]:
            self.assertEqual(self.classify(PR, rows + [meta()]), 'FIX_REQUIRED')

    def test_commit_status_only(self):
        self.assertEqual(self.classify(PR, evidence(HEAD, status='success') + [meta()]), 'CLEAR')
        self.assertEqual(self.classify(PR, evidence(HEAD, 'success', status='pending') + [meta()]),
                         'DEFER_HEAD_CI')

    def test_missing_or_untrusted_evidence(self):
        for replies in [[OSError()], [{}], [subprocess.TimeoutExpired('gh', 30)],
                        [dict(total_count=1, check_runs=[])], evidence(BASE, 'success'),
                        evidence(HEAD, 'cancelled'), evidence(HEAD, 'skipped') + [meta()]]:
            self.assertEqual(self.classify(PR, replies), 'BLOCKED_UNKNOWN')

    def test_late_page_blocks(self):
        page, status = evidence(HEAD, *(['success'] * 100))
        page['total_count'] = 101
        last = dict(total_count=101, check_runs=[dict(id=101, head_sha=HEAD, status='queued')])
        self.assertEqual(self.classify(PR, [page, last, status, meta()]), 'DEFER_HEAD_CI')

    def test_empty_exception_only_on_base(self):
        self.assertEqual(self.classify(TIP, evidence(BASE)), 'DEFER_BASE_CI')
        self.assertEqual(self.classify(TIP + ['--allow-empty-base'], evidence(BASE)), 'CLEAR')
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ci.main(['--repo', 'o/r', '--allow-empty-base'] + PR + TIP)

    def test_only_get_requests(self):
        replies = [subprocess.CompletedProcess([], 0, json.dumps(row))
                   for row in evidence(BASE, 'success') + evidence(HEAD, 'success') +
                   [meta(ref='release/a#b%c'), tip(ref='release/a#b%c')]]
        with patch.object(subprocess, 'run', side_effect=replies) as gh, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ci.main(['--repo', 'o/r'] + PR + TIP), 0)
        self.assertEqual(gh.call_count, 6)
        for call in gh.call_args_list:
            self.assertEqual(call[0][0][:4], ['gh', 'api', '--method', 'GET'])
            self.assertTrue(call[0][0][4].startswith('repos/o/r/'))
        # The live tip is read last, with the branch name escaped.
        self.assertEqual(gh.call_args[0][0][4], 'repos/o/r/git/ref/heads/release/a%23b%25c')
