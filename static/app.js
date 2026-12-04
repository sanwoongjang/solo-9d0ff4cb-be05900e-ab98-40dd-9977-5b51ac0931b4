/* 交换机相机帧提前转发演练台 —— 前端逻辑（原生 JS，无外部依赖） */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PORT_COLORS = { A: '#2563eb', B: '#0d9488' };
const FC_COLORS = {
  pause: '#dc2626',
  resume: '#16a34a',
  wait: '#d97706',
  planned: '#b45309',
  revoked: '#94a3b8',
  high: '#dc2626',
  low: '#16a34a',
};
const STATUS_META = {
  delivered:              { label: '好帧送达',                bar: '#16a34a', text: '#15803d' },
  bad_receiver_drop:      { label: '坏帧已发完·接收端丢弃',  bar: '#dc2626', text: '#b91c1c' },
  bad_pre_drop:           { label: '坏帧收齐即弃·未开传',   bar: '#f59e0b', text: '#b45309' },
  full_new:               { label: '槽满·丢弃新帧',          bar: '#94a3b8', text: '#475569' },
  evicted:                { label: '槽满·被抢占丢弃',        bar: '#ea580c', text: '#c2410c' },
};

const DEFAULT_FC = {
  enabled: false,
  high: '4',
  low: '1',
  delay: '0.05',
  recovery: 'simul',
  stagger: '0.05',
};

const state = {
  rates: { a: '100', b: '100', e: '100' },
  slots: '4',
  policy: 'drop_new',
  fc: { ...DEFAULT_FC },
  frames: { A: [], B: [] },
  uid: 1,
};

let lastResult = null;
let activeMode = 'cut';
let initialRunDone = false;
let runSeq = 0;

/* ---------------- 工具 ---------------- */

