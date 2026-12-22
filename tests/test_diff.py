import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

from support import CLI, CliCase


class TestDiff(CliCase):
    def run_diff(self, *arguments, expected=0):
        env = dict(os.environ, PYTHONIOENCODING="ascii", TMPDIR=str(self.directory),
                   TEMP=str(self.directory), TMP=str(self.directory))
        run = subprocess.run([sys.executable, "-B", str(CLI), "diff", *map(str, arguments)],
                             cwd=self.directory, capture_output=True, encoding="utf-8",
                             env=env, timeout=20)
        self.assertEqual(run.returncode, expected, run.stderr + "\n" + run.stdout)
        payload = json.loads(run.stdout)
        self.assertEqual(payload["ok"], expected in (0, 1))
        if expected in (0, 1):
            self.assertEqual(run.stderr, "")
        return payload, run

    def test_schema_and_row_count_diff(self):
        left = self.write('left.csv', 'id,name,age\n1,A,10\n2,B,20\n')
        right = self.write('right.csv', 'id,name,score\n1,A,1.5\n2,B,2.5\n3,C,3.5\n')
        result, _ = self.invoke('diff', left, right)
        self.assertTrue(result['ok'])
        self.assertEqual(result['command'], 'diff')
        self.assertEqual(result['left_rows'], 2)
        self.assertEqual(result['right_rows'], 3)
        self.assertEqual(result['row_count_delta'], 1)
        self.assertTrue(result['row_counts_exact'])
        self.assertEqual(result['columns_added'], ['score'])
        self.assertEqual(result['columns_removed'], ['age'])
        self.assertFalse(result['truncated'])

    def test_type_and_null_rate_changes(self):
        left = self.write('l.csv', 'id,amount,note\n1,10,hi\n2,,\n3,30,\n')
        right = self.write('r.csv', 'id,amount,note\n1,x,hi\n2,y,ok\n3,z,\n')
        result, _ = self.invoke('diff', left, right)
        types = {item['column']: item for item in result['type_changes']}
        self.assertEqual(types['amount']['left_type'], 'number')
        self.assertEqual(types['amount']['right_type'], 'string')
        rates = {item['column']: item for item in result['null_rate_changes']}
        self.assertIn('amount', rates)
        self.assertAlmostEqual(rates['amount']['left_null_rate'], 1/3)
        self.assertAlmostEqual(rates['amount']['right_null_rate'], 0.0)
        self.assertIn('note', rates)

    def test_key_diff_counts_and_changed_rows(self):
        left = self.write('l.jsonl', '{"id":1,"v":"a"}\n{"id":2,"v":"b"}\n{"id":3,"v":"c"}\n')
        right = self.write('r.jsonl', '{"id":2,"v":"B"}\n{"id":3,"v":"c"}\n{"id":4,"v":"d"}\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--limit', '10')
        self.assertEqual(result['key_column'], 'id')
        self.assertEqual(result['keys_added'], [4])
        self.assertEqual(result['keys_removed'], [1])
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], 2)
        self.assertIn('v', result['rows_changed'][0]['changed_columns'])
        self.assertEqual(result['rows_changed'][0]['left']['v'], 'b')
        self.assertEqual(result['rows_changed'][0]['right']['v'], 'B')

    def test_readiness_key_identity_preserves_literal_text_and_types(self):
        left = self.write('key-left.csv', 'id,v\n001,same\n1,old\ntrue,left\nTRUE,right\nnull,valid\n')
        right = self.write('key-right.csv', 'id,v\n001,same\n1,new\ntrue,left\nTRUE,right\nnull,valid\n')
        result, _ = self.run_diff(left, right, '--key', 'id', '--trim', '--ignore-case')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], '1')
        self.assertEqual(result['duplicate_key_rows_left'], 0)
        self.assertEqual(result['duplicate_key_rows_right'], 0)
        self.assertEqual(result['missing_key_rows_left'], 0)
        self.assertTrue(result['key_comparison_complete'])

        typed_left = self.write('typed-left.jsonl', '{"id":1,"v":"unchanged"}\n{"id":"1","v":"before"}\n')
        typed_right = self.write('typed-right.jsonl', '{"id":"1","v":"after"}\n{"id":1,"v":"unchanged"}\n')
        result, _ = self.run_diff(typed_left, typed_right, '--key', 'id', '--require-complete')
        self.assertTrue(result['coverage_complete'])
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], '1')

    def test_readiness_duplicate_and_missing_keys_are_excluded_in_memory_and_on_disk(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from lib.diff import diff_sources
        from lib.source import DataSource

        left = self.write('ambiguous-left.csv', 'id,v\namb,a\namb,b\nleft-dup,c\nleft-dup,d\n ,blank\n'
                          'keep,old\nleft-one,a\nleft-two,b\n')
        right = self.write('ambiguous-right.csv', 'id,v\namb,e\nright-dup,f\nright-dup,g\n,blank\n'
                           'keep,new\nright-one,a\nright-two,b\n')
        args = SimpleNamespace(table_left=None, table_right=None, key='id', max_scan_rows=100,
                               limit=1, cell_chars=200)
        for expected_store, budget in (('memory', 64 * 1024 * 1024), ('disk', 1), ('disk', 700)):
            with self.subTest(budget=budget), patch('lib.diff.DIFF_BYTES', budget):
                result = diff_sources(DataSource(left), DataSource(right), args)
                self.assertEqual(result['key_store'], expected_store)
                self.assertEqual(result['duplicate_key_rows_left'], 2)
                self.assertEqual(result['duplicate_key_rows_right'], 1)
                self.assertEqual(result['missing_key_rows_left'], 1)
                self.assertEqual(result['missing_key_rows_right'], 1)
                self.assertFalse(result['key_comparison_complete'])
                self.assertEqual(result['keys_added_count'], 2)
                self.assertEqual(result['keys_removed_count'], 2)
                self.assertEqual(result['keys_added'], ['right-one'])
                self.assertEqual(result['keys_removed'], ['left-one'])
                self.assertEqual(result['rows_changed_count'], 1)
                self.assertEqual(result['rows_changed'][0]['key'], 'keep')

        result, _ = self.run_diff(left, right, '--key', 'id', '--require-complete', expected=1)
        self.assertFalse(result['coverage_complete'])
        self.assertCountEqual(result['coverage_issues'], ['duplicate_keys', 'missing_keys'])

    def test_readiness_secret_key_previews_are_redacted(self):
        left = self.write('private-left.csv', 'token,v\nsample-removed,a\nsample-shared,b\n')
        right = self.write('private-right.csv', 'token,v\nsample-added,a\nsample-shared,c\n')
        result, run = self.run_diff(left, right, '--key', 'token')
        self.assertEqual(result['keys_added'], ['[REDACTED]'])
        self.assertEqual(result['keys_removed'], ['[REDACTED]'])
        self.assertEqual(result['rows_changed'][0]['key'], '[REDACTED]')
        for secret in ('sample-removed', 'sample-shared', 'sample-added'):
            self.assertNotIn(secret, run.stdout)

    def test_changed_columns_are_capped_with_truncation_flag(self):
        names = ['id'] + ['c' + str(index) for index in range(21)]
        left = self.write('l_wide.csv', ','.join(names) + '\n1,' + ','.join(['a'] * 21) + '\n')
        right = self.write('r_wide.csv', ','.join(names) + '\n1,' + ','.join(['b'] * 21) + '\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--cell-chars', '4096')
        changed = result['rows_changed'][0]
        self.assertEqual(len(changed['changed_columns']), 20)
        self.assertTrue(changed['changed_columns_truncated'])
        left = self.write('l_narrow.csv', 'id,a\n1,x\n')
        right = self.write('r_narrow.csv', 'id,a\n1,y\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id')
        self.assertFalse(result['rows_changed'][0]['changed_columns_truncated'])

    def test_key_limit_bounds_changed_rows(self):
        left = self.write('l.csv', 'id,v\n1,a\n2,b\n3,c\n')
        right = self.write('r.csv', 'id,v\n1,x\n2,y\n3,z\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--limit', '2')
        self.assertEqual(result['rows_changed_count'], 3)
        self.assertEqual(len(result['rows_changed']), 2)

    def test_keyed_candidates_keep_counts_and_redacted_preview_order(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from lib.diff import diff_sources
        from lib.source import DataSource

        left = self.write('left.jsonl',
                          '{"id":"001","amount":"1.00","note":" Same ","optional":null,"updated_at":"before"}\n'
                          '{"id":"3","note":"北京","token":"synthetic-left"}\n'
                          '{"id":"1","amount":"2.00"}\n'
                          '{"id":"equal","amount":"0.00"}\n')
        right = self.write('right.jsonl',
                           '{"id":"1","amount":"4.00"}\n'
                           '{"id":"equal","amount":"0.00"}\n'
                           '{"id":"3","note":"上海","token":"synthetic-right","optional":null}\n'
                           '{"note":"same","id":"001","amount":"1.05","updated_at":"after"}\n')
        args = SimpleNamespace(key='id', max_scan_rows=10, limit=1, cell_chars=200,
                               trim=True, ignore_case=True, float_tol=0.1, ignore_columns='*_at')
        for expected_store, budget in (('memory', 64 * 1024 * 1024), ('disk', 1), ('disk', 1200)):
            with self.subTest(budget=budget), patch('lib.diff.DIFF_BYTES', budget), patch(
                'lib.diff.tempfile.tempdir', str(self.directory)
            ):
                result = diff_sources(DataSource(left), DataSource(right), args)
                self.assertEqual(result['key_store'], expected_store)
                self.assertTrue(result['key_comparison_complete'])
                self.assertEqual(result['rows_changed_count'], 2)
                self.assertEqual(result['keys_added_count'], 0)
                self.assertEqual(result['keys_removed_count'], 0)
                self.assertEqual(result['rows_changed'], [{
                    'key': '3', 'changed_columns': ['note', 'token'], 'changed_columns_truncated': False,
                    'left': {'id': '3', 'note': '北京', 'token': '[REDACTED]'},
                    'right': {'id': '3', 'note': '上海', 'token': '[REDACTED]'},
                }])
                self.assertEqual(list(self.directory.glob('easy-datacheck-keys-*.sqlite')), [])

    def test_sqlite_table_required_and_selected(self):
        db1 = self.directory / 'a.db'
        db2 = self.directory / 'b.db'
        for db, rows in ((db1, [(1,'a')]), (db2, [(1,'a'), (2,'b')])):
            with closing(sqlite3.connect(db)) as conn:
                conn.execute('CREATE TABLE t(id INTEGER, name TEXT)')
                conn.execute('CREATE TABLE other(id INTEGER)')
                conn.executemany('INSERT INTO t VALUES (?,?)', rows)
                conn.commit()
        result, _ = self.invoke('diff', str(db1), str(db2), ok=False)
        self.assertEqual(result['error']['code'], 'table_required')
        result, _ = self.invoke('diff', str(db1), str(db2), '--table-left', 't', '--table-right', 't', '--key', 'id')
        self.assertEqual(result['keys_added_count'], 1)
        self.assertEqual(result['left']['table'], 't')

    def test_max_scan_rows_marks_truncated(self):
        left = self.write('l.csv', 'id\n1\n2\n3\n')
        right = self.write('r.csv', 'id\n1\n')
        result, _ = self.invoke('diff', left, right, '--max-scan-rows', '2')
        self.assertTrue(result['truncated'])
        self.assertFalse(result['row_counts_exact'])
        self.assertEqual(result['left_rows'], 2)

    def test_unknown_key_errors(self):
        left = self.write('l.csv', 'id\n1\n')
        right = self.write('r.csv', 'id\n1\n')
        result, _ = self.invoke('diff', left, right, '--key', 'missing', ok=False)
        self.assertEqual(result['error']['code'], 'unknown_column')

    def test_redaction_in_key_preview(self):
        left = self.write('l.csv', 'id,token\n1,secret123\n')
        right = self.write('r.csv', 'id,token\n1,secret456\n')
        result, run = self.invoke('diff', left, right, '--key', 'id')
        self.assertNotIn('secret123', run.stdout)
        self.assertNotIn('secret456', run.stdout)
        self.assertTrue(result['ok'])
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['changed_columns'], ['token'])

    def test_long_cell_change_past_cell_chars_is_detected(self):
        prefix = 'a' * 250
        left = self.write('l_long.csv', f'id,body\n1,{prefix}111\n')
        right = self.write('r_long.csv', f'id,body\n1,{prefix}222\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--cell-chars', '40')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['changed_columns'], ['body'])

    def test_trim_and_ignore_case_comparisons(self):
        left = self.write('l_trim.csv', 'id,name\n1, Alice \n2,BOB\n')
        right = self.write('r_trim.csv', 'id,name\n1,Alice\n2,bob\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id')
        self.assertEqual(result['rows_changed_count'], 2)
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--trim')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], '2')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--ignore-case')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], '1')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--trim', '--ignore-case')
        self.assertEqual(result['rows_changed_count'], 0)
        self.assertEqual(result['rows_changed'], [])

    def test_float_tolerance(self):
        left = self.write('l_float.csv', 'id,amount\n1,10.0\n2,20.0\n')
        right = self.write('r_float.csv', 'id,amount\n1,10.05\n2,25.0\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id')
        self.assertEqual(result['rows_changed_count'], 2)
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--float-tol', '0.1')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], '2')
        self.assertIn('amount', result['rows_changed'][0]['changed_columns'])
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--float-tol', '5')
        self.assertEqual(result['rows_changed_count'], 0)

    def test_float_tolerance_rejects_negative_and_non_finite(self):
        left = self.write('l_bad_tol.csv', 'id,amount\n1,10.0\n')
        right = self.write('r_bad_tol.csv', 'id,amount\n1,10.0\n')
        for value in ('-1', 'nan', 'inf', '-inf'):
            with self.subTest(value=value):
                result, _ = self.invoke('diff', left, right, '--key', 'id', '--float-tol=' + value, ok=False)
                self.assertEqual(result['error']['code'], 'invalid_arguments')
                self.assertIn('non-negative finite', result['error']['message'])

    def test_ignore_columns_exact_and_glob(self):
        left = self.write('l_ignore.csv', 'id,updated_at,created_ts,name\n1,2026-01-01,2026-01-01,a\n')
        right = self.write('r_ignore.csv', 'id,updated_at,created_ts,name\n1,2026-02-02,2026-02-02,b\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(set(result['rows_changed'][0]['changed_columns']),
                         {'updated_at', 'created_ts', 'name'})
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--ignore-columns', 'updated_at,*_ts')
        self.assertEqual(result['ignored_columns'], ['updated_at', 'created_ts'])
        self.assertEqual(result['rows_changed'][0]['changed_columns'], ['name'])
        result, _ = self.invoke('diff', left, right, '--key', 'id',
                                '--ignore-columns', 'updated_at,created_ts,name')
        self.assertEqual(result['rows_changed_count'], 0)

    def test_drift_numeric_and_categorical_psi(self):
        left = self.write('l_drift.csv', 'id,amount,region\n' + ''.join(
            '%d,%d,A\n' % (i, i) for i in range(1, 201)))
        right = self.write('r_drift.csv', 'id,amount,region\n' + ''.join(
            '%d,%d,B\n' % (i, i * 10 + 100) for i in range(1, 201)))
        result, _ = self.invoke('diff', left, right, '--drift')
        self.assertTrue(result['drift_detected'])
        self.assertFalse(result['drift_sample_insufficient'])
        self.assertEqual(result['drift_severity'], 'major')
        entries = {entry['column']: entry for entry in result['distribution_drift']}
        self.assertEqual(entries['amount']['kind'], 'numeric')
        self.assertEqual(entries['amount']['severity'], 'major')
        self.assertGreaterEqual(entries['amount']['psi'], 0.25)
        self.assertEqual(entries['region']['kind'], 'categorical')
        self.assertEqual(entries['region']['new_categories'], ['B'])
        self.assertEqual(entries['region']['removed_categories'], ['A'])
        self.assertEqual(result['distribution_drift'], sorted(
            result['distribution_drift'], key=lambda entry: -entry['psi']))

    def test_drift_ignores_columns_and_secret_categories(self):
        left = self.write('l_drift_ignore.csv', 'id,region,token\n1,A,aaa\n2,A,bbb\n')
        right = self.write('r_drift_ignore.csv', 'id,region,token\n1,B,ccc\n2,B,ddd\n')
        result, _ = self.invoke('diff', left, right, '--drift', '--ignore-columns', 'region')
        columns = {entry['column'] for entry in result['distribution_drift']}
        self.assertNotIn('region', columns)
        secret = next(entry for entry in result['distribution_drift'] if entry['column'] == 'token')
        self.assertTrue(secret['categories_redacted'])
        self.assertNotIn('new_categories', secret)
        self.assertNotIn('removed_categories', secret)

    def test_fail_on_drift_exit_codes(self):
        left = self.write('l_fail.csv', 'id,region\n' + ''.join('%d,A\n' % i for i in range(1, 201)))
        right = self.write('r_fail.csv', 'id,region\n' + ''.join('%d,B\n' % i for i in range(1, 201)))
        payload, run = self.run_diff(left, right, '--fail-on-drift', 'any', expected=1)
        self.assertEqual(payload['drift_severity'], 'major')
        self.assertIn('"ok":true', run.stdout)
        self.assertEqual(run.stderr, '')
        payload, _ = self.run_diff(left, right, '--fail-on-drift', 'major', expected=1)
        self.assertEqual(payload['drift_severity'], 'major')
        same = self.write('same_fail.csv', 'id,region\n' + ''.join('%d,A\n' % i for i in range(1, 201)))
        payload, run = self.run_diff(left, same, '--fail-on-drift', 'any')
        self.assertEqual(payload['drift_severity'], 'none')
        self.assertFalse(payload['drift_detected'])
        self.assertFalse(payload['drift_sample_insufficient'])
        self.assertEqual(run.stderr, '')

    def test_fail_on_drift_moderate_threshold(self):
        left = self.write('l_moderate.csv', 'id,region\n' + ''.join('%d,A\n' % i for i in range(140))
                          + ''.join('%d,B\n' % i for i in range(140, 200)))
        right = self.write('r_moderate.csv', 'id,region\n' + ''.join('%d,A\n' % i for i in range(100))
                           + ''.join('%d,B\n' % i for i in range(100, 200)))
        payload, run = self.run_diff(left, right, '--ignore-columns', 'id', '--fail-on-drift', 'moderate', expected=1)
        self.assertEqual(payload['drift_severity'], 'moderate')
        self.assertTrue(payload['drift_detected'])
        self.assertFalse(payload['drift_sample_insufficient'])
        self.assertIn('"ok":true', run.stdout)
        self.assertEqual(run.stderr, '')
        entry, = payload['distribution_drift']
        self.assertEqual(entry['column'], 'region')
        self.assertEqual(entry['severity'], 'moderate')
        self.assertGreaterEqual(entry['psi'], 0.1)
        self.assertLess(entry['psi'], 0.25)
        payload, run = self.run_diff(left, right, '--ignore-columns', 'id', '--fail-on-drift', 'major')
        self.assertEqual(payload['drift_severity'], 'moderate')
        self.assertTrue(payload['drift_detected'])
        self.assertEqual(run.stderr, '')

    def test_drift_insufficient_sample_is_not_reported_as_drift(self):
        left = self.write('l_tiny.csv', 'id,region\n1,A\n2,A\n3,A\n')
        right = self.write('r_tiny.csv', 'id,region\n1,B\n2,C\n3,D\n')
        result, _ = self.invoke('diff', left, right, '--drift')
        self.assertEqual(result['drift_severity'], 'insufficient_sample')
        self.assertFalse(result['drift_detected'])
        self.assertTrue(result['drift_sample_insufficient'])
        entry = next(item for item in result['distribution_drift'] if item['column'] == 'region')
        self.assertEqual(entry['severity'], 'insufficient_sample')
        self.assertFalse(entry['sample_adequate'])
        self.assertEqual(entry['min_sample_rows'], 100)
        self.assertGreater(entry['psi'], 0)
        payload, run = self.run_diff(left, right, '--fail-on-drift', 'any')
        self.assertEqual(payload['drift_severity'], 'insufficient_sample')
        self.assertEqual(run.stderr, '')

    def test_readiness_high_cardinality_drift_is_order_independent(self):
        categories = ['category_%04d' % index for index in range(600)]
        left = self.write('categories-left.csv', 'category\n' + '\n'.join(categories) + '\n')
        reordered = self.write('categories-reordered.csv', 'category\n' + '\n'.join(reversed(categories)) + '\n')
        result, _ = self.run_diff(left, reordered, '--fail-on-drift', 'major')
        self.assertEqual(result['drift_severity'], 'none')
        self.assertFalse(result['drift_detected'])
        self.assertTrue(result['drift_approximate'])
        self.assertEqual(result['distribution_drift'], [])
        result, _ = self.run_diff(left, reordered, '--drift', '--require-complete', expected=1)
        self.assertEqual(result['coverage_issues'], ['drift_approximate'])

        concentrated = self.write('categories-concentrated.csv', 'category\n' + (categories[0] + '\n') * 600)
        result, _ = self.run_diff(left, concentrated, '--fail-on-drift', 'major', expected=1)
        entry, = result['distribution_drift']
        self.assertEqual(entry['severity'], 'major')
        self.assertTrue(entry['approximate'])
        self.assertEqual(entry['left_sample_size'], 600)
        self.assertEqual(entry['right_sample_size'], 600)
        self.assertNotIn('new_categories', entry)
        self.assertNotIn('removed_categories', entry)

    def test_readiness_drift_gate_rejects_inconclusive_and_truncated_scans(self):
        same = self.write('tiny-same.csv', 'region\nA\nA\n')
        result, _ = self.run_diff(same, same, '--fail-on-drift', 'major', '--require-complete', expected=1)
        self.assertEqual(result['drift_severity'], 'insufficient_sample')
        self.assertEqual(result['coverage_issues'], ['drift_insufficient_sample'])
        result, _ = self.run_diff(same, same, '--require-complete', '--max-scan-rows', '1', expected=1)
        self.assertEqual(result['coverage_issues'], ['scan_truncated'])
        for budget in (256, 20000):
            with self.subTest(budget=budget):
                result, run = self.run_diff(same, same, '--drift', '--require-complete',
                                            '--max-chars', str(budget), '--cell-chars', '16', expected=1)
                self.assertLessEqual(len(run.stdout), budget)
                self.assertFalse(result['coverage_complete'])
                self.assertEqual(result['coverage_issues'], ['drift_insufficient_sample'])

    def test_readiness_drift_gate_distinguishes_exact_from_approximate(self):
        exact = self.write('exact.csv', 'category\n' + ''.join('category_%03d\n' % index for index in range(256)))
        result, _ = self.run_diff(exact, exact, '--fail-on-drift', 'major', '--require-complete')
        self.assertTrue(result['coverage_complete'])
        self.assertFalse(result['drift_approximate'])

        shifted = self.write('shifted.csv', 'category\n' + ''.join('category_%03d\n' % index for index in range(1, 257)))
        result, _ = self.run_diff(exact, shifted, '--drift', '--require-complete', expected=1)
        self.assertTrue(result['drift_approximate'])
        self.assertEqual(result['coverage_issues'], ['drift_approximate'])

        numeric = self.write('numeric.csv', 'amount\n' + ''.join('%d\n' % index for index in range(4100)))
        result, _ = self.run_diff(numeric, numeric, '--drift', '--require-complete', expected=1)
        self.assertEqual(result['distribution_drift'], [])
        self.assertEqual(result['coverage_issues'], ['drift_approximate'])

    def test_release_strict_privacy_keeps_counts_without_key_or_category_previews(self):
        left = self.write('privacy-left.csv', 'id,email\nkey-one,old@example.test\nkey-two,removed@example.test\n')
        right = self.write('privacy-right.csv', 'id,email\nkey-one,new@example.test\nkey-three,added@example.test\n')
        normal, _ = self.run_diff(left, right, '--key', 'id', '--drift')
        private, run = self.run_diff(left, right, '--key', 'id', '--drift', '--strict-privacy')
        self.assertTrue(private['strict_privacy'])
        for name in ('rows_changed_count', 'keys_added_count', 'keys_removed_count', 'drift_severity'):
            self.assertEqual(private[name], normal[name])
        self.assertEqual(private['rows_changed_count'], 1)
        self.assertEqual(private['keys_added_count'], 1)
        self.assertEqual(private['keys_removed_count'], 1)
        for name in ('rows_changed', 'keys_added', 'keys_removed'):
            self.assertEqual(private[name], [])
        entry = next(item for item in private['distribution_drift'] if item['column'] == 'email')
        self.assertTrue(entry['categories_redacted'])
        self.assertNotIn('new_categories', entry)
        self.assertNotIn('removed_categories', entry)
        self.assertNotIn('@example.test', run.stdout)
        self.assertNotIn('key-one', run.stdout)
        rejected, _ = self.run_diff(left, right, '--key', 'id', '--strict-privacy',
                                    '--float-tol', '0.1', expected=2)
        self.assertEqual(rejected['error']['code'], 'conflicting_options')

    def test_release_strict_privacy_does_not_spill_raw_cells_or_key_previews(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from lib.diff import _KeyStore, diff_sources
        from lib.source import DataSource

        left = self.write('spill-private-left.jsonl', '{"id":"private-id","email":"a@example.test","amount":91712345}\n')
        right = self.write('spill-private-right.jsonl', '{"id":"private-id","email":"b@example.test","amount":91712345}\n')
        args = SimpleNamespace(key='id', max_scan_rows=10, limit=10, cell_chars=200, strict_privacy=True)
        original_close = _KeyStore.close
        all_keys = []

        def inspect_and_close(store):
            try:
                rows = store.connection.execute('SELECT key, display, preview, numerics FROM keys').fetchall()
                self.assertEqual(len(rows), 2)
                for digest, display, preview, numerics in rows:
                    self.assertIsNone(display)
                    self.assertEqual(preview, '{}')
                    self.assertEqual(numerics, '{}')
                    self.assertEqual(digest, rows[0][0])
                all_keys.append(rows[0][0])
                contents = '\n'.join(store.connection.iterdump())
                for raw in ('private-id', '@example.test', '91712345'):
                    self.assertNotIn(raw, contents)
            finally:
                original_close(store)

        with patch('lib.diff.DIFF_BYTES', 64), patch.object(_KeyStore, 'close', inspect_and_close):
            for _ in range(2):
                result = diff_sources(DataSource(left), DataSource(right), args)
                self.assertEqual(result['key_store'], 'disk')
                self.assertEqual(result['rows_changed_count'], 1)
                self.assertEqual(result['rows_changed'], [])
        self.assertNotEqual(all_keys[0], all_keys[1])

    def test_keyed_diff_spills_to_disk_past_the_memory_budget(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from lib.diff import diff_sources
        from lib.source import DataSource

        left = self.write('l_mem.jsonl',
                          '{"id":1,"v":"a"}\n{"id":2,"v":"b"}\n{"id":3,"v":"c"}\n')
        right = self.write('r_mem.jsonl',
                           '{"id":2,"v":"B"}\n{"id":3,"v":"c"}\n{"id":4,"v":"d"}\n')
        args = SimpleNamespace(table_left=None, table_right=None, key='id', max_scan_rows=100,
                               limit=10, cell_chars=200)
        with patch('lib.diff.DIFF_BYTES', 64):
            result = diff_sources(DataSource(left), DataSource(right), args)
        self.assertEqual(result['key_store'], 'disk')
        self.assertEqual(result['keys_added'], [4])
        self.assertEqual(result['keys_removed'], [1])
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['key'], 2)
        self.assertEqual(result['rows_changed'][0]['changed_columns'], ['v'])
        self.assertEqual(result['rows_changed'][0]['right']['v'], 'B')
        self.assertEqual(result['duplicate_key_rows_left'], 0)

    def test_keyed_diff_reports_memory_store_and_cleans_up(self):
        import glob
        import os

        left = self.write('l_keep.csv', 'id,v\n1,a\n2,b\n')
        right = self.write('r_keep.csv', 'id,v\n1,a\n2,B\n')
        payload, _ = self.run_diff(left, right, '--key', 'id')
        self.assertEqual(payload['key_store'], 'memory')
        self.assertEqual(payload['rows_changed_count'], 1)
        leftovers = glob.glob(os.path.join(os.environ.get('TEMP', ''), 'easy-datacheck-keys-*.sqlite'))
        self.assertEqual(leftovers, [])

    def test_float_tolerance_handles_json_numbers_and_booleans(self):
        left = self.write('float-left.jsonl',
                          '{"id":1,"amount":10.0,"flag":true}\n{"id":2,"amount":20,"flag":true}\n')
        right = self.write('float-right.jsonl',
                           '{"id":1,"amount":10.05,"flag":false}\n{"id":2,"amount":25.0,"flag":true}\n')
        # Tolerance 2.0 absorbs 10.0 vs 10.05 and would also absorb true vs false (1.0)
        # if booleans were compared numerically; only a tolerance above 1.0 can tell.
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--float-tol', '2.0', '--limit', '10')
        self.assertEqual(result['rows_changed_count'], 2)
        changed = {row['key']: row['changed_columns'] for row in result['rows_changed']}
        self.assertEqual(changed, {1: ['flag'], 2: ['amount']})

    def test_float_tolerance_handles_integers_beyond_float_range(self):
        left = self.write('huge-left.jsonl', '{"id":1,"big":' + '9' * 400 + '}\n')
        right = self.write('huge-right.jsonl', '{"id":1,"big":' + '8' * 400 + '}\n')
        result, _ = self.invoke('diff', left, right, '--key', 'id', '--float-tol', '0.1')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['changed_columns'], ['big'])

    def test_header_only_input_keeps_its_columns_in_the_schema_diff(self):
        left = self.write('header-left.csv', 'id,a,b\n')
        right = self.write('header-right.csv', 'id,a\n1,2\n')
        result, _ = self.invoke('diff', left, right)
        self.assertEqual(result['left_rows'], 0)
        self.assertEqual(result['right_rows'], 1)
        self.assertEqual(result['columns_removed'], ['b'])
        self.assertEqual(result['columns_added'], [])

    def test_constant_numeric_column_falls_back_without_reporting_drift(self):
        left = self.write('constant-left.csv', 'amount\n' + '5\n' * 100)
        right = self.write('constant-right.csv', 'amount\n' + '5\n' * 100)
        result, _ = self.invoke('diff', left, right, '--drift')
        self.assertEqual(result['drift_severity'], 'none')
        self.assertFalse(result['drift_detected'])
        self.assertFalse(result['drift_sample_insufficient'])
        self.assertEqual(result['distribution_drift'], [])

    def test_column_empty_on_one_side_marks_drift_insufficient(self):
        left = self.write('null-drift-left.csv', 'id,v\n1,\n2,\n')
        right = self.write('null-drift-right.csv', 'id,v\n1,a\n2,b\n')
        result, _ = self.invoke('diff', left, right, '--drift', '--ignore-columns', 'id')
        self.assertEqual(result['drift_severity'], 'insufficient_sample')
        self.assertTrue(result['drift_sample_insufficient'])
        self.assertFalse(result['drift_detected'])
        self.assertEqual(result['distribution_drift'], [])

    def test_numeric_drift_returns_none_without_samples(self):
        from lib.diff import _new_stats, _numeric_drift

        # A column typed as "number" always records a sample through the CLI,
        # so the empty-sample guard is exercised directly.
        empty = _new_stats()
        sampled = _new_stats()
        sampled['numeric_sample'].append(1.0)
        self.assertIsNone(_numeric_drift('amount', empty, sampled))
        self.assertIsNone(_numeric_drift('amount', sampled, empty))

    def test_key_store_close_ignores_temp_file_removal_failures(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from lib.diff import diff_sources
        from lib.source import DataSource

        left = self.write('remove-left.jsonl', '{"id":1,"v":"a"}\n')
        right = self.write('remove-right.jsonl', '{"id":1,"v":"b"}\n')
        args = SimpleNamespace(key='id', max_scan_rows=10, limit=10, cell_chars=200)
        with patch('lib.diff.DIFF_BYTES', 1), \
                patch('lib.diff.tempfile.tempdir', str(self.directory)), \
                patch('lib.diff.os.remove', side_effect=OSError('file is busy')) as remove:
            result = diff_sources(DataSource(left), DataSource(right), args)
        self.assertEqual(result['key_store'], 'disk')
        self.assertEqual(result['rows_changed_count'], 1)
        self.assertEqual(result['rows_changed'][0]['changed_columns'], ['v'])
        self.assertEqual(remove.call_count, 1)
