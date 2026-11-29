"""Render static reports or serve one page on loopback; no execution endpoints."""

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from quant_core.serde import InputError, publish_report
from .render import render_page, read_report

MAX_PAGE = 32 * 1024 * 1024


def read_page(path):
    if not Path(path).is_file():
        raise InputError('page must be a regular local file')
    with Path(path).open('rb') as handle:
        page = handle.read(MAX_PAGE + 1)
    if len(page) > MAX_PAGE:
        raise InputError('page exceeds size limit')
    return page


def make_server(page, *, port=8765):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if urlsplit(self.path).path not in ('/', '/index.html'):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(page)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(page)

        def log_message(self, format, *args):
            pass

    return HTTPServer(('127.0.0.1', port), Handler)


def _format_extras(paths):
    extras = []
    for label, path in paths:
        if path is None:
            continue
        doc, _ = read_report(path)
        if label == 'Multi-Asset Portfolio':
            t = doc.get('trend', {})
            extras.append({
                'title': label,
                'summary': f"Return={t.get('total_return')} · MaxDD={t.get('maximum_drawdown')} · "
                           f"Trades={t.get('trade_count')} · Yield={t.get('cash_yield_earned')}",
            })
        elif label == 'CPCV / DSR':
            dsr = doc.get('deflated_sharpe', {})
            extras.append({
                'title': label,
                'summary': f"Splits={doc.get('split_count')} · PBO={doc.get('pbo')} · "
                           f"DSR={dsr.get('dsr', dsr.get('deflated_sharpe_prob'))} · Best=SMA-{dsr.get('best_candidate_lookback')}",
            })
        elif label == 'G0 Economics':
            extras.append({
                'title': label,
                'summary': f"Status={doc.get('status')} · DailyCost=${doc.get('daily_recurring_cost')} · "
                           f"Rows={len(doc.get('rows', []))}",
            })
        elif label == 'G1/G2 Microstructure':
            st = doc.get('sealed_test') or {}
            extras.append({
                'title': label,
                'summary': f"Selected={doc.get('selected_candidate')} · "
                           f"SealedMeanNet=${st.get('test_mean_daily_net', 'N/A')} · "
                           f"Cells={len(doc.get('latency_feed_sensitivity_12_cell') or [])}",
            })
        elif label == 'G3 Evidence Gate':
            extras.append({
                'title': label,
                'summary': f"Assessment={doc.get('numeric_assessment')} · "
                           f"Promotion={doc.get('promotion_allowed')}",
            })
        elif label == 'Almgren-Chriss Plan':
            p = doc.get('primary', {})
            extras.append({
                'title': label,
                'summary': f"Shares={doc.get('total_shares')} · ExpImpact={p.get('expected_cost_bps')} bps · "
                           f"Frontier={len(doc.get('efficient_frontier', []))}",
            })
        elif label == 'IBKR Capture Sim':
            extras.append({
                'title': label,
                'summary': f"Capture={doc.get('status')} · Trading={doc.get('trading_readiness')} · "
                           f"OrdersEnabled={doc.get('orders_enabled')}",
            })
    return extras


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only completed offline report viewer.')
    commands = parser.add_subparsers(dest='command', required=True)
    render = commands.add_parser('render')
    render.add_argument('--research', type=Path, required=True)
    render.add_argument('--control', type=Path, action='append', default=[])
    render.add_argument('--portfolio', type=Path)
    render.add_argument('--cpcv', type=Path)
    render.add_argument('--economics', type=Path)
    render.add_argument('--microstructure', type=Path)
    render.add_argument('--evidence', type=Path)
    render.add_argument('--execution', type=Path)
    render.add_argument('--broker', type=Path)
    render.add_argument('--output', type=Path, required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--page', type=Path, required=True)
    serve.add_argument('--port', type=int, default=8765)
    args = parser.parse_args(argv)
    try:
        if args.command == 'render':
            if os.path.lexists(args.output) or not args.output.parent.is_dir():
                raise InputError('output exists or parent missing')
            report, digest = read_report(args.research)
            controls = [read_report(path)[0] for path in args.control]
            extras = _format_extras([
                ('Multi-Asset Portfolio', args.portfolio),
                ('CPCV / DSR', args.cpcv),
                ('G0 Economics', args.economics),
                ('G1/G2 Microstructure', args.microstructure),
                ('G3 Evidence Gate', args.evidence),
                ('Almgren-Chriss Plan', args.execution),
                ('IBKR Capture Sim', args.broker),
            ])
            publish_report(args.output, render_page(report, controls, report_sha256=digest, extras=extras))
            print(f'Wrote read-only offline view: {args.output}')
            return 0
        if not 0 <= args.port <= 65535:
            raise InputError('invalid port')
        page = read_page(args.page)
        with make_server(page, port=args.port) as server:
            print(f'Offline view: http://127.0.0.1:{server.server_address[1]}', flush=True)
            server.serve_forever()
    except (InputError, OSError) as error:
        print(f'view error: {error}', file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
