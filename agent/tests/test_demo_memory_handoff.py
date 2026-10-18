"""The completed offline demo leaves usable current memory and a valid next step."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class DemoMemoryHandoff(unittest.TestCase):
    def test_actual_demo_restores_rule_projection_and_labels_final_state(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            db_path = directory / 'demo.db'
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(('ZHIYUNBOX_', 'PYTHONPATH', 'PYTHONHOME'))
                   and not any(word in k.upper() for word in ('API_KEY', 'TOKEN', 'SECRET', 'PASSWORD', 'CREDENTIAL'))}
            env['PYTHONIOENCODING'] = 'utf-8'
            command = [sys.executable, str(root / 'zhiyunbox/cli.py'), '--root', str(root),
                       '--owner', 'demo-memory-review', '--provider', 'heuristic', '--model-profile=',
                       '--framework', 'builtin', '--framework-model', 'offline', '--source', 'corpus',
                       '--corpus', str(root / 'data/corpus'), '--memory', '0', '--memory-backend', 'local',
                       'demo', '--db', str(db_path)]
            result = subprocess.run(command, cwd=directory, env=env, capture_output=True,
                                    text=True, encoding='utf-8', timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with closing(sqlite3.connect(db_path)) as db:
                watches = [json.loads(row[0]) for row in db.execute('SELECT data FROM watch')]
                projections = [json.loads(row[0]) for row in db.execute('SELECT data FROM memory_projection')]
                changes = [json.loads(row[0]) for row in db.execute('SELECT data FROM change_set')]
            watch = next(w for w in watches if w['project_id'] == 'huaxi-p1')
            self.assertEqual(watch['condition']['mode'], 'production')
            self.assertEqual(watch['version'], 3)
            self.assertTrue(any(c['watch_id'] == watch['watch_id'] and c['status'] == 'undone' for c in changes))
            current = [p for p in projections if p['watch_id'] == watch['watch_id']
                       and p['kind'] == 'rule' and p['business_version'] == watch['version']]
            self.assertEqual(len(current), 1)
            self.assertIn('正式投产', Path(current[0]['file_ref']).read_text(encoding='utf-8'))
            self.assertIn('第4步的修改已在第6步撤销', result.stdout)
            self.assertIn("'watch' '" + watch['watch_id'] + "'", result.stdout)


if __name__ == '__main__':
    unittest.main()
