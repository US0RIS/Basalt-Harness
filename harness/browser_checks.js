// Deterministic visual criteria; selector/expected are data, not executable JS.
(check) => {
  const result = {kind: check.kind, selector: check.selector, expected: check.expected, actual: null, pass: false};
  try {
    const matches = Array.from(document.querySelectorAll(check.selector));
    if (check.kind === 'color') {
      const property = check.property || 'color';
      const supported = ['color','background-color','border-top-color','border-right-color','border-bottom-color','border-left-color','outline-color','fill','stroke'];
      if (!supported.includes(property) || typeof check.expected !== 'string' || !matches.length) {
        result.detail = 'missing element or invalid color criterion';
        return result;
      }
      const probe = document.createElement('span');
      probe.style.setProperty(property, check.expected, 'important');
      if (!probe.style.getPropertyValue(property)) {
        result.detail = 'invalid expected CSS color';
        return result;
      }
      probe.style.setProperty('position','fixed','important');
      probe.style.setProperty('visibility','hidden','important');
      document.body.appendChild(probe);
      let expected;
      try { expected = getComputedStyle(probe).getPropertyValue(property).trim(); }
      finally { probe.remove(); }
      const actual = matches.slice(0,300).map(e=>getComputedStyle(e).getPropertyValue(property).trim());
      result.actual = actual;
      result.normalized_expected = expected;
      result.pass = matches.length <= 300 && actual.every(x=>x === expected);
    } else if (check.kind === 'spacing') {
      const axis = check.axis || 'x';
      const tolerance = check.tolerance === undefined ? 1 : check.tolerance;
      if (!['x','y'].includes(axis) || typeof tolerance !== 'number' || !Number.isFinite(tolerance) ||
          tolerance < 0 || typeof check.expected !== 'number' || !Number.isFinite(check.expected) ||
          matches.length < 2 || matches.length > 300) {
        result.detail = 'spacing needs two or more elements, finite pixel gap and tolerance';
        return result;
      }
      const rects = matches.map(e=>e.getBoundingClientRect()).filter(r=>r.width>0 && r.height>0);
      if (rects.length !== matches.length) {
        result.detail = 'one or more elements have no visible bounding box';
        return result;
      }
      const [start,end,crossStart,crossEnd] = axis === 'x' ? ['left','right','top','bottom'] : ['top','bottom','left','right'];
      rects.sort((a,b)=>a[start]-b[start]);
      // A wrapping layout cannot masquerade as uniform single-axis spacing.
      const commonStart = Math.max(...rects.map(r=>r[crossStart]));
      const commonEnd = Math.min(...rects.map(r=>r[crossEnd]));
      const gaps = rects.slice(1).map((r,i)=>r[start]-rects[i][end]);
      result.actual = gaps;
      result.pass = commonEnd > commonStart && gaps.every(g=>Math.abs(g-check.expected)<=tolerance);
      if (commonEnd <= commonStart) result.detail = 'elements do not share a row/column';
    } else {
      result.detail = 'unsupported visual check';
    }
  } catch(e) {
    result.detail = String(e).slice(0,300);
  }
  return result;
}
