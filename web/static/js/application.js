// Live underwriting view: polls the state endpoint, animates the orchestrator canvas and renders each agent's findings.
(function () {
  const root = document.getElementById('appPage');
  if (!root) return;
  const STATE_URL = root.dataset.stateUrl;
  const NAMES = { orchestrator: 'AI Orchestrator', officer: 'Bank officer' };
  const MODELS = {};
  document.querySelectorAll('.acard').forEach(c => { NAMES[c.dataset.key] = c.querySelector('h4').textContent; MODELS[c.dataset.key] = c.querySelector('.model').textContent; });
  const KEYS = [...document.querySelectorAll('.acard')].map(c => c.dataset.key);
  const ST = { queued: 'Queued', running: 'Working…', done: 'Done', done_with_warnings: 'Done · warnings', insufficient_data: 'Insufficient data', error: 'Failed' };
  let S = null, tab = 'a2a', userPicked = false, timer = null;

  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const inr = (n, d = 0) => n == null || isNaN(n) ? '—' : (n < 0 ? '-' : '') + '₹' + Math.abs(Number(n)).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
  const pct = x => x == null ? '—' : (x * 100).toFixed(0) + '%';
  const time = ts => { try { return new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }); } catch (e) { return ''; } };
  const chip = (txt, cls = '') => `<span class="chip ${cls}">${esc(txt)}</span>`;
  const sevCls = s => s === 'high' ? 'bad' : s === 'medium' ? 'warn' : s === 'ok' ? 'ok' : '';
  const stCls = s => s === 'pass' ? 'ok' : s === 'warn' ? 'warn' : s === 'fail' || s === 'missing' ? 'bad' : '';
  const kv = (label, val, cls = '') => `<div><span>${esc(label)}</span><b class="${cls}">${val}</b></div>`;

  // ------------------------------------------------------------------ polling
  async function poll() {
    try {
      const r = await fetch(STATE_URL, { credentials: 'same-origin' });
      if (r.status === 401) { location.href = '/login'; return; }
      S = await r.json();
      update();
    } catch (e) { /* transient network error – try again */ }
    const busy = S && (S.running || S.app.status === 'PROCESSING');
    timer = setTimeout(poll, busy ? 1000 : 6000);
  }

  function agentStatus(k) { return (S.agents[k] && S.agents[k].status) || (S.app.run_count ? 'queued' : 'idle'); }

  function update() {
    const a = S.app;
    const chipEl = document.getElementById('statusChip');
    chipEl.textContent = S.status_label;
    chipEl.className = 'chip ' + (a.status === 'PROCESSING' ? 'info' : a.status === 'APPROVED' ? 'ok' : a.status === 'REJECTED' || a.status === 'ERROR' ? 'bad' : 'warn');

    KEYS.forEach(k => {
      const st = agentStatus(k), ag = S.agents[k] || {}, tr = (S.traces[k] || []).slice(-1)[0];
      const card = document.querySelector(`.acard[data-key="${k}"]`);
      card.querySelector('.dot').className = 'dot ' + st;
      card.querySelector('.st-text').textContent = ST[st] || 'Not started';
      if (ag.summary) card.querySelector('.sum').textContent = ag.summary;
      card.querySelector('.tr').textContent = tr ? tr.message : '';
      card.classList.toggle('sel', tab === k);
      const node = document.querySelector(`.node[data-key="${k}"]`);
      node.className = 'node' + (node.dataset.top ? ' top' : '') + ' s-' + st;
      const li = document.querySelector(`#timeline li[data-k="${k}"]`);
      li.className = st === 'running' ? 'run' : st === 'done' ? 'done' : st === 'error' ? 'bad' : st === 'done_with_warnings' || st === 'insufficient_data' ? 'warn' : '';
      li.querySelector('.tl-sum').textContent = ag.phase && st === 'running' ? ag.phase : (ag.summary || 'Queued');
    });
    const orch = S.agents.orchestrator || {};
    document.getElementById('orchNode').classList.toggle('running', orch.status === 'running');
    const oli = document.querySelector('#timeline li[data-k="orchestrator"]');
    oli.className = orch.status === 'running' ? 'run' : orch.status === 'done' ? 'done' : orch.status === 'error' ? 'bad' : '';
    oli.querySelector('span').textContent = orch.status === 'running' ? (orch.phase || 'Working') : (orch.summary || 'Plans, routes, consolidates');
    const ofl = document.querySelector('#timeline li[data-k="officer"]');
    ofl.className = a.decision ? 'done' : a.status === 'AWAITING_DECISION' ? 'run' : '';
    ofl.querySelector('.tl-sum').textContent = a.decision ? `${a.decision} by ${a.decision_by}` : a.status === 'AWAITING_DECISION' ? 'Waiting for the officer' : 'Final decision';

    if (!userPicked) {
      const running = KEYS.find(k => agentStatus(k) === 'running');
      tab = running || 'a2a';
      document.querySelectorAll('.tab').forEach(t => t.classList.toggle('on', t.dataset.tab === tab));
    }
    drawEdges();
    renderPanel();
    renderDecision();
  }

  // ------------------------------------------------------------------ orchestrator canvas
  function drawEdges() {
    const cv = document.getElementById('orchCanvas'), svg = document.getElementById('orchSvg');
    const W = cv.clientWidth, H = cv.clientHeight;
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    const msgs = S.messages, last3 = msgs.slice(-3);
    const c = { x: W * 0.5, y: H * 0.47 };
    let out = '';
    KEYS.forEach(k => {
      const n = document.querySelector(`.node[data-key="${k}"]`);
      const p = { x: parseFloat(n.style.left) / 100 * W, y: parseFloat(n.style.top) / 100 * H };
      const dx = p.x - c.x, dy = p.y - c.y, len = Math.hypot(dx, dy) || 1, ux = dx / len, uy = dy / len;
      const a = { x: c.x + ux * 58, y: c.y + uy * 58 }, b = { x: p.x - ux * 38, y: p.y - uy * 38 };
      const mx = (a.x + b.x) / 2 - uy * 16, my = (a.y + b.y) / 2 + ux * 16;
      const fwd = `M${a.x.toFixed(1)} ${a.y.toFixed(1)} Q${mx.toFixed(1)} ${my.toFixed(1)} ${b.x.toFixed(1)} ${b.y.toFixed(1)}`;
      const rev = `M${b.x.toFixed(1)} ${b.y.toFixed(1)} Q${mx.toFixed(1)} ${my.toFixed(1)} ${a.x.toFixed(1)} ${a.y.toFixed(1)}`;
      const mine = msgs.filter(m => m.sender === k || m.receiver === k);
      const lm = mine[mine.length - 1];
      const running = agentStatus(k) === 'running';
      const recent = lm && last3.includes(lm);
      const active = running || recent;
      const cls = 'edge' + (lm && lm.channel === 'response' ? ' response' : '') + (lm && lm.channel === 'evidence' ? ' evidence' : '') + (active ? ' active' : '');
      out += `<path class="${cls}" d="${fwd}"/>`;
      if (active) {
        const toAgent = !lm || lm.receiver === k || running;
        out += `<circle class="glow" r="4.5" ${lm && lm.channel === 'evidence' ? 'style="fill:#0e6f80;filter:drop-shadow(0 0 6px #6fd6e8)"' : ''}><animateMotion dur="1.4s" repeatCount="indefinite" path="${toAgent ? fwd : rev}"/></circle>`;
      }
    });
    svg.innerHTML = out;
  }
  window.addEventListener('resize', () => S && drawEdges());

  // ------------------------------------------------------------------ tabs
  document.getElementById('tabs').addEventListener('click', e => { const t = e.target.closest('.tab'); if (t) selectTab(t.dataset.tab); });
  document.querySelectorAll('.acard').forEach(c => c.addEventListener('click', () => { selectTab(c.dataset.key); document.getElementById('tabs').scrollIntoView({ behavior: 'smooth', block: 'center' }); }));
  function selectTab(k) {
    userPicked = true; tab = k;
    document.querySelectorAll('.tab').forEach(t => t.classList.toggle('on', t.dataset.tab === k));
    document.querySelectorAll('.acard').forEach(c => c.classList.toggle('sel', c.dataset.key === k));
    if (S) renderPanel();
  }

  function renderPanel() {
    const el = document.getElementById('panel');
    let html;
    if (!S.app.run_count) html = '<div class="muted">Waiting to start. Upload documents and press <b>Start AI underwriting</b>.</div>';
    else if (tab === 'a2a') html = viewA2A();
    else if (tab === 'cam') html = viewCam();
    else html = viewAgent(tab);
    if (el.dataset.sig !== html) { const y = el.scrollTop; el.innerHTML = html; el.dataset.sig = html; el.scrollTop = y; }
  }

  // ------------------------------------------------------------------ A2A
  function viewA2A() {
    const fin = (S.agents.financial_analysis || {}).output, fr = (S.agents.fraud_detection || {}).output, rk = (S.agents.risk_assessment || {}).output;
    let story = '';
    if (fin && fin.mismatch) {
      const steps = [
        ['Financial Analysis Agent detects a revenue mismatch', true],
        ['Financial agent asks the Orchestrator to route an investigation request to the Fraud Detection Agent', S.messages.some(m => m.sender === 'financial_analysis' && m.receiver === 'orchestrator' && m.channel === 'task_request')],
        ['Fraud Detection Agent examines the suspicious transactions', !!(fr && fr.available)],
        ['Fraud agent returns its findings via the Orchestrator', S.messages.some(m => m.sender === 'fraud_detection' && m.channel === 'response')],
        ['Risk Assessment Agent receives the updated evidence', S.messages.some(m => m.receiver === 'risk_assessment' && m.channel === 'evidence')],
        ['Risk agent recalculates repayment risk', !!(rk && rk.final)],
        ['Orchestrator combines the findings of all agents into the CAM', !!S.cam],
      ];
      story = `<div class="sub">Revenue-mismatch investigation</div><ul class="tl" style="margin:0 0 6px;--x:0">${steps.map(([t, d]) => `<li class="${d ? 'done' : ''}" style="color:${d ? 'inherit' : 'var(--muted2)'}"><b style="font-weight:400">${esc(t)}</b></li>`).join('')}</ul>`;
    }
    const feed = S.messages.map(m => {
      const ch = m.channel === 'task_request' ? chip('Task request') : m.channel === 'response' ? chip('Response', 'ok') : chip('Evidence', 'info');
      return `<div class="msg"><div class="n">#${m.seq}</div><div><div class="route">${ch} ${esc(NAMES[m.sender] || m.sender)} → ${esc(NAMES[m.receiver] || m.receiver)} · ${time(m.ts)}</div><div>${esc(m.subject)}</div></div></div>`;
    }).join('');
    return `<h3>Agent-to-agent communication</h3><div class="muted small">Agents never talk directly. Every request, answer and piece of evidence passes through the Orchestrator and is logged.</div>${story}<div class="sub">Message log</div><div class="feed">${feed || '<div class="muted">No messages yet.</div>'}</div>`;
  }

  // ------------------------------------------------------------------ agent views
  function viewAgent(k) {
    const ag = S.agents[k] || {}, st = agentStatus(k), o = ag.output;
    const head = `<div class="row" style="justify-content:space-between"><div><h3>${esc(NAMES[k])}</h3><div class="tiny" style="color:var(--cyan)">${esc(MODELS[k])}</div></div><div class="row"><span class="dot ${st}"></span><span class="small muted">${ST[st] || 'Not started'}${ag.phase ? ' · ' + esc(ag.phase) : ''}</span></div></div>`;
    const tr = (S.traces[k] || []);
    const log = tr.length ? `<div class="sub">Live log</div><div class="log">${tr.slice(-14).map(t => `<div>${esc(t.message)}</div>`).join('')}</div>` : '';
    let body = '';
    if (st === 'queued' || st === 'idle') body = '<div class="muted" style="margin-top:14px">Waiting for the Orchestrator to assign work.</div>';
    else if (st === 'running') body = '<div class="muted" style="margin-top:14px">Working… findings appear when this agent finishes.</div>';
    else if (st === 'error') body = `<div class="callout bad" style="margin-top:14px">${esc(ag.summary)}. The Orchestrator continued with the remaining agents and the gap is flagged in the report.</div>`;
    else if (o) body = ({ document_intelligence: vDoc, financial_analysis: vFin, fraud_detection: vFraud, risk_assessment: vRisk, compliance: vComp, loan_structuring: vLoan }[k])(o, ag);
    return head + log + body;
  }

  function vDoc(o) {
    const src = d => d.extraction === 'ai_assisted' ? chip('AI-assisted · validated', 'info') : d.extraction === 'parser' ? chip('Rule-based parser', 'ok') : chip('Not extracted', 'bad');
    const notes = d => [...((d.review && d.review.required) ? ['Needs human verification: ' + d.review.reasons.join('; ')] : []), ...(d.warnings || [])].join('; ');
    const rows = o.documents.map(d => `<tr><td>${esc(d.name)}</td><td>${esc((d.format || '').toUpperCase())}</td><td class="small">${esc(d.method || '')}</td><td>${chip(d.type_label || 'Unclassified', d.type && d.type !== 'unclassified' ? 'ok' : 'warn')}</td><td>${src(d)}</td><td class="num">${d.confidence != null ? pct(d.confidence) : '—'}</td><td class="num">${d.ocr_confidence ? d.ocr_confidence + '%' : '—'}</td><td class="small muted">${esc(notes(d)) || '—'}</td></tr>`).join('');
    const ai = o.ai_fallback || {};
    const aiLine = `<div class="small muted" style="margin-top:6px">AI fallback: ${ai.enabled ? 'enabled (' + esc(ai.model) + ') – used only when the rule-based parsers fail; identifiers are masked before sending and every value is re-checked against the document.' : 'off – documents the parsers cannot read go to human verification.'}</div>`;
    const review = (o.needs_review || []).length ? `<div class="callout bad" style="margin-top:14px"><b>Human verification required (${o.needs_review.length})</b> – these documents were not used by the agents:<br>${o.needs_review.map(r => '• ' + esc(r.name) + ': ' + esc(r.reasons.join('; '))).join('<br>')}</div>` : '';
    const c = o.consolidated, b = c.bank || {}, g = c.gst || {}, i = c.itr || {}, k = c.kyc || {};
    const yes = (v, a = 'valid', b2 = 'check failed') => v ? chip(a, 'ok') : chip(b2, 'bad');
    let cards = '';
    if (b.available) cards += `<div class="sub">Bank statement</div><div class="kv">${kv('Account holder', esc(b.account_holder || '—'))}${kv('Bank / IFSC', esc((b.bank_name || '—') + ' · ' + (b.ifsc || '—')))}${kv('Account', esc(b.account_no_masked || '—'))}${kv('Period', esc((b.period_start || '—') + ' → ' + (b.period_end || '—')))}${kv('Transactions extracted', b.transaction_count)}${kv('Opening → closing balance', inr(b.opening_balance) + ' → ' + inr(b.closing_balance))}${kv('Running-balance integrity', b.integrity && b.integrity.ok ? `<span class="ok">Verified · ${b.integrity.checked} rows</span>` : `<span class="bad">${(b.integrity.mismatches || []).length} break(s)</span>`)}</div>`;
    if (g.available) cards += `<div class="sub">GST return</div><div class="kv">${kv('GSTIN', esc(g.gstin || '—') + ' ' + (g.gstin ? yes(g.gstin_valid, 'checksum valid') : ''))}${kv('Legal / trade name', esc((g.legal_name || '—') + ' / ' + (g.trade_name || '—')))}${kv('Months covered', g.months_covered)}${kv('Turnover in period', inr(g.annual_turnover))}</div>`;
    if (i.available) cards += `<div class="sub">Income-tax return</div><div class="kv">${kv('PAN', esc(i.pan || '—'))}${kv('Assessment year', esc(i.assessment_year || '—'))}${kv('Turnover', inr(i.turnover))}${kv('Net profit', inr(i.net_profit))}${kv('Total income', inr(i.total_income))}</div>`;
    if (k.available) cards += `<div class="sub">KYC</div><div class="kv">${kv('Name', esc(k.name || '—'))}${kv('Date of birth', esc(k.dob || '—'))}${kv('PAN', esc(k.pan || '—') + ' ' + (k.pan ? yes(k.pan_valid, 'format valid', 'invalid') : ''))}${kv('Aadhaar', esc(k.aadhaar_masked || '—') + ' ' + (k.aadhaar_masked ? yes(k.aadhaar_valid, 'checksum valid') : ''))}</div>`;
    const missing = (o.missing_types || []).length ? `<div class="callout" style="margin-top:14px">Not found among the uploads: ${o.missing_types.map(esc).join(', ')}.</div>` : '';
    const sample = (b.sample_transactions || []).length ? `<div class="sub">Document → data: first extracted transactions</div><div class="table-wrap"><table class="t"><thead><tr><th>ID</th><th>Date</th><th>Narration</th><th>Direction</th><th class="num">Amount</th><th class="num">Balance</th></tr></thead><tbody>${b.sample_transactions.map(t => `<tr><td class="mono small">${t.id}</td><td>${t.date}</td><td>${esc(t.description)}</td><td>${chip(t.direction, t.direction === 'credit' ? 'ok' : '')}</td><td class="num">${inr(t.amount, 2)}</td><td class="num">${inr(t.balance, 2)}</td></tr>`).join('')}</tbody></table></div>` : '';
    return `${review}<div class="sub">Documents read</div><div class="table-wrap"><table class="t"><thead><tr><th>File</th><th>Format</th><th>Read by</th><th>Classified as</th><th>Extraction</th><th class="num">Conf.</th><th class="num">OCR</th><th>Notes</th></tr></thead><tbody>${rows}</tbody></table></div>${aiLine}${missing}${cards}${sample}`;
  }

  function monthChart(series, declared) {
    const W = 720, H = 250, L = 56, R = 12, T = 14, B = 34, n = series.length;
    const max = Math.max(declared, ...series.map(s => s.gross_credits), 1) * 1.1, bw = (W - L - R) / n;
    const y = v => T + (H - T - B) * (1 - v / max);
    let g = '';
    for (let i = 0; i <= 4; i++) { const v = max * i / 4; g += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(255,255,255,.08)"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end">${v >= 1e5 ? (v / 1e5).toFixed(1) + 'L' : Math.round(v / 1e3) + 'k'}</text>`; }
    series.forEach((s, i) => {
      const x = L + i * bw + bw * .16, w = bw * .34;
      g += `<rect x="${x}" y="${y(s.gross_credits)}" width="${w}" height="${H - B - y(s.gross_credits)}" rx="3" fill="rgba(255,255,255,.55)"/>`;
      g += `<rect x="${x + w + 3}" y="${y(s.recurring_credits)}" width="${w}" height="${H - B - y(s.recurring_credits)}" rx="3" fill="#6fd6e8"/>`;
      g += `<text x="${L + i * bw + bw / 2}" y="${H - 12}" text-anchor="middle">${s.month.slice(2)}</text>`;
    });
    g += `<line x1="${L}" x2="${W - R}" y1="${y(declared)}" y2="${y(declared)}" stroke="#f0b35a" stroke-dasharray="6 5" stroke-width="1.6"/><text x="${W - R}" y="${y(declared) - 6}" text-anchor="end" style="fill:#f0b35a">declared ${inr(declared)}</text>`;
    return `<svg class="chart" viewBox="0 0 ${W} ${H}">${g}</svg><div class="row small muted" style="gap:18px"><span><i style="display:inline-block;width:10px;height:10px;background:rgba(255,255,255,.55);border-radius:2px"></i> Gross business credits</span><span><i style="display:inline-block;width:10px;height:10px;background:#6fd6e8;border-radius:2px"></i> Recurring credits (unusually large credits set aside)</span><span style="color:#f0b35a">- - Declared revenue</span></div>`;
  }

  function vFin(o) {
    if (!o.available) return `<div class="callout bad" style="margin-top:14px">${o.findings.map(f => esc(f.text)).join(' ')}</div>`;
    const v = o.variance;
    const cls = v.declared_vs_bank != null && v.declared_vs_bank > .2 ? 'bad' : 'ok';
    const exp = Object.entries(o.expenses).map(([k, x]) => `<tr><td>${esc(k.replace(/_/g, ' '))}</td><td class="num">${inr(x)}</td></tr>`).join('');
    return `<div class="kv">${kv('Declared revenue / month', inr(o.declared_monthly))}${kv('Bank recurring credits / month', inr(o.bank.recurring_credits_monthly), cls)}${kv('Bank gross business credits / month', inr(o.bank.gross_business_credits_monthly))}${kv('GST turnover / month', inr(o.gst.monthly_turnover))}${kv('Declared vs bank gap', pct(v.declared_vs_bank), cls)}${kv('GST vs bank gap', pct(v.gst_vs_bank))}${kv('Operating outflow / month', inr(o.operating_outflow_monthly))}${kv('EMI-like debits / month', inr(o.emi_detected_monthly))}${kv('Average / minimum balance', inr(o.avg_balance) + ' / ' + inr(o.min_balance))}${kv('Returned instruments', o.bounces)}${kv('Revenue volatility (CV)', o.revenue_cv)}</div>
      <div class="sub">Monthly credits vs declared revenue</div>${monthChart(o.monthly, o.declared_monthly)}
      <div class="sub">Findings</div>${o.findings.map(f => `<div class="finding">${chip(f.severity, sevCls(f.severity))}<span>${esc(f.text)}</span></div>`).join('')}
      ${emiTable(o.emi_check)}
      <div class="sub">Average monthly expenses by category</div><div class="table-wrap"><table class="t"><tbody>${exp}</tbody></table></div>`;
  }

  function emiTable(ec) {
    if (!ec) return '';
    const label = {match: ['Matches the form', 'ok'], undeclared: ['Undeclared EMI found', 'bad'], not_found: ['Declared EMI not seen', 'warn'],
                   partial: ['Only part of declared EMI seen', 'warn'], none: ['No existing loans', 'ok']}[ec.status] || [ec.status, ''];
    const rows = ec.obligations.map(e => `<tr><td>${esc(e.lender)}</td><td class="num">${inr(e.monthly_amount)}</td><td>${e.months_paid} of ${e.months_in_statement}</td><td>${e.regular ? chip('regular', 'ok') : chip(e.running ? 'irregular' : 'one-off', 'warn')}${e.missed_months.length ? ' missed ' + esc(e.missed_months.join(', ')) : ''}</td></tr>`).join('');
    return `<div class="sub">Existing EMIs: form vs bank statement ${chip(label[0], label[1])}</div>
      <div class="kv">${kv('Declared on form / month', inr(ec.declared))}${kv('Seen in statement / month', inr(ec.detected_monthly), label[1])}</div>
      ${rows ? `<div class="table-wrap"><table class="t"><thead><tr><th>Lender</th><th>EMI / month</th><th>Months paid</th><th>Pattern</th></tr></thead><tbody>${rows}</tbody></table></div>` : ''}`;
  }

  function scatter(monitor) {
    if (!monitor.length) return '';
    const W = 720, H = 230, L = 52, R = 12, T = 12, B = 28;
    const ds = monitor.map(m => +new Date(m.date)), x0 = Math.min(...ds), x1 = Math.max(...ds) || x0 + 1;
    const lv = monitor.map(m => Math.log10(Math.max(m.amount, 1))), y0 = Math.min(...lv) - .1, y1 = Math.max(...lv) + .1;
    const X = d => L + (d - x0) / ((x1 - x0) || 1) * (W - L - R), Y = v => T + (H - T - B) * (1 - (v - y0) / (y1 - y0));
    let g = '';
    for (let p = Math.ceil(y0); p <= y1; p++) g += `<line x1="${L}" x2="${W - R}" y1="${Y(p)}" y2="${Y(p)}" stroke="rgba(255,255,255,.08)"/><text x="${L - 8}" y="${Y(p) + 4}" text-anchor="end">₹${p >= 5 ? (Math.pow(10, p) / 1e5) + 'L' : Math.pow(10, p).toLocaleString('en-IN')}</text>`;
    monitor.filter(m => m.flag === 'normal').forEach(m => g += `<circle cx="${X(+new Date(m.date))}" cy="${Y(Math.log10(Math.max(m.amount, 1)))}" r="3" fill="${m.direction === 'credit' ? 'rgba(255,255,255,.55)' : 'rgba(255,255,255,.22)'}"/>`);
    monitor.filter(m => m.flag !== 'normal').forEach(m => { const cx = X(+new Date(m.date)), cy = Y(Math.log10(Math.max(m.amount, 1))), c = m.flag === 'high' ? '#ff7070' : '#f0b35a'; g += `<circle cx="${cx}" cy="${cy}" r="11" fill="none" stroke="${c}" stroke-width="1.5"/><circle cx="${cx}" cy="${cy}" r="5.5" fill="${c}"/>`; });
    const months = new Set(); monitor.forEach(m => months.add(m.date.slice(0, 7)));
    [...months].forEach(mo => g += `<text x="${X(+new Date(mo + '-15'))}" y="${H - 8}" text-anchor="middle">${mo.slice(2)}</text>`);
    return `<svg class="chart" viewBox="0 0 ${W} ${H}">${g}</svg><div class="row small muted" style="gap:18px"><span style="color:#fff">● credit</span><span>● debit</span><span style="color:#ff7070">● high flag</span><span style="color:#f0b35a">● medium flag</span><span>(vertical axis: amount, log scale)</span></div>`;
  }

  function vFraud(o) {
    if (!o.available) return '<div class="callout" style="margin-top:14px">No transactions were available to screen.</div>';
    const c = o.counts, m = o.model;
    const gap = o.gap_analysis ? `<div class="callout info" style="margin-top:14px"><b>Investigation request from Financial Analysis Agent.</b> ${esc(o.gap_analysis.statement)}</div>` : '';
    const rows = o.flagged.map(f => `<tr><td class="mono small">${f.txn_id}</td><td>${f.date}</td><td>${chip(f.direction, f.direction === 'credit' ? 'ok' : '')}</td><td class="num">${inr(f.amount)}</td><td>${chip(f.severity, sevCls(f.severity))}</td><td class="num">${f.anomaly_score.toFixed(2)}</td><td class="small">${f.reasons.map(r => '• ' + esc(r)).join('<br>')}</td></tr>`).join('');
    return `${gap}<div class="kv">${kv('Mode', o.mode === 'targeted_investigation' ? 'Targeted investigation' : 'Routine screening')}${kv('Model', 'IsolationForest · ' + m.n_estimators + ' trees' + (m.trained ? '' : ' (not trained – too few rows)'))}${kv('Transactions screened', c.total)}${kv('Flagged for investigation', c.flagged + ' (' + c.high + ' high · ' + c.medium + ' medium)', c.high ? 'bad' : c.medium ? 'warn' : 'ok')}${kv('Credits under review', inr(o.amount_under_review), o.amount_under_review ? 'warn' : '')}</div>
      <div class="sub">Transaction monitor</div>${scatter(o.monitor)}
      <div class="sub">Flagged transactions</div>${rows ? `<div class="table-wrap"><table class="t"><thead><tr><th>Txn</th><th>Date</th><th>Type</th><th class="num">Amount</th><th>Severity</th><th class="num">IF score</th><th>Why flagged</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="muted">Nothing abnormal found.</div>'}
      ${(o.notes || []).map(n => `<div class="callout" style="margin-top:12px">${esc(n)}</div>`).join('')}
      <p class="small muted" style="margin-top:14px">${esc(o.disclaimer)}</p>`;
  }

  function vRisk(o) {
    if (!o.available) return '<div class="callout" style="margin-top:14px">Risk could not be assessed without verified financial data.</div>';
    const p = o.preliminary, f = o.final, cur = f || o.current;
    const cat = c => chip(c.risk_category + ' risk · ' + c.risk_score + '/100', c.risk_category === 'Low' ? 'ok' : c.risk_category === 'Medium' ? 'warn' : 'bad');
    const box = (title, c) => `<div class="dscr-box"><div class="tiny muted" style="letter-spacing:.1em;text-transform:uppercase">${title}</div><div style="margin:10px 0"><b class="${c.dscr >= 1.25 ? 'ok' : 'bad'}" style="color:var(${c.dscr >= 1.25 ? '--green' : '--red'})">${c.dscr.toFixed(2)}×</b> <span class="muted small">DSCR</span></div>${cat(c)}<div class="small muted" style="margin-top:10px">${esc(c.basis)}</div></div>`;
    const row = (lbl, a, b) => `<tr><td>${lbl}</td><td class="num">${a}</td><td class="num">${b}</td></tr>`;
    const comps = cur.components.map(c => `<tr><td>${esc(c.factor)}</td><td style="width:180px"><div class="bar ${c.points >= c.max * .6 ? 'red' : c.points ? 'amber' : 'green'}"><i style="width:${c.max ? Math.max(c.points / c.max * 100, c.points ? 6 : 0) : 0}%"></i></div></td><td class="num">${c.points}/${c.max}</td><td class="small muted">${esc(c.reason)}</td></tr>`).join('');
    return `<div class="dscr-pair">${box('Preliminary · before fraud evidence', p)}${f ? box('Recalculated · after evidence', f) : '<div class="dscr-box muted">Waiting for evidence from the Orchestrator…</div>'}</div>
      <div class="sub">DSCR calculation</div><div class="table-wrap"><table class="t"><thead><tr><th>Per month</th><th class="num">Preliminary</th><th class="num">${f ? 'Recalculated' : 'Current'}</th></tr></thead><tbody>
      ${row('Verified revenue', inr(p.verified_revenue_monthly), inr(cur.verified_revenue_monthly))}${row('− Operating outflow', inr(p.operating_outflow_monthly), inr(cur.operating_outflow_monthly))}${row('= Net operating income', inr(p.noi_monthly), inr(cur.noi_monthly))}
      ${row('Existing EMI + proposed EMI @ ' + cur.indicative_rate + '%', inr(p.debt_service_monthly), inr(cur.debt_service_monthly))}${row('<b>DSCR = NOI ÷ debt service</b>', '<b>' + p.dscr.toFixed(2) + '×</b>', '<b>' + cur.dscr.toFixed(2) + '×</b>')}${row('Stress test (revenue −20%)', p.dscr_stressed.toFixed(2) + '×', cur.dscr_stressed.toFixed(2) + '×')}${row('Maximum affordable EMI at policy DSCR', inr(p.max_affordable_emi), inr(cur.max_affordable_emi))}</tbody></table></div>
      <div class="sub">Risk scorecard (points = risk)</div><div class="table-wrap"><table class="t"><tbody>${comps}</tbody></table></div>`;
  }

  function vComp(o) {
    const c = o.counts, st = o.status;
    const groups = {}; o.checklist.forEach(x => (groups[x.group] = groups[x.group] || []).push(x));
    const tbl = Object.entries(groups).map(([g, items]) => `<tr><td colspan="3" class="sub" style="padding-top:16px">${esc(g)}</td></tr>` + items.map(x => `<tr><td>${esc(x.item)}</td><td>${chip(x.status.toUpperCase(), stCls(x.status))}</td><td class="small muted">${esc(x.detail)}</td></tr>`).join('')).join('');
    return `<div class="row" style="margin:14px 0">${chip(st, st === 'COMPLIANT' ? 'ok' : st === 'CONDITIONAL' ? 'warn' : 'bad')}<span class="muted small">${c.pass} pass · ${c.warn} warn · ${c.fail} fail · ${c.missing} missing</span></div>
      ${o.missing.length ? `<div class="callout bad">Missing: ${o.missing.map(esc).join(', ')}</div>` : ''}${o.inconsistencies.length ? `<div class="callout" style="margin-top:10px"><b>Inconsistencies</b><br>${o.inconsistencies.map(i => '• ' + esc(i)).join('<br>')}</div>` : ''}
      <div class="table-wrap" style="margin-top:8px"><table class="t"><tbody>${tbl}</tbody></table></div>`;
  }

  function vLoan(o) {
    if (!o.available) return `<div class="row" style="margin:14px 0">${chip('AI recommendation: ' + o.recommendation_label, o.hard_stop ? 'bad' : 'warn')}</div>
      <div class="callout ${o.hard_stop ? 'bad' : ''}">${(o.rationale || []).map(esc).join(' ')}</div>
      ${(o.conditions || []).length ? `<div class="sub">Conditions / open items for the officer</div>${o.conditions.map(r => `<div class="finding"><span>• ${esc(r)}</span></div>`).join('')}` : ''}`;
    const cls = o.recommendation === 'APPROVE' ? 'ok' : o.recommendation === 'REFER_TO_OFFICER' ? 'bad' : 'warn';
    return `<div class="row" style="margin:14px 0">${chip('AI recommendation: ' + o.recommendation_label, cls)}</div>
      <div class="kv">${kv('Requested', inr(o.requested_amount))}${kv('Suggested amount', inr(o.suggested_amount), o.suggested_amount < o.requested_amount ? 'warn' : 'ok')}${kv('Interest-rate range', o.rate_min + '% – ' + o.rate_max + '% p.a.')}${kv('Repayment period', o.tenure_months + ' months')}${kv('EMI estimate', inr(o.emi_min) + ' – ' + inr(o.emi_max))}${kv('DSCR at suggested EMI', o.dscr_at_suggested ? o.dscr_at_suggested.toFixed(2) + '×' : '—')}</div>
      <div class="sub">Why</div>${o.rationale.map(r => `<div class="finding"><span>• ${esc(r)}</span></div>`).join('')}
      ${o.conditions.length ? `<div class="sub">Conditions / open items for the officer</div>${o.conditions.map(r => `<div class="finding"><span>• ${esc(r)}</span></div>`).join('')}` : ''}
      <div class="sub">Tenure alternatives (maximum supportable amount)</div><div class="table-wrap"><table class="t"><thead><tr><th>Tenure</th><th class="num">Max amount</th><th class="num">EMI @ mid rate</th></tr></thead><tbody>${o.tenure_options.map(t => `<tr><td>${t.tenure_months} months</td><td class="num">${inr(t.max_amount)}</td><td class="num">${inr(t.emi_at_mid_rate)}</td></tr>`).join('')}</tbody></table></div>`;
  }

  function viewCam() {
    const cam = S.cam;
    if (!cam) return '<h3>CAM report</h3><div class="muted" style="margin-top:10px">The Credit Appraisal Memorandum is generated once all agents have reported.</div>';
    const secs = ['AI recommendation', 'Applicant details', 'Business details', 'Financial analysis', 'Fraud investigation findings', 'Risk assessment and DSCR', 'Compliance status', 'Suggested loan structure', 'Document provenance and verification', 'Evidence references', 'Officer decision block'];
    return `<h3>Credit Appraisal Memorandum · ${esc(cam.reference)}</h3><div class="muted small">Generated ${esc(cam.generated_at)} · prepared for ${esc(cam.prepared_for)}</div>
      <div class="kv" style="margin-top:16px">${secs.map((s, i) => kv('Section ' + (i + 1), esc(s))).join('')}</div>
      <div class="row"><a class="btn btn-light btn-sm" target="_blank" href="${root.dataset.reportUrl}">Open PDF</a><a class="btn btn-outline btn-sm" href="${root.dataset.reportUrl}?dl=1">Download</a></div>
      <div class="sub">Evidence references (${cam.evidence.length})</div><div class="table-wrap"><table class="t"><tbody>${cam.evidence.slice(0, 40).map(e => `<tr><td class="mono small">${esc(e.ref)}</td><td class="small">${esc(e.doc)}</td><td class="small muted">${esc(e.note)}</td></tr>`).join('')}</tbody></table></div>`;
  }

  // ------------------------------------------------------------------ human decision
  function renderDecision() {
    const a = S.app, box = document.getElementById('decisionBox'), done = document.getElementById('decidedBox');
    const awaiting = a.status === 'AWAITING_DECISION';
    box.classList.toggle('hidden', !awaiting);
    const loan = (S.agents.loan_structuring || {}).output, risk = (S.agents.risk_assessment || {}).output;
    const approveBtn = document.getElementById('btnApprove');
    if (awaiting && loan) {
      const f = risk && (risk.final || risk.current);
      const stop = loan.recommendation === 'IDENTITY_MISMATCH';
      document.getElementById('recBox').innerHTML = `<div class="callout ${loan.recommendation === 'APPROVE' ? 'info' : stop ? 'bad' : ''}"><b>AI recommendation: ${esc(loan.recommendation_label)}</b>` +
        (stop ? '<br>Hard stop: approval is disabled. Reject the case, or request the applicant\'s own documents and re-run.'
              : (f ? `<br>DSCR ${f.dscr.toFixed(2)}× · ${esc(f.risk_category)} risk (${f.risk_score}/100)` : '')) +
        (loan.available ? `<br>Indicative: ${inr(loan.suggested_amount)} @ ${loan.rate_min}–${loan.rate_max}% · ${loan.tenure_months} months · EMI ≈ ${inr(loan.emi_mid)}` : '') +
        ((loan.conditions || []).length ? `<br>${loan.conditions.map(c => '• ' + esc(c)).join('<br>')}` : '') + '</div>';
      if (approveBtn) approveBtn.classList.toggle('hidden', stop);
    }
    const em = document.getElementById('emailBox');
    if (em) em.innerHTML = a.email_status === 'sent' ? `<span style="color:var(--green)">✓ Report e-mailed to ${esc(a.officer_email)}.</span> ${esc(a.email_detail)}` : a.email_status === 'queued_outbox' ? `<span style="color:var(--amber)">E-mail not sent – SMTP not configured.</span> ${esc(a.email_detail)}` : a.email_status === 'failed' ? `<span style="color:var(--red)">E-mail failed.</span> ${esc(a.email_detail)}` : '';
    if (a.decision) {
      done.classList.remove('hidden');
      done.innerHTML = `<div class="row" style="gap:14px"><div class="icon-box"><svg class="ico" viewBox="0 0 24 24"><rect x="5" y="5" width="14" height="14" rx="3"/><path d="M9 12l2 2 4-4"/></svg></div><div><div class="eyebrow" style="margin-bottom:6px">Final decision by human officer</div><h3 class="h3" style="font-size:26px">${esc(a.decision)}</h3></div></div>
        <p class="muted" style="margin:12px 0 0">By ${esc(a.decision_by)} · ${esc(new Date(a.decision_at).toLocaleString())}${a.ai_recommendation ? ' · AI had recommended: ' + esc(a.ai_recommendation.replace(/_/g, ' ').toLowerCase()) : ''}</p>${a.decision_remarks ? `<p style="margin:10px 0 0">“${esc(a.decision_remarks)}”</p>` : ''}`;
    } else done.classList.add('hidden');
  }

  poll();
})();
