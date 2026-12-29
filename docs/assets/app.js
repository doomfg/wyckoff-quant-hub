(() => {
  const state = {
    manifest: null,
    bottomHistory: [],
    wyckoffNav: null,
    bottom: null,
    watchlist: null,
    wyckoff: null,
    liquidity: null,
    liquidityHistory: { us: [], cn: [] },
    wyPool: 'all',
    charts: {},
  };

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmt = (n, d = 2) => (n === null || n === undefined || Number.isNaN(Number(n)) ? '-' : Number(n).toFixed(d));
  const fmtPct = (n) => (n === null || n === undefined ? '-' : `${Number(n) >= 0 ? '+' : ''}${Number(n).toFixed(2)}%`);
  const fmtMoney = (n) => (n === null || n === undefined ? '-' : Number(n).toLocaleString('zh-CN', { maximumFractionDigits: 0 }));

  async function fetchJson(url) {
    const r = await fetch(`${url}?_=${Date.now()}`);
    if (!r.ok) throw new Error(`${r.status} ${url}`);
    return r.json();
  }

  function lightMeta(label) {
    if (label === '亮') return { cls: 'dot-bright', color: '#22c55e', badge: 'badge-green' };
    if (label === '半亮') return { cls: 'dot-half', color: '#f59e0b', badge: 'badge-yellow' };
    return { cls: 'dot-off', color: '#ef4444', badge: 'badge-red' };
  }

  function liqStatusMeta(st) {
    if (st === 'ok') return { text: '正常', badge: 'badge-green', cls: 'st-ok' };
    if (st === 'warn') return { text: '预警', badge: 'badge-yellow', cls: 'st-warn' };
    if (st === 'alert') return { text: '警报', badge: 'badge-red', cls: 'st-alert' };
    return { text: '待获取', badge: 'badge-gray', cls: 'st-na' };
  }

  function fmtLiqName(name) {
    const raw = String(name ?? '');
    const m = raw.match(/^(.*?)\s*\[(代理[^\]]*)\]$/);
    if (!m) return esc(raw);
    return `${esc(m[1])}<span class="proxy-tag">${esc(m[2])}</span>`;
  }

  function zoneBadge(zone) {
    if (zone === '重仓区') return 'badge-green';
    if (zone === '买入区') return 'badge-blue';
    if (zone === '观察区') return 'badge-yellow';
    return 'badge-gray';
  }

  function destroyChart(key) {
    if (state.charts[key]) {
      state.charts[key].destroy();
      delete state.charts[key];
    }
  }

  function renderHealth() {
    const h = state.manifest?.data_health || {};
    const stale = Number(h.market_stale_count || 0);
    const failed = Number(h.market_failed_count || 0);
    const bmH = h.bottom_health || {};
    const pa = h.policy_alerts || {};
    const liqH = h.liquidity_health || {};
    const bmWarn = Object.values(bmH).filter((v) => String(v).startsWith('err') || String(v).startsWith('fallback')).length;
    const polWarn = pa.needs_review ? 1 : 0;
    const liqErrs = Object.keys(liqH.errors || {}).length;
    const liqNote = liqH.us_total || liqH.cn_total ? ` | 流动性: US ${liqH.us_ok ?? 0}/${liqH.us_total ?? 0}, CN ${liqH.cn_ok ?? 0}/${liqH.cn_total ?? 0}` : '';
    const pill = $('healthPill');
    if (stale === 0 && failed === 0 && bmWarn === 0 && polWarn === 0 && liqErrs === 0) {
      pill.className = 'pill pill-ok';
      pill.textContent = `数据健康 · 行情 ${h.market_canonical_date || '-'}`;
      pill.title = `行情、底部、估值、中美流动性均正常${liqNote}`;
    } else if (stale === 0 && failed === 0 && bmWarn === 0 && liqErrs === 0 && polWarn === 1) {
      pill.className = 'pill pill-warn';
      const expN = (pa.expiring_soon || []).length;
      pill.textContent = expN > 0 ? `政策库待复核 · ${expN}条临期` : `政策库超期未复核(${pa.review_age_days ?? '?'}天)`;
      pill.title = `最近复核: ${pa.last_reviewed_at || '未知'} | 临期条目: ${expN}${liqNote}`;
    } else {
      pill.className = 'pill pill-warn';
      pill.textContent = `部分降级 · 滞后${stale} 失败${failed} 指标回退${bmWarn}${liqErrs ? ` 流动性异常${liqErrs}` : ''}`;
      const details = h.market_stale_details ? JSON.stringify(h.market_stale_details) : '';
      pill.title = `滞后标的: ${details} | 底部模型状态: ${JSON.stringify(bmH)} | 政策库: ${JSON.stringify(pa)}${liqNote}`;
    }
    $('footerMeta').textContent = `最近构建：${state.manifest?.generated_at || '-'} (Asia/Shanghai) · 行情最新日：${h.market_canonical_date || '-'}`;
  }

  function renderKpis() {
    const wy = state.wyckoff;
    const navState = wy?.paper_state || state.wyckoffNav?.paper_state || {};
    const sigCnt = wy?.scan?.signals_count ?? 0;
    const maxPos = navState.max_positions ?? wy?.plan?.max_positions ?? 5;
    const scale = wy?.scan?.regime_slot_scale ?? navState.regime_slot_scale ?? 1.0;
    $('kpiWyDate').textContent = wy?.date || '-';
    $('kpiWyMain').innerHTML = `${sigCnt} <span class="small muted">信号</span> · ${fmtPct(navState.return_pct ?? 0)}`;
    $('kpiWySub').textContent = `净值 ${fmtMoney(navState.nav ?? 1000000)} · 持仓 ${navState.position_count ?? 0}/${maxPos} · 仓位${scale}x · 拦截${wy?.scan?.vetoed_count ?? 0}`;

    const bm = state.bottom;
    if (bm) {
      const score = bm.total_capped ?? bm.total;
      $('kpiBmDate').textContent = bm.date;
      $('kpiBmMain').innerHTML = `${fmt(score, 1)} <span class="small muted">/ 100</span>`;
      const delta = bm.prev_total !== undefined ? score - bm.prev_total : null;
      $('kpiBmSub').textContent = `${bm.level}${delta !== null ? ` (${delta >= 0 ? '+' : ''}${delta.toFixed(1)})` : ''}`;
    }

    const wl = state.watchlist;
    if (wl) {
      const top = (wl.items || [])[0];
      $('kpiWlDate').textContent = wl.date;
      $('kpiWlMain').innerHTML = `${wl.in_buy_or_heavy ?? 0} <span class="small muted">买入/重仓</span>`;
      $('kpiWlSub').textContent = top ? `最近买点：${top.name} (${top.dist_to_buy_pct >= 0 ? '+' : ''}${top.dist_to_buy_pct}%)` : '暂无数据';
    }

    const liq = state.liquidity;
    if (liq && (liq.us || liq.cn)) {
      const us = liq.us || {};
      const cn = liq.cn || {};
      const usK = us.key || {};
      const cnK = cn.key || {};
      const usM = liqStatusMeta(us.overall_status);
      const cnM = liqStatusMeta(cn.overall_status);
      $('kpiLiqDate').textContent = liq.date || '-';
      $('kpiLiqMain').innerHTML = `<span class="badge ${usM.badge}" style="font-size:13px;padding:3px 8px">美:${esc(usM.text)}</span> <span class="badge ${cnM.badge}" style="font-size:13px;padding:3px 8px">中:${esc(cn.overall_label || cnM.text)}</span>`;
      const usTxt = usK.sofr_iorb_bp != null ? `SOFR-IORB ${usK.sofr_iorb_bp >= 0 ? '+' : ''}${fmt(usK.sofr_iorb_bp, 0)}bp` : `NetLiq ${fmt(usK.net_liq_t)}T`;
      const cnTxt = cnK.dr007 != null ? `DR007 ${fmt(cnK.dr007)}%` : '-';
      $('kpiLiqSub').textContent = `${usTxt} · ${cnTxt}`;
    }
  }

  function renderBottomChart(canvasId, key) {
    const hist = state.bottomHistory || [];
    if (!hist.length || typeof Chart === 'undefined') return;
    destroyChart(key);
    const ctx = $(canvasId);
    if (!ctx) return;
    state.charts[key] = new Chart(ctx, {
      type: 'line',
      data: {
        labels: hist.map((x) => x.date.slice(5)),
        datasets: [
          {
            label: '底部综合评分',
            data: hist.map((x) => x.total),
            borderColor: '#4c8dff',
            backgroundColor: 'rgba(76,141,255,0.14)',
            fill: true,
            tension: 0.25,
            yAxisID: 'y',
            pointRadius: 3,
          },
          {
            label: '沪深300',
            data: hist.map((x) => x.hs300),
            borderColor: '#f59e0b',
            backgroundColor: 'transparent',
            tension: 0.25,
            yAxisID: 'y1',
            pointRadius: 2,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { labels: { color: '#cbd5e1', font: { size: 11 } } } },
        scales: {
          x: { ticks: { color: '#8ea0bd', font: { size: 11 } }, grid: { color: 'rgba(35,48,74,0.4)' } },
          y: { min: 0, max: 100, ticks: { color: '#93c5fd', font: { size: 11 } }, grid: { color: 'rgba(35,48,74,0.4)' } },
          y1: { position: 'right', ticks: { color: '#fcd34d', font: { size: 11 } }, grid: { drawOnChartArea: false } },
        },
      },
    });
  }

  function renderNavChart(canvasId, key) {
    const rows = state.wyckoffNav?.nav_history || [];
    if (!rows.length || typeof Chart === 'undefined') return;
    destroyChart(key);
    const ctx = $(canvasId);
    if (!ctx) return;
    state.charts[key] = new Chart(ctx, {
      type: 'line',
      data: {
        labels: rows.map((x) => x.date.slice(5)),
        datasets: [
          {
            label: '模拟盘净值',
            data: rows.map((x) => x.nav),
            borderColor: '#22c55e',
            backgroundColor: 'rgba(34,197,94,0.12)',
            fill: true,
            tension: 0.2,
            pointRadius: 3,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { labels: { color: '#cbd5e1', font: { size: 11 } } } },
        scales: {
          x: { ticks: { color: '#8ea0bd', font: { size: 11 } }, grid: { color: 'rgba(35,48,74,0.4)' } },
          y: { ticks: { color: '#8ea0bd', font: { size: 11 } }, grid: { color: 'rgba(35,48,74,0.4)' } },
        },
      },
    });
  }

  function renderOverview() {
    renderBottomChart('chartBottomOverview', 'bmOv');
    renderNavChart('chartNavOverview', 'navOv');
    const bm = state.bottom;
    if (bm) {
      $('bmChartMeta').textContent = `沪深300 ${fmt(bm.index?.close)} · PE ${fmt(bm.index?.pe)}`;
      $('ovBmBadge').textContent = `${bm.date} · ${bm.total_capped}/${100}`;
      const dims = bm.dimensions || {};
      const lightHtml = Object.entries(dims).map(([k, v]) => {
        const l = bm.lights?.[k] || '灭';
        const m = lightMeta(l);
        return `<div class="light-item"><div class="light-name"><span class="light-dot ${m.cls}"></span>${esc(k)}</div><div class="light-score">${fmt(v.score, 1)}<span class="small muted">/${v.max}</span></div></div>`;
      }).join('');
      $('ovBmLights').innerHTML = `<div class="light-grid">${lightHtml}</div>` +
        (bm.cap_note ? `<div class="callout callout-warn">${esc(bm.cap_note)}</div>` : '') +
        `<div class="callout">${esc(bm.action || '')}</div>`;
    }

    const wy = state.wyckoff;
    if (wy) {
      const sc = wy.scan;
      const pl = wy.plan;
      $('ovWyBadge').textContent = `${wy.date} · ${sc?.benchmark?.regime_label || '-'}`;
      let html = '';
      if (sc?.signals?.length) {
        html += `<div style="margin-bottom:8px">${sc.signals.slice(0, 8).map((s) => `<span class="badge badge-red" style="margin:0 6px 4px 0">${esc(s.name)} · ${esc(s.signal)} · ${s.hold_days || 12}日</span>${intradayBadge(s.code, true)}`).join('')}</div>`;
      } else {
        html += `<div class="empty">当日无通过 DistVeto+RS 的 v6 信号（拦截 ${sc?.vetoed_count ?? 0} 只）。</div>`;
      }
      if (pl) {
        html += `<div class="callout">${esc(pl.gate || '')}<div class="muted small" style="margin-top:4px">${esc(pl.text || '')}</div></div>`;
      }
      if (sc?.stale_codes?.length) {
        html += `<div class="callout callout-warn">⚠️ 数据滞后标的 (${sc.stale_codes.length})：${Object.values(sc.stale_details || {}).slice(0, 8).map((x) => `${esc(x.name)}(${x.last_date})`).join('、')}</div>`;
      }
      $('ovWySummary').innerHTML = html;
    }

    const navRows = state.wyckoffNav?.nav_history || [];
    const lastNav = navRows[navRows.length - 1];
    $('navChartMeta').textContent = lastNav ? `最新 ${fmtMoney(lastNav.nav)} (${fmtPct(lastNav.ret_pct)})` : '';

    const wlItems = (state.watchlist?.items || []).slice(0, 6);
    $('ovWlTop').innerHTML = renderWlTableHtml(wlItems);

    const liq = state.liquidity;
    if (liq && (liq.us || liq.cn)) {
      const us = liq.us || {};
      const cn = liq.cn || {};
      const usM = liqStatusMeta(us.overall_status);
      const cnM = liqStatusMeta(cn.overall_status);
      const distHtml = (cn.disturbance_tags || []).map((t) => `<span class="badge badge-yellow" style="margin-left:4px">${esc(t)}</span>`).join('');
      const usStages = (us.stages || []).map((s) => {
        const m = liqStatusMeta(s.status);
        return `<span class="stage-chip ${m.cls}"><span class="stage-dot ${m.cls}"></span>${esc(s.name)}</span>`;
      }).join('');
      const cnTiers = (cn.tiers || []).map((s) => {
        const m = liqStatusMeta(s.status);
        return `<span class="stage-chip ${m.cls}"><span class="stage-dot ${m.cls}"></span>L${s.id} ${esc(s.name)}</span>`;
      }).join('');
      $('ovLiqSummary').innerHTML = `
        <div class="liq-ov-grid">
          <div class="liq-ov-box">
            <div class="liq-ov-title"><span>美国流动性（数据 ${esc(us.data_date || '-')}）</span><span class="badge ${usM.badge}">${esc(us.overall_label || usM.text)}</span></div>
            <div class="stage-strip">${usStages}</div>
            <div class="small muted">${esc(us.summary || '-')}</div>
          </div>
          <div class="liq-ov-box">
            <div class="liq-ov-title"><span>中国流动性（数据 ${esc(cn.data_date || '-')}）</span><span><span class="badge ${cnM.badge}">${esc(cn.overall_label || cnM.text)}</span>${distHtml}</span></div>
            <div class="stage-strip">${cnTiers}</div>
            <div class="small muted">${esc(cn.summary || '-')}</div>
          </div>
        </div>
      `;
    } else {
      $('ovLiqSummary').innerHTML = `<div class="empty">中美流动性数据暂未生成。</div>`;
    }
  }

  function poolBadge(tag) {
    if (tag === 'HS300+Pool45') return '<span class="badge badge-blue">重合</span>';
    if (tag === 'Pool45') return '<span class="badge badge-yellow">Pool45</span>';
    return '<span class="badge badge-gray">HS300</span>';
  }

  function intradayBadge(code, inline = false) {
    const it = state.wyckoff?.intraday_audit?.items?.[code];
    if (!it) return inline ? '' : '<span class="muted small">-</span>';
    const cls = it.level === 'ok' ? 'badge-green' : (it.level === 'warn' ? 'badge-yellow' : (it.level === 'bad' ? 'badge-red' : 'badge-gray'));
    const tip = `尾盘30m量占 ${it.tail30_vol_pct}% (涨幅 ${it.tail30_ret_pct >= 0 ? '+' : ''}${it.tail30_ret_pct}%) | 站VWAP ${it.above_vwap_ratio_pct}% (收 ${it.close_vs_vwap_pct >= 0 ? '+' : ''}${it.close_vs_vwap_pct}%) | 阳量 ${it.up_bar_vol_share_pct}% | 高点回撤 ${it.dd_from_high_pct}% | 触板${it.limit_touch_count}/炸板${it.limit_open_count}`;
    const style = inline ? ' style="margin:0 6px 4px 0"' : '';
    return `<span class="badge ${cls}" title="${esc(tip)}"${style}>${esc(it.badge)}</span>`;
  }

  function renderWyckoff() {
    renderNavChart('chartNavDetail', 'navDt');
    const wy = state.wyckoff || {};
    const sc = wy.scan || {};
    const pl = wy.plan || {};
    const ps = wy.paper_state || state.wyckoffNav?.paper_state || {};
    const bm = sc.benchmark || ps.benchmark || {};
    const br = sc.breadth_4line || ps.breadth_4line || {};
    const maxPos = ps.max_positions ?? pl.max_positions ?? 5;
    const scale = sc.regime_slot_scale ?? ps.regime_slot_scale ?? bm.regime_slot_scale ?? 1.0;

    $('wyDateBadge').textContent = `${wy.date || '-'} · ${sc.version || 'v6'}`;
    const brLine = br.pos2 !== undefined
      ? `<div class="callout" style="margin-top:8px"><strong>《擒庄》四线宽度（HS300 ${br.sample_size || '-'} 只）</strong>：Pos1(短涨) <strong>${br.pos1}</strong> / Pos2(长涨) <strong>${br.pos2}</strong> / Pos3(短跌) <strong>${br.pos3}</strong> / Pos4(长跌) <strong>${br.pos4}</strong> · 比值 <strong>${br.breadth_ratio}</strong> · 5日Δ <strong>${br.delta_b5 >= 0 ? '+' : ''}${br.delta_b5}</strong> · ${esc(br.label || '')}</div>`
      : '';
    $('wyAccountBox').innerHTML = `
      <div class="kv-list">
        <div class="kv"><div class="k">总净值</div><div class="v">${fmtMoney(ps.nav ?? 1000000)}</div></div>
        <div class="kv"><div class="k">累计收益</div><div class="v ${(ps.return_pct ?? 0) >= 0 ? 'up' : 'down'}">${fmtPct(ps.return_pct ?? 0)}</div></div>
        <div class="kv"><div class="k">可用现金</div><div class="v">${fmtMoney(ps.cash ?? 1000000)}</div></div>
        <div class="kv"><div class="k">持仓 / 仓位系数</div><div class="v">${ps.position_count ?? 0}/${maxPos} 只 · <span class="${scale < 1 ? 'down' : 'up'}">${scale}x</span></div></div>
        <div class="kv"><div class="k">沪深300</div><div class="v">${fmt(bm.close)} (${fmtPct(bm.chg_pct)})</div></div>
        <div class="kv"><div class="k">大盘背景</div><div class="v" style="font-size:12px">${esc(bm.regime_label || '-')}</div></div>
      </div>
      ${brLine}
      <div class="callout">${esc(sc.baseline_note || '')}</div>
    `;

    $('wyPlanGate').textContent = pl.gate || '';
    if (pl.orders?.length) {
      $('wyPlanBox').innerHTML = `<table><thead><tr><th>代码</th><th>名称</th><th>股票池</th><th>类型</th><th class="num">限价</th><th class="num">止损</th><th class="num">金额</th><th class="num">自适应持有</th><th>日内体检(5m)</th><th>备注</th></tr></thead><tbody>` +
        pl.orders.map((o) => `<tr><td>${esc(o.code)}</td><td>${esc(o.name || '-')}</td><td>${poolBadge(o.pool_tag)}</td><td><span class="badge badge-blue">${esc(o.type)}</span></td><td class="num">${fmt(o.price)}</td><td class="num">${fmt(o.stop)}</td><td class="num">${fmtMoney(o.amount)}</td><td class="num">${o.hold_days || 12}日</td><td>${intradayBadge(o.code)}</td><td class="small muted">${esc(o.note)}</td></tr>`).join('') +
        `</tbody></table>`;
    } else {
      $('wyPlanBox').innerHTML = `<div class="empty">${esc(pl.text || '无计划挂单，orders 为空。')}</div>`;
    }

    // Pool filter for signals
    const allSigs = sc.signals || [];
    const pf = state.wyPool || 'all';
    document.querySelectorAll('[data-wy-pool]').forEach((b) => b.classList.toggle('active', b.dataset.wyPool === pf));
    const sigs = allSigs.filter((s) => {
      if (pf === 'pool45') return Boolean(s.in_pool45) || (s.pool_tag || '').includes('Pool45');
      if (pf === 'hs300') return Boolean(s.in_hs300) || (s.pool_tag || '').includes('HS300');
      return true;
    });
    $('wySigMeta').textContent = `扫描 ${sc.scanned_count ?? '-'}/${sc.universe_size ?? 336} · 显示 ${sigs.length}/${allSigs.length} 只`;
    $('wySignalsTable').innerHTML = sigs.length
      ? `<table><thead><tr><th>代码</th><th>名称</th><th>池</th><th>形态</th><th class="num">收盘</th><th class="num">涨跌%</th><th class="num">量比</th><th class="num">RS抗跌%</th><th class="num">持有期</th><th class="num">止损</th><th>日内体检(5m)</th></tr></thead><tbody>` +
        sigs.map((s) => `<tr><td>${esc(s.code)}</td><td><strong>${esc(s.name)}</strong></td><td>${poolBadge(s.pool_tag)}</td><td><span class="badge badge-red">${esc(s.signal)}</span></td><td class="num">${fmt(s.close)}</td><td class="num up">${fmtPct(s.chg_pct)}</td><td class="num">${fmt(s.vr)}</td><td class="num ${(s.rs_down_60_pct ?? 0) >= 0 ? 'up' : 'down'}">${s.rs_down_60_pct != null ? fmtPct(s.rs_down_60_pct) : '-'}</td><td class="num">${s.hold_days || 12}日</td><td class="num">${fmt(s.struct_stop ?? s.low_3d)}</td><td>${intradayBadge(s.code)}</td></tr>`).join('') +
        `</tbody></table>`
      : `<div class="empty">当前筛选下无通过 DistVeto+RS 的 v6 信号。</div>`;

    const positions = ps.positions || [];
    $('wyPositionsTable').innerHTML = positions.length
      ? `<table><thead><tr><th>代码</th><th>名称</th><th>池</th><th class="num">股数</th><th class="num">成本</th><th class="num">现价</th><th class="num">盈亏%</th><th class="num">市值</th><th class="num">持有</th><th class="num">止损</th><th>状态</th><th>日内体检(5m)</th></tr></thead><tbody>` +
        positions.map((p) => `<tr><td>${esc(p.code)}</td><td>${esc(p.name)}</td><td>${poolBadge(p.pool_tag)}</td><td class="num">${p.shares}</td><td class="num">${fmt(p.cost)}</td><td class="num">${fmt(p.close)}</td><td class="num ${p.pnl_pct >= 0 ? 'up' : 'down'}">${fmtPct(p.pnl_pct)}</td><td class="num">${fmtMoney(p.mv)}</td><td class="num">${p.days}/${p.hold}日</td><td class="num">${fmt(p.stop)}</td><td>${p.protected_1r ? '<span class="badge badge-green">1R保本</span>' : '<span class="badge badge-gray">初始止损</span>'}</td><td>${intradayBadge(p.code)}</td></tr>`).join('') +
        `</tbody></table>`
      : `<div class="empty">当前空仓。</div>`;

    // Vetoed signals (DistVeto / Weak RS)
    const vetoes = sc.vetoed_signals || [];
    $('wyVetoMeta').textContent = `拦截 ${sc.vetoed_count ?? vetoes.length} 只`;
    $('wyVetoTable').innerHTML = vetoes.length
      ? `<table><thead><tr><th>代码</th><th>名称</th><th>池</th><th class="num">量比</th><th>拦截原因</th></tr></thead><tbody>` +
        vetoes.slice(0, 15).map((v) => `<tr><td>${esc(v.code)}</td><td>${esc(v.name)}</td><td>${poolBadge(v.pool_tag)}</td><td class="num">${fmt(v.vr)}</td><td class="small">${(v.veto_reasons || []).map((r) => `<span class="badge badge-yellow" style="margin-right:4px">${esc(r)}</span>`).join('')}</td></tr>`).join('') +
        `</tbody></table>`
      : `<div class="empty">当日无被拦截信号。</div>`;

    // Golden Pit shadow (M2d)
    const pits = sc.golden_pits || [];
    $('wyPitMeta').textContent = `${sc.golden_pits_count ?? pits.length} 只`;
    $('wyPitTable').innerHTML = pits.length
      ? `<table><thead><tr><th>代码</th><th>名称</th><th>池</th><th class="num">收盘</th><th class="num">量比</th><th class="num">箱体下沿</th><th>日内体检(5m)</th></tr></thead><tbody>` +
        pits.slice(0, 15).map((g) => `<tr><td>${esc(g.code)}</td><td>${esc(g.name)}</td><td>${poolBadge(g.pool_tag)}</td><td class="num">${fmt(g.close)}</td><td class="num">${fmt(g.vr)}</td><td class="num">${fmt(g.box_low)}</td><td>${intradayBadge(g.code)}</td></tr>`).join('') +
        `</tbody></table>`
      : `<div class="empty">当日无地量黄金坑影子。</div>`;

    const shadows = wy.shadows || [];
    $('wyShadowMeta').textContent = `${sc.shadows_count ?? shadows.length} 条`;
    $('wyShadowsTable').innerHTML = shadows.length
      ? `<table><thead><tr><th>代码</th><th>名称</th><th class="num">收盘</th><th>未触发原因</th></tr></thead><tbody>` +
        shadows.slice(0, 20).map((s) => `<tr><td>${esc(s.code)}</td><td>${esc(s.name)}</td><td class="num">${fmt(s.close)}</td><td class="small muted">${esc(s.sig)}</td></tr>`).join('') +
        `</tbody></table>`
      : `<div class="empty">无影子信号。</div>`;

    const trades = state.wyckoffNav?.trades || [];
    $('wyTradesTable').innerHTML = trades.length
      ? `<table><thead><tr><th>日期</th><th>标的</th><th>方向</th><th class="num">股数</th><th class="num">成交价</th><th class="num">净盈亏</th><th>备注</th></tr></thead><tbody>` +
        trades.slice(0, 30).map((t) => `<tr><td>${esc(t.date)}</td><td>${esc(t.name)}</td><td><span class="badge ${t.side === 'buy' ? 'badge-red' : 'badge-green'}">${t.side === 'buy' ? '买' : '卖'}</span></td><td class="num">${t.shares}</td><td class="num">${fmt(t.price)}</td><td class="num ${t.pnl > 0 ? 'up' : (t.pnl < 0 ? 'down' : '')}">${t.side === 'sell' ? fmt(t.pnl, 0) : '-'}</td><td class="small muted">${esc(t.note)}</td></tr>`).join('') +
        `</tbody></table>`
      : `<div class="empty">暂无成交记录。</div>`;
  }

  function renderBottom() {
    renderBottomChart('chartBottomDetail', 'bmDt');
    const bm = state.bottom;
    if (!bm) return;
    $('bmDetailMeta').textContent = `${bm.date} · 沪深300 ${fmt(bm.index?.close)} · PE ${fmt(bm.index?.pe)}`;
    const score = bm.total_capped ?? bm.total;
    $('bmHero').innerHTML = `
      <div style="display:flex;align-items:baseline;gap:14px;flex-wrap:wrap">
        <div style="font-size:32px;font-weight:800;font-variant-numeric:tabular-nums">${fmt(score, 1)}<span class="muted" style="font-size:16px"> / 100</span></div>
        <span class="badge ${score >= 75 ? 'badge-green' : score >= 60 ? 'badge-blue' : score >= 45 ? 'badge-yellow' : 'badge-red'}" style="font-size:13px;padding:4px 12px">${esc(bm.level)}</span>
      </div>
      ${bm.cap_note ? `<div class="callout callout-warn">${esc(bm.cap_note)}</div>` : ''}
      <div class="callout">${esc(bm.action || '')}</div>
    `;
    const dims = bm.dimensions || {};
    $('bmBars').innerHTML = Object.entries(dims).map(([k, v]) => {
      const pct = Math.max(0, Math.min(100, (v.score / v.max) * 100));
      const m = lightMeta(bm.lights?.[k] || '灭');
      return `<div class="bar-row"><div class="small">${esc(k)}</div><div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${m.color}"></div></div><div class="num small">${fmt(v.score, 1)} / ${v.max}</div></div>`;
    }).join('');

    const cards = [];
    const d1 = dims['信贷']?.detail || {};
    cards.push(`
      <div class="card"><div class="card-head"><h2>① 信贷（定方向，${dims['信贷']?.score}/${dims['信贷']?.max}）</h2><span class="badge ${lightMeta(bm.lights?.['信贷']).badge}">${bm.lights?.['信贷']}</span></div>
      <ul class="detail-list">
        <li>M1同比 <strong>${fmtPct(d1.m1_yoy)}</strong>，连续回升 ${d1.m1_up_months ?? '-'} 个月（连升 ${d1.score_m1_up}/10，水平 ${d1.score_m1_level}/4）</li>
        <li>新增人民币贷款累计同比 <strong>${fmtPct(d1.loan_yoy)}</strong>（${d1.score_loan}/6）</li>
        <li>居民中长期贷款增量：<strong>${(d1.hh_increments || []).join(' / ') || '无'}</strong> 亿元 · ${esc(d1.hh_note)}（${d1.score_hh}/5）</li>
      </ul></div>`);

    const d2 = dims['周期']?.detail || {};
    cards.push(`
      <div class="card"><div class="card-head"><h2>② 周期（定时序，${dims['周期']?.score}/${dims['周期']?.max}）</h2><span class="badge ${lightMeta(bm.lights?.['周期']).badge}">${bm.lights?.['周期']}</span></div>
      <ul class="detail-list">
        <li>PPI同比 <strong>${fmtPct(d2.ppi_yoy)}</strong>，连续改善 ${d2.ppi_up_months ?? '-'} 个月（${d2.score_ppi_up}/6 + ${d2.score_ppi_level}/3）</li>
        <li>制造业PMI <strong>${fmt(d2.pmi, 1)}</strong>，连升 ${d2.pmi_up_months ?? '-'} 个月（${(d2.score_pmi_level || 0) + (d2.score_pmi_up || 0)}/3）</li>
        <li>规上工业营收累计同比 <strong>${fmtPct(d2.revenue_yoy)}</strong>（${d2.score_revenue}/4）｜产成品存货 <strong>${fmtPct(d2.inventory_yoy)}</strong>（${d2.score_inventory}/4）${d2.industry_month ? `[${d2.industry_month}]` : ''}</li>
      </ul></div>`);

    const d3 = dims['政策方向']?.detail || {};
    const pa = bm.policy_alerts || {};
    const lprTxt = d3.lpr_1y != null ? `LPR 1Y ${d3.lpr_1y}% / 5Y ${d3.lpr_5y}%（最近降息：${esc(d3.last_lpr_cut || '无')}）` : 'LPR 待获取';
    const expItems = pa.expiring_soon || [];
    const alertHtml = (pa.needs_review || expItems.length)
      ? `<div class="callout callout-warn" style="margin-top:8px">⚠️ <strong>政策库待复核</strong>（最近复核：${esc(pa.last_reviewed_at || '未知')}，距今 ${pa.review_age_days ?? '?'} 天）${expItems.length ? '<br>' + expItems.map((it) => `临期[${esc(it.type)}] ${esc(it.title)}（${it.days_left}天后到期：${esc(it.valid_until)}）`).join('<br>') : ''}</div>`
      : '';
    cards.push(`
      <div class="card"><div class="card-head"><h2>③ 政策方向（定下限，${dims['政策方向']?.score}/${dims['政策方向']?.max}）</h2><span class="badge ${lightMeta(bm.lights?.['政策方向']).badge}">${bm.lights?.['政策方向']}</span></div>
      <ul class="detail-list">
        <li>货币 ${d3.score_monetary}/8（最近降准：${esc(d3.last_rrr || '无')}；${lprTxt}）｜财政 ${d3.score_fiscal}/6｜资本市场 ${d3.score_capital}/6</li>
        ${(d3.events || []).map((e) => `<li class="muted small">${esc(e)}</li>`).join('')}
      </ul>${alertHtml}</div>`);

    const d4 = dims['政策落地']?.detail || {};
    cards.push(`
      <div class="card"><div class="card-head"><h2>④ 政策落地（定节奏，${dims['政策落地']?.score}/${dims['政策落地']?.max}）</h2><span class="badge ${lightMeta(bm.lights?.['政策落地']).badge}">${bm.lights?.['政策落地']}</span></div>
      <ul class="detail-list">
        <li>工具直接性 <strong>${fmt(d4.score_direct, 1)}/7</strong></li>
        <li>M1-M2 剪刀差 <strong>${fmt(d4.m1_m2_gap)} pct</strong>，传导分 ${d4.score_transmit}/4</li>
      </ul></div>`);

    const d5 = dims['情绪']?.detail || {};
    cards.push(`
      <div class="card" style="grid-column: 1 / -1"><div class="card-head"><h2>⑤ 情绪（定性价比，${dims['情绪']?.score}/${dims['情绪']?.max}）</h2><span class="badge ${lightMeta(bm.lights?.['情绪']).badge}">${bm.lights?.['情绪']}</span></div>
      <div class="kv-list" style="grid-template-columns: repeat(auto-fit, minmax(180px, 1fr))">
        <div class="kv"><div class="k">破净率 (${d5.score_bn}/4)</div><div class="v">${d5.below_net_asset_ratio != null ? d5.below_net_asset_ratio + '%' : '待获取'}</div></div>
        <div class="kv"><div class="k">成交额/60日均 (${d5.score_amount}/4)</div><div class="v">${fmt(d5.amount_ratio)}</div></div>
        <div class="kv"><div class="k">基金发行3年分位 (${d5.score_fund}/4)</div><div class="v">${d5.fund_pct36m != null ? d5.fund_pct36m + '%' : '待获取'}</div></div>
        <div class="kv"><div class="k">股债ERP 10年分位 (${d5.score_erp}/4)</div><div class="v">${d5.erp != null ? d5.erp + '% (' + d5.erp_pct10y + '%)' : '待获取'}</div></div>
        <div class="kv"><div class="k">融资20日变化 (${d5.score_margin}/4)</div><div class="v">${d5.margin_chg20 != null ? fmtPct(d5.margin_chg20) : '待获取'}</div></div>
        <div class="kv"><div class="k">涨跌家数比 (${d5.score_updown}/4)</div><div class="v">${d5.up_ratio != null ? Math.round(d5.up_ratio * 100) + '%' : '待获取'}</div></div>
      </div></div>`);

    $('bmDetailsGrid').innerHTML = cards.join('');
  }

  function renderWlTableHtml(items) {
    if (!items.length) return `<div class="empty">无匹配标的。</div>`;
    return `<table><thead><tr><th>#</th><th>公司</th><th class="num">现价</th><th class="num">涨跌</th><th class="num">重仓位</th><th class="num">买入位</th><th class="num">距买点</th><th>估值位置</th><th>当期估值</th><th>区域</th><th>说明</th></tr></thead><tbody>` +
      items.map((r) => {
        const minP = r.heavy_price * 0.9;
        const maxP = Math.max(r.watch_high, r.price) * 1.05;
        const span = Math.max(1e-6, maxP - minP);
        const zL = Math.max(0, Math.min(100, ((r.heavy_price - minP) / span) * 100));
        const zW = Math.max(0, Math.min(100 - zL, ((r.buy_price - r.heavy_price) / span) * 100));
        const pin = Math.max(0, Math.min(100, ((r.price - minP) / span) * 100));
        return `<tr>
          <td>${r.priority}</td>
          <td><strong>${esc(r.name)}</strong><div class="muted small">${esc(r.code)} · ${esc(r.type)}</div></td>
          <td class="num">${fmt(r.price)}</td>
          <td class="num ${r.chg_pct >= 0 ? 'up' : 'down'}">${fmtPct(r.chg_pct)}</td>
          <td class="num">${fmt(r.heavy_price)}</td>
          <td class="num"><strong>${fmt(r.buy_price)}</strong></td>
          <td class="num ${r.dist_to_buy_pct <= 0 ? 'down' : ''}">${r.dist_to_buy_pct >= 0 ? '+' : ''}${fmt(r.dist_to_buy_pct, 1)}%</td>
          <td style="white-space:nowrap"><span class="range-bar" title="重仓 ${r.heavy_price} | 买入 ${r.buy_price} | 上沿 ${r.watch_high}"><span class="range-zone" style="left:${zL}%;width:${zW}%"></span><span class="range-pin" style="left:${pin}%"></span></span><span class="small muted">${esc(r.range_label)}</span></td>
          <td class="small">${esc(r.val_metric)}<div class="muted" style="font-size:11px">${esc(r.est_source || '')}</div></td>
          <td><span class="badge ${zoneBadge(r.zone)}">${esc(r.zone)}</span></td>
          <td class="small muted" style="max-width:220px">${esc(r.note)}</td>
        </tr>`;
      }).join('') + `</tbody></table>`;
  }

  function renderWatchlist() {
    const q = ($('wlSearch')?.value || '').trim().toLowerCase();
    const zf = $('wlZoneFilter')?.value || 'all';
    let items = [...(state.watchlist?.items || [])];
    if (q) items = items.filter((x) => x.name.toLowerCase().includes(q) || x.code.includes(q));
    if (zf === 'buy') items = items.filter((x) => x.zone === '重仓区' || x.zone === '买入区');
    if (zf === 'watch') items = items.filter((x) => x.zone === '观察区');
    if (zf === 'high') items = items.filter((x) => x.zone === '偏高');
    $('wlTableWrap').innerHTML = renderWlTableHtml(items);
  }

  function renderUsLiqChart() {
    const hist = state.liquidityHistory?.us || [];
    if (!hist.length || typeof Chart === 'undefined') return;
    destroyChart('usLiq');
    const ctx = $('chartUsLiq');
    if (!ctx) return;
    state.charts.usLiq = new Chart(ctx, {
      type: 'line',
      data: {
        labels: hist.map((x) => x.date.slice(5)),
        datasets: [
          {
            label: 'Fed净流动性(万亿$)',
            data: hist.map((x) => x.net_liq_t),
            borderColor: '#4c8dff',
            backgroundColor: 'rgba(76,141,255,0.1)',
            fill: false,
            tension: 0.2,
            yAxisID: 'y',
            pointRadius: 1,
          },
          {
            label: 'SOFR−IORB (bp)',
            data: hist.map((x) => x.sofr_iorb_bp),
            borderColor: '#f59e0b',
            backgroundColor: 'transparent',
            tension: 0.2,
            yAxisID: 'y1',
            pointRadius: 1,
          },
          {
            label: 'HY OAS (%)',
            data: hist.map((x) => x.hy_oas),
            borderColor: '#ef4444',
            backgroundColor: 'transparent',
            borderDash: [4, 3],
            tension: 0.2,
            yAxisID: 'y1',
            pointRadius: 1,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { labels: { color: '#cbd5e1', font: { size: 11 } } } },
        scales: {
          x: { ticks: { color: '#8ea0bd', font: { size: 10 }, maxTicksLimit: 10 }, grid: { color: 'rgba(35,48,74,0.4)' } },
          y: { ticks: { color: '#93c5fd', font: { size: 11 } }, grid: { color: 'rgba(35,48,74,0.4)' }, title: { display: true, text: '万亿$', color: '#93c5fd', font: { size: 10 } } },
          y1: { position: 'right', ticks: { color: '#fcd34d', font: { size: 11 } }, grid: { drawOnChartArea: false }, title: { display: true, text: 'bp / %', color: '#fcd34d', font: { size: 10 } } },
        },
      },
    });
  }

  function renderCnLiqChart() {
    const hist = state.liquidityHistory?.cn || [];
    if (!hist.length || typeof Chart === 'undefined') return;
    destroyChart('cnLiq');
    const ctx = $('chartCnLiq');
    if (!ctx) return;
    state.charts.cnLiq = new Chart(ctx, {
      type: 'line',
      data: {
        labels: hist.map((x) => x.date.slice(5)),
        datasets: [
          {
            label: 'FDR007 (%)',
            data: hist.map((x) => x.fdr007),
            borderColor: '#22c55e',
            tension: 0.2,
            yAxisID: 'y',
            pointRadius: 1,
          },
          {
            label: 'FR007 (%)',
            data: hist.map((x) => x.fr007),
            borderColor: '#4c8dff',
            tension: 0.2,
            yAxisID: 'y',
            pointRadius: 1,
          },
          {
            label: 'GC007 (%)',
            data: hist.map((x) => x.gc007),
            borderColor: '#a855f7',
            borderDash: [3, 3],
            tension: 0.2,
            yAxisID: 'y',
            pointRadius: 1,
          },
          {
            label: 'FR007−FDR007 (bp)',
            data: hist.map((x) => x.r_dr_bp),
            borderColor: '#f59e0b',
            backgroundColor: 'rgba(245,158,11,0.12)',
            fill: true,
            tension: 0.2,
            yAxisID: 'y1',
            pointRadius: 1,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { labels: { color: '#cbd5e1', font: { size: 11 } } } },
        scales: {
          x: { ticks: { color: '#8ea0bd', font: { size: 10 }, maxTicksLimit: 10 }, grid: { color: 'rgba(35,48,74,0.4)' } },
          y: { ticks: { color: '#86efac', font: { size: 11 } }, grid: { color: 'rgba(35,48,74,0.4)' }, title: { display: true, text: '%', color: '#86efac', font: { size: 10 } } },
          y1: { position: 'right', ticks: { color: '#fcd34d', font: { size: 11 } }, grid: { drawOnChartArea: false }, title: { display: true, text: 'bp', color: '#fcd34d', font: { size: 10 } } },
        },
      },
    });
  }

  function renderLiquidity() {
    renderUsLiqChart();
    renderCnLiqChart();
    const liq = state.liquidity;
    if (!liq || (!liq.us && !liq.cn)) {
      $('liqUsHeader').innerHTML = `<div class="empty">暂无美国流动性数据。</div>`;
      $('liqCnHeader').innerHTML = `<div class="empty">暂无中国流动性数据。</div>`;
      $('liqUsTable').innerHTML = '';
      $('liqCnTable').innerHTML = '';
      return;
    }

    const us = liq.us || {};
    const usM = liqStatusMeta(us.overall_status);
    $('liqUsMeta').textContent = `数据日 ${us.data_date || '-'}`;
    const usStages = (us.stages || []).map((s) => {
      const m = liqStatusMeta(s.status);
      return `<span class="stage-chip ${m.cls}"><span class="stage-dot ${m.cls}"></span>${s.id}. ${esc(s.name)} · ${esc(m.text)}</span>`;
    }).join('');
    $('liqUsHeader').innerHTML = `
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap">
        <span class="badge ${usM.badge}" style="font-size:13px;padding:4px 12px">${esc(us.overall_label || usM.text)}</span>
        <span class="small muted">Fed 净流动性 ${fmt(us.key?.net_liq_t, 3)}T · VIX ${fmt(us.key?.vix, 1)} · 美债10Y ${fmt(us.key?.us10y)}%</span>
      </div>
      <div class="stage-strip">${usStages}</div>
      <div class="callout">${esc(us.summary || '')}</div>
    `;

    const usRows = us.indicators || [];
    $('liqUsTable').innerHTML = usRows.length
      ? `<table><thead><tr><th>环节</th><th>指标</th><th class="num">最新值</th><th class="num">变动/参照</th><th>状态</th><th>动态阈值说明</th><th>数据日 / 来源</th></tr></thead><tbody>` +
        usRows.map((r) => {
          const m = liqStatusMeta(r.status);
          return `<tr>
            <td class="small muted">S${r.stage}</td>
            <td><strong>${fmtLiqName(r.name)}</strong></td>
            <td class="num"><strong>${esc(r.value)}</strong></td>
            <td class="num small muted">${esc(r.change)}</td>
            <td><span class="badge ${m.badge}">${esc(m.text)}</span></td>
            <td class="small muted">${esc(r.threshold)}</td>
            <td class="small muted">${esc(r.date)} · ${esc(r.source)}</td>
          </tr>`;
        }).join('') + `</tbody></table>`
      : `<div class="empty">无美国指标数据。</div>`;

    const cn = liq.cn || {};
    const cnM = liqStatusMeta(cn.overall_status);
    $('liqCnMeta').textContent = `数据日 ${cn.data_date || '-'}`;
    const distHtml = (cn.disturbance_tags || []).map((t) => `<span class="badge badge-yellow">${esc(t)}</span>`).join(' ');
    const cnTiers = (cn.tiers || []).map((s) => {
      const m = liqStatusMeta(s.status);
      return `<span class="stage-chip ${m.cls}"><span class="stage-dot ${m.cls}"></span>L${s.id} ${esc(s.name)}</span>`;
    }).join('');
    $('liqCnHeader').innerHTML = `
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap">
        <span class="badge ${cnM.badge}" style="font-size:13px;padding:4px 12px">${esc(cn.overall_label || cnM.text)}</span>
        ${distHtml}
        <span class="small muted">DR007 ${fmt(cn.key?.dr007)}% · R−DR ${cn.key?.r_dr_bp != null ? `${cn.key.r_dr_bp >= 0 ? '+' : ''}${fmt(cn.key.r_dr_bp, 0)}bp` : '-'} · 中美10Y ${cn.key?.cn_us_bp != null ? `${fmt(cn.key.cn_us_bp, 0)}bp` : '-'}</span>
      </div>
      <div class="stage-strip">${cnTiers}</div>
      <div class="callout ${cn.disturbance_tags?.length ? 'callout-warn' : ''}">${esc(cn.summary || '')}</div>
    `;

    const cnRows = cn.indicators || [];
    $('liqCnTable').innerHTML = cnRows.length
      ? `<table><thead><tr><th>层级</th><th>指标</th><th class="num">最新值</th><th>说明/利差</th><th>状态</th><th>频率</th><th>来源</th></tr></thead><tbody>` +
        cnRows.map((r) => {
          const m = liqStatusMeta(r.status);
          return `<tr>
            <td class="small muted">${esc(r.tier)}</td>
            <td><strong>${fmtLiqName(r.name)}</strong></td>
            <td class="num"><strong>${esc(r.value)}</strong></td>
            <td class="small muted">${esc(r.detail)}</td>
            <td><span class="badge ${m.badge}">${esc(m.text)}</span></td>
            <td class="small muted">${esc(r.freq)}</td>
            <td class="small muted">${esc(r.source)}</td>
          </tr>`;
        }).join('') + `</tbody></table>`
      : `<div class="empty">无中国指标数据。</div>`;
  }

  function renderAll() {
    renderHealth();
    renderKpis();
    renderOverview();
    renderWyckoff();
    renderBottom();
    renderWatchlist();
    renderLiquidity();
  }

  function switchTab(tab) {
    document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    document.querySelectorAll('.panel').forEach((p) => p.classList.toggle('active', p.id === `panel-${tab}`));
    // Re-trigger chart resize for newly visible canvas
    Object.values(state.charts).forEach((c) => c.resize());
  }

  async function loadDate(dt) {
    const d = state.manifest.dates;
    const tasks = [];
    if (d.bottom?.includes(dt)) tasks.push(fetchJson(`data/bottom/${dt}.json`).then((x) => (state.bottom = x)));
    if (d.watchlist?.includes(dt)) tasks.push(fetchJson(`data/watchlist/${dt}.json`).then((x) => (state.watchlist = x)));
    if (d.wyckoff?.includes(dt)) tasks.push(fetchJson(`data/wyckoff/${dt}.json`).then((x) => (state.wyckoff = x)));
    if (d.liquidity?.includes(dt)) tasks.push(fetchJson(`data/liquidity/${dt}.json`).then((x) => (state.liquidity = x)));
    await Promise.allSettled(tasks);
    renderAll();
  }

  async function init() {
    document.querySelectorAll('.tab').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
    document.querySelectorAll('[data-jump]').forEach((el) => el.addEventListener('click', () => switchTab(el.dataset.jump)));
    document.querySelectorAll('[data-wy-pool]').forEach((b) => b.addEventListener('click', () => {
      state.wyPool = b.dataset.wyPool;
      renderWyckoff();
    }));
    $('wlSearch')?.addEventListener('input', renderWatchlist);
    $('wlZoneFilter')?.addEventListener('change', renderWatchlist);

    try {
      const latest = await fetchJson('data/latest.json');
      state.manifest = latest.manifest;
      state.bottom = latest.bottom;
      state.bottomHistory = latest.bottom_history || [];
      state.watchlist = latest.watchlist;
      state.wyckoff = latest.wyckoff;
      state.wyckoffNav = latest.wyckoff_nav;
      state.liquidity = latest.liquidity || null;
      state.liquidityHistory = latest.liquidity_history || { us: [], cn: [] };

      const sel = $('dateSelect');
      sel.innerHTML = (state.manifest.dates.all || []).map((dt) => `<option value="${dt}">${dt}</option>`).join('');
      sel.addEventListener('change', () => loadDate(sel.value));
      renderAll();
    } catch (e) {
      $('healthPill').className = 'pill pill-warn';
      $('healthPill').textContent = '数据加载失败';
      $('content').innerHTML = `<div class="card"><div class="empty">加载 data/latest.json 失败：${esc(e.message)}</div></div>`;
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
