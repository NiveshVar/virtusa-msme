// Desk view: while the analysis runs, tick off the plain-English steps; reload once it has finished.
(function () {
  const page = document.getElementById('deskPage');
  if (!page || page.dataset.running !== '1') return;
  const steps = [...document.querySelectorAll('.desk-steps li')];
  const tick = async () => {
    let s;
    try {
      const r = await fetch(page.dataset.stateUrl, { headers: { 'Accept': 'application/json' } });
      if (r.status === 401) { location.reload(); return; }
      s = await r.json();
    } catch (e) { setTimeout(tick, 3000); return; }
    const status = k => k === 'cam_report' ? (s.has_report ? 'done' : '') : ((s.agents[k] || {}).status || '');
    let current = false;
    steps.forEach(li => {
      const st = li.dataset.keys.split(',').map(status);
      const done = st.every(x => x === 'done'), failed = st.some(x => x === 'error');
      li.className = done ? 'done' : failed ? 'error' : (!current && st.some(x => x === 'running' || x === 'done')) ? 'running' : '';
      if (li.className === 'running') current = true;
    });
    if (!s.running && s.app.status !== 'PROCESSING') { location.reload(); return; }
    setTimeout(tick, 1500);
  };
  tick();
})();
