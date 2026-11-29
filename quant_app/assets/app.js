'use strict';
const $ = id => document.getElementById(id);
const PAGES = ['overview', 'setup', 'decisions', 'portfolio', 'research', 'microstructure', 'readiness', 'activity'];
let token = '', state = null, sending = false, polling = false;

const money = v => v === null || v === undefined ? '—'
  : new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 2 }).format(Number(v));
const percent = v => v === null || v === undefined ? '—'
  : new Intl.NumberFormat('en-US', { style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Number(v));
const numStr = (v, d = 2) => v === null || v === undefined ? '—' : Number(v).toFixed(d);
const text = (id, value) => { $(id).textContent = value ?? '—'; };
const el = (tag, value, cls) => {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = String(value);
  if (cls) node.className = cls;
  return node;
};
const labels = { runner: 'Shadow runner', setup_check: 'Data connection check', study: 'Historical study', checks: 'Local tool check' };

function notice(message, success = false) {
  text('notice', message);
  $('notice').hidden = false;
  $('notice').classList.toggle('success', success);
}

function page(name) {
  if (!PAGES.includes(name)) name = 'overview';
  document.querySelectorAll('.page').forEach(node => { node.hidden = node.id !== name; });
  document.querySelectorAll('[data-page]').forEach(node => {
    node.classList.toggle('selected', node.dataset.page === name);
    node.setAttribute('aria-current', node.dataset.page === name ? 'page' : 'false');
  });
  const btn = document.querySelector(`[data-page="${name}"]`);
  text('page-name', btn ? btn.textContent.trim().split(' ')[0] : 'Overview');
  location.hash = name;
}

async function request(path, body) {
  const options = { headers: { 'X-App-Token': token }, cache: 'no-store' };
  if (body) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Local app error ${response.status}`);
  return data;
}

function tag(id, ready, label) { text(id, label); $(id).className = 'tag ' + (ready ? 'good' : 'bad'); }

function controls() {
  if (!state) return;
  const busy = sending || state.jobs.running || state.jobs.external_runner;
  document.querySelectorAll('[data-action]').forEach(button => {
    const act = button.dataset.action;
    button.disabled = act === 'stop' ? sending || !state.jobs.running : busy;
    if (act === 'runner') {
      button.disabled ||= !state.environment.ready || !state.study.ready || !state.credentials.present || !state.portfolio.ready || !!state.history.error;
    }
    if (act === 'study') button.disabled ||= state.study.ready || !state.credentials.present || !state.environment.ready;
    if (act === 'setup_check') button.disabled ||= !state.study.ready || !state.credentials.present;
    if (act === 'recover_accounting') {
      button.hidden = !state.portfolio.accounting_pending;
      button.disabled ||= !state.portfolio.accounting_pending;
    }
    if (act === 'set_halt') button.disabled ||= !state.portfolio.book || state.portfolio.book.halted;
    if (act === 'settle_cash') button.disabled ||= !state.portfolio.book || (state.portfolio.book.cash === state.portfolio.book.settled_cash);
  });
  for (const id of ['keys-form', 'book-form', 'fill-form']) {
    $(id).querySelectorAll('button,input').forEach(node => { node.disabled = busy; });
  }
}

function detail(row) {
  text('decision-detail', JSON.stringify(row.detail || row, null, 2));
  $('decision-dialog').showModal();
}

function svgElem(svg, name, attrs, content) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', name);
  Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, String(v)));
  if (content !== undefined) node.textContent = String(content);
  svg.append(node);
  return node;
}

function drawChart(rows) {
  const marks = rows.filter(row => row.mark_valid && Number.isFinite(Number(row.nav))).slice().reverse();
  const svg = $('nav-chart');
  svg.replaceChildren();
  svg.hidden = !marks.length;
  $('chart-empty').hidden = !!marks.length;
  if (!marks.length) return;
  const values = marks.map(row => Number(row.nav));
  const minimum = Math.min(...values), maximum = Math.max(...values);
  const range = maximum - minimum || Math.max(maximum * .01, 1);
  const x = i => marks.length === 1 ? 460 : 80 + i * 790 / (marks.length - 1);
  const y = v => 175 - (v - minimum) * 140 / range;
  for (const v of [minimum, minimum + range / 2, minimum + range]) {
    const yy = y(v);
    svgElem(svg, 'line', { x1: 80, x2: 870, y1: yy, y2: yy, stroke: '#e1e9ee' });
    svgElem(svg, 'text', { x: 0, y: yy + 4, fill: '#627582', 'font-size': 11 }, money(v));
  }
  svgElem(svg, 'polyline', {
    points: marks.map((row, i) => `${x(i)},${y(Number(row.nav))}`).join(' '),
    fill: 'none', stroke: '#176b63', 'stroke-width': 2.5,
  });
  if (marks.length === 1) svgElem(svg, 'circle', { cx: x(0), cy: y(values[0]), r: 4, fill: '#176b63' });
  svgElem(svg, 'text', { x: 80, y: 215, fill: '#627582', 'font-size': 11 }, marks[0].session);
  if (marks.length > 1) svgElem(svg, 'text', { x: 870, y: 215, fill: '#627582', 'font-size': 11, 'text-anchor': 'end' }, marks.at(-1).session);
  text('chart-caption', `${marks.length} recorded marks · through ${marks.at(-1).session}`);
}

function drawDualCurve(svgId, seriesA, seriesB, labelA, labelB) {
  const svg = $(svgId);
  svg.replaceChildren();
  if (!seriesA || !seriesA.length) return;
  const valsA = seriesA.map(p => Number(p.nav));
  const valsB = seriesB ? seriesB.map(p => Number(p.nav)) : [];
  const all = [...valsA, ...valsB];
  const min = Math.min(...all), max = Math.max(...all), rng = max - min || Math.max(max * .01, 1);
  const x = i => 75 + i * 795 / Math.max(seriesA.length - 1, 1);
  const y = v => 195 - (v - min) * 155 / rng;
  for (let i = 0; i < 4; i++) {
    const val = min + rng * i / 3;
    const yy = y(val);
    svgElem(svg, 'line', { x1: 75, x2: 870, y1: yy, y2: yy, stroke: '#e1e9ee' });
    svgElem(svg, 'text', { x: 2, y: yy + 4, fill: '#627582', 'font-size': 11 }, money(val));
  }
  if (valsB.length) {
    svgElem(svg, 'polyline', {
      points: valsB.map((v, i) => `${x(i)},${y(v)}`).join(' '),
      fill: 'none', stroke: '#a46012', 'stroke-width': 2, 'stroke-dasharray': '5 4',
    });
  }
  svgElem(svg, 'polyline', {
    points: valsA.map((v, i) => `${x(i)},${y(v)}`).join(' '),
    fill: 'none', stroke: '#176b63', 'stroke-width': 2.5,
  });
  svgElem(svg, 'text', { x: 75, y: 225, fill: '#627582', 'font-size': 11 }, seriesA[0].session);
  svgElem(svg, 'text', { x: 870, y: 225, fill: '#627582', 'font-size': 11, 'text-anchor': 'end' },
    `${seriesA.at(-1).session} (${labelA}: teal / ${labelB}: amber dashed)`);
}

function addMetric(container, label, value, sub) {
  const div = el('div');
  div.append(el('span', label), el('strong', value), el('small', sub));
  container.append(div);
}

function syncArtifactSelectors(artifacts) {
  if (!artifacts) return;
  const populate = (selectId, items, defLabel) => {
    const sel = $(selectId);
    if (!sel) return;
    const prev = sel.value;
    sel.replaceChildren();
    const defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = defLabel;
    sel.append(defOpt);
    for (const rel of items || []) {
      const opt = document.createElement('option');
      opt.value = rel;
      opt.textContent = rel;
      sel.append(opt);
    }
    if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
  };
  populate('bundle-select', artifacts.bundles, 'examples/synthetic_spy_daily.csv (synthetic)');
  populate('paper-bundle-select', artifacts.bundles, 'examples/synthetic_spy_daily.csv (synthetic)');
  populate('universe-select', artifacts.universes, 'examples/multi_asset (synthetic)');
  populate('tape-select', artifacts.tapes, 'examples/microstructure/quote_tape.csv');
}

function render(next) {
  state = next;
  const { environment, credentials, study, portfolio, history, health, jobs } = state;
  syncArtifactSelectors(state.local_artifacts);
  const todo = [!environment.ready, !credentials.present, !study.ready, !portfolio.ready].filter(Boolean).length;
  text('setup-count', todo ? `${todo} left` : 'Ready');
  tag('env-tag', environment.ready, environment.ready ? 'Ready' : 'Action needed');
  text('env-info', environment.ready ? `Python ${environment.python_version} and required scripts ready.`
    : `Missing tools (Python ${environment.python_version}, bash ${environment.bash_present ? 'yes' : 'no'}).`);
  tag('keys-tag', credentials.present, credentials.present ? 'Saved locally' : 'Missing');
  tag('study-tag', study.ready, study.ready ? study.outcome : 'Action needed');
  text('study-info', study.ready ? `Verified ${study.feed.toUpperCase()} study: SMA-${study.selected_lookback}, verdict ${study.outcome}.`
    : (study.error || 'Verify the historical evidence before live shadow runs.'));
  $('strategy-evidence').hidden = !study.ready;
  if (study.ready && study.settings) {
    text('strategy-rule', `SPY daily close vs ${study.selected_lookback}-session SMA, entered at next open up to ${percent(study.settings.target_fraction)} target weight.`);
    text('strategy-risk', `Drawdown halt: ${percent(study.settings.max_drawdown)}. Participation cap: ${percent(study.settings.participation_limit)} prior volume.`);
    const c = study.settings.costs;
    text('strategy-costs', `Modeled costs: half spread ${c.half_spread_bps} bps, slippage ${c.slippage_bps} bps, impact ${c.impact_bps} bps.`);
    $('strategy-results').replaceChildren();
    for (const s of study.cost_scenarios) {
      const tr = document.createElement('tr');
      tr.append(
        el('td', `${s.cost_multiplier}x`),
        el('td', `${percent(s.trend.total_return)} / ${percent(s.trend.maximum_drawdown)}`),
        el('td', `${percent(s.benchmark.total_return)} / ${percent(s.benchmark.maximum_drawdown)}`),
        el('td', `${s.trend.trade_count} / ${s.trend.rejection_count}`),
      );
      $('strategy-results').append(tr);
    }
  }
  tag('book-tag', portfolio.ready, portfolio.ready ? 'Ready' : (portfolio.accounting_pending ? 'Pending' : 'Missing'));
  text('book-info', portfolio.ready
    ? `Simulated balance: cash ${money(portfolio.book.cash)}, settled ${money(portfolio.book.settled_cash)}, ${portfolio.book.shares} SPY shares.`
    : portfolio.error);

  const dot = $('runner-dot');
  dot.className = 'status-dot';
  if (jobs.running || jobs.external_runner) {
    dot.classList.add('good');
    text('runner-title', jobs.running ? `${labels[jobs.action] || jobs.action} running` : 'External runner active');
    text('runner-description', 'Local lock held while running. Check Activity for logs.');
  } else if (health.status === 'failed') {
    dot.classList.add('bad');
    text('runner-title', 'Runner reported an error');
    text('runner-description', health.issues.join(' · ') || 'See Activity or run.log for details.');
  } else if (todo || history.error) {
    text('runner-title', 'Shadow runner idle — setup incomplete');
    text('runner-description', history.error || 'Complete Setup to start the automated shadow runner, or use the offline labs anytime.');
  } else {
    dot.classList.add('good');
    text('runner-title', 'Ready for daily shadow runs');
    text('runner-description', 'Study, credentials and simulated book are verified.');
  }
  text('next-decision', health.expected_session ? `Next deadline: ${health.expected_session} by ${health.expected_deadline}` : 'No session timer active.');
  text('study-metric', study.ready ? study.outcome : 'Not run');
  text('feed-metric', study.ready ? `${study.feed.toUpperCase()} · SMA-${study.selected_lookback}` : 'Historical study');

  const rows = history.rows || [];
  const latest = rows[0] || null;
  text('decision-metric', latest ? latest.action : '—');
  text('decision-date', latest ? `${latest.session} · signal ${latest.signal || 'none'}` : 'No recorded decision');
  text('nav-metric', portfolio.last_mark ? money(portfolio.last_mark.nav)
    : (portfolio.book ? money(portfolio.book.peak_nav) : '—'));
  text('nav-date', portfolio.last_mark ? `Marked ${portfolio.last_mark.session}` : 'Simulated book');
  text('heartbeat-metric', health.status || 'missing');
  text('heartbeat-date', health.issues && health.issues.length ? health.issues[0] : 'Local health check');

  const lp = $('latest-decision');
  lp.replaceChildren();
  if (latest) {
    const left = el('div', undefined, 'decision-main');
    left.append(el('span', latest.action, 'pill ' + latest.action), el('h3', latest.session));
    const right = el('div', undefined, 'decision-reason');
    right.append(el('p', latest.reason));
    const btn = el('button', 'Inspect details');
    btn.type = 'button';
    btn.addEventListener('click', () => detail(latest));
    lp.append(left, right, btn);
  } else {
    lp.append(el('p', 'No frozen shadow decisions yet. Offline research & execution labs remain available anytime.', 'empty'));
  }

  $('history-error').hidden = !history.error;
  text('history-error', history.error || '');
  text('history-count', `${history.total} decisions`);
  $('history-empty').hidden = rows.length > 0 || !!history.error;
  $('history-body').replaceChildren();
  for (const row of rows) {
    const tr = document.createElement('tr');
    const actTd = document.createElement('td');
    actTd.append(el('span', row.action, 'pill ' + row.action));
    const btnTd = document.createElement('td');
    const btn = el('button', 'Inspect', 'text-button');
    btn.type = 'button';
    btn.addEventListener('click', () => detail(row));
    btnTd.append(btn);
    tr.append(
      el('td', row.session),
      actTd,
      el('td', row.quantity ? `${row.quantity} shares` : '—'),
      el('td', row.reference_price ? money(row.reference_price) : '—'),
      el('td', money(row.nav)),
      el('td', `${row.signal || 'none'} · ${row.reason}`, 'reason'),
      btnTd,
    );
    $('history-body').append(tr);
  }

  const pErr = $('portfolio-error');
  pErr.hidden = !portfolio.error;
  text('portfolio-error', portfolio.error || '');
  $('portfolio-empty').hidden = !!portfolio.book;
  $('portfolio-content').hidden = !portfolio.book;
  if (portfolio.book) {
    const b = portfolio.book;
    text('book-cash', money(b.cash));
    text('book-settled', money(b.settled_cash));
    text('book-shares', b.shares);
    text('book-peak', money(b.peak_nav));
    const q = portfolio.settlement_queue || [];
    text('settlement-note', q.length
      ? `Pending T+1 settlements: ${q.map(item => `${money(item.amount)} due ${item.settle_date}`).join(', ')}.`
      : 'Confirm settlement only when simulated sale proceeds have settled.');
    text('halt-description', b.halted
      ? 'Manual global halt active: BUY and SELL proposals are blocked.'
      : portfolio.entry_halted ? 'Drawdown entry halt latched: BUYs blocked, SELLs remain allowed.'
      : 'Pause all BUY and SELL proposals when the simulated book needs review.');
  }
  drawChart(rows);
  const eligible = latest && latest.fill_eligible;
  $('fill-form').hidden = !eligible;
  text('fill-description', eligible
    ? `Record the ${latest.action} proposal (${latest.quantity} SPY, ${latest.session}) explicitly.`
    : portfolio.accounting_pending ? 'Pending simulated fill requires recovery below.'
    : (latest && latest.fill_error) || 'Only the latest verified BUY/SELL can be recorded.');
  if (eligible && $('fill-form').elements.decision_id.value !== latest.decision_id) {
    $('fill-form').elements.decision_id.value = latest.decision_id;
    $('fill-form').elements.price.placeholder = latest.reference_price;
    $('fill-form').elements.fees.value = (latest.detail && latest.detail.proposal && latest.detail.proposal.estimated_fees) || '0';
  }

  text('job-tag', jobs.running ? `${labels[jobs.action] || jobs.action} active` : jobs.external_runner ? 'External runner active' : 'No active job');
  $('job-list').replaceChildren();
  for (const job of [...jobs.recent].reverse()) {
    const row = el('div', undefined, 'job-row');
    row.append(el('span', labels[job.action] || job.action),
      el('small', `${job.started_at} · ${job.exit_code === null ? 'Active' : job.stopped ? 'Stopped' : job.exit_code === 0 ? 'Completed' : 'Exit ' + job.exit_code}`));
    $('job-list').append(row);
  }
  text('job-output', jobs.logs.length ? jobs.logs.join('\n') : 'No jobs have run from this app yet.');
  text('activity-dot', jobs.running ? '●' : jobs.exit_code ? '!' : '');
  text('refreshed', `Updated ${new Date(state.generated_at).toLocaleTimeString()}`);
  controls();
}

function renderSingleResearch(res) {
  $('research-results').hidden = false;
  const s1 = res.research.scenarios[0], t = s1.trend, bh = s1.buy_hold;
  const cpcv = res.cpcv, wf = res.walk_forward;
  const mm = $('research-metrics');
  mm.replaceChildren();
  addMetric(mm, '1x Trend Return / Max DD', `${percent(t.total_return)}`, `Max DD: ${percent(t.maximum_drawdown)} (BH: ${percent(bh.total_return)})`);
  addMetric(mm, 'Trades & Cash Yield', `${t.trade_count} trades`, `Yield earned: ${money(t.cash_yield_earned || 0)}`);
  addMetric(mm, 'CPCV Overfit Prob (PBO)', percent(cpcv.pbo), `${cpcv.split_count} purged/embargoed folds`);
  addMetric(mm, 'Deflated Sharpe (DSR)', `${numStr(cpcv.deflated_sharpe.dsr ?? cpcv.deflated_sharpe.deflated_sharpe_prob, 3)}`, `Best candidate SMA-${cpcv.deflated_sharpe.best_candidate_lookback}`);
  text('research-chart-title', `Single-Asset SMA-${res.params.lookback} vs Buy & Hold`);
  drawDualCurve('research-chart', t.equity_curve, bh.equity_curve, 'Trend', 'Buy&Hold');
  text('research-table-sub', `Walk-forward folds (${wf.fold_count} expanding windows)`);
  $('research-thead').replaceChildren();
  const hrow = el('tr');
  ['Fold', 'Train End', 'Test Window', 'Selected SMA', 'OOS Trend Return', 'OOS BH Return'].forEach(h => hrow.append(el('th', h)));
  $('research-thead').append(hrow);
  $('research-tbody').replaceChildren();
  for (const f of wf.folds) {
    const tr = el('tr');
    tr.append(el('td', f.fold), el('td', f.train_end), el('td', `${f.test_start} → ${f.test_end}`),
      el('td', f.selected_lookback), el('td', percent(f.oos_trend_return)), el('td', percent(f.oos_buy_hold_return)));
    $('research-tbody').append(tr);
  }
}

function renderPortfolioResearch(res) {
  $('research-results').hidden = false;
  const s1 = res.report.scenarios[0], t = s1.portfolio, bh = s1.benchmark_equal_hold;
  const mm = $('research-metrics');
  mm.replaceChildren();
  addMetric(mm, 'Trend Portfolio Return', percent(t.total_return), `Max DD: ${percent(t.maximum_drawdown)}`);
  addMetric(mm, 'Equal-Weight Benchmark', percent(bh.total_return), `Max DD: ${percent(bh.maximum_drawdown)}`);
  addMetric(mm, 'Trades & Execution Cost', `${t.trade_count} trades`, `Friction+Fees: ${money(t.modeled_execution_cost)}`);
  addMetric(mm, 'Cash Yield Earned (SHV/Cash)', money(t.cash_yield_earned), `Weighting: ${res.config.weighting}`);
  text('research-chart-title', 'Multi-Asset Portfolio vs Equal-Weight Benchmark');
  drawDualCurve('research-chart', t.equity_curve, bh.equity_curve, 'Adaptive Multi-Asset', 'Equal Buy&Hold');
  text('research-table-sub', 'Final asset allocation (shares & cash/receivables)');
  $('research-thead').replaceChildren();
  const hrow = el('tr');
  ['Bucket', 'Shares / Units', 'Status'].forEach(h => hrow.append(el('th', h)));
  $('research-thead').append(hrow);
  $('research-tbody').replaceChildren();
  for (const [sym, sh] of Object.entries(t.final.positions)) {
    const tr = el('tr');
    tr.append(el('td', sym), el('td', sh), el('td', sym === res.config.defensive_symbol ? 'Defensive T-bill sleeve' : 'Trend sleeve'));
    $('research-tbody').append(tr);
  }
  const cashRow = el('tr');
  cashRow.append(el('td', 'Settled / Unsettled Cash'), el('td', `${money(t.final.settled_cash)} / ${money(t.final.unsettled_cash)}`), el('td', `Final NAV: ${money(t.final.nav)}`));
  $('research-tbody').append(cashRow);
}

function renderEconomics(res) {
  $('economics-out').hidden = false;
  $('economics-rows').replaceChildren();
  for (const r of res.report.rows.slice(0, 24)) {
    const tr = el('tr');
    tr.append(
      el('td', r.scenario), el('td', r.quantity), el('td', r.round_trips_per_session),
      el('td', r.constraint_status), el('td', r.constant_price_funding_bound),
      el('td', r.required_mid_move_bps === null ? '—' : numStr(r.required_mid_move_bps, 2)),
      el('td', money(r.zero_move_daily_net)),
    );
    $('economics-rows').append(tr);
  }
}

function renderMicrostructure(res) {
  $('micro-out').hidden = false;
  const r = res.report;
  const mm = $('micro-metrics');
  mm.replaceChildren();
  addMetric(mm, 'Selected Candidate', r.selected_candidate || 'NONE (Rejected)', r.family_rejected ? 'No val edge > 0' : `Causal flow: ${r.flow_semantics}`);
  addMetric(mm, 'Sealed Test Mean Net', r.sealed_test ? money(r.sealed_test.test_mean_daily_net) : '—', 'Synthetic intraday tape');
  addMetric(mm, 'Entry Latency (L_entry)', `${res.params.l_entry_ms} ms`, `Feed delay: ${res.params.feed_delay_ms} ms`);
  addMetric(mm, 'Validation Mode', 'Chronological + Purged', 'T+1 settled cash enforced');
  const grid = $('heatmap-grid');
  grid.replaceChildren();
  const cells = r.latency_feed_sensitivity_12_cell || [];
  for (const cell of cells) {
    const net = Number(cell.net_pnl_before_recurring);
    const box = el('div', undefined, 'heat-cell ' + (net > 0 ? 'pos' : net < 0 ? 'neg' : ''));
    box.append(
      el('small', `Exec ${cell.exec_delay_ms}ms · Feed ${cell.feed_delay_ms}ms`),
      el('strong', money(net)),
      el('small', `${cell.round_trips} trips · ${cell.outcome_bounded ? 'bounded' : 'unbounded'}`),
    );
    grid.append(box);
  }
  if (!cells.length) grid.append(el('p', 'No positive-validation candidate survived to run 12-cell sensitivity.', 'muted'));
  $('micro-rows').replaceChildren();
  for (const c of r.candidates) {
    const tr = el('tr');
    tr.append(el('td', c.candidate_id), el('td', c.feature_set), el('td', c.horizon_seconds),
      el('td', c.train_examples), el('td', money(c.validation_mean_daily_net)));
    $('micro-rows').append(tr);
  }
}

function renderEvidence(res) {
  $('evidence-out').hidden = false;
  const r = res.report;
  const mm = $('evidence-metrics');
  mm.replaceChildren();
  addMetric(mm, 'G3 Numeric Verdict', r.numeric_assessment, r.reasons.join(', ') || 'No flags');
  addMetric(mm, 'Primary 30d Total Net', money(r.scenarios.primary.total_net_pnl), `Mean/day: ${money(r.scenarios.primary.mean_daily_net_pnl)}`);
  addMetric(mm, 'Primary Block-5 CI Low', money(r.bootstrap[0].lower_bound_daily_net_pnl), '95% paired block lower bound');
  addMetric(mm, 'Promotion Status', r.promotion_allowed ? 'ALLOWED' : 'BLOCKED', 'Synthetic diagnostic cohort');
  $('evidence-rows').replaceChildren();
  for (const [name, s] of Object.entries(r.scenarios)) {
    const tr = el('tr');
    tr.append(el('td', name), el('td', s.session_count), el('td', money(s.total_gross_pnl)),
      el('td', money(Number(s.total_variable_cost) + Number(s.total_recurring_cost))),
      el('td', money(s.total_net_pnl)), el('td', money(s.worst_day)));
    $('evidence-rows').append(tr);
  }
}

function renderExecution(res) {
  $('execution-out').hidden = false;
  const p = res.schedule.primary;
  const mm = $('execution-metrics');
  mm.replaceChildren();
  addMetric(mm, 'Expected Impact Cost', `${numStr(p.expected_cost_bps, 2)} bps`, money(p.expected_cost_dollars));
  addMetric(mm, 'IS Risk (Std Dev)', money(p.shortfall_std_dollars), `Sqrt-ADV ref: ${numStr(p.sqrt_adv_reference_bps, 2)} bps`);
  addMetric(mm, 'Slices / Shares', `${res.schedule.intervals} slices`, `${res.schedule.total_shares} shares @ ${money(res.schedule.arrival_price)}`);
  addMetric(mm, 'Control Suite Audited', `${res.controls.length} scenarios`, 'A01–A14 deterministic states');

  const svg = $('exec-chart');
  svg.replaceChildren();
  const rows = p.schedule;
  const maxRem = res.schedule.total_shares || 1;
  const bw = 740 / rows.length;
  rows.forEach((row, i) => {
    const h = (row.shares / maxRem) * 160;
    const xPos = 80 + i * bw + 4;
    svgElem(svg, 'rect', { x: xPos, y: 180 - Math.max(h, 4), width: Math.max(bw - 8, 6), height: Math.max(h, 4), fill: '#176b63', rx: 2 });
    svgElem(svg, 'text', { x: xPos + Math.max(bw - 8, 6) / 2, y: 202, fill: '#627582', 'font-size': 10, 'text-anchor': 'middle' }, row.shares);
  });
  svgElem(svg, 'text', { x: 80, y: 18, fill: '#627582', 'font-size': 11 }, 'Shares executed per slice (front-loaded with risk aversion λ)');

  $('control-audit-rows').replaceChildren();
  for (const c of res.controls) {
    const tr = el('tr');
    const st = el('td');
    st.append(el('span', c.status, 'pill ' + c.status));
    tr.append(el('td', c.scenario_id), st, el('td', c.orders),
      el('td', c.cash === null ? '—' : money(c.cash)),
      el('td', c.inventory === null ? '—' : c.inventory),
      el('td', c.reasons.join(', ') || 'None', 'reason'));
    $('control-audit-rows').append(tr);
  }
}

function renderReadiness(res) {
  $('readiness-out').hidden = false;
  const b = res.broker_capture, p = res.preflight, rec = res.shadow_reconciliation || {};
  const netLiqRow = (b.summary_rows || []).find(r => r.tag === 'NetLiquidation');
  const mm = $('readiness-metrics');
  mm.replaceChildren();
  addMetric(mm, 'Capture Status', b.status, `Readiness: ${b.trading_readiness}`);
  addMetric(mm, 'Orders Enabled', b.orders_enabled ? 'TRUE' : 'FALSE', 'Read-only transport enforced');
  addMetric(mm, 'Broker NetLiquidation', netLiqRow ? money(netLiqRow.value) : '—', 'PAPER_PRIMARY (aliased in RAM)');
  addMetric(mm, 'Host Preflight', p.status, `${p.checks.filter(c => c.passed).length}/${p.checks.length} checks passed`);

  text('reconcile-sub', rec.source ? `Compared against ${rec.source} · matched=${Boolean(rec.matched)}` : '');
  $('reconcile-rows').replaceChildren();
  if (rec.shadow && rec.broker) {
    const byCode = new Map((rec.discrepancies || []).map(d => [d.code, JSON.stringify(d)]));
    for (const [label, sVal, bVal, code] of [
      ['Cash', money(rec.shadow.cash), money(rec.broker.cash), 'CASH_MISMATCH'],
      ['Settled cash', money(rec.shadow.settled_cash), money(rec.broker.settled_cash), 'SETTLED_CASH_MISMATCH'],
      ['SPY shares', rec.shadow.shares, rec.broker.shares, 'POSITION_MISMATCH'],
    ]) {
      const tr = el('tr');
      tr.append(el('td', label), el('td', sVal), el('td', bVal), el('td', byCode.get(code) || 'Aligned'));
      $('reconcile-rows').append(tr);
    }
  }

  $('allowed-methods').replaceChildren();
  res.allowed_methods.forEach(m => $('allowed-methods').append(el('li', m)));
  $('forbidden-methods').replaceChildren();
  res.forbidden_methods.forEach(m => $('forbidden-methods').append(el('li', m)));
  $('preflight-rows').replaceChildren();
  for (const chk of p.checks) {
    const tr = el('tr');
    const st = el('td');
    st.append(el('span', chk.passed ? 'PASS' : 'BLOCKED', 'tag ' + (chk.passed ? 'good' : 'bad')));
    tr.append(el('td', chk.id), st, el('td', chk.detail, 'reason'));
    $('preflight-rows').append(tr);
  }
}

async function runWorkbench(tool, params, renderer) {
  if (sending) return;
  sending = true;
  try {
    const res = await request('/api/action', { action: 'run_workbench', tool, params });
    renderer(res);
    notice(`Completed offline ${tool.replace('_', ' ')} analysis.`, true);
  } catch (error) {
    notice(error.message);
  } finally {
    sending = false;
  }
}

async function refresh() {
  if (polling) return;
  polling = true;
  try { render(await request('/api/status')); }
  catch (error) {
    notice(error.message);
    text('refreshed', 'Disconnected');
    document.querySelectorAll('[data-action],#keys-form button,#book-form button,#fill-form button').forEach(b => { b.disabled = true; });
  } finally { polling = false; }
}

async function action(name, payload = {}) {
  if (sending) return;
  sending = true;
  controls();
  try {
    await request('/api/action', { action: name, ...payload });
    notice(name === 'record_fill' ? 'Simulated fill recorded. No order was sent.'
      : name === 'save_keys' ? 'Keys saved locally.'
      : name === 'initialize_book' ? 'Simulated book created.'
      : name === 'set_halt' ? 'Manual global halt set. Risk memory preserved.'
      : name === 'recover_accounting' ? 'Pending accounting recovered.'
      : name === 'settle_cash' ? 'Cash settlement confirmed.'
      : 'Action accepted. Follow progress in Activity.', true);
    if (['runner', 'study', 'checks', 'setup_check'].includes(name)) page('activity');
  } catch (error) { notice(error.message); }
  finally { sending = false; await refresh(); controls(); }
}

document.querySelectorAll('[data-page],[data-go]').forEach(btn =>
  btn.addEventListener('click', () => page(btn.dataset.page || btn.dataset.go)));

document.querySelectorAll('.wb-tab').forEach(tab => tab.addEventListener('click', () => {
  const chosen = tab.dataset.tool;
  document.querySelectorAll('.wb-tab').forEach(t => t.classList.toggle('selected', t.dataset.tool === chosen));
  document.querySelectorAll('.wb-panel').forEach(p => { p.hidden = p.id !== 'panel-' + chosen; });
}));

document.querySelectorAll('[data-action]').forEach(btn => btn.addEventListener('click', () => {
  const name = btn.dataset.action;
  if (name === 'study' && !confirm('Download Alpaca historical data and run the study?')) return;
  if (name === 'set_halt' && !confirm('Set a manual global halt on all BUY and SELL proposals?')) return;
  if (name === 'settle_cash' && !confirm('Confirm that simulated sale proceeds have settled?')) return;
  action(name);
}));

for (const [id, name] of [['keys-form', 'save_keys'], ['book-form', 'initialize_book'], ['fill-form', 'record_fill']]) {
  $(id).addEventListener('submit', ev => {
    ev.preventDefault();
    const data = Object.fromEntries(new FormData(ev.currentTarget));
    if (name === 'save_keys') ev.currentTarget.reset();
    if (name === 'record_fill' && !confirm('Record this full simulated fill once?')) return;
    action(name, data);
  });
}

$('single-research-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const f = new FormData(ev.currentTarget);
  const params = {
    lookback: Number(f.get('lookback')), band_bps: Number(f.get('band_bps')),
    confirm_days: Number(f.get('confirm_days')), cadence: String(f.get('cadence')),
    cash_yield_annual_bps: String(f.get('cash_yield_annual_bps')),
  };
  if (f.get('target_vol_annual')) params.target_vol_annual = String(f.get('target_vol_annual'));
  if (f.get('bundle_relpath')) params.bundle_relpath = String(f.get('bundle_relpath'));
  runWorkbench('single_research', params, renderSingleResearch);
});

$('portfolio-research-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const f = new FormData(ev.currentTarget);
  const params = {
    lookback: Number(f.get('lookback')), band_bps: Number(f.get('band_bps')),
    weighting: String(f.get('weighting')), cadence: String(f.get('cadence')),
    rebalance_band_bps: Number(f.get('rebalance_band_bps')),
    cash_yield_annual_bps: String(f.get('cash_yield_annual_bps')),
  };
  if (f.get('universe_relpath')) params.universe_relpath = String(f.get('universe_relpath'));
  runWorkbench('portfolio_research', params, renderPortfolioResearch);
});

$('economics-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const f = Object.fromEntries(new FormData(ev.currentTarget));
  runWorkbench('economics', f, renderEconomics);
});

$('micro-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const f = new FormData(ev.currentTarget);
  const params = {
    l_entry_ms: Number(f.get('l_entry_ms')), feed_delay_ms: Number(f.get('feed_delay_ms')),
    l2_penalty: String(f.get('l2_penalty')), open_sealed_test: true,
  };
  if (f.get('tape_relpath')) params.tape_relpath = String(f.get('tape_relpath'));
  runWorkbench('microstructure', params, renderMicrostructure);
});

$('run-evidence').addEventListener('click', () => runWorkbench('evidence', {}, renderEvidence));

$('execution-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const f = new FormData(ev.currentTarget);
  runWorkbench('execution', {
    total_shares: Number(f.get('total_shares')), horizon_seconds: Number(f.get('horizon_seconds')),
    intervals: Number(f.get('intervals')), risk_aversion: String(f.get('risk_aversion')),
  }, renderExecution);
});

$('paper-form').addEventListener('submit', ev => {
  ev.preventDefault();
  const f = new FormData(ev.currentTarget);
  const params = { lookback: Number(f.get('lookback')), session_count: Number(f.get('session_count')), drill_crash: true };
  if (f.get('bundle_relpath')) params.bundle_relpath = String(f.get('bundle_relpath'));
  runWorkbench('paper_rehearse', params, renderPaperRehearse);
});

function renderPaperRehearse(res) {
  $('paper-out').hidden = false;
  const r = res.report, cal = r.execution_calibration;
  const mm = $('paper-metrics');
  mm.replaceChildren();
  addMetric(mm, 'Broker Parity / Mismatches', `${r.reconciled_sessions}/${r.sessions_evaluated} matched`, `Mismatches: ${r.mismatch_count} · Orders: FALSE`);
  addMetric(mm, 'Parent Orders / Child Fills', `${r.executed_parent_orders} / ${r.executed_child_fills}`, `Crash drill reconciled: ${r.crash_restart_reconciled}`);
  addMetric(mm, 'Empirical Shortfall / η̂', cal ? `${numStr(cal.mean_implementation_shortfall_bps, 2)} bps` : '0 trades', cal ? `eta_hat=${cal.calibrated_temporary_impact_eta}` : 'No parent fills in window');
  addMetric(mm, 'Closing Book NAV', money(r.final_nav), `Settled ${money(r.final_settled_cash)} · Shares ${r.final_shares}`);
  text('paper-sub', `Source: ${res.source} · Fees $${r.total_fees_dollars} · Slippage $${r.total_slippage_dollars}`);
  $('paper-rows').replaceChildren();
  for (const row of r.session_logs) {
    const tr = el('tr');
    const recCell = el('td', row.broker_reconciled ? 'MATCHED ($0.00 drift)' : 'MISMATCH');
    const act = row.side ? `${row.decision_status} ${row.side} ${row.quantity}` : `${row.decision_status} (${row.signal})`;
    tr.append(
      el('td', row.session), el('td', act), el('td', row.ac_slices),
      el('td', row.shortfall_bps === null ? '—' : `${row.shortfall_bps}`),
      el('td', `${money(row.settled_cash)} / ${money(row.unsettled_cash)}`),
      el('td', money(row.close_nav)), recCell,
    );
    $('paper-rows').append(tr);
  }
}

$('run-readiness').addEventListener('click', () => runWorkbench('readiness', {}, renderReadiness));
$('refresh').addEventListener('click', refresh);
$('close-dialog').addEventListener('click', () => $('decision-dialog').close());
window.addEventListener('hashchange', () => page(location.hash.slice(1)));
document.addEventListener('visibilitychange', () => { if (!document.hidden && token) refresh(); });

(async () => {
  page(location.hash.slice(1));
  try {
    token = (await request('/api/session')).token;
    await refresh();
    setInterval(() => { if (!document.hidden) refresh(); }, 5000);
  } catch (error) { notice(error.message); }
})();
