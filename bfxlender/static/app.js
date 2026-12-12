// Dashboard for bfx-lender. All values are written with textContent / attributes, never as HTML.
(function () {
  'use strict';

  var TOKEN = document.querySelector('meta[name="lender-token"]').getAttribute('content');
  var REFRESH_MS = 10000;
  var FEE = 0.15;
  var HOUR = 3600000, DAY = 86400000;
  var DAY_OPTIONS = [14, 30, 60, 120];
  var MODE_TEXT = {
    high_yield: ['高利', '在市場利率附近掛單等借款人成交，天期用「最長天數」。沒成交的單每 30 分鐘往下調一階。利率較高，成交需要時間。'],
    fast: ['極速', '一律 2 天期，掛在短天期借款人最近實際成交的利率附近，沒成交的單每 10 分鐘往下調。目標是一兩個小時內借完，利率較低。']
  };
  var STATUS = { running: ['運行中', ''], paused: ['已暫停', 'off'], idle: ['待命', 'warn'], error: ['錯誤', 'bad'] };
  var TABS = [['overview', '總覽'], ['market', '市場'], ['settings', '設定']];
  var MARK_TEXT = { floor: '你的最低年化', offer: '你的掛單' };
  var SVG = 'http://www.w3.org/2000/svg';

  var cards = {};        // bot -> the fixed parts of its card, made once so focus and scrolling survive a refresh
  var kept = {};         // slot -> {key, el}: a section is built again only when what it shows has changed
  var forms = {};        // bot -> {key, el}: the settings form, left alone while it is being edited
  var dirty = {};        // bot -> the form has edits that are not saved
  var tabOf = {};        // bot -> the open tab
  var focusApr = {};     // bot -> the rate picked in the comparison table
  var hourlyOpen = {};   // bot -> the hour-by-hour table is unfolded
  var adding = {};       // currency -> {open, busy, msg}: where the person is in adding a lender for it
  var lastState = null;
  var uid = 0;

  function h(tag, attrs) {
    var el = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') el.textContent = attrs[k];
      else if (k === 'class') el.className = attrs[k];
      else if (attrs[k] !== null && attrs[k] !== undefined && attrs[k] !== false) el.setAttribute(k, attrs[k] === true ? '' : attrs[k]);
    });
    for (var i = 2; i < arguments.length; i++) {
      var c = arguments[i];
      if (c === null || c === undefined || c === false || c === '') continue;
      el.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    }
    return el;
  }

  function svg(tag, attrs) {
    var el = document.createElementNS(SVG, tag);
    Object.keys(attrs || {}).forEach(function (k) { el.setAttribute(k, attrs[k]); });
    return el;
  }

  function keep(slot, key, build) {
    var c = kept[slot];
    if (c && c.key === key) return c.el;
    var el = build();
    kept[slot] = { key: key, el: el };
    return el;
  }

  // Puts exactly these children in the parent, in order, without touching the ones already in place.
  function setChildren(parent, kids) {
    kids = kids.filter(function (k) { return !!k; });
    kids.forEach(function (kid, i) { if (parent.childNodes[i] !== kid) parent.insertBefore(kid, parent.childNodes[i] || null); });
    while (parent.childNodes.length > kids.length) parent.removeChild(parent.lastChild);
  }

  function num(v, digits) {
    if (v === null || v === undefined || isNaN(Number(v))) return '—';
    return Number(v).toLocaleString('en-US', { minimumFractionDigits: digits === undefined ? 2 : digits, maximumFractionDigits: digits === undefined ? 2 : digits });
  }
  function pct(v) { return v === null || v === undefined ? '—' : num(v, 2) + '%'; }
  function p2(n) { return String(n).padStart(2, '0'); }
  function hm(ms) { var d = new Date(ms); return p2(d.getHours()) + ':' + p2(d.getMinutes()); }
  function md(ms) { var d = new Date(ms); return p2(d.getMonth() + 1) + '/' + p2(d.getDate()); }
  function clock(ms) { return md(ms) + ' ' + hm(ms); }
  function ago(ms, now) {
    var s = Math.max(0, Math.round((now - ms) / 1000));
    if (s < 60) return s + ' 秒前';
    if (s < 3600) return Math.floor(s / 60) + ' 分鐘前';
    if (s < 86400) return Math.floor(s / 3600) + ' 小時前';
    return Math.floor(s / 86400) + ' 天前';
  }
  function until(ms, now) {
    var s = Math.round((ms - now) / 1000);
    if (s <= 0) return '即將到期';
    if (s < 86400) return Math.ceil(s / 3600) + ' 小時後';
    return (s / 86400).toFixed(1) + ' 天後';
  }
  function spanText(hours) { return hours < 48 ? num(hours, 1) + ' 小時' : num(hours / 24, 1) + ' 天'; }
  function wan(v) {
    v = Number(v) || 0;
    if (v >= 1e8) return num(v / 1e8, 2) + ' 億';
    if (v >= 1e4) return num(v / 1e4, v >= 1e6 ? 0 : 1) + ' 萬';
    return num(v, 0);
  }
  function unitOf(s) { return s.currency === 'UST' ? 'USDT' : s.currency; }
  // Positions are set through the CSSOM: the page's CSP allows that, and not style attributes.
  function place(el, prop, percent) { el.style[prop] = percent + '%'; return el; }

  function fig(k, v, s, cls, unit) {
    var value = h('div', { class: 'v' }, v);
    if (unit) value.appendChild(h('span', { class: 'u', text: unit }));
    return h('div', { class: 'fig' + (cls ? ' ' + cls : '') }, h('div', { class: 'k', text: k }), value, s ? h('div', { class: 's', text: s }) : null);
  }

  function panel(title, small) {
    var el = h('section', { class: 'panel' }, h('div', { class: 'panel-h' }, h('h3', { text: title }), small ? h('small', { text: small }) : null));
    for (var i = 2; i < arguments.length; i++) if (arguments[i]) el.appendChild(arguments[i]);
    return el;
  }

  function table(head, rows, empty) {
    if (!rows.length) return h('div', { class: 'empty', text: empty });
    var thead = h('thead', {}, h.apply(null, ['tr', {}].concat(head.map(function (t) { return h('th', { text: t }); }))));
    function cell(c) { return typeof c === 'string' ? h('td', { text: c }) : h('td', {}, c.text, h('span', { class: 'chip', text: c.chip })); }
    var tbody = h.apply(null, ['tbody', {}].concat(rows.map(function (r) { return h.apply(null, ['tr', {}].concat(r.map(cell))); })));
    return h('div', { class: 'scroll' }, h('table', {}, thead, tbody));
  }

  // ---- charts -----------------------------------------------------------------------------

  function niceScale(max) {
    if (!(max > 0)) return { top: 1, ticks: [0] };
    var raw = max / 4, pow = Math.pow(10, Math.floor(Math.log10(raw))), f = raw / pow;
    var step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * pow;
    var count = Math.ceil(max / step - 1e-9), ticks = [];
    for (var i = 0; i <= count; i++) ticks.push(i * step);
    return { top: count * step, ticks: ticks };
  }
  function axisText(v, top) {
    if (v === 0) return '0';
    if (top >= 1e8) return (v / 1e8).toLocaleString('en-US', { maximumFractionDigits: 2 }) + ' 億';
    if (top >= 1e4) return (v / 1e4).toLocaleString('en-US', { maximumFractionDigits: 1 }) + ' 萬';
    return v.toLocaleString('en-US', { maximumFractionDigits: top < 10 ? 2 : top < 100 ? 1 : 0 });
  }

  // One bar per slot, a y axis with round ticks, labels under the slots that have one, and a tooltip per slot.
  function barChart(o) {
    var vals = o.values, n = vals.length;
    var maxV = Math.max.apply(null, vals.concat([0])), peak = vals.indexOf(maxV);
    var ref = o.ref && o.ref.value > 0 && o.ref.value <= maxV * 3 ? o.ref : null;  // a line far above every bar would flatten the bars
    var scale = niceScale(Math.max(maxV, ref ? ref.value : 0));
    var plot = h('div', { class: 'hc-plot' }), yAxis = h('div', { class: 'hc-y' }), xAxis = h('div', { class: 'hc-x' });
    scale.ticks.forEach(function (t) {
      plot.appendChild(place(h('div', { class: 'hc-grid' }), 'bottom', t / scale.top * 100));
      yAxis.appendChild(place(h('span', { text: axisText(t, scale.top) }), 'bottom', t / scale.top * 100));
    });
    (o.dayLines || []).forEach(function (i) { plot.appendChild(place(h('div', { class: 'hc-day' }), 'left', i / n * 100)); });
    (o.xLabels || []).forEach(function (l) { xAxis.appendChild(place(h('span', { class: l.strong ? 'day' : '', text: l.text }), 'left', l.at / n * 100)); });
    if (o.endLabel) xAxis.appendChild(h('span', { class: 'now', text: o.endLabel }));

    var tip = h('div', { class: 'hc-tip', hidden: true });
    function show(i) {
      var lines = o.tip(i);
      tip.replaceChildren(h('div', { class: 'when', text: lines[0] }), h('div', { class: 'val', text: lines[1] }));
      if (lines[2]) tip.appendChild(h('div', { class: 'when', text: lines[2] }));
      tip.style.left = tip.style.right = '';
      if (i < n / 2) tip.style.left = ((i + 1) / n * 100) + '%'; else tip.style.right = ((n - i) / n * 100) + '%';
      tip.hidden = false;
    }
    function hide() { tip.hidden = true; }
    var bars = h('div', { class: 'hc-bars' });
    vals.forEach(function (v, i) {
      var col = h('div', { class: 'hc-col' });
      if (v > 0) {
        col.setAttribute('tabindex', '0');
        col.setAttribute('aria-label', o.aria(i));
        col.appendChild(place(h('i', {}), 'height', Math.max(v / scale.top * 100, 1.5)));
      }
      col.addEventListener('pointerenter', function () { show(i); });
      col.addEventListener('focus', function () { show(i); });
      col.addEventListener('pointerleave', hide);
      col.addEventListener('blur', hide);
      bars.appendChild(col);
    });
    plot.appendChild(bars);
    if (ref) plot.appendChild(place(h('div', { class: 'hc-ref' }, h('span', { text: ref.text })), 'bottom', ref.value / scale.top * 100));
    if (maxV > 0 && o.peakText) {
      var side = peak < 4 ? ' l' : peak > n - 5 ? ' r' : '';
      var label = place(h('span', { class: 'hc-peak' + side, text: o.peakText(maxV) }), 'bottom', maxV / scale.top * 100);
      if (side === ' r') label.style.right = ((n - peak - 1) / n * 100) + '%';
      else label.style.left = ((peak + (side ? 0 : 0.5)) / n * 100) + '%';
      plot.appendChild(label);
    }
    plot.appendChild(tip);
    return h('div', { class: 'hchart' + (o.cls ? ' ' + o.cls : ''), role: 'group', 'aria-label': o.label },
      h('div', { class: 'hc-body' }, yAxis, plot, h('div', {}), xAxis));
  }

  function hourRange(from) { return md(from) + ' ' + hm(from) + ' – ' + hm(from + HOUR); }

  function hourChart(hist, L, unit) {
    var n = hist.buckets, start = hist.start_ms, labels = [], lines = [];
    for (var i = 0; i < n; i++) {
      var hour = new Date(start + i * HOUR).getHours();
      if (hour !== 0 && hour !== 12) continue;
      if (hour === 0) lines.push(i);
      if (i > n - 6) continue;  // no room left for a label before the right edge
      labels.push({ at: i, strong: hour === 0, text: hour === 0 ? md(start + i * HOUR) : '12:00' });
    }
    return barChart({
      values: L.hourly, xLabels: labels, dayLines: lines, endLabel: '現在 ' + hm(hist.as_of_ms), peakText: wan,
      ref: hist.own > 0 ? { value: hist.own, text: '你的待借資金 ' + wan(hist.own) } : null,
      tip: function (i) { return [hourRange(start + i * HOUR), num(L.hourly[i], 0) + ' ' + unit, L.hourly_trades[i] ? num(L.hourly_trades[i], 0) + ' 筆成交' : '沒有成交到這個年化']; },
      aria: function (i) { return hourRange(start + i * HOUR) + '：' + num(L.hourly[i], 0) + ' ' + unit + '，' + L.hourly_trades[i] + ' 筆'; },
      label: '每小時成交金額，年化 ' + pct(L.apr) + ' 以上'
    });
  }

  // Thirty days ending today (the days Bitfinex counts, UTC), one bar on each day that paid interest.
  function dailyChart(daily, now, unit) {
    if (!daily.length) return h('div', { class: 'empty', text: '還沒有利息紀錄。利息每天早上 9:30 左右入帳，第一筆在放貸成交後的隔天。' });
    var today = Math.floor(now / DAY), byDate = {}, vals = [], rows = [], labels = [];
    daily.forEach(function (d) { byDate[d.date] = d; });
    for (var i = 0; i < 30; i++) {
      var date = new Date((today - 29 + i) * DAY).toISOString().slice(0, 10), d = byDate[date] || null;
      rows.push({ date: date.replace(/-/g, '/'), d: d });
      vals.push(d ? Math.max(0, Number(d.interest) || 0) : 0);
      if (i % 9 === 0 && i <= 18) labels.push({ at: i, strong: true, text: rows[i].date.slice(5) });
    }
    return barChart({
      cls: 'earn', values: vals, xLabels: labels, endLabel: rows[29].date.slice(5), peakText: function (v) { return num(v, 2); },
      tip: function (i) {
        var d = rows[i].d, rate = d && d.daily_rate !== null && d.daily_rate !== undefined ? '當日實收年化 ' + num(d.daily_rate * 36500, 2) + '%' : '';
        return [rows[i].date, d ? num(d.interest, 4) + ' ' + unit : '沒有利息入帳', rate];
      },
      aria: function (i) { return rows[i].date + '：利息 ' + num(vals[i], 4) + ' ' + unit; },
      label: '每日利息，近 30 日'
    });
  }

  // Where the funds were over the last day: lent at the bottom, on offer above it, idle is what is left.
  // A reading holds until the next one, so the edges are steps.
  function fundsChart(series) {
    var pts = (series || []).filter(function (p) { return Number(p.balance) > 0; });
    if (pts.length < 2) return h('div', { class: 'empty', text: '資料累積中。機器人再跑幾輪，這裡會畫出近 24 小時的資金分布。' });
    var last = pts.length - 1, t0 = pts[0].ts, t1 = pts[last].ts, span = Math.max(t1 - t0, 1);
    function x(i) { return ((pts[i].ts - t0) / span * 1000).toFixed(1); }
    function part(v, p) { return Math.max(0, Math.min(1, (Number(v) || 0) / Number(p.balance))); }
    function lentOf(p) { return part(p.lent, p); }
    function bothOf(p) { return Math.min(1, lentOf(p) + part(p.offered, p)); }
    function zero() { return 0; }
    function y(share) { return (100 - share * 100).toFixed(2); }
    function forward(f) {
      var d = '';
      for (var i = 0; i <= last; i++) { d += (i ? 'L' : 'M') + x(i) + ' ' + y(f(pts[i])); if (i < last) d += 'L' + x(i + 1) + ' ' + y(f(pts[i])); }
      return d;
    }
    function back(f) {
      var d = '';
      for (var i = last; i >= 0; i--) { if (i < last) d += 'L' + x(i + 1) + ' ' + y(f(pts[i])); d += 'L' + x(i) + ' ' + y(f(pts[i])); }
      return d;
    }
    var art = svg('svg', { viewBox: '0 0 1000 100', preserveAspectRatio: 'none', 'aria-hidden': 'true' });
    art.appendChild(svg('path', { class: 'offered', d: forward(bothOf) + back(lentOf) + 'Z' }));
    art.appendChild(svg('path', { class: 'lent', d: forward(lentOf) + back(zero) + 'Z' }));
    art.appendChild(svg('path', { class: 'edge', d: forward(bothOf) }));
    art.appendChild(svg('path', { class: 'edge', d: forward(lentOf) }));

    var plot = h('div', { class: 'hc-plot fc-plot', tabindex: '0', role: 'img', 'aria-label': '近 24 小時的資金分布，左右方向鍵逐筆查看' });
    var yAxis = h('div', { class: 'hc-y' }), xAxis = h('div', { class: 'hc-x' });
    plot.appendChild(art);
    [0, 25, 50, 75, 100].forEach(function (t) {
      if (t > 0 && t < 100) plot.appendChild(place(h('div', { class: 'hc-grid' }), 'bottom', t));
      if (t % 50 === 0) yAxis.appendChild(place(h('span', { text: t + '%' }), 'bottom', t));
    });
    var step = span <= 3 * HOUR ? 1 : span <= 12 * HOUR ? 3 : 6, first = new Date(t0);
    first.setMinutes(0, 0, 0);
    for (var ms = first.getTime() + HOUR; ms < t1; ms += HOUR) {
      var hour = new Date(ms).getHours(), at = (ms - t0) / span;
      if (hour % step !== 0 || at > 0.88) continue;
      xAxis.appendChild(place(h('span', { class: hour === 0 ? 'day' : '', text: hour === 0 ? md(ms) : p2(hour) + ':00' }), 'left', at * 100));
    }
    xAxis.appendChild(h('span', { class: 'now', text: '現在 ' + hm(t1) }));

    var cross = h('div', { class: 'fc-cross', hidden: true }), tip = h('div', { class: 'hc-tip', hidden: true }), at = last;
    function row(cls, label, value) { return h('div', { class: 'row' }, h('i', { class: 'sw ' + cls }), h('span', { text: label }), h('b', { text: value })); }
    function show(i, frac) {
      at = i;
      var p = pts[i], bal = Number(p.balance), lent = Number(p.lent) || 0, off = Number(p.offered) || 0;
      var f = frac === undefined ? (p.ts - t0) / span : frac;
      tip.replaceChildren(h('div', { class: 'when', text: clock(t0 + f * span) }),
        row('lent', '放貸中', num(lent, 0) + '（' + num(lent / bal * 100, 1) + '%）'),
        row('offered', '掛單中', num(off, 0) + '（' + num(off / bal * 100, 1) + '%）'),
        row('', '閒置', num(Math.max(0, bal - lent - off), 0)));
      cross.style.left = (f * 100) + '%';
      tip.style.left = tip.style.right = '';
      if (f < 0.5) tip.style.left = (f * 100) + '%'; else tip.style.right = ((1 - f) * 100) + '%';
      cross.hidden = tip.hidden = false;
    }
    function hide() { cross.hidden = tip.hidden = true; }
    plot.addEventListener('pointermove', function (e) {
      var r = plot.getBoundingClientRect(), f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)), ts = t0 + f * span, lo = 0, hi = last;
      while (lo < hi) { var mid = (lo + hi + 1) >> 1; if (pts[mid].ts <= ts) lo = mid; else hi = mid - 1; }
      show(lo, f);
    });
    plot.addEventListener('pointerleave', hide);
    plot.addEventListener('focus', function () { show(at); });
    plot.addEventListener('blur', hide);
    plot.addEventListener('keydown', function (e) {
      if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
      e.preventDefault();
      show(Math.max(0, Math.min(last, at + (e.key === 'ArrowRight' ? 1 : -1))));
    });
    plot.appendChild(cross);
    plot.appendChild(tip);
    var legend = h('div', { class: 'legend' },
      h('span', {}, h('i', { class: 'sw lent' }), '放貸中'), h('span', {}, h('i', { class: 'sw offered' }), '掛單中'), h('span', {}, h('i', { class: 'sw' }), '閒置'));
    return h('div', { class: 'hchart' }, legend, h('div', { class: 'hc-body' }, yAxis, plot, h('div', {}), xAxis));
  }

  // ---- overview tab -----------------------------------------------------------------------

  // When lent money is due back: the next loans to expire, and how long the lent funds stay out on average.
  function dueBack(loans, now) {
    var open = (loans || []).filter(function (l) { return Number(l.amount) > 0 && l.expires_ms; });
    if (!open.length) return null;
    var soonest = Math.min.apply(null, open.map(function (l) { return l.expires_ms; }));
    var next = open.filter(function (l) { return l.expires_ms - soonest < HOUR; });
    var total = 0, weighted = 0, nextAmount = 0;
    open.forEach(function (l) { total += Number(l.amount); weighted += Number(l.amount) * Math.max(0, l.expires_ms - now); });
    next.forEach(function (l) { nextAmount += Number(l.amount); });
    return { when: until(soonest, now), amount: num(nextAmount), count: next.length, days: num(weighted / total / DAY, 1) };
  }

  function summary(snap, e, unit, due) {
    var bal = Number(snap.balance) || 0, lent = Number(snap.lent) || 0, off = Number(snap.offered) || 0, idle = Number(snap.available) || 0, apr = snap.lent_apr;
    function share(v) { return bal > 0 ? num(v / bal * 100, 1) + '%' : '—'; }
    function part(cls, label, v, extra) {
      return h('li', {}, h('i', { class: 'sw ' + cls }), h('span', {}, label, extra ? h('small', { text: '　' + extra }) : null),
        h('span', { class: 'amt', text: num(v) }), h('span', { class: 'pc', text: share(v) }));
    }
    var bar = h('div', { class: 'bar', role: 'img', 'aria-label': '資金分布：放貸中 ' + share(lent) + '，掛單中 ' + share(off) + '，閒置 ' + share(idle) });
    if (bal > 0 && lent > 0) bar.appendChild(place(h('i', { class: 'lent' }), 'width', Math.min(100, lent / bal * 100)));
    if (bal > 0 && off > 0) bar.appendChild(place(h('i', { class: 'offered' }), 'width', Math.min(100, off / bal * 100)));
    bar.appendChild(h('i', { class: 'idle' }));
    var has = apr !== null && apr !== undefined;
    var tail = snap.tail && snap.tail.share > 0 ? snap.tail : null;
    var tailText = tail ? '目標 ' + num(tail.target) + '（' + num(tail.share, tail.share % 1 ? 1 : 0) + '%），掛著 ' + num(tail.offered) + '，已借出 ' + num(tail.lent)
      + '。年化 ' + num(tail.min_apr, 0) + '% 到 ' + num(tail.max_apr, 0) + '%，平常借不到，等飆息' : '';
    var perDay = has ? lent * Number(apr) / 100 / 365 * (1 - FEE) : null;
    // What the whole wallet earns a day after the fee: money that is not lent counts too. Both figures below come from this one rate.
    var daily = has && bal > 0 ? perDay / bal : null;
    // Every day's interest lent again at the same rate for a year. An estimate: the rate will not hold that long.
    var grown = daily === null ? null : Math.pow(1 + daily, 365) - 1;
    return h('div', { class: 'summary' },
      panel('資金', '',
        fig('錢包餘額', num(snap.balance), bal > 0 ? '資金利用率 ' + share(lent) : '', 'lead', unit),
        bar,
        h('ul', { class: 'split' }, part('lent', '放貸中', lent), part('offered', '掛單中', off),
          part('', '閒置', idle, Number(snap.reserve) > 0 ? '含保留 ' + num(snap.reserve) : '')),
        due || tail ? h('div', { class: 'figs due' },
          due ? fig('最近到期', due.when, due.amount + ' ' + unit + '，' + due.count + ' 筆') : null,
          due ? fig('平均還要借出', due.days + ' 天', '依金額加權；借款人可以提前還款') : null,
          tail ? fig('尾單', num(Number(tail.offered) + Number(tail.lent)), tailText, 'span2', unit) : null) : null),
      panel('收益', '',
        fig('實際年化', daily === null ? '—' : pct(daily * 36500),
          has ? '放貸年化 ' + pct(apr) + '，已扣 15% 手續費' + (bal > 0 && lent / bal < 0.995 ? '，沒借出的錢也算進去' : '') : '目前沒有放貸中的部位', 'lead good'),
        h('div', { class: 'figs' },
          fig('估計每日利息', has ? num(perDay) : '—', has ? '照目前放貸中的部位，已扣 15%' : '', '', has ? unit : ''),
          fig('滾倉 1 年可拿到', grown === null ? '—' : num(bal * grown, 0),
            grown === null ? '' : '複利年化 ' + pct(grown * 100) + '，一年後約 ' + num(bal * (1 + grown), 0) + '；假設利率不變', '', grown === null ? '' : unit),
          fig('累計利息', num(e.total), e.payments + ' 筆入帳', '', unit),
          fig('近 30 日利息', num(e.interest_30d), e.days_30d ? e.days_30d + ' 天有利息入帳' : '尚無利息紀錄', '', unit))));
  }

  function logPanel(lines) {
    var body = lines.length
      ? h.apply(null, ['ul', { class: 'log' }].concat(lines.map(function (l) { return h('li', { class: l[2] ? '' : 'fail' }, h('span', { class: 't', text: l[0] }), h('span', { text: l[1] })); })))
      : h('div', { class: 'empty', text: '還沒有動作。機器人掛單或撤單後會列在這裡。' });
    return panel('最近動作', lines.length ? '只列掛單和撤單' : '', body);
  }

  function actionLine(a, now) {
    var what = a.kind === 'cancel' ? '取消掛單' : '掛單';
    var rate = a.apr === null || a.apr === undefined ? 'FRR' : '年化 ' + pct(a.apr);
    var text = (a.live ? '' : '［試算］') + what + ' ' + num(a.amount) + ' @ ' + rate + ' ' + a.period + ' 天' + (a.reason ? '：' + a.reason : '') + (a.error ? '，失敗：' + a.error : '');
    return [ago(a.ts, now), text, a.ok];
  }

  function overviewPane(b, state, unit) {
    var snap = b.snapshot, name = b.settings.name, now = state.now, e = b.earnings;
    function amount(x) { return x.tail ? { text: num(x.amount), chip: '尾單' } : num(x.amount); }
    // When Bitfinex last settled interest on each loan. A bot running older code does not report it: no column then.
    var paid = (snap.loans || []).some(function (l) { return l.last_payout_ms; });
    var loans = (snap.loans || []).map(function (l) {
      return [amount(l), pct(l.apr), String(l.period), until(l.expires_ms, now)].concat(paid ? [l.last_payout_ms ? clock(l.last_payout_ms) : '—'] : []);
    });
    var offers = (snap.offers || []).map(function (o) { return [amount(o), o.apr === null ? 'FRR' : pct(o.apr), String(o.period), o.created_ms ? ago(o.created_ms, now) : '—']; });
    var lines = (b.actions || []).map(function (a) { return actionLine(a, now); });
    var due = dueBack(snap.loans, now);
    return [
      keep(name + ':summary', JSON.stringify([snap.balance, snap.lent, snap.offered, snap.available, snap.reserve, snap.lent_apr, e, unit, due, snap.tail || null]), function () { return summary(snap, e, unit, due); }),
      keep(name + ':charts', JSON.stringify([b.series, b.daily, Math.floor(now / DAY), unit]), function () {
        return h('div', { class: 'grid2' },
          panel('資金分布', '近 24 小時，佔錢包餘額的比例', fundsChart(b.series)),
          panel('每日利息', '近 30 日，' + unit, dailyChart(b.daily || [], now, unit)));
      }),
      keep(name + ':positions', JSON.stringify([loans, offers]), function () {
        return h('div', { class: 'grid2' },
          panel('放貸中', loans.length + ' 筆', table(['金額', '年化', '天數', '到期'].concat(paid ? ['上次結息'] : []), loans, '目前沒有放貸中的部位。')),
          panel('掛單中', offers.length + ' 筆', table(['金額', '年化', '天數', '掛出'], offers, '目前沒有掛單。')));
      }),
      keep(name + ':log', JSON.stringify(lines), function () { return logPanel(lines); })
    ];
  }

  // ---- market tab -------------------------------------------------------------------------

  function verdict(L, hist, span, unit) {
    var hours = hist.buckets + ' 個小時裡';
    if (!L.trades) return ['bad', '借不出去', '近 ' + span + '沒有任何借款成交到這個年化。'];
    if (L.multiple !== null && L.multiple < 1) {
      return ['bad', '量不夠', '近 ' + span + '這個年化以上總共只成交 ' + num(L.volume, 0) + ' ' + unit + '，還不到你的待借資金 ' + num(hist.own, 0) + '。'];
    }
    var enough = L.multiple === null ? '' : '金額夠，但 ';
    var share = L.active_hours / hist.buckets;
    if (share < 1 / 3) return ['warn', '要等', enough + hours + '只有 ' + L.active_hours + ' 個小時有成交，最長連續 ' + L.longest_gap_hours + ' 小時沒有。要等大額借款人出現才借得出去。'];
    if (share < 2 / 3) return ['warn', '時有時無', enough + hours + '有 ' + L.active_hours + ' 個小時有成交，最長連續 ' + L.longest_gap_hours + ' 小時沒有。'];
    return ['', '經常成交', hours + '有 ' + L.active_hours + ' 個小時有成交到這個年化。'];
  }

  function burstRow(b) {
    var sameDay = md(b.start_ms) === md(b.end_ms), seconds = (b.end_ms - b.start_ms) / 1000;
    var when = seconds < 60 ? clock(b.start_ms) : sameDay ? clock(b.start_ms) + ' – ' + hm(b.end_ms) : clock(b.start_ms) + ' – ' + clock(b.end_ms);
    var lasted = seconds < 60 ? '同一分鐘內' : seconds < 3600 ? Math.round(seconds / 60) + ' 分鐘' : num(seconds / 3600, 1) + ' 小時';
    var rates = Math.abs(b.max_apr - b.min_apr) < 0.005 ? pct(b.min_apr) : pct(b.min_apr) + ' – ' + pct(b.max_apr);
    return [when, lasted, num(b.volume, 0), num(b.trades, 0), num(b.largest, 0), rates];
  }

  function ladder(hist, L, span, pick) {
    var maxV = Math.max.apply(null, hist.levels.map(function (x) { return x.volume; })) || 1;
    var head = ['年化', '近 6 小時', '近 24 小時', '近 ' + span, '', '筆數', '有成交的小時', '最長沒成交'].concat(hist.own > 0 ? ['是待借資金的'] : []);
    var thead = h('thead', {}, h.apply(null, ['tr', {}].concat(head.map(function (t) { return h('th', { text: t }); }))));
    var tbody = h('tbody', {});
    hist.levels.forEach(function (x) {
      var first = h('td', {}, h('button', { type: 'button', 'aria-pressed': x === L ? 'true' : 'false', text: '≥ ' + pct(x.apr) }));
      x.marks.forEach(function (m) { first.appendChild(h('span', { class: 'chip', text: MARK_TEXT[m] || m })); });
      var bar = h('td', { class: 'lbar' }, h('span', {}, place(h('i', {}), 'width', x.volume / maxV * 100)));
      var cells = [num(x.volume_6h, 0), num(x.volume_24h, 0), num(x.volume, 0)].map(function (t) { return h('td', { class: t === '0' ? 'zero' : '', text: t }); });
      var tr = h('tr', { class: x === L ? 'sel' : '' }, first, cells[0], cells[1], cells[2], bar,
        h('td', { text: num(x.trades, 0) }), h('td', { text: x.active_hours + ' / ' + hist.buckets }), h('td', { text: x.trades ? x.longest_gap_hours + ' 小時' : '—' }),
        hist.own > 0 ? h('td', { class: x.trades ? '' : 'zero', text: !x.trades ? '—' : x.multiple >= 10 ? num(x.multiple, 0) + ' 倍' : num(x.multiple, 1) + ' 倍' }) : null);
      tr.addEventListener('click', function () { pick(x.apr); });
      tbody.appendChild(tr);
    });
    return h('div', { class: 'scroll tall' }, h('table', { class: 'ladder' }, thead, tbody));
  }

  function buildDemand(hist, name, unit, pick) {
    var L = hist.levels[hist.focus], chosen = focusApr[name];
    if (chosen !== undefined) hist.levels.forEach(function (x) { if (Math.abs(x.apr - chosen) < 0.005) L = x; });
    var span = spanText(hist.hours), v = verdict(L, hist, span, unit), now = Date.now();
    var rate = h('div', { class: 'rate' }, '年化 ', h('b', { text: pct(L.apr) }), ' 以上');
    L.marks.forEach(function (m) { rate.appendChild(h('span', { class: 'chip', text: MARK_TEXT[m] || m })); });
    var box = h('div', { class: 'demand' },
      h('section', {},
        h('div', { class: 'verdict' }, rate, h('span', { class: 'pill ' + v[0], text: v[1] })),
        h('p', { class: 'note ' + (v[0] === '' ? 'ok' : v[0] === 'warn' ? '' : 'bad'), text: v[2] }),
        h('div', { class: 'figs wide' },
          fig('成交金額', num(L.volume, 0), '約 ' + wan(L.volume) + '，佔全部成交 ' + num(L.share * 100, 1) + '%', '', unit),
          L.multiple === null ? null : fig('是你待借資金的', num(L.multiple, L.multiple >= 10 ? 0 : 1) + ' 倍', '待借 ' + num(hist.own, 0)),
          fig('成交筆數', num(L.trades, 0), L.trades ? '最大一筆 ' + wan(L.largest) + '，中位 ' + num(L.median_size, 0) : ''),
          fig('有成交的小時', L.active_hours + ' / ' + hist.buckets, L.trades ? '最長連續 ' + L.longest_gap_hours + ' 小時沒有' : ''),
          fig('最近一筆', L.last ? ago(L.last.ms, now) : '—', L.last ? clock(L.last.ms) + '，' + num(L.last.amount, 0) + ' @ ' + pct(L.last.apr) + '，' + L.last.period + ' 天期' : ''))));
    if (L.trades) {
      var rows = [];
      for (var i = hist.buckets - 1; i >= 0; i--) if (L.hourly_trades[i]) rows.push([hourRange(hist.start_ms + i * HOUR), num(L.hourly[i], 0), num(L.hourly_trades[i], 0)]);
      var detail = h('details', { class: 'more', open: !!hourlyOpen[name] }, h('summary', { text: '每小時明細（' + rows.length + ' 個有成交的小時）' }), table(['時間', '成交金額', '筆數'], rows, ''));
      detail.addEventListener('toggle', function () { hourlyOpen[name] = detail.open; });
      box.appendChild(h('section', {},
        h('h4', {}, '每小時成交金額', h('small', { text: '年化 ' + pct(L.apr) + ' 以上，近 ' + span + '，' + unit })),
        hourChart(hist, L, unit), detail));
      var more = L.bursts_total > L.bursts.length ? '。只列最近 ' + L.bursts.length + ' 波，共 ' + L.bursts_total + ' 波' : '';
      box.appendChild(h('section', {},
        h('h4', {}, '每一波成交', h('small', { text: '相隔 ' + hist.burst_gap_minutes + ' 分鐘內的成交算同一波' + more })),
        table(['時間', '持續', '成交金額', '筆數', '最大一筆', '年化'], L.bursts.map(burstRow), ''),
        // Short waves that run up through a range of rates: one large borrower taking the cheapest offers first.
        L.bursts.every(function (b) { return b.end_ms - b.start_ms < 5 * 60000 && b.max_apr - b.min_apr >= 0.005; })
          ? h('div', { class: 'hint', text: '這幾波都在幾分鐘內結束，年化由低到高一路成交：是大額借款人一次借一大筆，從最便宜的掛單往上吃，吃到這個年化才輪到。掛得越低越先被借走。' })
          : null));
    }
    box.appendChild(h('section', {},
      h('h4', {}, '換個年化比較', h('small', { text: '點任一列，上面的數字和圖會換成那個年化' })),
      ladder(hist, L, span, pick)));
    box.appendChild(h('div', { class: 'hint', text: '只算你的掛單（' + hist.period + ' 天期）吃得到的借款。這是整個市場的成交：同一年化排在你前面的掛單會先被借走，實際輪到你的會比較少。資料到 ' + clock(hist.as_of_ms) + '。' }));
    return box;
  }

  function pricing(a) {
    var notes = a.notes || [];
    return panel('機器人現在的定價', '',
      h('div', { class: 'figs wide' },
        fig('掛單區間', Math.abs(a.high_apr - a.low_apr) < 0.005 ? pct(a.low_apr) : pct(a.low_apr) + ' – ' + pct(a.high_apr)),
        fig('短天期成交中位', pct(a.short_median_apr)),
        fig('FRR', pct(a.frr_apr))),
      h('div', { class: 'basis' }, a.basis, notes.length ? h.apply(null, ['ul', {}].concat(notes.map(function (n) { return h('li', { text: n }); }))) : null));
  }

  function marketPane(b, unit) {
    var s = b.settings, snap = b.snapshot, name = s.name, m = snap.market, a = snap.anchors, out = [];
    if (a && a.basis) out.push(keep(name + ':pricing', JSON.stringify(a), function () { return pricing(a); }));
    if (m && m.rows) {
      out.push(keep(name + ':trades', JSON.stringify([m.rows, m.hours, m.period]), function () {
        return panel('市場成交', '其他人最近實際借到的年化，近 ' + num(m.hours, 1) + ' 小時',
          table(['天期', '成交量', '最低', '低位', '中位', '高位', '最新一筆'], m.rows.map(function (r) {
            var label = r.label + (r.serves ? ' ●' : '');
            if (!r.trades) return [label, '沒有成交', '—', '—', '—', '—', '—'];
            return [label, num(r.volume, 0), pct(r.min_apr), pct(r.low_apr), pct(r.median_apr), pct(r.high_apr), pct(r.last_apr)];
          }), '沒有成交資料。'),
          h('div', { class: 'hint', text: '● 你的掛單（' + m.period + ' 天期）吃得到的借款。低位、高位是成交量的第 10、第 90 百分位。' }));
      }));
      var hist = m.history;
      out.push(keep(name + ':demand', JSON.stringify(hist || null) + '|' + focusApr[name], function () {
        var body;
        if (hist && hist.levels && hist.levels.length) body = buildDemand(hist, name, unit, function (apr) { focusApr[name] = apr; if (lastState) render(lastState); });
        else if (hist && hist.error) body = h('p', { class: 'note bad', text: '成交統計失敗：' + hist.error });
        else body = h('div', { class: 'empty', text: '近 3 天的成交資料讀取中，下一輪就會顯示。' });
        return panel('這個年化借得出去嗎', '', body);
      }));
    }
    if (!out.length) out.push(keep(name + ':nomarket', '', function () { return h('div', { class: 'empty', text: '還沒有市場資料，機器人下一輪讀到後會顯示。' }); }));
    return out;
  }

  // ---- settings tab -----------------------------------------------------------------------

  function send(path, body) {
    return fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Lender-Token': TOKEN },
      body: JSON.stringify(body)
    }).then(function (r) { return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status)); return j; }); });
  }
  function post(name, changes) { return send('/api/bots/' + encodeURIComponent(name) + '/settings', changes); }

  function settingsForm(s) {
    var name = s.name, unit = unitOf(s);
    var msg = h('span', { class: 'form-msg', role: 'status' });
    var modes = h('div', { class: 'modes' });
    Object.keys(MODE_TEXT).forEach(function (m) {
      modes.appendChild(h('label', { class: 'mode' },
        h('input', { type: 'radio', name: 'mode', value: m, checked: s.mode === m }),
        h('span', {}, h('b', { text: MODE_TEXT[m][0] }), h('small', { text: MODE_TEXT[m][1] }))));
    });
    var days = h('select', { name: 'max_period_days' });
    DAY_OPTIONS.concat(DAY_OPTIONS.indexOf(s.max_period_days) < 0 ? [s.max_period_days] : []).sort(function (a, b) { return a - b; }).forEach(function (d) {
      days.appendChild(h('option', { value: d, selected: d === s.max_period_days, text: d + ' 天' + (d === 14 ? '（資金最靈活）' : d === 120 ? '（鎖最久）' : '') }));
    });
    var reserve = h('input', { type: 'number', name: 'reserve', min: 0, step: 'any', value: s.reserve });
    var minApr = h('input', { type: 'number', name: 'min_apr', min: 0, max: 365, step: 'any', value: s.min_apr });
    var maxApr = h('input', { type: 'number', name: 'max_apr', min: 0, max: 365, step: 'any', value: s.max_apr || 0 });
    // A bot started before the tail existed does not know these settings: they show after it is restarted.
    var hasTail = s.tail_share !== undefined;
    var tailShare = h('input', { type: 'number', name: 'tail_share', min: 0, max: 100, step: 'any', value: s.tail_share || 0 });
    var tailMin = h('input', { type: 'number', name: 'tail_min_apr', min: 1, max: 2555, step: 'any', value: hasTail ? s.tail_min_apr : 100 });
    var tailMax = h('input', { type: 'number', name: 'tail_max_apr', min: 1, max: 2555, step: 'any', value: hasTail ? s.tail_max_apr : 1000 });
    var save = h('button', { type: 'submit', class: 'primary', text: '儲存設定' });
    var undo = h('button', { type: 'button', text: '還原' });
    function field(label, control, help) { return h('label', {}, h('span', { text: label }), control, h('small', { text: help })); }
    var form = h('form', { class: 'panel settings' },
      h('fieldset', {}, h('legend', { text: '放貸模式' }), modes),
      h('fieldset', {}, h('legend', { text: '條件' }), h('div', { class: 'fields' },
        field('最長天數', days, '只用在高利模式，新掛的單才會套用'),
        field('保留資金（' + unit + '）', reserve, '這筆錢不會借出'),
        field('最低年化 %', minApr, '低於這個利率不掛單'),
        field('最高年化 %', maxApr, '掛單不高於它，0 代表不限'))),
      hasTail ? h('fieldset', {}, h('legend', { text: '尾單（等飆息）' }),
        h('p', { class: 'hint', text: '把一部分資金用 120 天期掛在平常借不到的高利率，市場飆息時才會成交。這筆錢平常是閒置的，沒有利息；飆息時借出的部位多半幾小時內就被還掉，賺的是那幾小時的高利率。回來的錢會先補滿尾單，再掛一般單。比例填 0 就是關閉。' }),
        h('div', { class: 'fields' },
          field('尾單比例 %', tailShare, '佔可借出資金（餘額減保留）的比例，0 代表關閉'),
          field('尾單最低年化 %', tailMin, '從這裡開始掛。一般掛單不會掛到這個利率以上'),
          field('尾單最高年化 %', tailMax, '最高掛到這裡。交易所上限是 2555（日息 7%）'))) : null,
      h('div', { class: 'form-end' }, save, undo, msg));
    form.addEventListener('input', function () { dirty[name] = true; msg.textContent = ''; });
    undo.addEventListener('click', function () { dirty[name] = false; forms[name] = null; if (lastState) render(lastState); });
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var mode = form.querySelector('input[name="mode"]:checked');
      var changes = { mode: mode ? mode.value : s.mode, max_period_days: Number(days.value), reserve: Number(reserve.value || 0), min_apr: Number(minApr.value || 0), max_apr: Number(maxApr.value || 0) };
      if (hasTail) {
        changes.tail_share = Number(tailShare.value || 0);
        changes.tail_min_apr = Number(tailMin.value || 0);
        changes.tail_max_apr = Number(tailMax.value || 0);
      }
      save.disabled = true;
      post(name, changes).then(function () {
        dirty[name] = false;
        forms[name] = null;  // build the form again from what was saved
        return refresh().then(function () {
          var fresh = forms[name] && forms[name].el.querySelector('.form-msg');
          if (fresh) { fresh.className = 'form-msg ok'; fresh.textContent = '已儲存，已套用'; }
        });
      }).catch(function (err) {
        msg.className = 'form-msg bad'; msg.textContent = '儲存失敗：' + err.message;
      }).then(function () { save.disabled = false; });
    });
    return form;
  }

  function formFor(s) {
    var key = JSON.stringify(s), f = forms[s.name];
    if (f && (f.key === key || dirty[s.name] || f.el.contains(document.activeElement))) return f.el;
    forms[s.name] = { key: key, el: settingsForm(s) };
    return forms[s.name].el;
  }

  // ---- one bot ----------------------------------------------------------------------------

  function currentTab(name) {
    if (!tabOf[name]) {
      var saved = null;
      try { saved = window.sessionStorage.getItem('tab:' + name); } catch (e) { saved = null; }
      tabOf[name] = TABS.some(function (t) { return t[0] === saved; }) ? saved : 'overview';
    }
    return tabOf[name];
  }
  function openTab(name, id) {
    tabOf[name] = id;
    try { window.sessionStorage.setItem('tab:' + name, id); } catch (e) { /* the tab is still remembered until the page closes */ }
    if (lastState) render(lastState);
  }

  function makeCard(name) {
    var c = { enabled: true, tabButtons: {} };
    c.title = h('span', {});
    c.chips = h('span', {});
    c.toggleMsg = h('span', { class: 'bad', role: 'status' });
    c.toggle = h('button', { type: 'button' });
    c.toggle.addEventListener('click', function () {
      c.toggle.disabled = true;
      c.toggleMsg.textContent = '';
      post(name, { enabled: !c.enabled }).then(refresh).catch(function (err) { c.toggleMsg.textContent = '操作失敗：' + err.message; }).then(function () { c.toggle.disabled = false; });
    });
    c.tabs = h('div', { class: 'tabs', role: 'tablist', 'aria-label': name });
    TABS.forEach(function (t) {
      var b = h('button', { type: 'button', role: 'tab', id: 'tab-' + (++uid), text: t[1] });
      b.addEventListener('click', function () { openTab(name, t[0]); });
      c.tabButtons[t[0]] = b;
      c.tabs.appendChild(b);
    });
    c.tabs.addEventListener('keydown', function (e) {
      if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
      var ids = TABS.map(function (t) { return t[0]; });
      var next = ids[(ids.indexOf(currentTab(name)) + (e.key === 'ArrowRight' ? 1 : ids.length - 1)) % ids.length];
      e.preventDefault();
      openTab(name, next);
      c.tabButtons[next].focus();
    });
    c.alerts = h('div', { class: 'alerts' });
    c.pane = h('div', { class: 'pane', role: 'tabpanel' });
    c.el = h('article', { class: 'bot', 'data-bot': name },
      h('header', { class: 'bot-head' }, h('h2', {}, c.title, c.chips), h('div', { class: 'acts' }, c.toggleMsg, c.toggle)),
      c.alerts, c.tabs, c.pane);
    return c;
  }

  function updateCard(c, b, state) {
    var s = b.settings, snap = b.snapshot, now = state.now, name = s.name, unit = unitOf(s);
    var st = !s.enabled ? STATUS.paused : snap ? (STATUS[snap.status] || STATUS.running) : ['尚未執行', 'off'];
    var mode = (MODE_TEXT[s.mode] || [s.mode])[0] + (s.mode === 'high_yield' ? ' · ' + s.max_period_days + ' 天' : ' · 2 天');
    c.enabled = s.enabled;
    c.title.textContent = name;
    c.toggle.textContent = s.enabled ? '暫停' : '啟動';
    setChildren(c.chips, [keep(name + ':chips', [st[0], st[1], unit, mode].join('|'), function () {
      return h('span', { class: 'chips' }, h('span', { class: 'pill ' + st[1], text: st[0] }), h('span', { class: 'chip', text: unit }), h('span', { class: 'chip', text: mode }));
    })]);

    var notes = [];
    if (snap) {
      if (b.stale) notes.push(['bad', '資料已經 ' + ago(snap.ts, now) + '沒有更新，請確認機器人還在執行。']);
      if (snap.note) notes.push([snap.status === 'error' ? 'bad' : '', snap.note]);
      if (snap.status === 'error') {
        notes.push(['bad', snap.as_of_ms
          ? '現在讀不到帳戶。下面是 ' + clock(snap.as_of_ms) + '（' + ago(snap.as_of_ms, now) + '）最後一次讀到的數字，之後的成交和還款這裡看不到。最近一次嘗試：' + ago(snap.ts, now) + '。'
          : '還沒有成功讀過帳戶，沒有數字可以顯示。最近一次嘗試：' + ago(snap.ts, now) + '。']);
      }
    }
    setChildren(c.alerts, notes.map(function (n, i) {
      return keep(name + ':note' + i, n.join('|'), function () { return h('p', { class: 'note ' + n[0], text: n[1] }); });
    }));

    var tab = currentTab(name), kids;
    TABS.forEach(function (t) {
      c.tabButtons[t[0]].setAttribute('aria-selected', t[0] === tab ? 'true' : 'false');
      c.tabButtons[t[0]].tabIndex = t[0] === tab ? 0 : -1;
    });
    c.pane.setAttribute('aria-labelledby', c.tabButtons[tab].id);
    if (tab === 'settings') kids = [formFor(s)];
    else if (!snap || (snap.status === 'error' && !snap.as_of_ms)) {
      kids = [keep(name + ':nodata', snap ? 'unread' : 'new', function () {
        return h('div', { class: 'panel' }, h('div', { class: 'empty', text: snap ? '還沒有成功讀過帳戶。讀到之後，資金、收益和部位會顯示在這裡。' : '還沒有資料。機器人跑完第一輪，資金、收益和部位就會顯示在這裡。' }));
      })];
    } else kids = tab === 'market' ? marketPane(b, unit) : overviewPane(b, state, unit);
    setChildren(c.pane, kids);
  }

  // ---- another currency -------------------------------------------------------------------

  // A lender's settings in one line: what a new lender would start with.
  function settingsLine(s) {
    var parts = [(MODE_TEXT[s.mode] || [s.mode])[0] + (s.mode === 'high_yield' ? ' ' + s.max_period_days + ' 天' : ' 2 天')];
    parts.push(Number(s.max_apr) > 0 ? '年化 ' + pct(s.min_apr) + ' 到 ' + pct(s.max_apr) : '最低年化 ' + pct(s.min_apr) + '，不設上限');
    parts.push('保留 ' + num(s.reserve, 0));
    if (Number(s.tail_share) > 0) parts.push('尾單 ' + num(s.tail_share, s.tail_share % 1 ? 1 : 0) + '%');
    return parts.join('、');
  }

  // One block per currency that has no lender yet. A bot running older code does not say which: nothing is shown then.
  function addSection(state) {
    var list = state.addable || [];
    if (!list.length) return null;
    var blocks = list.map(function (a) {
      var st = adding[a.currency] || (adding[a.currency] = {});
      var unit = unitOf(a);
      var like = state.bots.filter(function (b) { return b.settings.name === a.like; })[0];
      var line = like ? settingsLine(like.settings) : '';
      return keep('add:' + a.currency, JSON.stringify([a, line, state.live, !!st.open, !!st.busy, st.msg || '']), function () {
        function again() { if (lastState) render(lastState); }
        if (!st.open) {
          var start = h('button', { type: 'button', text: '新增 ' + unit + ' 放貸' });
          start.addEventListener('click', function () {
            st.open = true;
            again();
            var opened = kept['add:' + a.currency];
            if (opened) opened.el.focus();
          });
          return h('div', { class: 'add-row' }, h('p', { text: '還可以放貸 ' + unit + '。新增後設定比照 ' + a.like + '，先暫停，由你啟動。' }), start);
        }
        var yes = h('button', { type: 'button', class: 'primary', text: '確定新增', disabled: !!st.busy });
        var no = h('button', { type: 'button', text: '取消', disabled: !!st.busy });
        yes.addEventListener('click', function () {
          st.busy = true;
          st.msg = '';
          again();
          send('/api/bots', { currency: a.currency }).then(function (j) {
            delete adding[a.currency];
            tabOf[j.settings.name] = 'settings';  // what it copied is the first thing to look at
            return refresh().then(function () {
              var card = cards[j.settings.name];
              if (card) { card.el.scrollIntoView({ block: 'start' }); card.tabButtons.settings.focus(); }  // never the start button: a stray key press must not start lending
            });
          }).catch(function (err) {
            st.busy = false;
            st.msg = '新增失敗：' + err.message;
            again();
          });
        });
        no.addEventListener('click', function () { st.open = false; st.msg = ''; again(); });
        return h('section', { class: 'panel add-confirm', tabindex: '-1', 'aria-label': '新增 ' + unit + ' 放貸' },
          h('h3', { text: '新增 ' + unit + ' 放貸' }),
          h('ul', {},
            h('li', { text: '帳戶裡所有 ' + unit + ' 放貸掛單都會交給它管理。它暫停時會把這些掛單撤掉：你如果有手動掛的 ' + unit + ' 單，新增後馬上會被撤。已經借出去的部位不受影響。'
              + (state.live ? '' : '（現在是試算模式，不會真的撤單。）') }),
            h('li', { text: '設定比照 ' + a.like + (line ? '：' + line : '') + '。這些數字原本是為 ' + (like ? unitOf(like.settings) : '另一個幣種') + ' 設的，' + unit + ' 的行情不一樣。' }),
            h('li', { text: '建立後是暫停的，不會掛單。到它的「設定」確認之後，按「啟動」才開始放貸。' })),
          h('div', { class: 'form-end' }, yes, no, h('span', { class: 'form-msg bad', role: 'status', text: st.msg || '' })));
      });
    });
    var wrap = keep('add', '', function () { return h('div', { class: 'add' }); });
    setChildren(wrap, blocks);
    return wrap;
  }

  function render(state) {
    lastState = state;
    var mode = document.getElementById('run-mode'), updated = document.getElementById('updated');
    mode.textContent = state.live ? '實際放貸' : '試算模式（不送出掛單）';
    mode.className = 'pill' + (state.live ? '' : ' warn');
    updated.textContent = '更新於 ' + clock(state.now);
    updated.className = 'muted';
    var seen = {};
    var kids = state.bots.map(function (b) {
      var name = b.settings.name;
      seen[name] = true;
      if (!cards[name]) cards[name] = makeCard(name);
      updateCard(cards[name], b, state);
      return cards[name].el;
    });
    Object.keys(cards).forEach(function (name) { if (!seen[name]) delete cards[name]; });
    if (!kids.length) kids = [keep('nobots', '', function () { return h('p', { class: 'empty', text: 'config.json 裡還沒有設定機器人。' }); })];
    setChildren(document.getElementById('bots'), kids.concat([addSection(state)]));
  }

  function refresh() {
    return fetch('/api/state', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(render, function () {
      var updated = document.getElementById('updated');
      updated.textContent = '連不上機器人（程式可能已停止）';
      updated.className = 'bad';
    });
  }

  refresh();
  setInterval(function () { if (!document.hidden) refresh(); }, REFRESH_MS);
})();
