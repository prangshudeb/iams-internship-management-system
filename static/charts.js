/* Tiny dependency-free charts for IAMS (all text is escaped). */
window.IAMS = (function () {
  function esc(s) { return String(s).replace(/[&<>"']/g, function (c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  function col(v) { return v >= 75 ? '#2f8f55' : (v >= 50 ? '#2f55d4' : '#d9534f'); }

  // vertical bars: data = [{label, sub, value, tip}]
  function bars(el, data, o) {
    o = o || {};
    if (!data.length) { el.innerHTML = '<p class="empty">' + esc(o.empty || 'No data yet.') + '</p>'; return; }
    var W = 460, H = 240, L = 32, B = 46, T = 18, R = 6, n = data.length, cw = (W - L - R) / n, bw = Math.min(48, cw * 0.62);
    var max = o.max || Math.max.apply(null, data.map(function (d) { return d.value; })) || 1;
    var s = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" style="width:100%;height:auto;display:block">';
    [0, .25, .5, .75, 1].forEach(function (f) {
      var y = T + (H - T - B) * (1 - f);
      s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y + '" y2="' + y + '" stroke="#e3e9f6"/>' +
           '<text x="' + (L - 6) + '" y="' + (y + 4) + '" font-size="11" fill="#8a97b8" text-anchor="end">' + Math.round(max * f) + '</text>';
    });
    data.forEach(function (d, i) {
      var x = L + cw * i + (cw - bw) / 2, h = (H - T - B) * d.value / max, y = H - B - h;
      var c = o.color ? o.color(d) : col(d.value);
      s += '<g><title>' + esc(d.tip || (d.label + ': ' + d.value)) + '</title><rect x="' + x + '" y="' + y + '" width="' + bw + '" height="' + Math.max(h, 1) + '" rx="5" fill="' + c + '"/>' +
           (o.hideZero && !d.value ? '' : '<text x="' + (x + bw / 2) + '" y="' + (y - 5) + '" font-size="11" font-weight="700" fill="#0f1b4d" text-anchor="middle">' + esc(d.text != null ? d.text : d.value) + '</text>') +
           '<text x="' + (x + bw / 2) + '" y="' + (H - B + 16) + '" font-size="11" fill="#5b6aa0" text-anchor="middle">' + esc(d.label) + '</text>' +
           (d.sub ? '<text x="' + (x + bw / 2) + '" y="' + (H - B + 30) + '" font-size="10" fill="#8a97b8" text-anchor="middle">' + esc(d.sub) + '</text>' : '') + '</g>';
    });
    el.innerHTML = s + '</svg>';
  }

  // horizontal bars (long labels): data = [{label, value, text, href}]
  function hbars(el, data, o) {
    o = o || {};
    if (!data.length) { el.innerHTML = '<p class="empty">' + esc(o.empty || 'No data yet.') + '</p>'; return; }
    var max = o.max || 100;
    el.innerHTML = data.map(function (d) {
      var w = Math.max(0, Math.min(100, d.value / max * 100)), c = d.color || (o.color ? o.color(d) : col(d.value));
      return '<div style="display:grid;grid-template-columns:minmax(80px,1.3fr) 2fr 52px;gap:10px;align-items:center;margin:9px 0;font-size:13px">' +
        '<span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="' + esc(d.label) + '">' + esc(d.label) + '</span>' +
        '<div style="height:10px;background:#e6ebf7;border-radius:6px;overflow:hidden"><i style="display:block;height:100%;width:' + w + '%;background:' + c + ';border-radius:6px"></i></div>' +
        '<b style="text-align:right">' + esc(d.text != null ? d.text : d.value) + '</b></div>';
    }).join('');
  }

  // line + area: data = [{label, value, tip}]  (value is 0-100)
  function line(el, data, o) {
    o = o || {};
    if (!data.length) { el.innerHTML = '<p class="empty">' + esc(o.empty || 'No data yet.') + '</p>'; return; }
    var W = 460, H = 230, L = 32, B = 30, T = 16, R = 12, n = data.length;
    var X = function (i) { return n === 1 ? (L + W - R) / 2 : L + (W - L - R) * i / (n - 1); };
    var Y = function (v) { return T + (H - T - B) * (1 - v / 100); };
    var pts = data.map(function (d, i) { return X(i) + ',' + Y(d.value); });
    var s = '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;display:block"><defs><linearGradient id="lg" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="#2f55d4" stop-opacity=".28"/><stop offset="1" stop-color="#2f55d4" stop-opacity="0"/></linearGradient></defs>';
    [0, 25, 50, 75, 100].forEach(function (v) {
      s += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + Y(v) + '" y2="' + Y(v) + '" stroke="#e3e9f6"/><text x="' + (L - 6) + '" y="' + (Y(v) + 4) + '" font-size="11" fill="#8a97b8" text-anchor="end">' + v + '</text>';
    });
    s += '<polygon points="' + X(0) + ',' + Y(0) + ' ' + pts.join(' ') + ' ' + X(n - 1) + ',' + Y(0) + '" fill="url(#lg)"/>' +
         '<polyline points="' + pts.join(' ') + '" fill="none" stroke="#2f55d4" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>';
    var step = Math.ceil(n / 8);
    data.forEach(function (d, i) {
      s += '<g><title>' + esc(d.tip || d.label) + '</title><circle cx="' + X(i) + '" cy="' + Y(d.value) + '" r="4.5" fill="#fff" stroke="#2f55d4" stroke-width="2.5"/></g>';
      if (i % step === 0 || i === n - 1) s += '<text x="' + X(i) + '" y="' + (H - 10) + '" font-size="11" fill="#5b6aa0" text-anchor="middle">' + esc(d.label) + '</text>';
    });
    el.innerHTML = s + '</svg>';
  }

  // histogram of 10 bins (score %)
  function hist(el, bins) {
    var data = bins.map(function (c, i) { return { label: (i * 10) + '-' + (i * 10 + 10), value: c, tip: c + ' intern(s) scored ' + (i * 10) + '-' + (i * 10 + 10) + '%' }; });
    if (!bins.some(function (c) { return c > 0; })) { el.innerHTML = '<p class="empty">No assessment scores yet.</p>'; return; }
    bars(el, data, { hideZero: true, max: Math.max(Math.max.apply(null, bins), 4), color: function (d) { var lo = parseInt(d.label, 10); return lo >= 70 ? '#2f8f55' : (lo >= 40 ? '#2f55d4' : '#d9534f'); } });
  }
  return { esc: esc, bars: bars, hbars: hbars, line: line, hist: hist, col: col };
})();
