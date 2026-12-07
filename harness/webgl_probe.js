/* Basalt page probe, injected before any page script (init script). General purpose: it hooks the browser's
   own WebGL/rAF/PerformanceObserver APIs, so it works for Three.js, Babylon, raw WebGL, or no WebGL at all.
   Everything it reports is page-side telemetry; independent evidence (pixels) is measured by the harness. */
(() => {
  if (window.__basaltProbe) return;
  const P = window.__basaltProbe = {
    version: 1, contexts: [], counters: {draw_calls: 0, triangles: 0, points: 0, lines: 0, instanced_calls: 0},
    live: {textures: 0, buffers: 0, programs: 0, shaders: 0, framebuffers: 0, renderbuffers: 0, vertex_arrays: 0},
    created: {textures: 0, buffers: 0, programs: 0, shaders: 0, framebuffers: 0, renderbuffers: 0, vertex_arrays: 0},
    frames: [], longtasks: [], layout_shifts: 0, errors: [], rafCount: 0, glErrors: 0,
  };
  const KIND = {createTexture: ['textures', 'deleteTexture'], createBuffer: ['buffers', 'deleteBuffer'],
    createProgram: ['programs', 'deleteProgram'], createShader: ['shaders', 'deleteShader'],
    createFramebuffer: ['framebuffers', 'deleteFramebuffer'], createRenderbuffer: ['renderbuffers', 'deleteRenderbuffer'],
    createVertexArray: ['vertex_arrays', 'deleteVertexArray']};
  const TRI = 4, TRI_STRIP = 5, TRI_FAN = 6, POINTS = 0, LINES = 1, LINE_STRIP = 3, LINE_LOOP = 2;
  function prim(mode, count, inst) {
    const c = P.counters; c.draw_calls++; if (inst > 1) c.instanced_calls++;
    inst = inst || 1;
    if (mode === TRI) c.triangles += Math.floor(count / 3) * inst;
    else if (mode === TRI_STRIP || mode === TRI_FAN) c.triangles += Math.max(0, count - 2) * inst;
    else if (mode === POINTS) c.points += count * inst;
    else if (mode === LINES) c.lines += Math.floor(count / 2) * inst;
    else if (mode === LINE_STRIP || mode === LINE_LOOP) c.lines += Math.max(0, count - 1) * inst;
  }
  function wrapGL(proto) {
    if (!proto || proto.__basaltWrapped) return;
    Object.defineProperty(proto, '__basaltWrapped', {value: true});
    const w = (name, fn) => { const o = proto[name]; if (typeof o !== 'function') return;
      proto[name] = function (...a) { try { fn(a); } catch (e) {} return o.apply(this, a); }; };
    w('drawArrays', a => prim(a[0], a[2], 1));
    w('drawElements', a => prim(a[0], a[1], 1));
    w('drawRangeElements', a => prim(a[0], a[3], 1));
    w('drawArraysInstanced', a => prim(a[0], a[2], a[3]));
    w('drawElementsInstanced', a => prim(a[0], a[1], a[4]));
    for (const [create, [kind, del]] of Object.entries(KIND)) {
      const oc = proto[create], od = proto[del];
      if (typeof oc === 'function') proto[create] = function (...a) { const r = oc.apply(this, a);
        if (r) { P.live[kind]++; P.created[kind]++; } return r; };
      if (typeof od === 'function') proto[del] = function (...a) { if (a[0]) P.live[kind] = Math.max(0, P.live[kind] - 1);
        return od.apply(this, a); };
    }
  }
  if (window.WebGLRenderingContext) wrapGL(WebGLRenderingContext.prototype);
  if (window.WebGL2RenderingContext) wrapGL(WebGL2RenderingContext.prototype);

  const origGet = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = function (type, attrs) {
    const ctx = origGet.call(this, type, attrs);
    if (ctx && !this.__basaltSeen) {
      this.__basaltSeen = true;
      const rec = {canvas: this, type: String(type), attrs: attrs || null, lost: false, lost_count: 0, restored_count: 0};
      P.contexts.push(rec);
      this.addEventListener('webglcontextlost', () => { rec.lost = true; rec.lost_count++; }, false);
      this.addEventListener('webglcontextrestored', () => { rec.lost = false; rec.restored_count++; }, false);
      this.addEventListener('webglcontextcreationerror', e => P.errors.push('context creation: ' + (e.statusMessage || '')), false);
    }
    return ctx;
  };

  // Frame boundary = requestAnimationFrame callback. Per-frame draw/triangle counts are deltas.
  const origRaf = window.requestAnimationFrame.bind(window);
  let last = {d: 0, t: 0}, lastT = 0;
  window.requestAnimationFrame = cb => origRaf(ts => {
    P.rafCount++;
    const now = performance.now();
    if (lastT) { P.frames.push({dt: now - lastT, draws: P.counters.draw_calls - last.d, tris: P.counters.triangles - last.t});
      if (P.frames.length > 600) P.frames.shift(); }
    lastT = now; last = {d: P.counters.draw_calls, t: P.counters.triangles};
    return cb(ts);
  });

  try { new PerformanceObserver(l => { for (const e of l.getEntries()) { P.longtasks.push({start: e.startTime, duration: e.duration});
    if (P.longtasks.length > 300) P.longtasks.shift(); } }).observe({type: 'longtask', buffered: true}); } catch (e) {}
  try { new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) P.layout_shifts += e.value; })
    .observe({type: 'layout-shift', buffered: true}); } catch (e) {}

  function findRenderers() {
    const out = [];
    const cands = [window.__basaltRenderer];
    try { for (const k of Object.keys(window)) { const v = window[k];
      if (v && typeof v === 'object' && v.info && v.info.render && v.domElement && typeof v.render === 'function') cands.push(v); } } catch (e) {}
    for (const r of new Set(cands)) if (r && r.info) out.push({
      draw_calls: r.info.render.calls, triangles: r.info.render.triangles, points: r.info.render.points, lines: r.info.render.lines,
      frame: r.info.render.frame, geometries: r.info.memory && r.info.memory.geometries, textures: r.info.memory && r.info.memory.textures,
      programs: r.info.programs ? r.info.programs.length : null,
    });
    return out;
  }
  function pct(arr, q) { if (!arr.length) return null; const s = [...arr].sort((a, b) => a - b); return s[Math.min(s.length - 1, Math.floor((s.length - 1) * q))]; }

  P.canvases = function () {
    return Array.from(document.querySelectorAll('canvas')).map((c, i) => {
      const r = c.getBoundingClientRect(), rec = P.contexts.find(x => x.canvas === c);
      const info = {index: i, id: c.id || null, width: c.width, height: c.height, css: [r.x, r.y, r.width, r.height].map(Math.round),
        context: rec ? rec.type : null, context_lost: rec ? rec.lost : null, lost_events: rec ? rec.lost_count : 0,
        restored_events: rec ? rec.restored_count : 0, preserve_drawing_buffer: rec && rec.attrs ? !!rec.attrs.preserveDrawingBuffer : false};
      try { if (rec && rec.type === '2d') { const g = c.getContext('2d'); const d = g.getImageData(0, 0, Math.min(c.width, 256), Math.min(c.height, 256)).data;
        let s = 0, s2 = 0, n = d.length / 4; for (let k = 0; k < d.length; k += 4) { const y = .299 * d[k] + .587 * d[k + 1] + .114 * d[k + 2]; s += y; s2 += y * y; }
        info.readback_luma_std = Math.sqrt(Math.max(0, s2 / n - (s / n) ** 2)); } } catch (e) { info.readback_error = String(e).slice(0, 80); }
      return info;
    });
  };
  P.webgl = function () {
    const gls = P.contexts.filter(c => /webgl/.test(c.type));
    let gpu = null;
    try { const c = gls[0] && gls[0].canvas.getContext(gls[0].type); const e = c && c.getExtension('WEBGL_debug_renderer_info');
      gpu = e ? {vendor: c.getParameter(e.UNMASKED_VENDOR_WEBGL), renderer: c.getParameter(e.UNMASKED_RENDERER_WEBGL)} : null; } catch (e) {}
    return {webgl_contexts: gls.length, context_lost: gls.some(c => c.lost), context_loss_events: gls.reduce((a, c) => a + c.lost_count, 0),
      three_present: !!window.THREE, three_revision: window.THREE ? window.THREE.REVISION : null, gpu,
      gl_counters: {...P.counters}, live_objects: {...P.live}, created_objects: {...P.created},
      per_frame: {draw_calls_p50: pct(P.frames.map(f => f.draws), .5), triangles_p50: pct(P.frames.map(f => f.tris), .5), frames_observed: P.frames.length},
      three_renderers: findRenderers(), errors: P.errors.slice(0, 20), canvases: P.canvases()};
  };
  // Sample frame pacing for `ms` milliseconds. Resolves even if the page never animates (frames=0).
  P.perf = function (ms) {
    return new Promise(resolve => {
      const dts = [], t0 = performance.now(), lt0 = P.longtasks.length; let prev = t0, id;
      const end = () => { const total = performance.now() - t0, lt = P.longtasks.slice(lt0);
        const nav = performance.getEntriesByType('navigation')[0], res = performance.getEntriesByType('resource'), pt = performance.getEntriesByType('paint');
        const mem = performance.memory;
        resolve({duration_ms: total, frames: dts.length, fps: dts.length ? 1000 * dts.length / dts.reduce((a, b) => a + b, 0) : 0,
          frame_ms: {p50: pct(dts, .5), p95: pct(dts, .95), p99: pct(dts, .99), max: dts.length ? Math.max(...dts) : null, mean: dts.length ? dts.reduce((a, b) => a + b, 0) / dts.length : null},
          dropped_frames: dts.filter(d => d > 33.4).length,
          long_tasks: {count: lt.length, total_ms: lt.reduce((a, e) => a + e.duration, 0), max_ms: lt.length ? Math.max(...lt.map(e => e.duration)) : 0,
            blocking_ms: lt.reduce((a, e) => a + Math.max(0, e.duration - 50), 0)},
          js_heap: mem ? {used: mem.usedJSHeapSize, total: mem.totalJSHeapSize, limit: mem.jsHeapSizeLimit} : null,
          load: nav ? {dom_content_loaded_ms: nav.domContentLoadedEventEnd, load_ms: nav.loadEventEnd, response_end_ms: nav.responseEnd} : null,
          first_paint_ms: (pt.find(p => p.name === 'first-paint') || {}).startTime ?? null,
          first_contentful_paint_ms: (pt.find(p => p.name === 'first-contentful-paint') || {}).startTime ?? null,
          resources: {count: res.length, transfer_bytes: res.reduce((a, r) => a + (r.transferSize || r.encodedBodySize || 0), 0),
            slowest: res.slice().sort((a, b) => b.duration - a.duration).slice(0, 3).map(r => ({name: r.name.slice(-80), ms: Math.round(r.duration)}))},
          cumulative_layout_shift: P.layout_shifts, webgl: P.contexts.length ? {draw_calls_per_frame_p50: pct(P.frames.map(f => f.draws), .5), triangles_per_frame_p50: pct(P.frames.map(f => f.tris), .5)} : null});
      };
      const tick = now => { dts.push(now - prev); prev = now; if (now - t0 >= ms) end(); else id = origRaf(tick); };
      id = origRaf(tick);
      setTimeout(() => { if (!dts.length || performance.now() - t0 >= ms + 1500) end(); }, ms + 2000);
    });
  };
})();
