import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / 'scripts/run_daily.sh'


class DailyRunnerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'scripts').mkdir()
        shutil.copy2(RUNNER, self.root / 'scripts/run_daily.sh')
        (self.root / 'alpaca').touch()
        self.write_script('python', '''
if [[ $* == *market-clock* ]]; then
    echo 'open 0 3600'
else
    echo 'simulated verdict'
    exit "${VERDICT_STATUS:-0}"
fi
''')
        self.write_script('curl', 'exit 7\n')
        self.write_script('scripts/run_study.sh', 'exit 2\n')
        self.write_script('scripts/daily_shadow.sh', 'echo "decision reached"\n')
        self.portfolio = self.root / 'portfolio.json'
        self.holdout = self.root / '.research-output/spy-daily-v1/holdout.json'
        self.holdout.parent.mkdir(parents=True)

    def write_script(self, name, content):
        path = self.root / name
        path.write_text('#!/bin/bash\n' + content)
        path.chmod(0o700)

    def run_daily(self, mode, **overrides):
        env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                   PYTHON=str(self.root / 'python'), ALPACA_ENV=str(self.root / 'alpaca'),
                   NOTIFY_ENV=str(self.root / 'no-notifications'), NTFY_TOPIC='',
                   PORTFOLIO=str(self.portfolio), VERDICT_STATUS='0')
        env.update(overrides)
        return subprocess.run([self.root / 'scripts/run_daily.sh', mode],
                              env=env, capture_output=True, text=True, timeout=5)

    def test_setup_check_requires_portfolio_and_delivery_if_configured(self):
        result = self.run_daily('--check')
        self.assertEqual(result.returncode, 2)
        self.assertIn('portfolio.json', result.stderr)
        self.portfolio.touch()
        result = self.run_daily('--check', NTFY_TOPIC='synthetic')
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('Setup check passed', result.stdout)
        self.assertEqual(self.run_daily('--check').returncode, 0)

    def test_once_requires_successful_study_and_permitting_verdict(self):
        self.portfolio.touch()
        failed = self.run_daily('--once')
        self.assertEqual(failed.returncode, 2)
        self.assertIn('Study FAILED', failed.stdout)
        self.assertNotIn('decision reached', failed.stdout)
        self.holdout.touch()
        for status in ('2', '3'):
            with self.subTest(status=status):
                rejected = self.run_daily('--once', VERDICT_STATUS=status)
                self.assertEqual(rejected.returncode, 2)
                self.assertNotIn('decision reached', rejected.stdout)
        allowed = self.run_daily('--once')
        self.assertEqual(allowed.returncode, 0)
        self.assertIn('decision reached', allowed.stdout)
