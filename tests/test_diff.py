import json
import sqlite3
from contextlib import closing

from support import CliCase


class TestDiff(CliCase):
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
        right = self.write('r.csv', 'id,token\n1,changed\n')
        result, run = self.invoke('diff', left, right, '--key', 'id')
        # token values in changed row previews should be sanitized/redacted by key name? output is sanitized; key name "token" triggers redaction
        self.assertNotIn('secret123', run.stdout)
        self.assertTrue(result['ok'])
