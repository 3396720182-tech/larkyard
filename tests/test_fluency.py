"""离线体验对照，所有毫秒数都是测试构造值。"""
import csv
import io
import unittest
from contextlib import redirect_stdout

from helpers import REPO  # 将仓库加入导入路径
from scripts import check_fluency as check


class FluencyTest(unittest.TestCase):
    def setUp(self):
        self.rows = [
            ['client', 'short', str(i), 'reply', side, 'ok', 100, 200, update, 1000]
            for i in range(20)
            for side, update in [('base', '300'), ('candidate', '600')]
        ]

    def run_check(self, expected, target='short'):
        data = io.StringIO()
        writer = csv.writer(data)
        writer.writerow('source group case kind side outcome feedback_ms body_ms updates_ms done_ms'.split())
        writer.writerows(self.rows)
        data.seek(0)
        output = io.StringIO()
        with redirect_stdout(output):
            result = check.compare(data, target)
        self.assertEqual(result, expected, output.getvalue())
        return output.getvalue()

    def test_improvement_and_nearest_rank(self):
        self.rows[-2][-1] = 5000
        report = self.run_check(0)
        self.assertIn('700/700/4700', report)
        self.assertIn('400/400/400', report)

    def test_feedback_does_not_reset_gap_and_last_segment_counts(self):
        self.assertEqual(check.timings('reply', 500, 800, [900, 1300], 1400)['gap'], 800)
        self.assertEqual(check.timings('reply', 100, 800, [400, 900], 1900)['gap'], 1000)
        self.assertEqual(check.timings('stop', 100, None, [], 700), {'feedback': 100, 'gap': 700, 'done': 700})

    def test_one_worse_stall_blocks_even_when_p95_improves(self):
        self.rows[-1][-2] = '210'
        self.assertIn('gap', self.run_check(1))

    def test_control_group_regression_cannot_be_averaged_out(self):
        self.rows.extend([r[:1] + ['control'] + r[2:] for r in self.rows])
        self.rows[-1][6] = 180
        self.assertIn('control', self.run_check(1))

    def test_failure_is_counted_even_without_timings(self):
        self.rows[-1][5:] = ['timeout', '', '', '', '']
        self.assertIn('timeout=1', self.run_check(1))
        self.rows[-1][5] = 'duplicate'
        self.assertIn('duplicate=1', self.run_check(1))

    def test_no_improvement_does_not_pass(self):
        for r in self.rows:
            r[-2] = '300'
        self.run_check(2)

    def test_missing_or_unpaired_observations_never_pass(self):
        self.run_check(2, 'unknown')
        self.rows[-1][2] = 'unpaired'
        self.run_check(2)
        self.rows[-1][2] = '19'
        self.rows[-1][5] = 'missing'
        self.run_check(2)
        self.rows = self.rows[:38]
        self.run_check(2)
        self.rows = []
        self.run_check(2)

    def test_invalid_evidence_or_order_rejected(self):
        for index, value in [(0, 'bridge'), (6, -1), (6, 201), (7, ''), (8, '1100'), (9, 199)]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.rows[0][index], old = value, self.rows[0][index]
                self.run_check(0)
            self.rows[0][index] = old
        self.rows.append(self.rows[0])
        with self.assertRaises(ValueError):
            self.run_check(0)
