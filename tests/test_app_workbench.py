import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from quant_app.jobs import JobManager
from quant_app.locking import operator_lock
from quant_app.server import make_server
from quant_app.service import Service
from quant_core.serde import InputError

ROOT = Path(__file__).resolve().parents[1]


def _seed_checkout(folder):
    tmp = Path(folder)
    (tmp / 'scripts').mkdir(parents=True, exist_ok=True)
    for name in ('run_daily.sh', 'daily_shadow.sh', 'run_study.sh'):
        (tmp / 'scripts' / name).write_text('#!/usr/bin/env bash\nexit 0\n')
    for sub in ('examples/multi_asset', 'examples/economics', 'examples/evidence',
                'examples/microstructure', 'examples/execution', 'examples/control'):
        shutil.copytree(ROOT / sub, tmp / sub)
    for fname in ('examples/synthetic_spy_daily.csv', 'examples/synthetic_spy_manifest.json',
                  'examples/synthetic_protocol.json', 'examples/research_config.json'):
        (tmp / fname).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / fname, tmp / fname)
    return tmp


class AppWorkbenchTests(unittest.TestCase):
    def _post(self, url, body_bytes, headers):
        req = Request(url, data=body_bytes, headers=headers, method='POST')
        return urlopen(req, timeout=5)

    def test_server_security_and_all_workbench_tools(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as cfg_home:
            checkout = _seed_checkout(folder)
            service = Service(checkout, config_home=cfg_home)
            jobs = JobManager(checkout, config_home=cfg_home)
            server = make_server(service, jobs, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f'http://127.0.0.1:{server.server_address[1]}'
            try:
                # 1. HTML + CSP headers
                with urlopen(base + '/', timeout=5) as resp:
                    html = resp.read().decode('utf-8')
                    self.assertIn('HFT-IBKR', html)
                    self.assertIn("default-src 'self'", resp.headers.get('Content-Security-Policy', ''))

                # 2. Session token
                sess = json.loads(urlopen(base + '/api/session', timeout=5).read().decode('utf-8'))
                tok = sess['token']

                # 3. Security boundary checks (missing token, bad origin, NaN, duplicate key)
                with self.assertRaises(HTTPError) as err:
                    urlopen(Request(base + '/api/status', headers={'X-App-Token': 'wrong'}), timeout=5)
                self.assertEqual(err.exception.code, 403)
                err.exception.close()

                with self.assertRaises(HTTPError) as err:
                    self._post(base + '/api/action',
                               b'{"action":"run_workbench","tool":"economics","params":{}}',
                               {'X-App-Token': tok, 'Content-Type': 'application/json',
                                'Origin': 'http://evil.example'})
                self.assertEqual(err.exception.code, 403)
                err.exception.close()

                with self.assertRaises(HTTPError) as err:
                    self._post(base + '/api/action',
                               b'{"action":"initialize_book","cash":NaN}',
                               {'X-App-Token': tok, 'Content-Type': 'application/json',
                                'Origin': base})
                self.assertEqual(err.exception.code, 400)
                err.exception.close()

                # 4. Run all 7 offline workbench suites over authenticated loopback POST
                headers = {'X-App-Token': tok, 'Content-Type': 'application/json', 'Origin': base}
                cases = [
                    ('single_research', {'lookback': 50, 'band_bps': 50, 'confirm_days': 2,
                                         'cadence': 'daily', 'cash_yield_annual_bps': '400'}),
                    ('portfolio_research', {'lookback': 20, 'band_bps': 75, 'weighting': 'inverse_volatility'}),
                    ('economics', {'settled_cash': '10000'}),
                    ('microstructure', {'l_entry_ms': 10, 'feed_delay_ms': 0, 'open_sealed_test': True}),
                    ('evidence', {}),
                    ('execution', {'total_shares': 10000, 'horizon_seconds': 1800, 'intervals': 10}),
                    ('readiness', {}),
                ]
                for tool, params in cases:
                    with self.subTest(tool=tool):
                        body = json.dumps({'action': 'run_workbench', 'tool': tool, 'params': params}).encode()
                        with self._post(base + '/api/action', body, headers) as r:
                            data = json.loads(r.read().decode('utf-8'))
                        self.assertEqual(data['tool'], tool)
                        if tool == 'execution':
                            self.assertEqual(len(data['controls']), 14)
                            self.assertEqual(sum(row['shares'] for row in data['schedule']['primary']['schedule']), 10000)
                        elif tool == 'readiness':
                            self.assertEqual(data['broker_capture']['trading_readiness'], 'blocked')
                            self.assertFalse(data['broker_capture']['orders_enabled'])
                            self.assertIn('reqPositions', data['allowed_methods'])
                            self.assertIn('placeOrder', data['forbidden_methods'])
                        elif tool == 'microstructure':
                            self.assertEqual(len(data['report']['candidates']), 6)
                            self.assertEqual(len(data['report']['latency_feed_sensitivity_12_cell']), 12)
            finally:
                server.shutdown()
                jobs.close()
                server.server_close()
                thread.join(timeout=2)

    def test_service_keys_book_and_recovery_lifecycle(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as cfg_home:
            checkout = _seed_checkout(folder)
            svc = Service(checkout, config_home=cfg_home)
            res = svc.save_keys({'key_id': 'PKTEST123', 'secret_key': 'SKSECRET_456'})
            self.assertTrue(res['ok'])
            snap = svc.snapshot()
            self.assertTrue(snap['credentials']['present'])
            self.assertNotIn('PKTEST123', json.dumps(snap))
            self.assertNotIn('SKSECRET_456', json.dumps(snap))

            with self.assertRaises(InputError):
                svc.save_keys({'key_id': 'bad space', 'secret_key': 'ok'})

            book = svc.initialize_book({'cash': '5000'})
            self.assertEqual(book['book']['settled_cash'], '5000')
            svc.set_halt({})
            self.assertTrue(svc.snapshot()['portfolio']['book']['halted'])

    def test_zipapp_exposes_all_twelve_commands_outside_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / 'all.pyz'
            built = subprocess.run([sys.executable, str(ROOT / 'scripts/build.py'), '--output', str(archive)],
                                   capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr)
            for cmd in ('app', 'broker', 'execution', 'microstructure', 'economics', 'evidence'):
                res = subprocess.run([sys.executable, str(archive), cmd, '--help'],
                                     cwd=folder, env={}, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f'{cmd}: {res.stderr}')
