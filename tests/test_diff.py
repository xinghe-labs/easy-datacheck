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