function escapeHtml(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function fmtMs(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—';
  const n = Number(v);
  const d = Math.abs(n) >= 1 ? 3 : Math.abs(n) >= 0.01 ? 4 : 6;
  return String(parseFloat(n.toFixed(d)));
}

function niceTicks(max, count = 8) {
  if (!(max > 0)) return { ticks: [0], step: 1 };
  const raw = max / count;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const norm = raw / mag;
  let step;
  if (norm < 1.5) step = 1 * mag;
  else if (norm < 3) step = 2 * mag;
  else if (norm < 7) step = 5 * mag;
  else step = 10 * mag;
  const ticks = [];
  for (let v = 0; v <= max + step * 0.25; v += step) {
    ticks.push(Math.round(v * 1e9) / 1e9);
  }
  return { ticks, step };
}

function orderedFrames(res) {
  return [...res.frames].sort((a, b) => a.port_index - b.port_index || a.row - b.row);
}

function sharedTimeMax(data) {
  const vals = [0];
  for (const mode of ['saf', 'cut']) {
    for (const f of data.results[mode].frames) {
      for (const k of ['t0_ms', 'hdr_end_ms', 'rx_end_ms', 'tx_start_ms', 'tx_end_ms', 'drop_time_ms']) {
        if (f[k] !== null && f[k] !== undefined) vals.push(Number(f[k]));
      }
    }
  }
  return Math.max(...vals) * 1.06 || 1;
}

/* ---------------- 帧表 ---------------- */

function rowHTML(port, row, idx) {
  const crcCls = row.crc ? 'ok' : 'bad';
  return `
    <tr data-idx="${idx}">
      <td class="col-idx">${idx + 1}</td>
      <td><input type="text" inputmode="decimal" data-field="t" value="${escapeHtml(row.t)}" placeholder="0.000" aria-label="${port} 口第 ${idx + 1} 帧到达时刻 ms"></td>
      <td><input type="number" min="14" step="1" data-field="len" value="${escapeHtml(row.len)}" aria-label="${port} 口第 ${idx + 1} 帧长度字节"></td>
      <td>
        <select class="crc-select ${crcCls}" data-field="crc" aria-label="${port} 口第 ${idx + 1} 帧 CRC">
          <option value="true"${row.crc ? ' selected' : ''}>✓ 正确</option>
          <option value="false"${!row.crc ? ' selected' : ''}>✗ 错误</option>
        </select>
      </td>
      <td class="col-op"><button class="del-btn" data-del="${port}" data-idx="${idx}" title="删除该帧" aria-label="删除 ${port} 口第 ${idx + 1} 帧">✕</button></td>
    </tr>`;
}

function renderTables(onlyPort) {
  for (const p of ['A', 'B']) {
    if (onlyPort && onlyPort !== p) continue;
    const tbody = $(`#tbody-${p}`);
    const rows = state.frames[p];
    if (!rows.length) {
      tbody.innerHTML = `<tr class="empty-row"><td colspan="5">暂无帧，点击下方「＋ 添加 ${p} 帧」</td></tr>`;
    } else {
      tbody.innerHTML = rows.map((r, i) => rowHTML(p, r, i)).join('');
    }
    $(`#count-${p}`).textContent = `${rows.length} 帧`;
  }
}

function syncParamInputs() {
  $('#rate-a').value = state.rates.a;
  $('#rate-b').value = state.rates.b;
  $('#rate-e').value = state.rates.e;
  $('#slots').value = state.slots;
  const radio = document.querySelector(`input[name="policy"][value="${state.policy}"]`);
  if (radio) radio.checked = true;
  syncFcControls();
}

function syncFcControls() {
  const fc = state.fc;
  const enabledBox = $('#fc-enabled');
  if (enabledBox) enabledBox.checked = !!fc.enabled;
  const fields = $('#fc-fields');
  if (fields) fields.disabled = !fc.enabled;
  const setVal = (id, v) => { const el = $(`#${id}`); if (el) el.value = v; };
  setVal('fc-high', fc.high);
  setVal('fc-low', fc.low);
  setVal('fc-delay', fc.delay);
  setVal('fc-stagger', fc.stagger);
  const recRadio = document.querySelector(`input[name="fc-recovery"][value="${fc.recovery}"]`);
  if (recRadio) recRadio.checked = true;
  const staggerInput = $('#fc-stagger');
  if (staggerInput) staggerInput.disabled = !fc.enabled || fc.recovery !== 'stagger';
  const staggerField = $('#fc-stagger-field');
  if (staggerField) staggerField.classList.toggle('is-disabled', !fc.enabled || fc.recovery !== 'stagger');
}

function loadSample(sample) {
  state.rates = {
    a: String(sample.rates.a ?? '100'),
    b: String(sample.rates.b ?? '100'),
    e: String(sample.rates.e ?? '100'),
  };
  state.slots = String(sample.slots ?? 4);
  state.policy = sample.policy || 'drop_new';
  const f = sample.flow_control || null;
  state.fc = {
    ...DEFAULT_FC,
    enabled: !!(f && f.enabled),
    high: String(f?.high_water ?? f?.high ?? DEFAULT_FC.high),
    low: String(f?.low_water ?? f?.low ?? DEFAULT_FC.low),
    delay: String(f?.prop_delay_ms ?? f?.prop_delay ?? DEFAULT_FC.delay),
    recovery: f?.recovery || DEFAULT_FC.recovery,
    stagger: String(f?.stagger_ms ?? f?.stagger ?? f?.prop_delay_ms ?? DEFAULT_FC.stagger),
  };
  state.frames = { A: [], B: [] };
  for (const f of sample.frames || []) {
    const p = f.port === 'B' || f.port === 1 ? 'B' : 'A';
    state.frames[p].push({
      id: ++state.uid,
      t: String(f.t_ms ?? f.t ?? ''),
      len: String(f.length ?? 1500),
      crc: f.crc ?? f.crc_ok ?? true,
    });
  }
  syncParamInputs();
  renderTables();
}

function readFcFromForm() {
  state.fc.enabled = $('#fc-enabled').checked;
  state.fc.high = $('#fc-high').value.trim();
  state.fc.low = $('#fc-low').value.trim();
  state.fc.delay = $('#fc-delay').value.trim();
  state.fc.stagger = $('#fc-stagger').value.trim();
  const rec = document.querySelector('input[name="fc-recovery"]:checked');
  state.fc.recovery = rec ? rec.value : 'simul';
}

function collectPayload() {
  state.rates.a = $('#rate-a').value.trim();
  state.rates.b = $('#rate-b').value.trim();
  state.rates.e = $('#rate-e').value.trim();
  state.slots = $('#slots').value.trim();
  const policyRadio = document.querySelector('input[name="policy"]:checked');
  state.policy = policyRadio ? policyRadio.value : 'drop_new';
  readFcFromForm();

  const frames = [];
  for (const p of ['A', 'B']) {
    state.frames[p].forEach((r) => {
      frames.push({
        port: p,
        t_ms: r.t,
        length: r.len === '' ? null : Number(r.len),
        crc: r.crc,
      });
    });
  }
  return {
    rates: { a: state.rates.a, b: state.rates.b, e: state.rates.e },
    slots: state.slots === '' ? null : Number(state.slots),
    policy: state.policy,
    flow_control: {
      enabled: state.fc.enabled,
      high_water: state.fc.high === '' ? null : Number(state.fc.high),
      low_water: state.fc.low === '' ? null : Number(state.fc.low),
      prop_delay_ms: state.fc.delay === '' ? null : Number(state.fc.delay),
      recovery: state.fc.recovery,
      stagger_ms: state.fc.stagger === '' ? null : Number(state.fc.stagger),
    },
    frames,
  };
}

/* ---------------- 结果渲染 ---------------- */

function showError(msg) {
  const box = $('#error-box');
  box.hidden = false;
  box.textContent = msg;
}
function hideError() {
  const box = $('#error-box');
  box.hidden = true;
  box.textContent = '';
}

function buildCallout(data) {
  const cut = data.results.cut.summary;
  const saf = data.results.saf.summary;
  const lines = [];

  if (cut.bad_after_tx_receiver_drop > 0) {
    lines.push(
      `直通（边收边发）有 <b class="text-bad">${cut.bad_after_tx_receiver_drop}</b> 个 CRC 坏帧在整帧收齐前就已开传` +
      `（${cut.bad_after_tx_ids.map(escapeHtml).join('、')}），只能按出口线速把整帧连续发完，累计占线 ` +
      `<b class="text-bad">${fmtMs(cut.bad_egress_occupy_ms)} ms</b>，单帧最长 ` +
      `<b class="text-bad">${fmtMs(cut.bad_egress_max_ms)} ms</b>，发完后由接收端丢弃。`
    );
  } else {
    lines.push('直通模式下本批坏帧均未获得开传（多在出口排队期间 CRC 已确认），坏帧出口占线为 0 ms。');
  }

  lines.push(
    `存储转发（收齐再发）以整帧收齐为可发时刻，而 CRC 恰在收齐时才知道，因此 ` +
    `<b class="text-good">${saf.bad_pre_tx_dropped}</b> 个坏帧全部「未开传即丢」，坏帧出口占线 ` +
    `<b class="text-good">0 ms</b>；代价是好帧开传更晚——好帧首字节到开传的平均延迟：存储转发 ` +
    `<b>${fmtMs(saf.avg_start_delay_ms)} ms</b>，直通 <b>${fmtMs(cut.avg_start_delay_ms)} ms</b>。`
  );

  const cg = cut.good_squeezed_ids;
  const sg = saf.good_squeezed_ids;
  lines.push(
    `缓冲满导致的好帧损失：直通被挤掉 <b class="${cg.length ? 'text-bad' : 'text-good'}">${cg.length}</b> 帧` +
    `（${cg.length ? cg.map(escapeHtml).join('、') : '无'}）；存储转发被挤掉 ` +
    `<b class="${sg.length ? 'text-bad' : 'text-good'}">${sg.length}</b> 帧` +
    `（${sg.length ? sg.map(escapeHtml).join('、') : '无'}）。`
  );

  lines.push(
    `当前满槽策略：<b>${escapeHtml(data.input.policy_label)}</b>；峰值占用槽位：直通 ${cut.peak_slots}/${cut.slots}，` +
    `存储转发 ${saf.peak_slots}/${saf.slots}。可切换上方策略后重新运行，对比抢占行为。`
  );

  const fc = data.results.fc;
  if (fc) {
    const f = fc.summary;
    lines.push(
      `已启用<b>入口流控</b>（高水位 ${f.high_water} / 低水位 ${f.low_water} 槽，通知传播时延 ${fmtMs(f.prop_delay_ms)} ms），` +
      `采用<b class="text-warn">${escapeHtml(f.recovery_label)}</b>` +
      (f.recovery === 'stagger' ? `（错开 Δ=${fmtMs(f.stagger_ms)} ms）` : '') +
      `：共 ${f.pause_cycles} 轮暂停，双口收到暂停通知 ${f.pause_notices} 条、恢复通知到达 ${f.resume_notices_delivered} 条` +
      (f.resume_notices_revoked ? `，<b class="text-bad">撤销尚未发出的恢复通知 ${f.resume_notices_revoked} 条</b>` : '') +
      `；相机等待最大 <b>${fmtMs(f.max_camera_wait_ms)} ms</b>、平均 ${fmtMs(f.avg_camera_wait_ms)} ms；` +
      `流控演练下好帧送达 <b class="text-good">${f.delivered_good}</b>，槽满/抢占损失 ` +
      `<b class="${(f.dropped_full_new + f.evicted_old) ? 'text-bad' : 'text-good'}">${f.dropped_full_new + f.evicted_old}</b> 帧。` +
      ` <button type="button" class="btn mini-btn" id="goto-fc-tab">查看入口流控逐帧结果 →</button>`
    );
  }

  return `<div class="callout-title">本批对比要点</div><ul>${lines.map((l) => `<li>${l}</li>`).join('')}</ul>`;
}

function fcKpiCard(f) {
  const loss = f.dropped_full_new + f.evicted_old;
  const items = [
    { v: f.delivered_good, label: '流控下好帧送达', cls: 'good' },
    { v: fmtMs(f.max_camera_wait_ms), label: '相机最大等待 (ms)', cls: 'warn' },
    { v: fmtMs(f.avg_camera_wait_ms), label: '相机平均等待 (ms)', cls: 'warn' },
    { v: f.pause_cycles, label: '高水位暂停轮次', cls: 'blue' },
    { v: f.resume_notices_revoked, label: '撤销未发恢复通知', cls: f.resume_notices_revoked ? 'bad' : 'muted' },
    { v: loss, label: '交换机槽满/抢占丢帧', cls: loss ? 'bad' : 'good' },
  ];
  const cards = items.map((it) =>
    `<div class="fc-kpi ${it.cls}"><b>${it.v}</b><span>${it.label}</span></div>`).join('');
  return `
  <div class="fc-kpi-grid">${cards}</div>
  <ul class="kpi-meta fc-meta">
    <li>采用恢复方式：<b class="hl-fc">${escapeHtml(f.recovery_label)}</b>${f.recovery === 'stagger' ? `；错开量 Δ=${fmtMs(f.stagger_ms)} ms（≤ 传播时延 d=${fmtMs(f.prop_delay_ms)} ms）` : `；两条恢复通知同一时刻发出，均经 d=${fmtMs(f.prop_delay_ms)} ms 到达`}</li>
    <li>水位与槽位：高 H=${f.high_water}、低 L=${f.low_water}、共享槽 ${f.slots}；峰值占用 ${f.peak_slots}/${f.slots}；满槽策略：${escapeHtml(f.policy_label)}</li>
    <li>通知：暂停 ${f.pause_notices} 条（双口每轮各 1）；恢复到达 ${f.resume_notices_delivered} 条；撤销 ${f.resume_notices_revoked} 条；全部通知到达 ${f.notices_delivered} 条</li>
    <li>时间范围：最早实际入线 ${fmtMs(f.first_ingress_ms)} ms → 末帧出口发完 ${fmtMs(f.last_tx_end_ms)} ms；出口累计忙时 ${fmtMs(f.egress_busy_ms)} ms</li>
  </ul>`;
}

function kpiCard(modeKey, s) {
  const meta = modeKey === 'cut'
    ? { cls: 'cut', badge: '边收边发', sub: '直通：14 字节帧头收齐即可排队开传' }
    : { cls: 'saf', badge: '收齐再发', sub: '存储转发：整帧收齐、CRC 可知后才开传' };
  const squeezed = s.good_squeezed_ids;
  return `
  <div class="kpi-card mode-${meta.cls}">
    <div class="kpi-card-head">
      <span class="mode-badge ${meta.cls}">${meta.badge}</span>
      <span class="sub">${meta.sub}</span>
    </div>
    <div class="kpi-main">
      <div class="kpi good"><b>${s.delivered_good}</b><span>好帧送达</span></div>
      <div class="kpi bad"><b>${s.bad_after_tx_receiver_drop}</b><span>坏帧上线·接收端丢</span></div>
      <div class="kpi warn"><b>${s.bad_pre_tx_dropped}</b><span>坏帧未发即弃</span></div>
      <div class="kpi muted"><b>${s.dropped_full_new + s.evicted_old}</b><span>缓冲压力丢帧</span></div>
    </div>
    <ul class="kpi-meta">
      <li>坏帧出口累计占线：<span class="${s.bad_egress_occupy_ms > 0 ? 'hl-bad' : 'hl-good'}">${fmtMs(s.bad_egress_occupy_ms)} ms</span>（最长 ${fmtMs(s.bad_egress_max_ms)} ms）</li>
      <li>好帧被挤掉：<b class="${squeezed.length ? 'hl-bad' : 'hl-good'}">${s.good_squeezed}</b> 帧${squeezed.length ? `（${squeezed.map(escapeHtml).join('、')}）` : '（无）'}</li>
      <li>槽满丢新 ${s.dropped_full_new} 帧${s.full_new_ids.length ? `（${s.full_new_ids.map(escapeHtml).join('、')}）` : ''}；抢占旧帧 ${s.evicted_old} 帧${s.evicted_ids.length ? `（被抢：${s.evicted_ids.map(escapeHtml).join('、')}）` : ''}</li>
      <li>峰值槽位 ${s.peak_slots}/${s.slots}；出口累计忙时 ${fmtMs(s.egress_busy_ms)} ms；末帧发完 ${fmtMs(s.last_tx_end_ms)} ms</li>
    </ul>
  </div>`;
}

function renderResults(data) {
  lastResult = data;
  $('#compare-callout').innerHTML = buildCallout(data);
  $('#kpi-grid').innerHTML = ['cut', 'saf'].map((m) => kpiCard(m, data.results[m].summary)).join('');
  $('#results').hidden = false;

  const fcTab = $('.tab[data-mode="fc"]');
  const hasFc = !!data.results.fc;
  if (fcTab) fcTab.hidden = !hasFc;
  const gotoBtn = $('#goto-fc-tab');
  if (gotoBtn) gotoBtn.addEventListener('click', () => renderDetail('fc'));

  if (activeMode === 'fc' && !hasFc) activeMode = 'cut';
  renderDetail(activeMode);
}

function renderDetail(mode) {
  activeMode = mode;
  $$('#mode-tabs .tab').forEach((t) => {
    const on = t.dataset.mode === mode;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  if (mode === 'fc') {
    if (lastResult.results.fc) renderFcDetail(lastResult.results.fc);
    else renderDetail('cut');
    return;
  }
  const res = lastResult.results[mode];
  const tMax = sharedTimeMax(lastResult);
  const panel = $('#tab-panel');
  panel.innerHTML = `
    <div class="chart-block">
      <p class="chart-title">逐帧收发时序（单位 ms，两种模式共用时间轴）</p>
      <p class="chart-sub">每帧上行细条为入线接收区间（左端竖线为 14 字节帧头收齐时刻）；下行粗条为出口连续发送区间；✕ 为丢弃点。悬停色块可见精确时刻与原因。</p>
      <div class="legend">
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.A};opacity:.45"></span>入口 A 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.B};opacity:.45"></span>入口 B 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.delivered.bar}"></span>好帧出口发送</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_receiver_drop.bar}"></span>坏帧出口发送（接收端丢弃）</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_pre_drop.bar}"></span>坏帧未开传丢弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.evicted.bar}"></span>抢占丢弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.full_new.bar}"></span>槽满丢新</span>
      </div>
      <div class="svg-scroll">${ganttSVG(res, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">共享缓冲槽占用曲线</p>
      <p class="chart-sub">每个被接收帧自首字节到达起占 1 槽，丢弃或出口发完释放；红色虚线为槽数上限。</p>
      <div class="svg-scroll">${occupancySVG(res, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">逐帧明细</p>
      <div class="table-wrap">${detailTableHTML(res)}</div>
    </div>`;
}

/* ---------------- SVG 甘特图 ---------------- */

function ganttSVG(res, tMax) {
  const frames = orderedFrames(res);
  const W = 1080;
  const LW = 60;
  const R = 18;
  const plotW = W - LW - R;
  const rowH = 38;
  const topY = 16;
  const axisGap = 34;
  const H = topY + frames.length * rowH + axisGap;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const { ticks } = niceTicks(tMax, 10);

  let svg = `<svg class="gantt" viewBox="0 0 ${W} ${H}" role="img" aria-label="${escapeHtml(res.mode_label)}逐帧时序图" xmlns="http://www.w3.org/2000/svg">`;
  // 网格 + 时间轴
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${topY - 6}" x2="${x.toFixed(1)}" y2="${H - axisGap + 6}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  svg += `<line x1="${LW}" y1="${H - axisGap + 6}" x2="${W - R}" y2="${H - axisGap + 6}" stroke="#94a3b8" stroke-width="1"/>`;
  svg += `<text class="axis-label" x="${W - R}" y="${H - 26}" text-anchor="end" style="font-size:11px;font-weight:700;fill:#334155">时间 (ms)</text>`;

  frames.forEach((f, i) => {
    const rowTop = topY + i * rowH;
    const cy = rowTop + rowH / 2;
    const pColor = PORT_COLORS[f.port] || '#64748b';
    const st = STATUS_META[f.status] || STATUS_META.full_new;

    if (i % 2 === 1) {
      svg += `<rect x="${LW}" y="${rowTop + 2}" width="${plotW}" height="${rowH - 4}" rx="6" fill="#f8fafc"/>`;
    }
    // 行标签
    svg += `<circle cx="16" cy="${cy.toFixed(1)}" r="4.5" fill="${pColor}"/>`;
    svg += `<text class="gantt-label" x="26" y="${(cy + 4).toFixed(1)}">${escapeHtml(f.fid)}</text>`;
    if (!f.crc_ok) {
      svg += `<text x="${52}" y="${(cy + 4).toFixed(1)}" font-size="11" fill="#dc2626" font-weight="800">✗</text>`;
    }

    // 入线接收细条（全程按入口线速）
    const rxX = X(f.t0_ms);
    const rxW = Math.max(1.2, X(f.rx_end_ms) - rxX);
    svg += `<rect x="${rxX.toFixed(2)}" y="${(cy - 12).toFixed(1)}" width="${rxW.toFixed(2)}" height="7" rx="2.5" fill="${pColor}" opacity="0.30" stroke="${pColor}" stroke-width="0.8">
      <title>${escapeHtml(`${f.fid}（入口 ${f.port}${f.crc_ok ? '，CRC 正确' : '，CRC 错误'}）入线接收：${fmtMs(f.t0_ms)} → ${fmtMs(f.rx_end_ms)} ms，${f.length} 字节 @ ${f.rate_in_mbps} Mbps`)}</title></rect>`;
    // 帧头收齐刻度
    const hx = X(f.hdr_end_ms);
    svg += `<line x1="${hx.toFixed(2)}" y1="${(cy - 14).toFixed(1)}" x2="${hx.toFixed(2)}" y2="${(cy - 3).toFixed(1)}" stroke="${pColor}" stroke-width="1.6"/>`;

    if (f.tx_start_ms !== null && f.tx_end_ms !== null) {
      const txX = X(f.tx_start_ms);
      const txW = Math.max(2, X(f.tx_end_ms) - txX);
      const tip = `${f.fid} 出口发送：${fmtMs(f.tx_start_ms)} → ${fmtMs(f.tx_end_ms)} ms，连续占线 ${fmtMs(f.tx_duration_ms)} ms（${f.length} 字节）；结果：${f.status_label}${f.drop_reason ? '；' + f.drop_reason : ''}`;
      svg += `<rect x="${txX.toFixed(2)}" y="${(cy + 2).toFixed(1)}" width="${txW.toFixed(2)}" height="14" rx="3.5" fill="${st.bar}">
        <title>${escapeHtml(tip)}</title></rect>`;
      // 时长标签
      const durText = `${fmtMs(f.tx_duration_ms)}`;
      if (txW >= 52) {
        svg += `<text x="${(txX + 6).toFixed(1)}" y="${(cy + 12).toFixed(1)}" font-size="10" font-weight="700" fill="#fff">${durText}</text>`;
      } else if (f.status === 'bad_receiver_drop') {
        svg += `<text class="gantt-dur" x="${(txX + txW + 5).toFixed(1)}" y="${(cy + 12).toFixed(1)}" fill="${st.text}">${durText}ms</text>`;
      }
    } else {
      // 丢弃点 ✕
      const dt = f.drop_time_ms !== null ? f.drop_time_ms : f.t0_ms;
      const dx = X(dt);
      const my = cy + 9;
      const reason = f.drop_reason || f.status_label;
      svg += `<g><title>${escapeHtml(`${f.fid}：${f.status_label}；${reason}`)}</title>
        <circle cx="${dx.toFixed(1)}" cy="${my.toFixed(1)}" r="8" fill="#fff" stroke="${st.bar}" stroke-width="1.6"/>
        <path d="M ${(dx - 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx + 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)} M ${(dx + 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx - 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)}"
          stroke="${st.bar}" stroke-width="2" stroke-linecap="round"/></g>`;
    }
  });

  svg += `</svg>`;
  return svg;
}

/* ---------------- 槽位占用曲线 ---------------- */

function occupancySVG(res, tMax) {
  const pts = res.occupancy || [];
  const slots = res.summary.slots;
  const peak = res.summary.peak_slots;
  const W = 1080;
  const LW = 60;
  const R = 18;
  const plotW = W - LW - R;
  const H = 172;
  const top = 18;
  const bottom = 32;
  const plotH = H - top - bottom;
  const yMax = Math.max(slots, peak, 1) + 1;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const Y = (c) => top + (1 - c / yMax) * plotH;
  const { ticks } = niceTicks(tMax, 10);
  const yTicks = niceTicks(yMax, 5);

  let svg = `<svg class="occ" viewBox="0 0 ${W} ${H}" role="img" aria-label="共享缓冲槽占用曲线" xmlns="http://www.w3.org/2000/svg">`;
  // 横向网格 + Y 刻度
  for (const yt of yTicks.ticks) {
    const y = Y(yt);
    svg += `<line class="grid-line" x1="${LW}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}"/>`;
    svg += `<text class="axis-label" x="${LW - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${yt}</text>`;
  }
  // X 轴刻度
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${top}" x2="${x.toFixed(1)}" y2="${top + plotH}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  // 槽数上限线
  const ly = Y(slots);
  svg += `<line class="limit-line" x1="${LW}" y1="${ly.toFixed(1)}" x2="${W - R}" y2="${ly.toFixed(1)}"/>`;
  svg += `<text class="limit-text" x="${W - R}" y="${(ly - 5).toFixed(1)}" text-anchor="end">槽数上限 ${slots}</text>`;

  // 阶梯面积 + 线（post-step：到新时刻先水平再垂直）
  if (pts.length) {
    let line = `M ${X(pts[0][0]).toFixed(2)} ${Y(pts[0][1]).toFixed(2)}`;
    for (let i = 1; i < pts.length; i++) {
      line += ` H ${X(pts[i][0]).toFixed(2)} V ${Y(pts[i][1]).toFixed(2)}`;
    }
    const lastX = X(pts[pts.length - 1][0]);
    const area = `${line} L ${lastX.toFixed(2)} ${Y(0).toFixed(2)} L ${X(pts[0][0]).toFixed(2)} ${Y(0).toFixed(2)} Z`;
    svg += `<path class="occ-area" d="${area}"/>`;
    svg += `<path class="occ-line" d="${line}"/>`;
  }
  svg += `<text class="axis-label" x="${LW}" y="${H - 24}" style="font-size:11px;font-weight:700;fill:#334155">槽数</text>`;
  svg += `</svg>`;
  return svg;
}

/* ---------------- 明细表 ---------------- */

function detailTableHTML(res) {
  const rows = orderedFrames(res);
  const body = rows.map((f) => {
    const st = STATUS_META[f.status] || { label: f.status_label };
    const reason = f.drop_reason
      ? escapeHtml(f.drop_reason)
      : (f.status === 'delivered'
        ? `按出口线速连续发完 ${f.length} 字节（占线 ${fmtMs(f.tx_duration_ms)} ms），接收端 CRC 正确，帧完整送达。`
        : '—');
    return `
    <tr class="row-${f.status}">
      <td class="fid">${escapeHtml(f.fid)}</td>
      <td><span class="port-tag p${f.port_index}">${f.port}</span></td>
      <td>${f.crc_ok ? '<span class="crc ok">✓ 正确</span>' : '<span class="crc bad">✗ 错误</span>'}</td>
      <td class="num">${fmtMs(f.t0_ms)}</td>
      <td class="num">${fmtMs(f.hdr_end_ms)}</td>
      <td class="num">${fmtMs(f.rx_end_ms)}</td>
      <td class="num">${fmtMs(f.tx_start_ms)}</td>
      <td class="num">${fmtMs(f.tx_end_ms)}</td>
      <td class="num">${f.tx_duration_ms === null ? '—' : fmtMs(f.tx_duration_ms)}</td>
      <td class="num">${f.start_delay_ms === null ? '—' : fmtMs(f.start_delay_ms)}</td>
      <td><span class="badge st-${f.status}">${escapeHtml(f.status_label || st.label)}</span></td>
      <td class="reason">${reason}</td>
    </tr>`;
  }).join('');
  return `
  <table class="detail-table frame-table">
    <thead><tr>
      <th>帧号</th><th>入口</th><th>CRC</th>
      <th style="text-align:right">首字节到达<br>(ms)</th>
      <th style="text-align:right">帧头收齐<br>(ms)</th>
      <th style="text-align:right">整帧收齐<br>(ms)</th>
      <th style="text-align:right">发送开始<br>(ms)</th>
      <th style="text-align:right">发送结束<br>(ms)</th>
      <th style="text-align:right">出口占线<br>(ms)</th>
      <th style="text-align:right">开传延迟*<br>(ms)</th>
      <th>送达结果</th><th>丢弃原因 / 说明</th>
    </tr></thead>
    <tbody>${body}</tbody>
  </table>
  <p class="hint" style="margin:8px 2px 0">* 开传延迟 = 发送开始时刻 − 首字节到达时刻（含帧头接收与出口排队等待）。</p>`;
}

/* ---------------- 入口流控（FC）结果渲染 ---------------- */

function fcTimeMax(fc) {
  const vals = [0];
  for (const f of fc.frames) {
    for (const k of ['t0_ms', 'ingress_start_ms', 'hdr_end_ms', 'rx_end_ms', 'tx_start_ms', 'tx_end_ms', 'drop_time_ms']) {
      if (f[k] !== null && f[k] !== undefined) vals.push(Number(f[k]));
    }
  }
  for (const e of fc.control_events || []) {
    for (const k of ['t_ms', 'recv_ms', 'planned_send_ms']) {
      if (e[k] !== null && e[k] !== undefined) vals.push(Number(e[k]));
    }
  }
  for (const n of fc.notifications || []) {
    for (const k of ['send_ms', 'planned_send_ms', 'recv_ms', 'revoke_ms']) {
      if (n[k] !== null && n[k] !== undefined) vals.push(Number(n[k]));
    }
  }
  for (const b of fc.pause_bands || []) vals.push(Number(b.start_ms), Number(b.end_ms));
  return Math.max(...vals) * 1.05 || 1;
}

function fcBannerHTML(fc) {
  const f = fc.summary;
  const methodCls = f.recovery === 'stagger' ? 'method-stagger' : 'method-simul';
  return `
  <div class="fc-banner">
    <div class="fc-banner-main">
      <span class="fc-banner-tag">入口流控演练 · 收齐再发口径</span>
      <div class="fc-method ${methodCls}">
        <span class="fc-method-label">采用的恢复方式</span>
        <b>${escapeHtml(f.recovery_label)}</b>
        <small>H=${f.high_water} / L=${f.low_water} 槽 · 传播时延 d=${fmtMs(f.prop_delay_ms)} ms` +
        (f.recovery === 'stagger' ? ` · 错开 Δ=${fmtMs(f.stagger_ms)} ms（≤ d）` : ' · 双口通知同时发出') +
        ` · 满槽策略：${escapeHtml(f.policy_label)}</small>
      </div>
    </div>
    <div class="fc-banner-stats">
      <div><b>${f.pause_cycles}</b><span>暂停轮次</span></div>
      <div><b class="hl-warn">${fmtMs(f.max_camera_wait_ms)}</b><span>最大相机等待 ms</span></div>
      <div><b class="${f.resume_notices_revoked ? 'hl-bad' : 'hl-good'}">${f.resume_notices_revoked}</b><span>撤销恢复通知</span></div>
      <div><b class="hl-good">${f.delivered_good}</b><span>好帧送达</span></div>
    </div>
  </div>`;
}

function renderFcDetail(fc) {
  const tMax = fcTimeMax(fc);
  const panel = $('#tab-panel');
  panel.innerHTML = `
    <div class="chart-block">
      ${fcBannerHTML(fc)}
      ${fcKpiCard(fc.summary)}
    </div>
    <div class="chart-block">
      <p class="chart-title">控制通知泳道图：水位触发 → 通知在途 → 相机暂停/恢复 → 撤销</p>
      <p class="chart-sub">上方泳道为交换机阈值与通知发出点；下方两条为相机 A/B 的暂停区间与通知到达时刻；连线为控制通知传播时延 d。灰色 ✕ 为再次达到高水位时撤销的、尚未发出的错开恢复通知。</p>
      <div class="legend">
        <span class="legend-item"><span class="legend-swatch" style="background:${FC_COLORS.pause}"></span>暂停通知</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${FC_COLORS.resume}"></span>恢复通知</span>
        <span class="legend-item"><span class="legend-swatch" style="background:#fff;border:2px solid ${FC_COLORS.revoked}"></span>撤销（未发出）</span>
        <span class="legend-item"><span class="legend-swatch" style="background:rgba(220,38,38,.18);border:1px dashed #dc2626"></span>相机暂停区间</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${FC_COLORS.high}"></span>高水位触发</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${FC_COLORS.low}"></span>低水位触发</span>
      </div>
      <div class="svg-scroll">${fcControlSVG(fc, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">逐帧相机等待与收发时序（单位 ms）</p>
      <p class="chart-sub">琥珀色细条 = 帧在相机处等待（表填最早可开传时刻 → 实际入线起点）；其后蓝色/青色细条为入线接收，刻度为 14 字节帧头收齐；粗条为出口发送；红色虚线底带为该口相机暂停区间；✕ 为交换机丢弃点。</p>
      <div class="legend">
        <span class="legend-item"><span class="legend-swatch" style="background:${FC_COLORS.wait};opacity:.65"></span>相机等待</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.A};opacity:.45"></span>入口 A 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${PORT_COLORS.B};opacity:.45"></span>入口 B 接收</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.delivered.bar}"></span>好帧出口发送</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.bad_pre_drop.bar}"></span>坏帧收齐即弃</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.full_new.bar}"></span>槽满丢新</span>
        <span class="legend-item"><span class="legend-swatch" style="background:${STATUS_META.evicted.bar}"></span>抢占丢弃</span>
      </div>
      <div class="svg-scroll">${fcGanttSVG(fc, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">共享缓冲槽占用曲线与高/低水位</p>
      <p class="chart-sub">每帧自实际首字节到达交换机起占 1 槽；红实线为高水位 H（达到即通知暂停），绿虚线为低水位 L（降到即通知恢复），灰虚线为槽数上限；三角为水位触发点。</p>
      <div class="svg-scroll">${fcOccupancySVG(fc, tMax)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">控制通知与水位事件台账</p>
      <div class="table-wrap">${fcNotifTableHTML(fc)}</div>
    </div>
    <div class="chart-block">
      <p class="chart-title">流控逐帧明细：实际入线起点 · 相机等待时间 · 转发结果</p>
      <div class="table-wrap">${fcDetailTableHTML(fc)}</div>
    </div>`;
}

function fcControlSVG(fc, tMax) {
  const W = 1080, LW = 72, R = 18;
  const plotW = W - LW - R;
  const topY = 16, laneH = 52, gap = 16;
  const cyS = topY + laneH / 2;                 // 交换机泳道中心 42
  const yA = topY + laneH + gap;                // 84
  const cyA = yA + laneH / 2;                   // 110
  const yB = yA + laneH + gap;                  // 152
  const cyB = yB + laneH / 2;                   // 178
  const axisY = yB + laneH + 18;                // 222
  const H = axisY + 26;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const camCy = { 0: cyA, 1: cyB };
  const { ticks } = niceTicks(tMax, 10);

  let svg = `<svg class="fc-control" viewBox="0 0 ${W} ${H}" role="img" aria-label="入口流控控制通知泳道图" xmlns="http://www.w3.org/2000/svg">`;
  svg += `<defs>
    <marker id="fc-arrow-pause" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto" markerUnits="strokeWidth">
      <path d="M0,0 L7,3 L0,6 Z" fill="${FC_COLORS.pause}"/></marker>
    <marker id="fc-arrow-resume" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto" markerUnits="strokeWidth">
      <path d="M0,0 L7,3 L0,6 Z" fill="${FC_COLORS.resume}"/></marker>
    <marker id="fc-arrow-gray" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto" markerUnits="strokeWidth">
      <path d="M0,0 L7,3 L0,6 Z" fill="${FC_COLORS.revoked}"/></marker>
  </defs>`;

  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${topY - 4}" x2="${x.toFixed(1)}" y2="${axisY}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 8}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  svg += `<line x1="${LW}" y1="${axisY}" x2="${W - R}" y2="${axisY}" stroke="#94a3b8" stroke-width="1"/>`;
  svg += `<text class="axis-label" x="${W - R}" y="${axisY - 6}" text-anchor="end" style="font-size:11px;font-weight:700;fill:#334155">时间 (ms)</text>`;

  // 三条泳道底
  const lanes = [
    { y: topY, cy: cyS, label: '交换机', sub: '阈值/通知' },
    { y: yA, cy: cyA, label: '相机 A', sub: '入口 A' },
    { y: yB, cy: cyB, label: '相机 B', sub: '入口 B' },
  ];
  for (const ln of lanes) {
    svg += `<rect x="${LW}" y="${ln.y}" width="${plotW}" height="${laneH}" rx="10" fill="#f8fafc" stroke="#e2e8f0"/>`;
    svg += `<text x="${LW - 10}" y="${ln.cy - 2}" text-anchor="end" class="fc-lane-label">${ln.label}</text>`;
    svg += `<text x="${LW - 10}" y="${ln.cy + 13}" text-anchor="end" class="fc-lane-sub">${ln.sub}</text>`;
  }

  // 相机暂停区间带
  for (const b of fc.pause_bands || []) {
    const cy = camCy[b.port_index];
    const x0 = X(b.start_ms), x1 = X(b.end_ms);
    svg += `<rect x="${x0.toFixed(2)}" y="${(cy - 15).toFixed(1)}" width="${Math.max(3, x1 - x0).toFixed(2)}" height="30" rx="7"
      fill="rgba(220,38,38,.13)" stroke="${FC_COLORS.pause}" stroke-width="1.1" stroke-dasharray="5 3">
      <title>相机 ${b.port} 暂停区间：${fmtMs(b.start_ms)} → ${fmtMs(b.end_ms)} ms（收到暂停通知至收到恢复通知）</title></rect>`;
  }

  // 水位触发标记
  for (const e of fc.control_events || []) {
    if (e.type !== 'watermark_high' && e.type !== 'watermark_low') continue;
    const x = X(e.t_ms);
    if (e.type === 'watermark_high') {
      const y = cyS - 8;
      svg += `<path d="M ${x} ${y - 9} L ${x - 6.5} ${y + 3} L ${x + 6.5} ${y + 3} Z" fill="${FC_COLORS.high}">
        <title>高水位触发（第 ${e.episode} 轮）：占用 ${e.used} ≥ H=${e.watermark} @ ${fmtMs(e.t_ms)} ms，随即通知双口暂停</title></path>`;
      svg += `<text x="${x.toFixed(1)}" y="${(y - 12).toFixed(1)}" text-anchor="middle" class="fc-wm-label" fill="${FC_COLORS.high}">H${e.watermark}</text>`;
    } else {
      const y = cyS + 8;
      svg += `<path d="M ${x} ${y + 9} L ${x - 6.5} ${y - 3} L ${x + 6.5} ${y - 3} Z" fill="${FC_COLORS.low}">
        <title>低水位触发（第 ${e.episode} 轮）：占用 ${e.used} ≤ L=${e.watermark} @ ${fmtMs(e.t_ms)} ms，随即通知双口恢复</title></path>`;
      svg += `<text x="${x.toFixed(1)}" y="${(y + 22).toFixed(1)}" text-anchor="middle" class="fc-wm-label" fill="${FC_COLORS.low}">L${e.watermark}</text>`;
    }
  }

  // 通知：发送点、传播连线、到达刻度、撤销标记
  const railY = cyS + 15;
  for (const n of fc.notifications || []) {
    const color = n.kind === 'pause' ? FC_COLORS.pause : FC_COLORS.resume;
    const camY = camCy[n.port_index];
    if (n.status === 'revoked') {
      const xp = X(n.planned_send_ms);
      const xr = X(n.revoke_ms);
      svg += `<line x1="${xp.toFixed(1)}" y1="${railY}" x2="${xr.toFixed(1)}" y2="${railY}" stroke="${FC_COLORS.revoked}" stroke-width="1.6" stroke-dasharray="4 4">
        <title>${n.nid} 恢复通知→${n.port}：计划 ${fmtMs(n.planned_send_ms)} ms 错开发出，${fmtMs(n.revoke_ms)} ms 再次达到高水位，撤销（未发出）</title></line>`;
      svg += `<circle cx="${xr.toFixed(1)}" cy="${railY}" r="6.5" fill="#fff" stroke="${FC_COLORS.revoked}" stroke-width="1.6"/>`;
      svg += `<path d="M ${(xr - 3.4).toFixed(1)} ${(railY - 3.4).toFixed(1)} L ${(xr + 3.4).toFixed(1)} ${(railY + 3.4).toFixed(1)} M ${(xr + 3.4).toFixed(1)} ${(railY - 3.4).toFixed(1)} L ${(xr - 3.4).toFixed(1)} ${(railY + 3.4).toFixed(1)}"
        stroke="${FC_COLORS.revoked}" stroke-width="2" stroke-linecap="round"/>`;
      continue;
    }
    if (n.send_ms === null || n.recv_ms === null) continue;
    const xs = X(n.send_ms), xr = X(n.recv_ms);
    const marker = n.kind === 'pause' ? 'url(#fc-arrow-pause)' : 'url(#fc-arrow-resume)';
    svg += `<line x1="${xs.toFixed(1)}" y1="${railY}" x2="${xr.toFixed(1)}" y2="${camY}"
      stroke="${color}" stroke-width="1.3" opacity=".5" marker-end="${marker}">
      <title>${n.nid} ${n.kind_label}→相机 ${n.port}（第 ${n.episode} 轮）：发出 ${fmtMs(n.send_ms)} ms，传播 ${fmtMs(n.prop_delay_ms)} ms，到达 ${fmtMs(n.recv_ms)} ms</title></line>`;
    svg += `<circle cx="${xs.toFixed(1)}" cy="${railY}" r="4.6" fill="${color}" stroke="#fff" stroke-width="1.4">
      <title>${n.nid} ${n.kind_label}通知发往 ${n.port} @ ${fmtMs(n.send_ms)} ms</title></circle>`;
    svg += `<line x1="${xr.toFixed(1)}" y1="${(camY - 17).toFixed(1)}" x2="${xr.toFixed(1)}" y2="${(camY + 17).toFixed(1)}"
      stroke="${color}" stroke-width="1.8"/>`;
    svg += `<text x="${xr.toFixed(1)}" y="${(camY - 20).toFixed(1)}" text-anchor="middle" class="fc-recv-label" fill="${color}">${n.kind === 'pause' ? '停' : '复'}</text>`;
  }

  svg += `</svg>`;
  return svg;
}

function fcGanttSVG(fc, tMax) {
  const frames = orderedFrames(fc);
  const W = 1080, LW = 60, R = 18;
  const plotW = W - LW - R;
  const rowH = 38, topY = 16, axisGap = 34;
  const H = topY + frames.length * rowH + axisGap;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const { ticks } = niceTicks(tMax, 10);

  let svg = `<svg class="gantt fc-gantt" viewBox="0 0 ${W} ${H}" role="img" aria-label="入口流控逐帧相机等待与时序图" xmlns="http://www.w3.org/2000/svg">`;
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${topY - 6}" x2="${x.toFixed(1)}" y2="${H - axisGap + 6}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  svg += `<line x1="${LW}" y1="${H - axisGap + 6}" x2="${W - R}" y2="${H - axisGap + 6}" stroke="#94a3b8" stroke-width="1"/>`;
  svg += `<text class="axis-label" x="${W - R}" y="${H - 26}" text-anchor="end" style="font-size:11px;font-weight:700;fill:#334155">时间 (ms)</text>`;

  // 斑马行
  frames.forEach((f, i) => {
    const rowTop = topY + i * rowH;
    if (i % 2 === 1) {
      svg += `<rect x="${LW}" y="${rowTop + 2}" width="${plotW}" height="${rowH - 4}" rx="6" fill="#f8fafc"/>`;
    }
  });

  // 相机暂停区间底带（按口覆盖该口全部行）
  const rangeOf = (p) => {
    const idxs = frames.map((f, i) => (f.port_index === p ? i : -1)).filter((i) => i >= 0);
    return idxs.length ? [Math.min(...idxs), Math.max(...idxs)] : null;
  };
  for (const b of fc.pause_bands || []) {
    const rng = rangeOf(b.port_index);
    if (!rng) continue;
    const y = topY + rng[0] * rowH + 2;
    const h = (rng[1] - rng[0] + 1) * rowH - 4;
    const x0 = X(b.start_ms), x1 = X(b.end_ms);
    svg += `<rect x="${x0.toFixed(2)}" y="${y}" width="${Math.max(3, x1 - x0).toFixed(2)}" height="${h}" rx="6"
      fill="rgba(220,38,38,.07)" stroke="rgba(220,38,38,.35)" stroke-width="1" stroke-dasharray="5 4">
      <title>相机 ${b.port} 暂停区间（覆盖该口全部帧行）：${fmtMs(b.start_ms)} → ${fmtMs(b.end_ms)} ms</title></rect>`;
  }

  frames.forEach((f, i) => {
    const rowTop = topY + i * rowH;
    const cy = rowTop + rowH / 2;
    const pColor = PORT_COLORS[f.port] || '#64748b';
    const st = STATUS_META[f.status] || STATUS_META.full_new;

    svg += `<circle cx="16" cy="${cy.toFixed(1)}" r="4.5" fill="${pColor}"/>`;
    svg += `<text class="gantt-label" x="26" y="${(cy + 4).toFixed(1)}">${escapeHtml(f.fid)}</text>`;
    if (!f.crc_ok) svg += `<text x="52" y="${(cy + 4).toFixed(1)}" font-size="11" fill="#dc2626" font-weight="800">✗</text>`;

    const t0 = Number(f.t0_ms);
    const ingress = f.ingress_start_ms !== null ? Number(f.ingress_start_ms) : t0;

    // 相机等待条（原定最早开传 → 实际入线起点）
    if (f.camera_wait_ms !== null && Number(f.camera_wait_ms) > 1e-9) {
      const wx = X(t0), ww = Math.max(1.5, X(ingress) - wx);
      svg += `<rect x="${wx.toFixed(2)}" y="${(cy - 12).toFixed(1)}" width="${ww.toFixed(2)}" height="7" rx="2.5"
        fill="${FC_COLORS.wait}" opacity=".6" stroke="#b45309" stroke-width=".8">
        <title>${f.fid} 在相机等待 ${fmtMs(f.camera_wait_ms)} ms：表填最早可开传 ${fmtMs(t0)} → 实际入线起点 ${fmtMs(ingress)} ms</title></rect>`;
    } else {
      svg += `<path d="M ${X(t0).toFixed(2)} ${(cy - 14).toFixed(1)} L ${(X(t0) + 3.4).toFixed(2)} ${(cy - 10.5).toFixed(1)} L ${X(t0).toFixed(2)} ${(cy - 7).toFixed(1)} L ${(X(t0) - 3.4).toFixed(2)} ${(cy - 10.5).toFixed(1)} Z"
        fill="${FC_COLORS.wait}" opacity=".85"><title>${f.fid} 按原定时刻 ${fmtMs(t0)} ms 即开传，相机等待 0</title></path>`;
    }

    // 入线接收细条（实际起点 → 实际整帧收齐）
    const rxX = X(ingress);
    const rxW = Math.max(1.2, X(f.rx_end_ms) - rxX);
    svg += `<rect x="${rxX.toFixed(2)}" y="${(cy - 12).toFixed(1)}" width="${rxW.toFixed(2)}" height="7" rx="2.5"
      fill="${pColor}" opacity=".30" stroke="${pColor}" stroke-width=".8">
      <title>${escapeHtml(`${f.fid}（入口 ${f.port}${f.crc_ok ? '，CRC 正确' : '，CRC 错误'}）实际入线接收：${fmtMs(ingress)} → ${fmtMs(f.rx_end_ms)} ms，${f.length} 字节 @ ${f.rate_in_mbps} Mbps`)}</title></rect>`;
    const hx = X(f.hdr_end_ms);
    svg += `<line x1="${hx.toFixed(2)}" y1="${(cy - 14).toFixed(1)}" x2="${hx.toFixed(2)}" y2="${(cy - 3).toFixed(1)}" stroke="${pColor}" stroke-width="1.6"/>`;

    if (f.tx_start_ms !== null && f.tx_end_ms !== null) {
      const txX = X(f.tx_start_ms);
      const txW = Math.max(2, X(f.tx_end_ms) - txX);
      const tip = `${f.fid} 出口发送：${fmtMs(f.tx_start_ms)} → ${fmtMs(f.tx_end_ms)} ms，占线 ${fmtMs(f.tx_duration_ms)} ms；相机等待 ${fmtMs(f.camera_wait_ms)} ms；结果：${f.status_label}${f.drop_reason ? '；' + f.drop_reason : ''}`;
      svg += `<rect x="${txX.toFixed(2)}" y="${(cy + 2).toFixed(1)}" width="${txW.toFixed(2)}" height="14" rx="3.5" fill="${st.bar}">
        <title>${escapeHtml(tip)}</title></rect>`;
      if (txW >= 52) {
        svg += `<text x="${(txX + 6).toFixed(1)}" y="${(cy + 12).toFixed(1)}" font-size="10" font-weight="700" fill="#fff">${fmtMs(f.tx_duration_ms)}</text>`;
      }
    } else {
      const dt = f.drop_time_ms !== null ? f.drop_time_ms : ingress;
      const dx = X(dt);
      const my = cy + 9;
      const reason = f.drop_reason || f.status_label;
      svg += `<g><title>${escapeHtml(`${f.fid}：${f.status_label}；${reason}`)}</title>
        <circle cx="${dx.toFixed(1)}" cy="${my.toFixed(1)}" r="8" fill="#fff" stroke="${st.bar}" stroke-width="1.6"/>
        <path d="M ${(dx - 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx + 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)} M ${(dx + 3.6).toFixed(1)} ${(my - 3.6).toFixed(1)} L ${(dx - 3.6).toFixed(1)} ${(my + 3.6).toFixed(1)}"
          stroke="${st.bar}" stroke-width="2" stroke-linecap="round"/></g>`;
    }
  });
  svg += `</svg>`;
  return svg;
}

function fcOccupancySVG(fc, tMax) {
  const pts = fc.occupancy || [];
  const s = fc.summary;
  const W = 1080, LW = 60, R = 18;
  const plotW = W - LW - R;
  const H = 190, top = 18, bottom = 32;
  const plotH = H - top - bottom;
  const yMax = Math.max(s.slots, s.peak_slots, s.high_water, s.low_water, 1) + 1;
  const X = (t) => LW + (Number(t) / tMax) * plotW;
  const Y = (c) => top + (1 - c / yMax) * plotH;
  const { ticks } = niceTicks(tMax, 10);
  const yTicks = niceTicks(yMax, 5);

  let svg = `<svg class="occ fc-occ" viewBox="0 0 ${W} ${H}" role="img" aria-label="入口流控槽位占用与水位曲线" xmlns="http://www.w3.org/2000/svg">`;
  for (const yt of yTicks.ticks) {
    const y = Y(yt);
    svg += `<line class="grid-line" x1="${LW}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}"/>`;
    svg += `<text class="axis-label" x="${LW - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${yt}</text>`;
  }
  for (const tk of ticks) {
    const x = X(tk);
    svg += `<line class="grid-line" x1="${x.toFixed(1)}" y1="${top}" x2="${x.toFixed(1)}" y2="${top + plotH}"/>`;
    svg += `<text class="axis-label" x="${x.toFixed(1)}" y="${H - 10}" text-anchor="middle">${escapeHtml(fmtMs(tk))}</text>`;
  }
  // 槽数上限
  const ly = Y(s.slots);
  svg += `<line class="limit-line" x1="${LW}" y1="${ly.toFixed(1)}" x2="${W - R}" y2="${ly.toFixed(1)}"/>`;
  svg += `<text class="limit-text" x="${W - R}" y="${(ly - 5).toFixed(1)}" text-anchor="end">槽数上限 ${s.slots}</text>`;
  // 高/低水位
  const hy = Y(s.high_water);
  svg += `<line x1="${LW}" y1="${hy.toFixed(1)}" x2="${W - R}" y2="${hy.toFixed(1)}" stroke="${FC_COLORS.high}" stroke-width="1.8"/>`;
  svg += `<text x="${LW + 6}" y="${(hy - 5).toFixed(1)}" text-anchor="start" style="font-size:10.5px;font-weight:800;fill:${FC_COLORS.high}">高水位 H=${s.high_water}（达到即暂停双口）</text>`;
  const lwy = Y(s.low_water);
  svg += `<line x1="${LW}" y1="${lwy.toFixed(1)}" x2="${W - R}" y2="${lwy.toFixed(1)}" stroke="${FC_COLORS.low}" stroke-width="1.6" stroke-dasharray="7 4"/>`;
  svg += `<text x="${LW + 6}" y="${(lwy + 13).toFixed(1)}" text-anchor="start" style="font-size:10.5px;font-weight:800;fill:${FC_COLORS.low}">低水位 L=${s.low_water}（降到即恢复）</text>`;

  if (pts.length) {
    let line = `M ${X(pts[0][0]).toFixed(2)} ${Y(pts[0][1]).toFixed(2)}`;
    for (let i = 1; i < pts.length; i++) {
      line += ` H ${X(pts[i][0]).toFixed(2)} V ${Y(pts[i][1]).toFixed(2)}`;
    }
    const lastX = X(pts[pts.length - 1][0]);
    const area = `${line} L ${lastX.toFixed(2)} ${Y(0).toFixed(2)} L ${X(pts[0][0]).toFixed(2)} ${Y(0).toFixed(2)} Z`;
    svg += `<path class="occ-area" d="${area}"/>`;
    svg += `<path class="occ-line" d="${line}"/>`;
  }
  // 水位触发点
  for (const e of fc.control_events || []) {
    if (e.type !== 'watermark_high' && e.type !== 'watermark_low') continue;
    const x = X(e.t_ms), y = Y(e.used);
    const c = e.type === 'watermark_high' ? FC_COLORS.high : FC_COLORS.low;
    svg += `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="4.5" fill="#fff" stroke="${c}" stroke-width="2">
      <title>${e.type === 'watermark_high' ? '高' : '低'}水位触发 @ ${fmtMs(e.t_ms)} ms，当时占用 ${e.used}</title></circle>`;
  }
  svg += `<text class="axis-label" x="${LW}" y="${H - 24}" style="font-size:11px;font-weight:700;fill:#334155">槽数</text>`;
  svg += `</svg>`;
  return svg;
}

function fcNotifTableHTML(fc) {
  const rows = (fc.notifications || []).map((n) => {
    const stCls = `notice-${n.status}`;
    let note = '';
    if (n.status === 'revoked') {
      note = `@ ${fmtMs(n.revoke_ms)} ms 再次达到高水位，撤销原定 ${fmtMs(n.planned_send_ms)} ms 发出的恢复通知`;
    } else if (n.status === 'delivered') {
      note = `发出后传播 ${fmtMs(n.prop_delay_ms)} ms 到达相机 ${n.port}`;
    } else if (n.status === 'planned') {
      note = `错开排队，计划 ${fmtMs(n.planned_send_ms)} ms 发出`;
    }
    const sendCell = n.status === 'revoked' ? '—' : (n.send_ms === null ? '—' : fmtMs(n.send_ms));
    const recvCell = n.recv_ms === null ? '—' : fmtMs(n.recv_ms);
    return `<tr class="row-notice ${stCls}">
      <td class="fid">${escapeHtml(n.nid)}</td>
      <td><span class="notice-kind ${n.kind}">${escapeHtml(n.kind_label)}</span></td>
      <td><span class="port-tag p${n.port_index}">${n.port}</span></td>
      <td class="num">第 ${n.episode} 轮</td>
      <td class="num">${sendCell}</td>
      <td class="num">${n.planned_send_ms !== null && n.status !== 'revoked' ? fmtMs(n.planned_send_ms) : '—'}</td>
      <td class="num">${recvCell}</td>
      <td class="num">${fmtMs(n.prop_delay_ms)}</td>
      <td><span class="badge st-${n.status}">${escapeHtml(n.status_label)}</span></td>
      <td class="reason">${escapeHtml(note)}</td>
    </tr>`;
  }).join('');
  return `
  <table class="detail-table frame-table fc-notif-table">
    <thead><tr>
      <th>通知</th><th>类型</th><th>目标口</th><th>控制轮次</th>
      <th style="text-align:right">实际发出 (ms)</th>
      <th style="text-align:right">计划发出 (ms)</th>
      <th style="text-align:right">相机到达 (ms)</th>
      <th style="text-align:right">传播时延 (ms)</th>
      <th>状态</th><th>说明</th>
    </tr></thead>
    <tbody>${rows || '<tr><td colspan="10" class="empty-row">本次运行没有控制通知（占用未触及高水位）</td></tr>'}</tbody>
  </table>`;
}

function fcDetailTableHTML(fc) {
  const rows = orderedFrames(fc).map((f) => {
    const st = STATUS_META[f.status] || { label: f.status_label };
    let reason = f.drop_reason
      ? escapeHtml(f.drop_reason)
      : (f.status === 'delivered'
        ? `按出口线速连续发完 ${f.length} 字节（占线 ${fmtMs(f.tx_duration_ms)} ms），CRC 正确，帧完整送达。`
        : '—');
    if (f.status === 'delivered' && f.camera_wait_ms !== null && Number(f.camera_wait_ms) > 1e-9) {
      reason += ` 相机处等待 <b class="hl-warn">${fmtMs(f.camera_wait_ms)} ms</b>（流控暂停/同口逐帧串行）。`;
    }
    const waitCls = f.camera_wait_ms !== null && Number(f.camera_wait_ms) > 1e-9 ? 'cell-wait' : '';
    return `
    <tr class="row-${f.status}">
      <td class="fid">${escapeHtml(f.fid)}</td>
      <td><span class="port-tag p${f.port_index}">${f.port}</span></td>
      <td>${f.crc_ok ? '<span class="crc ok">✓ 正确</span>' : '<span class="crc bad">✗ 错误</span>'}</td>
      <td class="num col-key">${fmtMs(f.t0_ms)}</td>
      <td class="num col-key cell-ingress">${fmtMs(f.ingress_start_ms)}</td>
      <td class="num col-key ${waitCls}"><b>${fmtMs(f.camera_wait_ms)}</b></td>
      <td class="num">${fmtMs(f.hdr_end_ms)}</td>
      <td class="num">${fmtMs(f.rx_end_ms)}</td>
      <td class="num">${fmtMs(f.tx_start_ms)}</td>
      <td class="num">${fmtMs(f.tx_end_ms)}</td>
      <td><span class="badge st-${f.status}">${escapeHtml(f.status_label || st.label)}</span></td>
      <td class="reason">${reason}</td>
    </tr>`;
  }).join('');
  return `
  <table class="detail-table frame-table fc-detail-table">
    <thead><tr>
      <th>帧号</th><th>入口</th><th>CRC</th>
      <th style="text-align:right" class="col-key-head">原定最早开传 t₀<br>(ms，帧表时刻)</th>
      <th style="text-align:right" class="col-key-head">实际入线起点<br>(ms)</th>
      <th style="text-align:right" class="col-key-head">相机等待<br>(ms)</th>
      <th style="text-align:right">帧头收齐<br>(ms)</th>
      <th style="text-align:right">整帧收齐<br>(ms)</th>
      <th style="text-align:right">出口开始<br>(ms)</th>
      <th style="text-align:right">出口结束<br>(ms)</th>
      <th>转发结果</th><th>丢弃原因 / 说明</th>
    </tr></thead>
    <tbody>${rows}</tbody>
  </table>
  <p class="hint" style="margin:8px 2px 0">* 相机等待 = 实际入线起点 − 帧表填报的最早可开传时刻；实际入线起点即相机把该帧首字节送上入线的时刻（数据链路传播按原口径忽略，与交换机首字节到达同刻）。</p>`;
}

/* ---------------- 运行与事件绑定 ---------------- */

async function runSimulation({ scroll = true } = {}) {
  const seq = ++runSeq;
  const btn = $('#btn-run');
  const status = $('#run-status');
  btn.disabled = true;
  status.textContent = '正在按离散事件推演两种模式…';
  hideError();
  try {
    const resp = await fetch('/api/simulate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(collectPayload()),
    });
    const data = await resp.json().catch(() => null);
    if (seq !== runSeq) return; // 已有更新的一次运行，本次结果作废
    if (!resp.ok || !data) {
      showError((data && data.error) || `服务返回异常（HTTP ${resp.status}）`);
      return;
    }
    renderResults(data);
    const modeCount = data.results.fc ? '3 套（直通 / 收齐再发 / 入口流控）' : '2 模式';
    status.textContent = `完成：${data.results.cut.summary.total} 帧 × ${modeCount}`;
    if (scroll) {
      $('#results').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  } catch (err) {
    if (seq !== runSeq) return;
    showError(`无法连接仿真服务（${err.message}）。请确认 Flask 已启动（docker compose up 或 python app.py）。`);
  } finally {
    if (seq === runSeq) {
      btn.disabled = false;
      setTimeout(() => {
        if (seq === runSeq) status.textContent = '';
      }, 4000);
    }
  }
}

async function loadSampleAndRun() {
  try {
    const resp = await fetch('/api/sample');
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const sample = await resp.json();
    loadSample(sample);
    hideError();
    await runSimulation();
  } catch (err) {
    showError(`载入样例失败：${err.message}`);
  }
}

function wireEvents() {
  $('#btn-run').addEventListener('click', () => runSimulation());
  $('#btn-sample').addEventListener('click', loadSampleAndRun);
  $('#btn-clear').addEventListener('click', () => {
    state.frames = { A: [], B: [] };
    renderTables();
    hideError();
    $('#results').hidden = true;
    window.scrollTo({ top: 0, behavior: 'smooth' });
  });

  $$('[data-add]').forEach((btn) => btn.addEventListener('click', () => {
    const p = btn.dataset.add;
    state.frames[p].push({ id: ++state.uid, t: '', len: '1500', crc: true });
    renderTables(p);
    const input = $(`#tbody-${p} tr:last-child input[data-field="t"]`);
    if (input) input.focus();
  }));

  for (const p of ['A', 'B']) {
    const tbody = $(`#tbody-${p}`);
    const syncFromEvent = (e) => {
      const tr = e.target.closest('tr');
      if (!tr) return;
      const idx = Number(tr.dataset.idx);
      const field = e.target.dataset.field;
      const row = state.frames[p][idx];
      if (!row || !field) return;
      if (field === 'crc') {
        row.crc = e.target.value === 'true';
        e.target.classList.toggle('ok', row.crc);
        e.target.classList.toggle('bad', !row.crc);
      } else {
        row[field] = e.target.value;
      }
    };
    tbody.addEventListener('input', syncFromEvent);
    tbody.addEventListener('change', syncFromEvent);
    tbody.addEventListener('click', (e) => {
      const del = e.target.closest('[data-del]');
      if (!del) return;
      const idx = Number(del.dataset.idx);
      state.frames[p].splice(idx, 1);
      renderTables(p);
    });
  }

  $('#mode-tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('.tab');
    if (!tab || !lastResult) return;
    renderDetail(tab.dataset.mode);
  });

  for (const id of ['rate-a', 'rate-b', 'rate-e', 'slots']) {
    $(`#${id}`).addEventListener('input', () => {
      state.rates.a = $('#rate-a').value;
      state.rates.b = $('#rate-b').value;
      state.rates.e = $('#rate-e').value;
      state.slots = $('#slots').value;
    });
  }
  $$('input[name="policy"]').forEach((r) => r.addEventListener('change', () => {
    state.policy = r.value;
  }));

  // 入口流控表单
  $('#fc-enabled').addEventListener('change', () => {
    readFcFromForm();
    syncFcControls();
  });
  for (const id of ['fc-high', 'fc-low', 'fc-delay', 'fc-stagger']) {
    $(`#${id}`).addEventListener('input', () => readFcFromForm());
  }
  $$('input[name="fc-recovery"]').forEach((r) => r.addEventListener('change', () => {
    readFcFromForm();
    syncFcControls();
  }));
}

async function init() {
  wireEvents();
  renderTables();
  try {
    const resp = await fetch('/api/sample');
    if (resp.ok) {
      const sample = await resp.json();
      loadSample(sample);
    }
  } catch (_) {
    /* 离线/直开场景：保留空表，用户可手动添加 */
  }
  // 打开页面即按样例跑一遍，结果直接可见
  await runSimulation({ scroll: !initialRunDone });
  initialRunDone = true;
}

init();
