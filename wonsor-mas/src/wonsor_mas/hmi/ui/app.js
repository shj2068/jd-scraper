(function () {
  'use strict';

  var view = {
    data: null,
    revision: -1,
    pollTimer: null,
    es: null,
    tab: 'audit',
    auditFilter: '',
    lastError: ''
  };

  var ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  var TOKEN_SIGNERS = {
    L2: ['process_engineer', 'shift_confirm'],
    L3: ['process', 'production']
  };
  var SIGNER_LABELS = {
    process_engineer: '工艺工程师',
    shift_confirm: '当班确认',
    process: '工艺',
    production: '生产'
  };

  function $(id) { return document.getElementById(id); }

  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, function (ch) {
      return ESC_MAP[ch];
    });
  }

  function clip(text, max) {
    var s = String(text === null || text === undefined ? '' : text);
    return s.length > max ? s.slice(0, max) + '…' : s;
  }

  function fmtNum(value, digits) {
    var n = Number(value);
    return Number.isFinite(n) ? n.toFixed(digits === undefined ? 3 : digits) : '--';
  }

  function fmtSec(ms) {
    var n = Number(ms);
    return Number.isFinite(n) ? (n / 1000).toFixed(1) : '--';
  }

  function jsonText(value) {
    try { return JSON.stringify(value, null, 2); } catch (err) { return String(value); }
  }

  function renderHTML(el, html) {
    if (!el) return;
    if (el.__html === html) return;
    el.__html = html;
    el.innerHTML = html;
  }

  function toast(message, kind) {
    var box = $('toast-container');
    if (!box) return;
    var node = document.createElement('div');
    node.className = 'toast ' + (kind || 'info');
    node.textContent = String(message);
    box.appendChild(node);
    window.setTimeout(function () {
      if (node.parentNode) node.parentNode.removeChild(node);
    }, 4600);
  }

  // ------------------------------------------------------------------ 通信
  async function postCommand(action, payload) {
    try {
      var resp = await fetch('/api/command', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: action, payload: payload || {} })
      });
      var data;
      try { data = await resp.json(); } catch (err) { throw new Error('响应解析失败 (HTTP ' + resp.status + ')'); }
      if (data && typeof data === 'object') data.__httpStatus = resp.status;
      return data;
    } catch (err) {
      return { ok: false, error: (err && err.message) ? err.message : String(err), error_type: 'NetworkError' };
    }
  }

  function summarizeResult(action, result) {
    if (!result || typeof result !== 'object') return '已完成';
    var bits = [];
    function add(value) {
      if (value !== undefined && value !== null && String(value).trim() !== '') bits.push(String(value));
    }
    if (result.outcome) add(result.outcome);
    if (result.verdict) add('判定 ' + result.verdict);
    if (result.reason) add(result.reason);
    if (result.decision) add('决策 ' + result.decision);
    if (result.severity) add('严重度 ' + result.severity);
    if (result.status && !result.outcome) add('状态 ' + result.status);
    if (result.certain !== undefined) add(result.certain ? '有据可依' : '依据不足');
    if (result.passed !== undefined) add(result.passed ? '评估通过' : '评估未通过');
    if (result.auto_trigger !== undefined) add('自动触发 ' + (result.auto_trigger ? '开' : '关'));
    if (result.level && !result.outcome && !result.decision) add('等级 ' + result.level);
    if (result.agent_id) add(result.agent_id + (result.enabled ? ' 已启用' : ' 已停用'));
    if (action === 'evolve.tick' && result.count !== undefined) add('处理 ' + result.count + ' 项');
    if (result.token_id) add('令牌 ' + result.token_id);
    if (result.revoked) add('已撤销');
    if (result.frozen !== undefined) add(result.frozen ? '仍冻结' : '已解冻');
    return bits.length ? bits.join(' · ') : '已完成';
  }

  async function send(action, payload, opts) {
    opts = opts || {};
    var data = await postCommand(action, payload);
    var label = opts.label || action;
    if (data && data.ok) {
      if (data.state) applyState(data.state);
      if (opts.success !== false) toast(label + '：' + summarizeResult(action, data.result), 'ok');
      return data;
    }
    var message = (data && data.error) ? data.error : '操作失败';
    toast(label + '失败：' + message, 'error');
    return data || { ok: false, error: message };
  }

  // ------------------------------------------------------------------ 状态接入
  async function fetchState() {
    try {
      var resp = await fetch('/api/state', { cache: 'no-store' });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      var data = await resp.json();
      applyState(data);
      return true;
    } catch (err) {
      return false;
    }
  }

  function setConnection(kind, text) {
    var el = $('conn-pill');
    if (!el) return;
    el.textContent = text;
    el.className = 'pill ' + (kind === 'ok' ? 'pill-ok' : (kind === 'bad' ? 'pill-bad' : 'pill-warn'));
  }

  function startPolling() {
    if (view.pollTimer) return;
    view.pollTimer = window.setInterval(async function () {
      if (view.es && view.es.readyState === 1) return;
      await fetchState();
    }, 1500);
  }

  function stopPolling() {
    if (view.pollTimer) {
      window.clearInterval(view.pollTimer);
      view.pollTimer = null;
    }
  }

  function startStream() {
    if (typeof window.EventSource === 'undefined') {
      setConnection('warn', '轮询模式');
      startPolling();
      return;
    }
    try {
      var es = new EventSource('/api/stream');
      view.es = es;
      es.onopen = function () {
        stopPolling();
        setConnection('ok', '实时连接');
      };
      es.addEventListener('state', function (ev) {
        try {
          var data = JSON.parse(ev.data);
          applyState(data);
          setConnection('ok', '实时连接');
        } catch (err) { /* 忽略单帧解析失败，等待下一帧 */ }
      });
      es.onerror = function () {
        setConnection('warn', 'SSE 重连中…');
        startPolling();
      };
    } catch (err) {
      setConnection('warn', '轮询模式');
      startPolling();
    }
  }

  function applyState(data) {
    if (!data || typeof data !== 'object') return;
    if (typeof data.revision === 'number' && view.data && data.revision < view.revision) return;
    view.data = data;
    view.revision = typeof data.revision === 'number' ? data.revision : 0;
    if ($('fatal-banner')) $('fatal-banner').hidden = true;
    renderAll(data);
  }

  // ------------------------------------------------------------------ 渲染：顶栏 / KPI
  function renderHeader(data) {
    $('clock-value').textContent = fmtSec(data.clock_ms) + ' s';
    $('clock-value').title = data.clock_iso || '';
    $('rev-value').textContent = String(data.revision === undefined ? '-' : data.revision);
    var auditPill = $('audit-pill');
    auditPill.textContent = '审计链 ' + (data.audit_integrity ? '完整' : '异常') + ' · ' + (data.audit_records === undefined ? 0 : data.audit_records);
    auditPill.className = 'pill ' + (data.audit_integrity ? 'pill-ok' : 'pill-bad');

    var levelSel = $('level-select');
    var levels = Array.isArray(data.levels) ? data.levels : [];
    var levelSig = levels.join(',');
    if (levelSel.dataset.sig !== levelSig) {
      levelSel.innerHTML = levels.map(function (l) { return '<option value="' + esc(l) + '">' + esc(l) + '</option>'; }).join('');
      levelSel.dataset.sig = levelSig;
    }
    if (document.activeElement !== levelSel && levelSel.value !== data.level) levelSel.value = data.level;
    $('level-semantics').textContent = data.level_semantics || '';

    var sess = data.session || {};
    $('auto-confirm-toggle').checked = !!sess.auto_confirm;

    var simRunning = !!sess.sim_running;
    var simStatus = $('sim-status');
    simStatus.textContent = simRunning ? ('模拟运行 · ' + (sess.sim_seams || 0) + ' 条') : '模拟停止';
    simStatus.className = 'pill ' + (simRunning ? 'pill-ok' : 'pill-muted');
    $('sim-start').disabled = simRunning;
    $('sim-stop').disabled = !simRunning;
    var intervalEl = $('sim-interval');
    if (document.activeElement !== intervalEl) {
      var iv = Math.round(Number(sess.sim_interval_ms || 1000));
      if (Number.isFinite(iv) && Number(intervalEl.value) !== iv) intervalEl.value = String(iv);
    }

    var errText = sess.last_error || '';
    if (errText && errText !== view.lastError) toast('模拟错误：' + errText, 'error');
    view.lastError = errText;

    var frozen = !!data.frozen;
    var banner = $('freeze-banner');
    banner.hidden = !frozen;
    if (frozen) {
      $('freeze-reason').textContent = data.freeze_reason || '(未注明)';
      $('freeze-evidence').textContent = jsonText(data.freeze_evidence || {});
    }
  }

  function renderKpis(data) {
    var tokens = data.tokens || {};
    var activeParam = (tokens.param || []).filter(function (t) { return t.active; }).length;
    var activeEvo = (tokens.evolution || []).filter(function (t) { return t.active; }).length;
    var items = [
      { label: '红线冻结', value: data.frozen ? '冻结' : '正常', cls: data.frozen ? 'bad' : 'ok', foot: data.frozen ? (data.freeze_reason || '红线熔断') : '红线守护在线' },
      { label: '焊缝样本', value: data.archive_seams === undefined ? 0 : data.archive_seams, cls: '', foot: '展示最近 ' + (data.seams || []).length + ' 条' },
      { label: '目标任务', value: data.tasks_total === undefined ? 0 : data.tasks_total, cls: '', foot: '待人工 ' + (data.pending_human || []).length + ' 项' },
      { label: '待批建议', value: (data.suggestions || []).length, cls: (data.suggestions || []).length ? 'warn' : '', foot: 'param.suggest' },
      { label: '有效令牌', value: activeParam + activeEvo, cls: 'info', foot: '参数 ' + activeParam + ' / 进化 ' + activeEvo },
      { label: '现役模型', value: data.model_active || '--', cls: 'info', foot: (data.model_versions || []).length + ' 个版本' },
      { label: '实验样本', value: data.experiment_samples === undefined ? 0 : data.experiment_samples, cls: '', foot: '审计记录 ' + (data.audit_records || 0) },
      { label: '审计链', value: data.audit_integrity ? '完整' : '异常', cls: data.audit_integrity ? 'ok' : 'bad', foot: data.audit_integrity ? '哈希链校验通过' : '哈希链校验失败' }
    ];
    renderHTML($('kpi-strip'), items.map(function (k) {
      return '<div class="kpi"><div class="kpi-label">' + esc(k.label) + '</div>' +
        '<div class="kpi-value ' + k.cls + '" title="' + esc(k.value) + '">' + esc(k.value) + '</div>' +
        '<div class="kpi-foot" title="' + esc(k.foot) + '">' + esc(k.foot) + '</div></div>';
    }).join(''));
  }

  // ------------------------------------------------------------------ 渲染：图表 / 焊缝
  function verdictClass(verdict) {
    if (verdict === 'OK') return 'ok';
    if (verdict === 'NG') return 'bad';
    return 'warn';
  }

  function verdictBadge(verdict) {
    var cls = verdictClass(verdict);
    var kind = cls === 'ok' ? 'badge-ok' : (cls === 'bad' ? 'badge-bad' : 'badge-warn');
    return '<span class="badge ' + kind + '">' + esc(verdict || '--') + '</span>';
  }

  function renderChart(data) {
    var el = $('penetration-chart');
    var seams = Array.isArray(data.seams) ? data.seams : [];
    var win = Array.isArray(data.process_window_mm) ? data.process_window_mm : [1.0, 1.8];
    var card = data.card || {};
    $('chart-meta').textContent = '工艺窗口 ' + fmtNum(win[0], 2) + '–' + fmtNum(win[1], 2) + ' mm · 工艺卡 ' +
      (card.card_no || '--') + ' ' + (card.version || '') + ' · 展示最近 ' + seams.length + ' 条';
    if (!seams.length) {
      renderHTML(el, '<div class="chart-empty">暂无焊缝数据：点击“单步采集”或提交观测</div>');
      return;
    }
    var W = 680, H = 240, L = 50, R = 20, T = 18, B = 34;
    var vals = seams.map(function (s) { return Number(s.penetration_mm); }).filter(Number.isFinite);
    var all = vals.concat([Number(win[0]), Number(win[1])]);
    var lo = Math.min.apply(null, all.concat([0.9]));
    var hi = Math.max.apply(null, all.concat([2.0]));
    lo = Math.floor((lo - 0.12) * 10) / 10;
    hi = Math.ceil((hi + 0.12) * 10) / 10;
    if (hi - lo < 0.6) hi = lo + 0.6;
    var plotW = W - L - R, plotH = H - T - B;
    function xAt(i) { return seams.length === 1 ? L + plotW / 2 : L + (plotW * i) / (seams.length - 1); }
    function yAt(v) { return T + plotH * (1 - (v - lo) / (hi - lo)); }
    var parts = ['<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="焊缝熔深趋势图">'];
    var ticks = 5, t, val, y;
    for (t = 0; t <= ticks; t++) {
      val = lo + ((hi - lo) * t) / ticks;
      y = yAt(val);
      parts.push('<line x1="' + L + '" y1="' + y.toFixed(1) + '" x2="' + (W - R) + '" y2="' + y.toFixed(1) + '" stroke="#1d2f49" stroke-width="1"/>');
      parts.push('<text x="' + (L - 7) + '" y="' + (y + 3.5).toFixed(1) + '" text-anchor="end" fill="#7f95b3" font-size="10" font-family="monospace">' + val.toFixed(2) + '</text>');
    }
    var yTop = yAt(Number(win[1]));
    var yBot = yAt(Number(win[0]));
    parts.push('<rect x="' + L + '" y="' + yTop.toFixed(1) + '" width="' + plotW + '" height="' + Math.max(1, yBot - yTop).toFixed(1) + '" fill="rgba(52,211,153,0.10)"/>');
    parts.push('<line x1="' + L + '" y1="' + yTop.toFixed(1) + '" x2="' + (W - R) + '" y2="' + yTop.toFixed(1) + '" stroke="rgba(52,211,153,0.65)" stroke-dasharray="5 4" stroke-width="1"/>');
    parts.push('<line x1="' + L + '" y1="' + yBot.toFixed(1) + '" x2="' + (W - R) + '" y2="' + yBot.toFixed(1) + '" stroke="rgba(52,211,153,0.65)" stroke-dasharray="5 4" stroke-width="1"/>');
    parts.push('<text x="' + (W - R - 4) + '" y="' + (yTop + 11).toFixed(1) + '" text-anchor="end" fill="#6ee7b7" font-size="10">上限 ' + fmtNum(win[1], 2) + '</text>');
    parts.push('<text x="' + (W - R - 4) + '" y="' + (yBot - 4).toFixed(1) + '" text-anchor="end" fill="#6ee7b7" font-size="10">下限 ' + fmtNum(win[0], 2) + '</text>');
    var pts = seams.map(function (s, i) {
      var v = Number(s.penetration_mm);
      if (!Number.isFinite(v)) v = (lo + hi) / 2;
      return { x: xAt(i), y: yAt(v), s: s };
    });
    parts.push('<polyline points="' + pts.map(function (p) { return p.x.toFixed(1) + ',' + p.y.toFixed(1); }).join(' ') + '" fill="none" stroke="rgba(56,189,248,0.65)" stroke-width="1.6"/>');
    var step = Math.max(1, Math.ceil(seams.length / 8));
    seams.forEach(function (s, i) {
      if (i % step === 0 || i === seams.length - 1) {
        parts.push('<text x="' + xAt(i).toFixed(1) + '" y="' + (H - 12) + '" text-anchor="middle" fill="#7f95b3" font-size="9.5" font-family="monospace">' + esc(clip(s.seam_id || String(i + 1), 10)) + '</text>');
      }
    });
    pts.forEach(function (p) {
      var vc = verdictClass(p.s.verdict);
      var color = vc === 'ok' ? '#34d399' : (vc === 'bad' ? '#f87171' : '#fbbf24');
      var tip = (p.s.seam_id || '') + ' | 熔深 ' + fmtNum(p.s.penetration_mm, 3) + ' mm | ' + (p.s.verdict || '--') +
        ' | ' + (p.s.outcome || '') + ' | ' + (p.s.reason || '') + ' | ' + (p.s.attribution_category || '');
      parts.push('<circle cx="' + p.x.toFixed(1) + '" cy="' + p.y.toFixed(1) + '" r="4" fill="' + color + '" stroke="#08111f" stroke-width="1.2"><title>' + esc(tip) + '</title></circle>');
    });
    parts.push('</svg>');
    renderHTML(el, parts.join(''));
  }

  function renderSeams(data) {
    var seams = Array.isArray(data.seams) ? data.seams : [];
    $('seam-count').textContent = String(seams.length);
    $('archive-count').textContent = String(data.archive_seams === undefined ? 0 : data.archive_seams);
    var rows = seams.slice(-18).reverse().map(function (s) {
      var reason = [s.reason || '', s.attribution_category ? ('归因:' + s.attribution_category) : ''].filter(Boolean).join(' · ');
      var meta = s.degraded ? ' <span class="badge badge-warn">降级</span>' : '';
      return '<tr>' +
        '<td class="mono">' + esc(s.seam_id || '--') + meta + '</td>' +
        '<td class="mono">' + fmtNum(s.penetration_mm, 3) + '</td>' +
        '<td>' + verdictBadge(s.verdict) + '</td>' +
        '<td>' + esc(s.outcome || '--') + '<div class="cell-sub">' + esc(s.sa04_outcome || '') + '</div></td>' +
        '<td>' + esc(clip(reason || '--', 64)) + '</td>' +
        '<td class="mono">' + esc(s.model_version || '--') + '</td>' +
        '<td class="path-text">' + esc((s.path || []).join('→')) + '</td>' +
        '</tr>';
    }).join('');
    renderHTML($('seam-table-body'), rows || '<tr><td class="empty-row" colspan="7">暂无焊缝记录</td></tr>');
  }

  // ------------------------------------------------------------------ 渲染：产线 / 红线 / 令牌
  function renderPlant(data) {
    var plant = data.plant || {};
    var params = plant.params || {};
    var baseline = plant.baseline || {};
    var keys = Array.from(new Set(Object.keys(params).concat(Object.keys(baseline)))).sort();
    var paramHtml = keys.length ? keys.map(function (k) {
      var cur = Number(params[k]), base = Number(baseline[k]);
      var delta = (Number.isFinite(cur) && Number.isFinite(base)) ? cur - base : null;
      var cls = (delta !== null && Math.abs(delta) > 1e-9) ? 'up' : '';
      var deltaTxt = delta === null ? '' : (Math.abs(delta) <= 1e-9 ? 'Δ 0' : ('Δ ' + (delta > 0 ? '+' : '') + delta.toFixed(3)));
      return '<div class="kv-row"><span class="k">' + esc(k) + '</span>' +
        '<span class="v">' + fmtNum(cur, 3) + ' <span class="cell-sub">/ 基线 ' + fmtNum(base, 3) + '</span></span>' +
        '<span class="delta ' + cls + '">' + esc(deltaTxt) + '</span></div>';
    }).join('') : '<div class="item-meta">无参数数据</div>';
    renderHTML($('plant-params'), paramHtml);

    var logs = Array.isArray(plant.write_log) ? plant.write_log : [];
    renderHTML($('plant-write-log'), logs.length ? logs.map(function (entry) {
      var ok = entry && entry.ok !== false;
      return '<div class="item-card"><div class="item-head"><span class="item-title mono">' + esc((entry && entry.code) || 'write') + '</span>' +
        (ok ? '<span class="badge badge-ok">成功</span>' : '<span class="badge badge-bad">拒绝</span>') + '</div>' +
        '<pre class="code-block">' + esc(clip(JSON.stringify(entry), 360)) + '</pre></div>';
    }).join('') : '<div class="item-meta">暂无产线写入记录</div>');

    var serving = $('serving-pill');
    serving.textContent = plant.serving === false ? '产线离线' : '产线在线';
    serving.className = 'badge ' + (plant.serving === false ? 'badge-bad' : 'badge-ok');

    var rl = data.redlines || {};
    var r1 = rl.r1 || {};
    renderHTML($('r1-note'), '<strong>R-1 已执行</strong> · 离线专用子体：' + esc((r1.offline_only_agents || []).join(', ') || '--') +
      ' · 自进化：' + (r1.evolution_enabled ? '已启用' : '未启用') + '<br>' + esc(r1.note || ''));

    var r2 = rl.r2 || {};
    var limit2 = Number(r2.limit_mm);
    var lastBias = (r2.last_bias_mm === null || r2.last_bias_mm === undefined) ? NaN : Math.abs(Number(r2.last_bias_mm));
    var ratio2 = (Number.isFinite(limit2) && limit2 > 0 && Number.isFinite(lastBias)) ? Math.min(100, (lastBias / limit2) * 100) : 0;
    renderHTML($('r2-gauge'),
      '<div class="gauge-head"><span>R-2 偏置上限 ±' + fmtNum(limit2, 3) + ' mm</span>' +
      '<span>' + (r2.exceeded ? '<span class="badge badge-bad">超限</span>' : '<span class="badge badge-ok">正常</span>') + '</span></div>' +
      '<div class="gauge-track"><div class="gauge-fill ' + (r2.exceeded ? 'bad' : '') + '" style="width:' + ratio2.toFixed(1) + '%"></div></div>' +
      '<div class="gauge-meta">最新偏置 ' + (r2.last_bias_mm === null || r2.last_bias_mm === undefined ? '--' : fmtNum(r2.last_bias_mm, 4) + ' mm') +
      ' · 历史最大绝对偏置 ' + (r2.max_abs_bias_mm === null || r2.max_abs_bias_mm === undefined ? '--' : fmtNum(r2.max_abs_bias_mm, 4) + ' mm') + '</div>');

    var r3 = rl.r3 || {};
    var limit3 = Number(r3.limit_pct);
    var maxOff = Number(r3.max_abs_offset_pct);
    var ratio3 = (Number.isFinite(limit3) && limit3 > 0 && Number.isFinite(maxOff)) ? Math.min(100, (maxOff / limit3) * 100) : 0;
    var offsets = r3.offsets_pct || {};
    var offsetText = Object.keys(offsets).map(function (k) { return k + '=' + fmtNum(offsets[k], 2) + '%'; }).join(' · ') || '--';
    renderHTML($('r3-gauge'),
      '<div class="gauge-head"><span>R-3 累计偏移上限 ' + fmtNum(limit3, 1) + '%</span>' +
      '<span>' + (r3.exceeded ? '<span class="badge badge-bad">超限</span>' : '<span class="badge badge-ok">正常</span>') + '</span></div>' +
      '<div class="gauge-track"><div class="gauge-fill ' + (r3.exceeded ? 'bad' : '') + '" style="width:' + ratio3.toFixed(1) + '%"></div></div>' +
      '<div class="gauge-meta">最大累计偏移 ' + fmtNum(maxOff, 2) + '% · ' + esc(offsetText) + '</div>');

    renderTokens(data);
  }

  function renderTokens(data) {
    var tokens = data.tokens || {};
    var list = (tokens.param || []).concat(tokens.evolution || []);
    var html = list.length ? list.map(function (t) {
      var kind = t.kind === 'evolution' ? '进化' : '参数';
      var badge = t.active ? '<span class="badge badge-ok">有效</span>' : '<span class="badge badge-muted">已过期</span>';
      var scope = t.kind === 'evolution'
        ? (t.slot_id || t.subject || 'evolution')
        : ((t.level || '') + ' · ' + ((t.scope_dims || []).join(', ') || '--'));
      var maxDelta = t.max_delta ? clip(JSON.stringify(t.max_delta), 160) : '';
      return '<div class="item-card">' +
        '<div class="item-head"><span class="item-title mono">' + esc(t.token_id || '--') + '</span><span>' + badge + ' <span class="badge badge-info">' + esc(kind) + '</span></span></div>' +
        '<div class="item-meta">' + esc(scope) + ' · 签认 ' + esc((t.signers || []).join('+') || '--') +
        ' · 剩余 ' + (Math.max(0, Number(t.remaining_ms) || 0) / 1000).toFixed(0) + ' s · 到期 T+' + fmtSec(t.expires_at_ms) + ' s</div>' +
        (maxDelta ? '<div class="item-meta">范围 ' + esc(maxDelta) + '</div>' : '') +
        (t.note ? '<div class="item-meta">说明：' + esc(t.note) + '</div>' : '') +
        (t.active ? '<div class="item-actions"><button class="btn btn-small danger" type="button" data-token-revoke="' + esc(t.token_id) + '">撤销令牌</button></div>' : '') +
        '</div>';
    }).join('') : '<div class="item-meta">暂无令牌</div>';
    renderHTML($('token-list'), html);
  }

  function renderTokenSigners() {
    var levelSel = $('token-level');
    var level = levelSel ? levelSel.value : 'L2';
    var names = TOKEN_SIGNERS[level] || [];
    var el = $('token-signers');
    renderHTML(el, names.map(function (name) {
      return '<label class="ctrl-check"><input type="checkbox" class="token-signer" value="' + esc(name) + '">' +
        '<span>' + esc(name) + '（' + esc(SIGNER_LABELS[name] || '') + '）</span></label>';
    }).join('') + '<span class="item-meta">' + esc(level) + ' 需双签齐备方可签发</span>');
  }

  // ------------------------------------------------------------------ 渲染：人工关口 / 建议
  function capturePendingDrafts(el) {
    var drafts = {};
    Array.prototype.forEach.call(el.querySelectorAll('[data-pending-card]'), function (card) {
      var tid = card.getAttribute('data-task-id');
      var a = card.querySelector('[data-draft="approver"]');
      var n = card.querySelector('[data-draft="note"]');
      drafts[tid] = { approver: a ? a.value : '', note: n ? n.value : '' };
    });
    return drafts;
  }

  function renderPending(data) {
    var el = $('pending-list');
    var list = Array.isArray(data.pending_human) ? data.pending_human : [];
    var countEl = $('pending-count');
    countEl.textContent = list.length + ' 项';
    countEl.className = 'badge ' + (list.length ? 'badge-warn' : 'badge-muted');
    var sig = JSON.stringify(list);
    if (el.__sig === sig) return;
    var drafts = capturePendingDrafts(el);
    var html = list.length ? list.map(function (p) {
      var draft = drafts[p.task_id] || {};
      return '<div class="item-card pending-card" data-pending-card="1" data-task-id="' + esc(p.task_id) + '">' +
        '<div class="item-head"><span class="item-title">待确认 8D · 焊缝 ' + esc(p.seam_id || '--') + '</span>' +
        '<span><span class="badge badge-warn">PENDING_HUMAN</span> <span class="badge badge-info">归因 ' + esc(p.attribution_category || '--') + '</span></span></div>' +
        '<div class="item-meta">task ' + esc(p.task_id) + ' · 路径 ' + esc((p.path || []).join('→') || '--') + ' · 到达 T+' + fmtSec(p.arrived_at_ms) + ' s</div>' +
        '<div class="item-body">' + esc(p.outcome || '') + '</div>' +
        '<pre class="code-block">' + esc(p.eight_d_markdown || '') + '</pre>' +
        '<div class="form-row">' +
        '<label>确认人（当班确认）<input type="text" data-draft="approver" placeholder="例如：当班确认" autocomplete="off"></label>' +
        '<label>确认说明<input type="text" data-draft="note" placeholder="例如：同意加严抽检" autocomplete="off"></label>' +
        '</div>' +
        '<div class="item-actions"><button class="btn primary" type="button" data-confirm-task="' + esc(p.task_id) + '">确认并继续抽检排程</button></div>' +
        '</div>';
    }).join('') : '<div class="item-meta">当前没有待人工确认的任务。</div>';
    el.__sig = sig;
    el.__html = html;
    el.innerHTML = html;
    Array.prototype.forEach.call(el.querySelectorAll('[data-pending-card]'), function (card) {
      var tid = card.getAttribute('data-task-id');
      var draft = drafts[tid];
      if (!draft) return;
      var a = card.querySelector('[data-draft="approver"]');
      var n = card.querySelector('[data-draft="note"]');
      if (a) a.value = draft.approver || '';
      if (n) n.value = draft.note || '';
    });
  }

  function renderSuggestions(data) {
    var list = Array.isArray(data.suggestions) ? data.suggestions : [];
    var html = list.length ? list.map(function (s) {
      var lines = '';
      if (s.changes && typeof s.changes === 'object') {
        lines = Object.keys(s.changes).map(function (k) {
          var c = s.changes[k];
          if (c && typeof c === 'object') {
            return k + ': ' + c.from + ' -> ' + c.to + ' (Δ ' + c.delta + ', ' + c.pct + '%)';
          }
          return k + ': ' + JSON.stringify(c);
        }).join('\n');
      }
      return '<div class="item-card">' +
        '<div class="item-head"><span class="item-title">焊缝 ' + esc(s.seam_id || '--') + ' · 参数建议</span>' +
        '<span><span class="badge badge-warn">待审批</span> <span class="badge badge-info">' + esc(s.suggested_level || '--') + '</span></span></div>' +
        '<div class="item-meta">原因 ' + esc(s.reason || '--') + ' · 依据 ' + esc(s.basis || '--') + ' · change #' + esc(s.change_seq === undefined ? '--' : s.change_seq) + '</div>' +
        (lines ? '<pre class="code-block">' + esc(lines) + '</pre>' : '') +
        (s.worst_consequence ? '<div class="item-body">最坏后果：' + esc(s.worst_consequence) + '</div>' : '') +
        '</div>';
    }).join('') : '<div class="item-meta">暂无待审批建议。</div>';
    renderHTML($('suggestion-list'), html);
  }

  // ------------------------------------------------------------------ 渲染：子智能体 / 问答
  function renderAgents(data) {
    var agents = Array.isArray(data.agents) ? data.agents : [];
    var html = agents.map(function (a) {
      var st = a.status || (a.enabled ? 'online' : 'disabled');
      var badge = st === 'disabled'
        ? '<span class="badge badge-bad">已停用</span>'
        : (st === 'offline_only' ? '<span class="badge badge-violet">离线专用</span>' : '<span class="badge badge-ok">在线</span>');
      var last = a.last_task_id
        ? '<div class="agent-meta">最近 ' + esc(a.last_task_id) + ' · ' + esc(a.last_status || '') + ' · ' + esc(a.last_outcome || '') + '</div>'
        : '<div class="agent-meta">尚无任务记录</div>';
      return '<div class="agent-card ' + (st === 'disabled' ? 'disabled' : '') + ' ' + (st === 'offline_only' ? 'offline-only' : '') + '">' +
        '<div class="agent-head"><div><span class="agent-id">' + esc(a.id) + '</span> <span class="agent-name">' + esc(a.name || '') + '</span></div>' + badge + '</div>' +
        '<div class="agent-question">' + esc(a.question || '') + '</div>' +
        '<div class="agent-meta"><span>v' + esc(a.version || '-') + '</span><span>' + fmtNum(a.nominal_latency_ms, 0) + ' ms</span>' +
        '<span>GPU ' + fmtNum(a.gpu_pct, 1) + '%</span><span>' + (a.uses_llm ? 'LLM' : '本地') + '</span><span>心跳 ' + (a.heartbeats || 0) + '</span></div>' +
        last +
        '<div class="agent-foot"><span class="item-meta">' + (a.offline_only ? '离线影子，只读现役' : (a.enabled ? '参与在线编排' : '已从编排停用')) + '</span>' +
        '<button class="btn btn-small ' + (a.enabled ? 'danger' : 'primary') + '" type="button" data-agent-set="' + esc(a.id) + '" data-agent-enable="' + (a.enabled ? 'false' : 'true') + '">' +
        (a.enabled ? '停用' : '启用') + '</button></div></div>';
    }).join('');
    renderHTML($('agent-grid'), html || '<div class="item-meta">暂无子智能体数据</div>');
  }

  function citationLine(c) {
    return typeof c === 'string' ? c : JSON.stringify(c);
  }

  function renderAnswers(data) {
    var list = Array.isArray(data.answers) ? data.answers : [];
    var html = list.length ? list.map(function (a) {
      var citations = Array.isArray(a.citations) ? a.citations : [];
      return '<div class="item-card ' + (a.certain ? 'alert-ok' : '') + '">' +
        '<div class="item-head"><span class="item-title">' + esc(a.query || '--') + '</span>' +
        (a.certain ? '<span class="badge badge-ok">有据可依</span>' : '<span class="badge badge-warn">依据不足</span>') + '</div>' +
        '<div class="item-meta">提问人 ' + esc(a.requester || '--') + ' · T+' + fmtSec(a.at_ms) + ' s · ' + esc(a.outcome || '') + '</div>' +
        '<div class="item-body answer-text">' + esc(a.answer || '') + '</div>' +
        (citations.length ? '<div style="margin-top:6px">' + citations.map(function (c) { return '<div class="citation">' + esc(citationLine(c)) + '</div>'; }).join('') + '</div>' : '<div class="item-meta" style="margin-top:5px">无检索引用</div>') +
        '</div>';
    }).join('') : '<div class="item-meta">暂无问答记录。</div>';
    renderHTML($('qa-answers'), html);
  }

  // ------------------------------------------------------------------ 渲染：漂移 / 标定
  function alertLine(alert) {
    if (!alert || typeof alert !== 'object') return '';
    var bits = [];
    ['metric', 'value', 'threshold', 'severity', 'category', 'reject_rate'].forEach(function (k) {
      if (alert[k] !== undefined && alert[k] !== null) bits.push(k + '=' + alert[k]);
    });
    return bits.length ? bits.join(' · ') : clip(JSON.stringify(alert), 160);
  }

  function renderDrift(data) {
    var list = Array.isArray(data.drift) ? data.drift : [];
    var html = list.length ? list.map(function (d) {
      var alert = d.alert || {};
      var sev = alert.severity || '';
      var sevBadge = sev ? '<span class="badge ' + (sev === 'high' ? 'badge-bad' : (sev === 'medium' ? 'badge-warn' : 'badge-info')) + '">' + esc(sev) + '</span>' : '';
      var line = alertLine(alert);
      return '<div class="item-card ' + (sev === 'high' ? 'alert-bad' : '') + '">' +
        '<div class="item-head"><span class="item-title">' + esc(d.outcome || d.status || '漂移事件') + '</span><span>' + sevBadge + '</span></div>' +
        '<div class="item-meta">task ' + esc(d.task_id || '--') + ' · T+' + fmtSec(d.at_ms) + ' s' + (line ? ' · ' + esc(line) : '') + '</div>' +
        (d.recommendation ? '<div class="item-body">建议：' + esc(d.recommendation) + '</div>' : '') +
        (d.rolled_back_to ? '<div class="item-meta">已回滚至 ' + esc(d.rolled_back_to) + '</div>' : '') +
        '<details><summary>告警与分析</summary><pre class="code-block">' + esc(jsonText({ alert: d.alert, analysis: d.analysis })) + '</pre></details>' +
        '</div>';
    }).join('') : '<div class="item-meta">暂无漂移告警记录。</div>';
    renderHTML($('drift-history'), html);
  }

  function renderCalibration(data) {
    var list = Array.isArray(data.calibration) ? data.calibration : [];
    var html = list.length ? list.map(function (c) {
      var cal = c.calibration || {};
      var metrics = cal.metrics || {};
      var vd = c.version_decision || {};
      var verdictCls = c.outcome === '进入灰度' ? 'alert-ok' : '';
      var decision = vd.decision || vd.outcome || '';
      return '<div class="item-card ' + verdictCls + '">' +
        '<div class="item-head"><span class="item-title">' + esc(c.outcome || c.status || '标定事件') + '</span>' +
        '<span>' + (c.degraded ? '<span class="badge badge-warn">降级</span> ' : '') + '<span class="badge badge-info mono">' + esc(c.candidate_version || '--') + '</span></span></div>' +
        '<div class="item-meta">task ' + esc(c.task_id || '--') + ' · T+' + fmtSec(c.at_ms) + ' s · MAE ' + fmtNum(metrics.mae_mm, 3) +
        ' mm · 一致率 ' + fmtNum(metrics.agreement, 3) + ' · 样本 ' + esc(cal.sample_count === undefined ? '--' : cal.sample_count) + '</div>' +
        (decision ? '<div class="item-body">版本决策：' + esc(decision) + (vd.reason ? ' · ' + esc(vd.reason) : '') + '</div>' : '') +
        '<details><summary>标定与版本决策详情</summary><pre class="code-block">' + esc(jsonText({ calibration: c.calibration, version_decision: c.version_decision, shadow: c.shadow })) + '</pre></details>' +
        '</div>';
    }).join('') : '<div class="item-meta">暂无标定记录。</div>';
    renderHTML($('cal-history'), html);
  }

  // ------------------------------------------------------------------ 渲染：自进化
  function renderRollbackOptions(evo) {
    var sel = $('evo-rollback-slot');
    if (!sel) return;
    var prev = sel.value;
    var slots = Array.isArray(evo.slots) ? evo.slots : [];
    var sig = slots.map(function (s) { return s.slot_id + ':' + (s.active_version || ''); }).join('|');
    if (sel.dataset.sig === sig) return;
    sel.innerHTML = slots.map(function (s) {
      return '<option value="' + esc(s.slot_id) + '">' + esc(s.slot_id) + ' · ' + esc(s.active_version || '--') + '</option>';
    }).join('');
    sel.dataset.sig = sig;
    if (prev && slots.some(function (s) { return s.slot_id === prev; })) {
      sel.value = prev;
    } else {
      var preferred = slots.find(function (s) { return typeof s.active_version === 'string' && /-r([2-9]|[1-9][0-9])$/.test(s.active_version); }) ||
        slots.find(function (s) { return s.slot_id === 'prompt:SA-06:knowledge_qa'; }) || slots[0];
      if (preferred) sel.value = preferred.slot_id;
    }
  }

  function renderCandidates(evo, enabled) {
    var list = Array.isArray(evo.candidates) ? evo.candidates : [];
    var html = list.length ? list.map(function (c) {
      var ev = c.eval || {};
      var status = String(c.status || '');
      var promoted = status === 'promoted' || status === 'active';
      var statusCls = status === 'shadow_passed' ? 'badge-ok' : (promoted ? 'badge-info' : (status === 'manual_queue' ? 'badge-warn' : 'badge-muted'));
      var statusLabel = status === 'shadow_passed' ? '影子评估通过' : (promoted ? '已转正' : (status === 'manual_queue' ? '待人工转正' : (status || '未知')));
      var failures = Array.isArray(ev.hard_failures) ? ev.hard_failures : [];
      var regressions = Array.isArray(ev.regressions) ? ev.regressions : [];
      var evalBadge = ev.passed === true
        ? '<span class="badge badge-ok">评估通过</span>'
        : (ev.passed === false ? '<span class="badge badge-bad">评估未通过</span>' : '<span class="badge badge-muted">未评估</span>');
      var delta = '';
      if (ev.delta && typeof ev.delta === 'object') {
        delta = Object.keys(ev.delta).map(function (k) {
          var v = ev.delta[k];
          return k + ': ' + (typeof v === 'number' ? v.toFixed(4) : String(v));
        }).join(' · ');
      }
      var actionDisabled = enabled ? '' : 'disabled';
      var promoteDisabled = (!enabled || promoted) ? 'disabled' : '';
      var promotionText = '';
      if (c.promotion && typeof c.promotion === 'object' && Object.keys(c.promotion).length) {
        promotionText = '<div class="item-meta">转正记录：' + esc(clip(JSON.stringify(c.promotion), 200)) + '</div>';
      }
      return '<div class="item-card evo-candidate">' +
        '<div class="item-head"><span class="item-title mono">' + esc(c.candidate_version || c.candidate_id || '--') + '</span>' +
        '<span><span class="badge ' + statusCls + '">' + esc(statusLabel) + '</span> ' +
        '<span class="badge ' + (c.risk_class === 'A' ? 'badge-warn' : 'badge-info') + '">风险 ' + esc(c.risk_class || '-') + '</span></span></div>' +
        '<div class="item-meta">' + esc(c.candidate_id || '--') + ' · 槽位 ' + esc(c.slot_id || '--') + ' · 运行 ' + (c.run_count || 0) +
        ' 次 · 创建 T+' + fmtSec(c.created_at_ms) + ' s · 评估 T+' + fmtSec(c.evaluated_at_ms) + ' s</div>' +
        '<div class="item-body">' + esc(c.rationale || '') + '</div>' +
        '<div class="item-meta" style="margin-top:4px">' + evalBadge + ' ' + esc(ev.annotation || '') +
        (failures.length ? ' · 硬失败 ' + failures.length : '') + (regressions.length ? ' · 回归 ' + regressions.length : '') + '</div>' +
        (delta ? '<div class="item-meta">Δ ' + esc(delta) + '</div>' : '') +
        ((failures.length || regressions.length) ? '<pre class="code-block">' + esc(jsonText({ hard_failures: failures, regressions: regressions })) + '</pre>' : '') +
        promotionText +
        '<details><summary>候选内容 / 评估报告 / 证据</summary><pre class="code-block">' +
        esc(jsonText({ proposed_content: c.proposed_content, evidence: c.evidence, guard: c.guard, eval: c.eval })) + '</pre></details>' +
        '<div class="item-actions">' +
        '<button class="btn btn-small" type="button" data-evo-evaluate="' + esc(c.candidate_id) + '" ' + actionDisabled + '>重新评估</button>' +
        '<button class="btn btn-small" type="button" data-evo-promote-request="' + esc(c.candidate_id) + '" ' + promoteDisabled + '>转正申请（入人工队列）</button>' +
        '<button class="btn btn-small primary" type="button" data-evo-promote-signed="' + esc(c.candidate_id) + '" ' + promoteDisabled + '>双签转正</button>' +
        '</div></div>';
    }).join('') : '<div class="item-meta">暂无候选。可点击“注入 30 条问答反馈”触发自动候选，或“触发候选评估”。</div>';
    renderHTML($('evo-candidates'), html);
  }

  function renderEvolution(data) {
    var evo = data.evolution || {};
    var enabled = !!evo.enabled;
    var pill = $('evo-enabled-pill');
    pill.textContent = enabled ? ('自进化已启用 · ' + (evo.auto_promote ? '自动转正' : '手工转正')) : '自进化未启用';
    pill.className = 'badge ' + (enabled ? 'badge-ok' : 'badge-muted');
    $('evo-disabled-note').hidden = enabled;

    var auto = $('evo-auto-trigger-toggle');
    auto.checked = !!evo.auto_trigger;
    auto.disabled = !enabled;
    ['evo-feedback-btn', 'evo-tick-btn', 'evo-guard-btn', 'evo-rollback-btn'].forEach(function (id) {
      var el = $(id);
      if (el) el.disabled = !enabled;
    });

    $('evo-feedback-count').textContent = String(evo.feedback_count === undefined ? 0 : evo.feedback_count);
    $('evo-candidates-total').textContent = String(evo.candidates_total === undefined ? 0 : evo.candidates_total);
    var pers = evo.persistence || {};
    $('evo-persistence').textContent = pers.enabled
      ? ((pers.integrity === false || pers.tampered) ? '落盘（异常）' : '落盘（完整）')
      : '内存';

    var wm = evo.auto_trigger_watermarks || {};
    var wmKeys = Object.keys(wm).sort();
    renderHTML($('evo-watermarks'), wmKeys.length ? wmKeys.map(function (k) {
      return '<div class="kv-row"><span class="k mono">' + esc(k) + '</span><span class="v">' + esc(String(wm[k])) + '</span></div>';
    }).join('') : '<div class="item-meta">暂无自动触发水位（反馈累计达到阈值后生成候选）。</div>');

    var slots = Array.isArray(evo.slots) ? evo.slots : [];
    var slotRows = slots.map(function (s) {
      var active = s.active_version || '';
      var activeContent = '';
      if (s.active_content !== undefined && s.active_content !== null) {
        activeContent = typeof s.active_content === 'string' ? s.active_content : JSON.stringify(s.active_content);
      }
      var riskCls = s.risk_class === 'A' ? 'badge-warn' : 'badge-info';
      var ready = s.ready ? '<span class="badge badge-ok">就绪</span>' : '<span class="badge badge-muted">未就绪</span>';
      return '<tr>' +
        '<td><div class="mono">' + esc(s.slot_id || '--') + '</div><div class="slot-more" title="' + esc(s.description || '') + '">' + esc(clip(s.description || '', 66)) + '</div></td>' +
        '<td><span class="badge ' + riskCls + '">' + esc(s.risk_class || '-') + '</span></td>' +
        '<td><div class="mono">' + esc(active || '--') + '</div>' +
        (activeContent ? '<div class="slot-more" title="' + esc(activeContent) + '">' + esc(clip(activeContent, 44)) + '</div>' : '') + '</td>' +
        '<td class="mono">' + esc(String(s.related_feedback === undefined ? 0 : s.related_feedback)) + ' / ' + esc(String(s.threshold === undefined ? '--' : s.threshold)) + '</td>' +
        '<td>' + ready + '</td>' +
        '<td><button class="btn btn-small" type="button" data-evo-tick-slot="' + esc(s.slot_id || '') + '" ' + (enabled ? '' : 'disabled') + '>评估</button></td>' +
        '</tr>';
    }).join('');
    renderHTML($('evo-slots-body'), slotRows || '<tr><td class="empty-row" colspan="6">暂无槽位</td></tr>');

    renderRollbackOptions(evo);
    renderCandidates(evo, enabled);

    var mq = Array.isArray(evo.manual_queue) ? evo.manual_queue : [];
    renderHTML($('evo-manual-queue'), mq.length ? mq.map(function (item) {
      var text = typeof item === 'string' ? item : JSON.stringify(item);
      return '<div class="item-card"><div class="item-meta mono">' + esc(clip(text, 420)) + '</div></div>';
    }).join('') : '<div class="item-meta">暂无人工队列条目。</div>');

    var events = Array.isArray(evo.events) ? evo.events : [];
    renderHTML($('evo-events'), events.length ? events.map(function (e) {
      return '<div class="item-card"><pre class="code-block">' + esc(clip(JSON.stringify(e), 460)) + '</pre></div>';
    }).join('') : '<div class="item-meta">暂无进化事件。</div>');

    var feedback = Array.isArray(evo.feedback_recent) ? evo.feedback_recent : [];
    renderHTML($('evo-feedback-recent'), feedback.length ? feedback.map(function (f) {
      return '<div class="item-card"><pre class="code-block">' + esc(clip(JSON.stringify(f), 360)) + '</pre></div>';
    }).join('') : '<div class="item-meta">暂无最近反馈。</div>');
  }

  // ------------------------------------------------------------------ 渲染：记录区
  function taskStatusBadge(status) {
    var cls = 'badge-muted';
    if (status === 'SUCCEEDED') cls = 'badge-ok';
    else if (status === 'FAILED') cls = 'badge-bad';
    else if (status === 'DEGRADED' || status === 'PENDING_HUMAN') cls = 'badge-warn';
    else if (status === 'RUNNING') cls = 'badge-info';
    return '<span class="badge ' + cls + '">' + esc(status || '--') + '</span>';
  }

  function renderAudit(data) {
    var filter = view.auditFilter.trim().toLowerCase();
    var records = Array.isArray(data.audit) ? data.audit : [];
    if (filter) {
      records = records.filter(function (r) {
        var hay = [r.actor, r.action, r.trace_key, r.evidence_id, r.record_hash, JSON.stringify(r.detail || {})].join(' ').toLowerCase();
        return hay.indexOf(filter) !== -1;
      });
    }
    var html = records.length ? records.map(function (r) {
      var detail = JSON.stringify(r.detail || {});
      return '<tr><td class="mono">' + esc(r.seq) + '</td><td class="mono">' + fmtNum(r.executed_at_ms, 0) + '</td>' +
        '<td>' + esc(r.actor) + '</td><td><span class="badge badge-info">' + esc(r.action) + '</span></td>' +
        '<td class="path-text">' + esc(clip(r.trace_key, 60)) + '</td><td class="mono">' + esc(r.record_hash || '') + '</td>' +
        '<td class="path-text" title="' + esc(clip(detail, 500)) + '">' + esc(clip(detail, 220)) + '</td></tr>';
    }).join('') : '<tr><td class="empty-row" colspan="7">没有匹配的审计记录</td></tr>';
    renderHTML($('audit-body'), html);
    var badge = $('audit-integrity-badge');
    badge.textContent = data.audit_integrity ? '哈希链完整' : '哈希链异常';
    badge.className = 'badge ' + (data.audit_integrity ? 'badge-ok' : 'badge-bad');
  }

  function renderTasks(data) {
    var tasks = Array.isArray(data.tasks) ? data.tasks : [];
    var html = tasks.map(function (t) {
      return '<tr><td class="mono">' + esc(t.task_id || '--') + '</td><td>' + esc(t.event_type || '--') + '</td>' +
        '<td>' + esc(t.task_type || '--') + '</td><td>' + taskStatusBadge(t.status) + '</td>' +
        '<td class="mono">' + esc(t.seam_id || '--') + '</td><td>' + esc(t.outcome || '--') + '</td>' +
        '<td class="path-text">' + esc((t.path || []).join(' → ')) + '</td>' +
        '<td>' + (t.degraded ? '<span class="badge badge-warn">降级</span>' : '<span class="badge badge-muted">正常</span>') + '</td></tr>';
    }).join('');
    renderHTML($('tasks-body'), html || '<tr><td class="empty-row" colspan="8">暂无任务</td></tr>');
  }

  function renderMessages(data) {
    var list = Array.isArray(data.messages) ? data.messages : [];
    var html = list.length ? list.map(function (m) {
      return '<div class="item-card">' +
        '<div class="item-head"><span class="item-title mono">' + esc(m.contract || '--') + ' <span class="badge badge-info">v' + esc(m.version || '') + '</span></span>' +
        '<span class="item-meta">' + esc(m.producer || '--') + ' · T+' + fmtSec(m.created_at_ms) + ' s</span></div>' +
        '<div class="item-meta">' + esc(m.message_id || '--') + ' · seam ' + esc(m.seam_id || '--') + ' · task ' + esc(m.task_id || '--') + '</div>' +
        '<pre class="code-block">' + esc(clip(JSON.stringify(m.payload || {}), 650)) + '</pre></div>';
    }).join('') : '<div class="item-meta">暂无总线消息。</div>';
    renderHTML($('messages-list'), html);
  }

  function renderGates(data) {
    var gates = Array.isArray(data.gate_decisions) ? data.gate_decisions : [];
    var html = gates.length ? gates.map(function (g) {
      var outcomes = Array.isArray(g.outcomes) ? g.outcomes : [];
      return '<div class="item-card">' +
        '<div class="item-head"><span class="item-title">' + esc(g.seam_id || '--') + ' · ' + esc(g.decision || '--') + '</span>' +
        '<span>' + (g.allowed ? '<span class="badge badge-ok">允许</span>' : '<span class="badge badge-warn">拒绝/排队</span>') +
        (g.freeze_requested ? ' <span class="badge badge-bad">请求冻结</span>' : '') +
        ' <span class="badge badge-muted">' + esc(g.level || '') + '</span></span></div>' +
        '<div class="item-meta">' + esc(g.reason || '--') + ' · T+' + fmtSec(g.at_ms) + ' s</div>' +
        '<div class="item-body">' + outcomes.map(function (o) {
          return '<span class="badge ' + (o.passed ? 'badge-ok' : 'badge-bad') + '" title="' + esc((o.reason || '') + ' ' + JSON.stringify(o.evidence || {})) + '">' +
            esc(o.gate || '') + ' ' + esc(o.decision || '') + '</span>';
        }).join(' ') + '</div></div>';
    }).join('') : '<div class="item-meta">暂无门禁决策记录。</div>';
    renderHTML($('gate-list'), html);

    var parts = [];
    (Array.isArray(data.vetoes) ? data.vetoes : []).forEach(function (v) {
      parts.push('<div class="item-card alert-bad"><div class="item-head"><span class="item-title">否决记录</span></div>' +
        '<pre class="code-block">' + esc(clip(JSON.stringify(v), 600)) + '</pre></div>');
    });
    (Array.isArray(data.freeze_log) ? data.freeze_log : []).forEach(function (f) {
      parts.push('<div class="item-card"><div class="item-head"><span class="item-title">冻结记录</span>' +
        '<span class="item-meta">T+' + fmtSec(f.at_ms) + ' s</span></div>' +
        '<div class="item-body">' + esc(f.reason || '') + '</div>' +
        '<pre class="code-block">' + esc(clip(JSON.stringify(f.evidence || {}), 400)) + '</pre></div>');
    });
    renderHTML($('veto-list'), parts.length ? parts.join('') : '<div class="item-meta">暂无否决或冻结记录。</div>');
  }

  function renderAll(data) {
    renderHeader(data);
    renderKpis(data);
    renderChart(data);
    renderSeams(data);
    renderPlant(data);
    renderPending(data);
    renderSuggestions(data);
    renderAgents(data);
    renderAnswers(data);
    renderDrift(data);
    renderCalibration(data);
    renderEvolution(data);
    renderAudit(data);
    renderTasks(data);
    renderMessages(data);
    renderGates(data);
  }

  // ------------------------------------------------------------------ 动作触发
  function setTab(name) {
    view.tab = name;
    Array.prototype.forEach.call(document.querySelectorAll('[data-tab]'), function (btn) {
      btn.classList.toggle('active', btn.getAttribute('data-tab') === name);
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-tab-panel]'), function (panel) {
      panel.hidden = panel.getAttribute('data-tab-panel') !== name;
    });
  }

  function submitQa() {
    var query = $('qa-input').value.trim();
    var requester = $('qa-requester').value.trim() || 'operator';
    if (!query) { toast('请输入工艺问题', 'error'); return; }
    send('knowledge.ask', { query: query, requester: requester }, { label: '知识问答' }).then(function (res) {
      if (res && res.ok) $('qa-input').value = '';
    });
  }

  function submitObservation() {
    var mean = Number($('obs-mean').value);
    var std = Number($('obs-std').value);
    var loss = Number($('obs-loss').value);
    if (!Number.isFinite(mean)) { toast('Keyhole 均值必须是数字', 'error'); return; }
    if (!Number.isFinite(std) || std < 0) { toast('标准差必须是非负数字', 'error'); return; }
    if (!Number.isFinite(loss) || loss < 0 || loss > 1) { toast('信号丢失率必须在 0~1 之间', 'error'); return; }
    var payload = {
      keyhole_mean_mm: mean,
      keyhole_std_mm: std,
      signal_loss_ratio: loss,
      use_token: $('obs-use-token').checked
    };
    var seamId = $('obs-seam-id').value.trim();
    if (seamId) payload.seam_id = seamId;
    send('observation.submit', payload, { label: '焊缝观测' }).then(function (res) {
      if (res && res.ok) $('obs-seam-id').value = '';
    });
  }

  function applyObsQuick(kind) {
    var preset = {
      ok: { mean: '1.20', std: '0.04', loss: '0' },
      edge: { mean: '1.60', std: '0.04', loss: '0' },
      ng: { mean: '0.85', std: '0.04', loss: '0' },
      lost: { mean: '1.20', std: '0.04', loss: '0.7' }
    }[kind];
    if (!preset) return;
    $('obs-seam-id').value = '';
    $('obs-mean').value = preset.mean;
    $('obs-std').value = preset.std;
    $('obs-loss').value = preset.loss;
    $('obs-use-token').checked = true;
    submitObservation();
  }

  function submitDrift() {
    var metrics;
    try { metrics = JSON.parse($('drift-metrics').value); } catch (err) {
      toast('指标必须是合法 JSON', 'error');
      return;
    }
    if (!metrics || typeof metrics !== 'object' || Array.isArray(metrics)) {
      toast('指标必须是 JSON 对象', 'error');
      return;
    }
    send('drift.alert', { metrics: metrics }, { label: '漂移告警' });
  }

  function applyCalPreset(kind) {
    if (kind === 'good') {
      $('cal-mae').value = '0.08';
      $('cal-agreement').value = '0.94';
      $('cal-samples').value = '320';
    } else {
      $('cal-mae').value = '0.25';
      $('cal-agreement').value = '0.80';
      $('cal-samples').value = '120';
    }
    $('cal-version').value = '';
    submitCalibration();
  }

  function submitCalibration() {
    var mae = Number($('cal-mae').value);
    var agreement = Number($('cal-agreement').value);
    var samples = Number($('cal-samples').value);
    if (!Number.isFinite(mae) || !Number.isFinite(agreement) || !Number.isFinite(samples)) {
      toast('标定参数必须是数字', 'error');
      return;
    }
    var payload = { mae_mm: mae, agreement: agreement, sample_count: samples };
    var version = $('cal-version').value.trim();
    if (version) payload.version = version;
    send('calibration.submit', payload, { label: '标定提交' }).then(function (res) {
      if (res && res.ok) $('cal-version').value = '';
    });
  }

  function grantToken() {
    var level = $('token-level').value;
    var signers = Array.prototype.slice.call(document.querySelectorAll('#token-signers .token-signer:checked')).map(function (cb) { return cb.value; });
    var changes;
    try { changes = JSON.parse($('token-changes').value); } catch (err) {
      toast('允许增量必须是合法 JSON', 'error');
      return;
    }
    if (!changes || typeof changes !== 'object' || Array.isArray(changes)) {
      toast('允许增量必须是 JSON 对象', 'error');
      return;
    }
    var ttl = Number($('token-ttl').value);
    if (!Number.isFinite(ttl) || ttl <= 0) { toast('TTL 必须是正数（毫秒）', 'error'); return; }
    var payload = {
      level: level,
      signers: signers,
      changes: changes,
      ttl_ms: ttl,
      note: $('token-note').value.trim()
    };
    send('token.grant', payload, { label: '双签授权' }).then(function (res) {
      if (res && res.ok) $('token-note').value = '';
    });
  }

  function confirmTask(btn) {
    var card = btn.closest('[data-pending-card]');
    if (!card) return;
    var taskId = btn.getAttribute('data-confirm-task');
    var approverEl = card.querySelector('[data-draft="approver"]');
    var noteEl = card.querySelector('[data-draft="note"]');
    var approver = approverEl ? approverEl.value.trim() : '';
    var note = noteEl ? noteEl.value.trim() : '';
    if (!approver) { toast('请填写确认人（当班确认）', 'error'); return; }
    send('task.confirm', { task_id: taskId, approver: approver, note: note }, { label: '人工确认 8D' });
  }

  function promoteSigned(candidateId) {
    var selected = Array.prototype.slice.call(document.querySelectorAll('.evo-signer:checked')).map(function (cb) { return cb.value; });
    if (selected.indexOf('process') === -1 || selected.indexOf('production') === -1) {
      toast('双签转正需同时勾选 process 与 production', 'error');
      return;
    }
    send('evolve.promote', { candidate_id: candidateId, approvers: selected }, { label: '双签转正' });
  }

  function doRollback() {
    var slot = $('evo-rollback-slot').value;
    var approver = $('evo-rollback-approver').value.trim();
    var reason = $('evo-rollback-reason').value.trim() || 'hmi_manual_rollback';
    if (!slot) { toast('请选择回滚槽位', 'error'); return; }
    if (!approver) { toast('请填写回滚签认人', 'error'); return; }
    send('evolve.rollback', { slot_id: slot, approver: approver, reason: reason }, { label: '进化回滚' }).then(function (res) {
      if (res && res.ok) $('evo-rollback-approver').value = '';
    });
  }

  function resetFreeze() {
    var approver = $('freeze-approver').value.trim();
    var note = $('freeze-note').value.trim();
    if (!approver) { toast('请填写复位签认人', 'error'); return; }
    send('reset.freeze', { approver: approver, note: note }, { label: '人工复位' }).then(function (res) {
      if (res && res.ok) {
        $('freeze-approver').value = '';
        $('freeze-note').value = '';
      }
    });
  }

  // ------------------------------------------------------------------ 事件绑定
  function bindEvents() {
    document.addEventListener('click', function (ev) {
      var target = ev.target;
      if (!(target instanceof Element)) return;
      var btn = target.closest('button');
      if (!btn || btn.disabled) return;
      var ds = btn.dataset;
      if (ds.tab) { setTab(ds.tab); return; }
      if (ds.qaPreset !== undefined) {
        $('qa-input').value = ds.qaPreset;
        submitQa();
        return;
      }
      if (ds.obsQuick !== undefined) { applyObsQuick(ds.obsQuick); return; }
      if (ds.driftPreset !== undefined) {
        $('drift-metrics').value = ds.driftPreset;
        submitDrift();
        return;
      }
      if (ds.calPreset !== undefined) { applyCalPreset(ds.calPreset); return; }
      if (ds.tokenRevoke !== undefined) {
        send('token.revoke', { token_id: ds.tokenRevoke }, { label: '撤销令牌' });
        return;
      }
      if (ds.confirmTask !== undefined) { confirmTask(btn); return; }
      if (ds.agentSet !== undefined) {
        var enableAgent = ds.agentEnable === 'true';
        send('agent.set', { agent_id: ds.agentSet, enabled: enableAgent }, { label: '子智能体 ' + ds.agentSet });
        return;
      }
      if (ds.evoTickSlot !== undefined) {
        send('evolve.tick', { slots: [ds.evoTickSlot] }, { label: '进化评估 ' + ds.evoTickSlot });
        return;
      }
      if (ds.evoEvaluate !== undefined) {
        send('evolve.evaluate', { candidate_id: ds.evoEvaluate }, { label: '候选评估' });
        return;
      }
      if (ds.evoPromoteRequest !== undefined) {
        send('evolve.promote', { candidate_id: ds.evoPromoteRequest }, { label: '转正申请' });
        return;
      }
      if (ds.evoPromoteSigned !== undefined) {
        promoteSigned(ds.evoPromoteSigned);
        return;
      }
    });

    $('level-select').addEventListener('change', function () {
      var sel = $('level-select');
      send('level.set', { level: sel.value }, { label: '权限等级' }).then(function (res) {
        if ((!res || !res.ok) && view.data) sel.value = view.data.level;
      });
    });

    $('auto-confirm-toggle').addEventListener('change', function () {
      var el = $('auto-confirm-toggle');
      send('auto_confirm.set', { enabled: el.checked }, { label: '自动确认' }).then(function (res) {
        if ((!res || !res.ok) && view.data && view.data.session) el.checked = !!view.data.session.auto_confirm;
      });
    });

    $('sim-start').addEventListener('click', function () {
      var interval = Number($('sim-interval').value);
      if (!Number.isFinite(interval) || interval <= 0) { toast('模拟节拍必须是正数（毫秒）', 'error'); return; }
      send('sim.start', { interval_ms: interval }, { label: '模拟启动' });
    });
    $('sim-stop').addEventListener('click', function () {
      send('sim.stop', {}, { label: '模拟停止' });
    });
    $('sim-step').addEventListener('click', function () {
      send('sim.step', {}, { label: '模拟单步' });
    });
    $('sim-interval').addEventListener('change', function () {
      var el = $('sim-interval');
      var interval = Number(el.value);
      if (!Number.isFinite(interval) || interval <= 0) {
        toast('模拟节拍必须是正数（毫秒）', 'error');
        if (view.data && view.data.session) el.value = String(Math.round(Number(view.data.session.sim_interval_ms) || 1000));
        return;
      }
      send('sim.set_interval', { interval_ms: interval }, { label: '模拟节拍' });
    });

    $('freeze-form').addEventListener('submit', function (ev) { ev.preventDefault(); resetFreeze(); });
    $('freeze-reset-btn').addEventListener('click', function (ev) { ev.preventDefault(); resetFreeze(); });

    $('token-level').addEventListener('change', renderTokenSigners);
    $('token-grant-btn').addEventListener('click', grantToken);

    $('qa-form').addEventListener('submit', function (ev) { ev.preventDefault(); submitQa(); });
    $('obs-submit-btn').addEventListener('click', submitObservation);
    $('drift-submit-btn').addEventListener('click', submitDrift);
    $('cal-submit-btn').addEventListener('click', submitCalibration);

    $('evo-feedback-btn').addEventListener('click', function () {
      send('evolve.feedback_demo', { count: 30 }, { label: '注入 30 条问答反馈' });
    });
    $('evo-tick-btn').addEventListener('click', function () {
      send('evolve.tick', {}, { label: '进化评估' });
    });
    $('evo-guard-btn').addEventListener('click', function () {
      send('evolve.guard', { metrics: { primary_metric_drop: 0.05 }, reason: 'hmi_demo' }, { label: '守护熔断' });
    });
    $('evo-rollback-btn').addEventListener('click', doRollback);
    $('evo-auto-trigger-toggle').addEventListener('change', function () {
      var el = $('evo-auto-trigger-toggle');
      send('evolve.auto_trigger', { enabled: el.checked }, { label: '自动触发' }).then(function (res) {
        if ((!res || !res.ok) && view.data && view.data.evolution) el.checked = !!view.data.evolution.auto_trigger;
      });
    });

    $('audit-filter').addEventListener('input', function () {
      view.auditFilter = $('audit-filter').value || '';
      if (view.data) renderAudit(view.data);
    });
    $('audit-clear-btn').addEventListener('click', function () {
      $('audit-filter').value = '';
      view.auditFilter = '';
      if (view.data) renderAudit(view.data);
    });
  }

  async function init() {
    renderTokenSigners();
    bindEvents();
    setTab('audit');
    var ok = await fetchState();
    if (!ok) {
      var banner = $('fatal-banner');
      banner.textContent = '无法获取初始状态：请确认 HMI 服务已启动并可通过当前地址访问。';
      banner.hidden = false;
      toast('无法获取初始状态', 'error');
    }
    startStream();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
