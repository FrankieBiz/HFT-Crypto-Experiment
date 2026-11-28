"""Build and run every offline workflow into a fresh local artifact directory."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from build import ROOT, build
from shadow_demo import shadow_workflows


def demo(folder):
    artifact = folder / 'quant-system.pyz'
    build(artifact)

    def run(*args, expected=0):
        result = subprocess.run([sys.executable, str(artifact), *map(str, args)],
                                cwd=folder, env={}, capture_output=True, text=True)
        if result.returncode != expected:
            raise RuntimeError(f'{args}: exit {result.returncode}: {result.stderr}')

    intake = ROOT / 'examples/intake'
    bundle = folder / 'synthetic.qdata'
    run('data', 'prepare', '--prices', intake / 'prices.csv',
        '--distributions', intake / 'distributions.csv', '--calendar', intake / 'calendar.csv',
        '--metadata', intake / 'metadata.json', '--output', bundle)
    run('data', 'inspect', '--bundle', bundle, '--output', folder / 'intake-report.json')

    shared = ['--data', ROOT / 'examples/synthetic_spy_daily.csv',
              '--manifest', ROOT / 'examples/synthetic_spy_manifest.json',
              '--config', ROOT / 'examples/research_config.json']
    run('research', 'replay', *shared, '--output', folder / 'replay.json')
    bundled = ['--bundle', bundle, '--config', ROOT / 'examples/research_config.json']
    run('research', 'replay', *bundled, '--output', folder / 'bundled-replay.json')
    original = json.loads((folder / 'replay.json').read_text())
    normalized = json.loads((folder / 'bundled-replay.json').read_text())
    for key in ('data_sha256', 'scenarios'):
        if original[key] != normalized[key]:
            raise RuntimeError(f'bundled research differs from original: {key}')

    evaluation = [*bundled, '--protocol', ROOT / 'examples/synthetic_protocol.json',
                  '--registry', folder / 'experiments.sqlite']
    run('research', 'evaluate', *evaluation, '--run-id', 'validation',
        '--selection', folder / 'selection.json', '--output', folder / 'validation.json')
    run('research', 'robustness', *bundled, '--protocol', ROOT / 'examples/synthetic_protocol.json',
        '--train-min', 40, '--step', 20, '--block-size', 10, '--samples', 200,
        '--output', folder / 'robustness.json')
    run('research', 'cpcv', *bundled, '--protocol', ROOT / 'examples/synthetic_protocol.json',
        '--groups', 5, '--k-test', 2, '--purge', 2, '--output', folder / 'cpcv.json')
    run('research', 'holdout', *evaluation, '--run-id', 'holdout',
        '--selection', folder / 'selection.json', '--output', folder / 'holdout.json')
    run('research', 'recover', '--registry', folder / 'experiments.sqlite', '--run-id', 'holdout',
        '--output', folder / 'recovered-holdout.json')
    if (folder / 'holdout.json').read_bytes() != (folder / 'recovered-holdout.json').read_bytes():
        raise RuntimeError('persisted holdout recovery mismatch')
    run('research', 'holdout', *evaluation, '--run-id', 'repeat',
        '--selection', folder / 'selection.json', '--output', folder / 'repeat.json', expected=2)

    multi = ROOT / 'examples/multi_asset'
    universe = folder / 'universe.mqdata'
    run('data', 'prepare-universe',
        '--input-dir', multi / 'SPY', '--input-dir', multi / 'TLT',
        '--input-dir', multi / 'GLD', '--input-dir', multi / 'SHV',
        '--output', universe)
    run('research', 'portfolio', '--universe', universe,
        '--config', multi / 'portfolio_config.json', '--output', folder / 'portfolio.json')

    run('economics', 'assess', '--config', ROOT / 'examples/economics/synthetic.json',
        '--output', folder / 'economics.json')
    run('evidence', 'assess', '--input', ROOT / 'examples/evidence/synthetic.json',
        '--output', folder / 'evidence.json')
    run('microstructure', 'evaluate', '--tape', ROOT / 'examples/microstructure/quote_tape.csv',
        '--config', ROOT / 'examples/microstructure/config.json',
        '--output', folder / 'microstructure.json', '--open-sealed-test')
    run('execution', 'plan', '--config', ROOT / 'examples/execution/synthetic_plan.json',
        '--output', folder / 'execution.json')
    run('broker', 'capture-sim', '--output', folder / 'broker-capture.json')
    (folder / 'reconcile-book.json').write_text(
        json.dumps({'cash': '50000', 'settled_cash': '50000', 'shares': 0}, indent=2) + '\n')
    run('broker', 'reconcile', '--portfolio', folder / 'reconcile-book.json',
        '--snapshot', folder / 'broker-capture.json', '--output', folder / 'reconcile.json')

    for number in range(1, 15):
        scenario = f'A{number:02}'
        run('control', 'replay', '--fixture', ROOT / 'examples/control' / f'{scenario}.json',
            '--output', folder / f'{scenario}.json', expected=2 if scenario == 'A03' else 0)
    run('control', 'replay', '--fixture', ROOT / 'examples/control/A12.json', '--output', folder / 'A12-repeat.json')
    if (folder / 'A12.json').read_bytes() != (folder / 'A12-repeat.json').read_bytes():
        raise RuntimeError('control deterministic replay mismatch')
    run('control', 'continue', '--fixture', ROOT / 'examples/control/A12.json',
        '--journal', folder / 'control.jsonl', '--output', folder / 'durable-first.json')
    restart = json.loads((ROOT / 'examples/control/A12.json').read_text())
    restart['events'] = []
    restart['scenario_id'] = 'restart-with-reservation'
    (folder / 'restart-fixture.json').write_text(json.dumps(restart, indent=2) + '\n')
    run('control', 'continue', '--fixture', folder / 'restart-fixture.json',
        '--journal', folder / 'control.jsonl', '--output', folder / 'durable-restart.json')
    state = json.loads((folder / 'durable-restart.json').read_text())['final_state']
    if state['mode'] != 'RECONCILING' or state['orders'][0]['status'] != 'UNKNOWN_OUTCOME' or state['cash'] != '802':
        raise RuntimeError('durable restart did not preserve uncertain exposure')

    summary = {
        'status': 'offline_workflows_passed', 'data_kind': 'synthetic',
        'data_intake': 'prepared_and_inspected', 'bundled_replay': 'financial_results_identical',
        'strategy_validation': 'unproven', 'control_scenarios': 14,
        'holdout_repeat': 'rejected', 'holdout_recovery': 'byte_identical',
        'control_replay': 'byte_identical', 'durable_restart': 'reconciliation_required',
        'multi_asset_portfolio': 'simulated', 'cpcv_diagnostics': 'computed',
        'economics_g0': 'assessed', 'evidence_g3': 'assessed',
        'microstructure_g1_g2': 'evaluated', 'execution_plan': 'computed',
        'broker_capture': 'read_only_simulated',
        'broker_reconciliation': 'matched',
        'broker_connection': 'read_only_capture_rehearsal_only',
        'artifacts': str(folder),
    }
    summary.update(shadow_workflows(run, ROOT, folder, bundle))
    controls = []
    for number in range(1, 15):
        if number == 3:
            continue
        controls += ['--control', folder / f'A{number:02}.json']
    run('view', 'render', '--research', folder / 'bundled-replay.json', *controls,
        '--portfolio', folder / 'portfolio.json', '--cpcv', folder / 'cpcv.json',
        '--economics', folder / 'economics.json', '--microstructure', folder / 'microstructure.json',
        '--evidence', folder / 'evidence.json', '--execution', folder / 'execution.json',
        '--broker', folder / 'broker-capture.json', '--output', folder / 'dashboard.html')
    summary['results_view'] = 'dashboard.html'
    (folder / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    if args.output_dir:
        folder = args.output_dir.resolve()
        folder.mkdir(parents=True, exist_ok=False)
    else:
        parent = ROOT / '.research-output'
        parent.mkdir(exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix='demo-', dir=parent))
    print(json.dumps(demo(folder), indent=2))
