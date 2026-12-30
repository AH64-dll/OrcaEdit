// Runs inside an animated scene. Gives Orca three things: how to move time, what the
// scene contains, and a fingerprint of everything visible at a moment. Reading the
// page costs about 1/50 of drawing it, so Orca can tell which frames really changed.
(() => {
  if (window.__orca) return;
  const O = (window.__orca = {}), res = {};
  const SKIP = new Set(['SCRIPT', 'STYLE', 'LINK', 'META', 'TITLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD']);
  const UNREADABLE = new Set(['CANVAS', 'VIDEO', 'IFRAME', 'OBJECT', 'EMBED']);
  let rules = [], base = [0x811c9dc5 | 0, 0x1b873593 | 0], files = '', blind = false, cache = new WeakMap();

  const mix = (h, s) => {
    let a = h[0], b = h[1];
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      a = Math.imul(a ^ c, 0x9e3779b1); a ^= a >>> 15;
      b = Math.imul(b ^ c, 0x5f356495); b ^= b >>> 13;
    }
    h[0] = a; h[1] = b;
  };
  const text = h => (h[0] >>> 0).toString(16).padStart(8, '0') + (h[1] >>> 0).toString(16).padStart(8, '0');
  const short = s => { const h = [7, 13]; mix(h, s); return text(h); };
  const full = (u, from) => { try { return new URL(u, from).href; } catch { return u; } };
  const content = u => res[u.split('#')[0]] || '?';
  const urls = (s, from) => s.includes('url(')
    ? s.replace(/url\((['"]?)([^'")]+)\1\)/g, (m, q, u) => u.startsWith('data:') ? m : m + content(full(u, from))) : s;

  O.prepare = async () => {
    await document.fonts.ready;
    await Promise.all([...document.images].map(i => i.decode().catch(() => 0)));
    let how = 'seek';
    const moving = document.getAnimations().filter(a => !a.paused && a.playState !== 'paused');
    const hold = t => document.getAnimations().forEach(a => { a.pause(); a.currentTime = t * 1000; });
    if (typeof window.seek === 'function') {
      if (moving.length) { const own = window.seek; window.seek = t => { own(t); hold(t); }; } // CSS animations follow too
    } else {
      const lines = window.__timelines ? Object.values(window.__timelines) : [];
      if (lines.length) {
        how = 'timelines';
        window.seek = t => lines.forEach(l => { if (l.pause) l.pause(); (l.totalTime || l.time || l.seek).call(l, t); });
        const said = [...document.querySelectorAll('[data-duration]')].map(e => parseFloat(e.dataset.duration) || 0);
        window.DURATION ??= Math.max(0, ...said, ...lines.map(l => (l.totalDuration || l.duration).call(l)));
      } else if (moving.length) {
        how = 'css';
        const end = a => { const e = a.effect && a.effect.getComputedTiming().endTime; return Number.isFinite(+e) ? +e / 1000 : 0; };
        window.DURATION ??= Math.max(0, ...moving.map(end));
        window.seek = hold;
      } else return { error: 'no-time' };
    }
    if (!(window.DURATION > 0)) return { error: 'no-duration' };
    // Run every animation once, so what the page keeps on its elements does not depend on
    // which moments were visited before.
    window.seek(window.DURATION); window.seek(0);
    const scenes = (Array.isArray(window.SCENES) ? window.SCENES : []).map((s, i) => ({
      name: String(s.name ?? s.title ?? s.label ?? s.id ?? s.i ?? i + 1), start: +(s.start ?? s.at ?? 0),
      dur: +(s.dur ?? s.duration ?? (s.end != null ? s.end - s.start : 0)) }));
    const cues = (Array.isArray(window.CUES) ? window.CUES : []).map(c => Array.isArray(c)
      ? { at: +c[0], file: String(c[1]), gain_db: +(c[2] || 0) }
      : { at: +(c.at ?? c.time ?? 0), file: String(c.file ?? c.name ?? c.sound), gain_db: +(c.gain_db ?? c.gain ?? 0) });
    // Anything that still moves on its own would make every build different.
    const now = () => { const h = [1, 2]; walk(document.documentElement, '', h, 0); return text(h); };
    const before = now();
    await new Promise(r => setTimeout(r, 60));
    const notes = before === now() ? [] : ['Something on the page moves by itself instead of following seek(t). Pause it, or drive it from seek.'];
    cache = new WeakMap();
    return { duration: +window.DURATION, scenes, cues, how, notes };
  };

  const collect = (list, from) => {
    for (const r of list) {
      if (r.selectorText !== undefined) {
        const sel = r.selectorText.replace(/::?(before|after|first-letter|first-line|marker|selection|placeholder|backdrop)\b/g, '');
        rules.push([sel.trim() || '*', short(urls(r.cssText, from))]);
      } else if (r.styleSheet) collect(r.styleSheet.cssRules, r.styleSheet.href || from);
      else if (r.cssRules && !/^@(-webkit-)?keyframes/.test(r.cssText)) { mix(base, r.conditionText || r.name || ''); collect(r.cssRules, from); }
      else mix(base, urls(r.cssText, from)); // fonts, keyframes: they can affect anything
    }
  };

  // res: {file address: content hash}. Called once per page, after everything has loaded.
  O.learn = (known, allFiles) => {
    Object.assign(res, known); files = allFiles; rules = []; cache = new WeakMap(); blind = false;
    base = [0x811c9dc5 | 0, 0x1b873593 | 0];
    mix(base, `${innerWidth}x${innerHeight}`);
    for (const sheet of document.styleSheets) {
      try { collect(sheet.cssRules, sheet.href || document.baseURI); } catch { blind = true; }
    }
    if (blind) mix(base, files);
    return { rules: rules.length, blind };
  };

  // Hash of the style rules that apply to an element; recomputed only if it or a parent changed.
  const styled = (el, sig) => {
    const known = cache.get(el);
    if (known && known[0] === sig) return known[1];
    let out = '';
    for (const [selector, id] of rules) { let hit; try { hit = el.matches(selector); } catch { hit = true; } if (hit) out += id; }
    out = short(out);
    cache.set(el, [sig, out]);
    return out;
  };

  const walk = (el, up, h, t) => {
    if (SKIP.has(el.tagName)) return;
    if (!el.checkVisibility({ opacityProperty: true }) && getComputedStyle(el).display !== 'contents') return;
    let sig = up + '>' + el.tagName, style = '';
    for (const a of el.attributes) {
      if (a.name === 'style') style = urls(a.value, document.baseURI); else sig += '|' + a.name + '=' + a.value;
    }
    sig = short(sig);
    if (getComputedStyle(el).visibility === 'visible') {
      const r = el.getBoundingClientRect();
      mix(h, `${sig};${style};${styled(el, sig)};${r.x.toFixed(2)},${r.y.toFixed(2)},${r.width.toFixed(2)},${r.height.toFixed(2)}`);
      if (el.tagName === 'IMG') mix(h, content(el.currentSrc || el.src));
      else if (UNREADABLE.has(el.tagName) || el.shadowRoot) { mix(h, `@${t}${files}`); O.unreadable = el.tagName.toLowerCase(); }
      else if ('value' in el && typeof el.value === 'string') mix(h, el.value);
      if (el.tagName === 'svg') {
        const drawn = el.outerHTML;
        mix(h, drawn);
        for (const m of drawn.matchAll(/href="([^"]+)"/g)) {
          const target = m[1][0] === '#' ? document.getElementById(m[1].slice(1)) : null;
          mix(h, target ? target.outerHTML : content(full(m[1], document.baseURI)));
        }
        for (const inner of el.querySelectorAll('*')) mix(h, styled(inner, short(sig + inner.tagName + inner.getAttribute('class') + inner.id)));
        return;
      }
      for (const n of el.childNodes) if (n.nodeType === 3) mix(h, n.data);
    } else if (el.tagName === 'svg') return;
    for (const child of el.children) walk(child, sig, h, t);
  };

  O.print = t => {
    window.seek(t);
    const h = [base[0], base[1]];
    for (const a of document.getAnimations()) mix(h, `${a.currentTime}`);
    walk(document.documentElement, '', h, t);
    return text(h);
  };
  O.prints = (first, last, fps) => { const out = []; for (let f = first; f < last; f++) out.push(O.print(f / fps)); return out; };
})();
