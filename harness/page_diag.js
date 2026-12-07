/* Basalt page diagnostics: evaluated on demand, returns {issues:[...], summary:{...}}. No network, no globals kept.
   Layout defects (overflow/clipping/overlap/unreadable text) and axe-style accessibility rules that can be decided
   from the DOM + computed style alone. Each issue: {rule, kind: layout|a11y|asset, severity: error|warn, selector, detail}. */
() => {
  const issues = [];
  const add = (rule, kind, severity, el, detail) => { if (issues.length < 200) issues.push({rule, kind, severity, selector: sel(el), detail}); };
  function sel(el) {
    if (!el || !el.tagName) return '';
    if (el.id) return el.tagName.toLowerCase() + '#' + el.id;
    let s = el.tagName.toLowerCase(); const c = (el.className && el.className.baseVal === undefined ? String(el.className) : '').trim().split(/\s+/).filter(Boolean)[0];
    if (c) s += '.' + c; return s;
  }
  const vw = innerWidth, vh = innerHeight;
  const visible = el => { const cs = getComputedStyle(el); if (cs.display === 'none' || cs.visibility === 'hidden' || +cs.opacity === 0) return false;
    const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const all = Array.from(document.body ? document.body.querySelectorAll('*') : []).filter(e => !['SCRIPT', 'STYLE', 'META', 'LINK', 'NOSCRIPT', 'TEMPLATE', 'HEAD'].includes(e.tagName));
  const vis = all.filter(visible);

  // ---- layout
  const de = document.documentElement;
  if (de.scrollWidth > vw + 1) add('horizontal-overflow', 'layout', 'error', de, `document is ${de.scrollWidth}px wide in a ${vw}px viewport`);
  let off = 0;
  for (const el of vis) { const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    if (cs.position === 'fixed' || el.closest('canvas,svg')) continue;
    if (r.right > vw + 2 && r.left < vw && off++ < 8) add('offscreen-right', 'layout', 'warn', el, `extends to x=${Math.round(r.right)} beyond viewport ${vw}`);
  }
  let clip = 0;
  for (const el of vis) { const cs = getComputedStyle(el);
    if ((cs.overflowX !== 'visible' || cs.overflowY !== 'visible') && (el.scrollWidth > el.clientWidth + 2 || el.scrollHeight > el.clientHeight + 2)
        && el.clientWidth > 0 && cs.overflow !== 'auto' && cs.overflow !== 'scroll' && cs.overflowX !== 'auto' && cs.overflowY !== 'auto' && el.textContent.trim()
        && clip++ < 8) add('clipped-content', 'layout', 'warn', el, `content ${el.scrollWidth}x${el.scrollHeight} clipped to ${el.clientWidth}x${el.clientHeight}`);
    if (cs.textOverflow === 'ellipsis' && el.scrollWidth > el.clientWidth + 1 && clip++ < 8) add('text-truncated', 'layout', 'warn', el, 'text truncated with ellipsis');
  }
  const inter = vis.filter(e => e.matches('a[href],button,input:not([type=hidden]),select,textarea,[role=button],[tabindex]:not([tabindex="-1"])')).slice(0, 120);
  let ov = 0;
  for (let i = 0; i < inter.length && ov < 8; i++) for (let j = i + 1; j < inter.length && ov < 8; j++) {
    const a = inter[i], b = inter[j]; if (a.contains(b) || b.contains(a)) continue;
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    const w = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left), h = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
    if (w > 2 && h > 2 && (w * h) / Math.min(ra.width * ra.height, rb.width * rb.height) > 0.3) { ov++; add('overlapping-controls', 'layout', 'error', a, `overlaps ${sel(b)} by ${Math.round(w)}x${Math.round(h)}px`); }
  }
  // ---- readability
  const parseC = s => { const m = s.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(/[ ,/]+/).filter(Boolean).map(Number); return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; };
  const lum = c => { const f = v => { v /= 255; return v <= .03928 ? v / 12.92 : Math.pow((v + .055) / 1.055, 2.4); }; return .2126 * f(c.r) + .7152 * f(c.g) + .0722 * f(c.b); };
  const bgOf = el => { let acc = {r: 255, g: 255, b: 255}; const chain = []; for (let e = el; e; e = e.parentElement) chain.push(e);
    for (const e of chain.reverse()) { const c = parseC(getComputedStyle(e).backgroundColor); if (c && c.a > 0) acc = {r: c.r * c.a + acc.r * (1 - c.a), g: c.g * c.a + acc.g * (1 - c.a), b: c.b * c.a + acc.b * (1 - c.a)}; } return acc; };
  let lc = 0, sm = 0;
  for (const el of vis) { const own = Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim()); if (!own) continue;
    const cs = getComputedStyle(el), fg = parseC(cs.color); if (!fg) continue;
    const size = parseFloat(cs.fontSize), bold = +cs.fontWeight >= 700;
    if (size < 11 && sm++ < 6) add('tiny-text', 'layout', 'warn', el, `font-size ${size}px`);
    const bg = bgOf(el), L1 = lum({r: fg.r * fg.a + bg.r * (1 - fg.a), g: fg.g * fg.a + bg.g * (1 - fg.a), b: fg.b * fg.a + bg.b * (1 - fg.a)}), L2 = lum(bg);
    const ratio = (Math.max(L1, L2) + .05) / (Math.min(L1, L2) + .05), need = (size >= 24 || (size >= 18.66 && bold)) ? 3 : 4.5;
    if (ratio < need && lc++ < 8) add('low-contrast', 'a11y', 'error', el, `contrast ${ratio.toFixed(2)} < ${need}`);
  }
  // ---- assets
  for (const im of document.images) if (im.complete && im.naturalWidth === 0 && (im.currentSrc || im.src)) add('broken-image', 'asset', 'error', im, (im.currentSrc || im.src).slice(-80));
  // ---- accessibility (axe-like)
  const name = el => (el.getAttribute('aria-label') || '').trim() || (el.getAttribute('aria-labelledby') ? el.getAttribute('aria-labelledby').split(/\s+/).map(i => (document.getElementById(i) || {}).textContent || '').join(' ').trim() : '')
    || (el.textContent || '').trim() || (el.getAttribute('title') || '').trim() || (el.getAttribute('alt') || '').trim() || (el.querySelector('img[alt]:not([alt=""])') ? 'img' : '');
  if (!de.getAttribute('lang')) add('html-has-lang', 'a11y', 'error', de, 'missing lang attribute');
  if (!document.title.trim()) add('document-title', 'a11y', 'error', de, 'document has no title');
  const vp = document.querySelector('meta[name=viewport]');
  if (!vp) add('meta-viewport', 'a11y', 'warn', de, 'no viewport meta (poor mobile rendering)');
  else if (/user-scalable\s*=\s*(no|0)|maximum-scale\s*=\s*1(\.0)?(?![0-9])/.test(vp.content)) add('meta-viewport-zoom', 'a11y', 'error', vp, 'zoom disabled');
  for (const im of document.images) if (!im.hasAttribute('alt') && im.getAttribute('role') !== 'presentation') add('image-alt', 'a11y', 'error', im, 'img without alt');
  for (const el of document.querySelectorAll('button,[role=button]')) if (visible(el) && !name(el)) add('button-name', 'a11y', 'error', el, 'button has no accessible name');
  for (const el of document.querySelectorAll('a[href]')) if (visible(el) && !name(el)) add('link-name', 'a11y', 'error', el, 'link has no accessible name');
  for (const el of document.querySelectorAll('input:not([type=hidden]):not([type=submit]):not([type=button]),select,textarea')) {
    if (!visible(el)) continue; const id = el.id;
    const labelled = el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || el.getAttribute('title') || el.closest('label') || (id && document.querySelector('label[for="' + CSS.escape(id) + '"]'));
    if (!labelled) add('label', 'a11y', 'error', el, 'form control without label');
  }
  const ids = {}; for (const el of document.querySelectorAll('[id]')) { if (ids[el.id]) add('duplicate-id', 'a11y', 'error', el, 'duplicate id ' + el.id); ids[el.id] = 1; }
  let prevH = 0; for (const h of document.querySelectorAll('h1,h2,h3,h4,h5,h6')) { const l = +h.tagName[1]; if (prevH && l > prevH + 1) add('heading-order', 'a11y', 'warn', h, `h${prevH} -> h${l}`); prevH = l; }
  if (!document.querySelector('h1') && document.body && document.body.innerText.trim()) add('page-has-heading-one', 'a11y', 'warn', de, 'no h1');
  if (!document.querySelector('main,[role=main]') && document.body && document.body.innerText.trim().length > 200) add('landmark-main', 'a11y', 'warn', de, 'no main landmark');
  for (const el of document.querySelectorAll('[tabindex]')) if (+el.getAttribute('tabindex') > 0) add('tabindex', 'a11y', 'warn', el, 'positive tabindex');
  for (const el of document.querySelectorAll('[aria-hidden=true]')) if (el.matches('a[href],button,input,select,textarea,[tabindex]:not([tabindex="-1"])')) add('aria-hidden-focus', 'a11y', 'error', el, 'focusable element hidden from AT');
  let ts = 0; for (const el of inter) { const r = el.getBoundingClientRect(); if ((r.width < 24 || r.height < 24) && ts++ < 6) add('target-size', 'a11y', 'warn', el, `${Math.round(r.width)}x${Math.round(r.height)}px`); }
  for (const c of document.querySelectorAll('canvas')) if (visible(c) && !c.getAttribute('aria-label') && !c.getAttribute('role') && !c.textContent.trim()) add('canvas-alt', 'a11y', 'warn', c, 'canvas has no text alternative');

  const count = (k, s) => issues.filter(i => i.kind === k && (!s || i.severity === s)).length;
  return {issues, summary: {total: issues.length, layout_errors: count('layout', 'error'), layout_warnings: count('layout', 'warn'),
    a11y_errors: count('a11y', 'error'), a11y_warnings: count('a11y', 'warn'), asset_errors: count('asset', 'error'),
    elements: vis.length, viewport: [vw, vh], document: [de.scrollWidth, de.scrollHeight]}};
}
