/* term.js: a small terminal emulator for the Scarlet PC app. No libraries; a classic script in the browser and a CommonJS module in Node. */
(function () {   // its own scope: the page has its own hex(), Screen and friends

const TERM_16 = [
  '#000000', '#cd0000', '#00cd00', '#cdcd00', '#0000ee', '#cd00cd', '#00cdcd', '#e5e5e5',
  '#7f7f7f', '#ff0000', '#00ff00', '#ffff00', '#5c5cff', '#ff00ff', '#00ffff', '#ffffff'
];

function term256(n) {
  n = n | 0;
  if (n < 16) return TERM_16[n];
  if (n < 232) {
    const i = n - 16;
    const r = Math.floor(i / 36), g = Math.floor((i % 36) / 6), b = i % 6;
    const v = (k) => (k === 0 ? 0 : 55 + k * 40);
    return hex(v(r), v(g), v(b));
  }
  const g = 8 + (n - 232) * 10;
  return hex(g, g, g);
}

function hex(r, g, b) {
  const p = (k) => Math.max(0, Math.min(255, k | 0)).toString(16).padStart(2, '0');
  return '#' + p(r) + p(g) + p(b);
}

function paramNum(parts, i, d) {
  if (i >= parts.length) return d;
  const n = parseInt(parts[i], 10);
  return Number.isFinite(n) ? n : d;
}

class Screen {
  constructor(cols = 100, rows = 30, scrollback = 5000) {
    this.cols = cols;
    this.rows = rows;
    this.scrollback = scrollback;
    this.lines = [];
    this.top = 0;
    this.cursor = { x: 0, y: 0 };
    this.cursorVisible = true;
    this.title = '';
    this.full = false;
    this.dirty = new Set();
    this.buf = '';
    this.state = 0; /* 0 text, 1 after ESC, 2 in CSI, 3 in OSC */
    this.csi = '';
    this.osc = '';
    this.saved = null;
    this.alt = null;
    this.cur = { fg: null, bg: null, bold: false, dim: false, italic: false, underline: false, inverse: false };
  }

  newLine() {
    const l = new Array(this.cols);
    for (let i = 0; i < this.cols; i++) l[i] = { ch: ' ', s: null };
    return l;
  }

  get base() { return this.top; }

  touch(i) { this.dirty.add(i); }

  markLine(sy) {
    const i = this.base + sy;
    if (i >= 0 && i < this.lines.length) this.touch(i);
  }

  line(sy) {
    const i = this.top + sy;
    while (this.lines.length <= i) this.lines.push(this.newLine());
    return this.lines[i];
  }

  styleOf() {
    const c = this.cur;
    if (!c.fg && !c.bg && !c.bold && !c.dim && !c.italic && !c.underline && !c.inverse) return null;
    return { fg: c.fg, bg: c.bg, bold: c.bold, dim: c.dim, italic: c.italic, underline: c.underline, inverse: c.inverse };
  }

  put(ch, s) {
    const l = this.line(this.cursor.y);
    const x = this.cursor.x;
    if (x >= 0 && x < this.cols) {
      l[x] = { ch, s };
      this.touch(this.base + this.cursor.y);
    }
  }

  scrollUp() {
    this.top++;
    while (this.lines.length < this.top + this.rows) this.lines.push(this.newLine());
    while (this.top > this.scrollback) {
      this.lines.shift();
      this.top--;
      this.full = true;
    }
    for (let sy = 0; sy < this.rows; sy++) this.markLine(sy);
  }

  lf() {
    if (this.cursor.y === this.rows - 1) this.scrollUp();
    else this.cursor.y++;
  }

  write(text) {
    if (typeof text !== 'string') text = String(text);
    this.buf += text;
    let i = 0;
    while (i < this.buf.length) {
      const ch = this.buf[i];
      if (this.state === 0) {
        if (ch === '\x1b') { this.state = 1; i++; continue; }
        this.print(ch);
        i++;
      } else if (this.state === 1) {
        if (ch === '[') { this.state = 2; this.csi = ''; i++; continue; }
        if (ch === ']') { this.state = 3; this.osc = ''; i++; continue; }
        /* other ESC x two-character sequences are ignored */
        this.state = 0; i++;
      } else if (this.state === 2) {
        const code = this.buf.charCodeAt(i);
        if (code >= 0x40 && code <= 0x7e) { this.csiEnd(ch); this.state = 0; i++; continue; }
        this.csi += ch; i++;
      } else {
        if (ch === '\x07') { this.oscEnd(); this.state = 0; i++; continue; }
        if (ch === '\x1b') {
          if (this.buf[i + 1] === '\\') { this.oscEnd(); this.state = 0; i += 2; continue; }
          this.oscEnd(); this.state = 1; i++; continue;
        }
        this.osc += ch; i++;
      }
    }
    this.buf = '';
  }

  print(ch) {
    const s = this.styleOf();
    if (ch === '\r') { this.cursor.x = 0; return; }
    if (ch === '\n') { this.lf(); return; }
    if (ch === '\b') { if (this.cursor.x > 0) this.cursor.x--; return; }
    if (ch === '\t') {
      let x = (Math.floor(this.cursor.x / 8) + 1) * 8;
      if (x >= this.cols) x = this.cols - 1;
      this.cursor.x = x;
      return;
    }
    if (ch === '\x07') return;
    this.put(ch, s);
    this.cursor.x++;
    if (this.cursor.x >= this.cols) { this.cursor.x = 0; this.lf(); }
  }

  csiEnd(final) {
    const priv = this.csi.startsWith('?');
    const raw = priv ? this.csi.slice(1) : this.csi;
    const parts = raw.split(';');
    const num = (i, d) => paramNum(parts, i, d);
    if (final === 'm') { this.sgr(parts); return; }
    if (final === 'K') {
      const mode = num(0, 0);
      const l = this.line(this.cursor.y);
      const a = mode === 0 ? this.cursor.x : 0;
      const b = mode === 1 ? this.cursor.x + 1 : this.cols;
      for (let x = a; x < b && x < this.cols; x++) { l[x] = { ch: ' ', s: null }; }
      this.touch(this.base + this.cursor.y);
      return;
    }
    if (final === 'J') {
      const mode = num(0, 0);
      if (mode === 0) {
        const l = this.line(this.cursor.y);
        for (let x = this.cursor.x; x < this.cols; x++) l[x] = { ch: ' ', s: null };
        this.touch(this.base + this.cursor.y);
        for (let sy = this.cursor.y + 1; sy < this.rows; sy++) {
          const m = this.line(sy);
          for (let x = 0; x < this.cols; x++) m[x] = { ch: ' ', s: null };
          this.touch(this.base + sy);
        }
      } else if (mode === 1) {
        const l = this.line(this.cursor.y);
        for (let x = 0; x <= this.cursor.x && x < this.cols; x++) l[x] = { ch: ' ', s: null };
        this.touch(this.base + this.cursor.y);
        for (let sy = 0; sy < this.cursor.y; sy++) {
          const m = this.line(sy);
          for (let x = 0; x < this.cols; x++) m[x] = { ch: ' ', s: null };
          this.touch(this.base + sy);
        }
      } else {
        this.lines = [];
        this.top = 0;
        for (let sy = 0; sy < this.rows; sy++) this.line(sy);
        this.cursor = { x: 0, y: 0 };
        this.full = true;
      }
      return;
    }
    if (final === 'A') { this.cursor.y = Math.max(0, this.cursor.y - num(0, 1)); return; }
    if (final === 'B') { this.cursor.y = Math.min(this.rows - 1, this.cursor.y + num(0, 1)); return; }
    if (final === 'C') { this.cursor.x = Math.min(this.cols - 1, this.cursor.x + num(0, 1)); return; }
    if (final === 'D') { this.cursor.x = Math.max(0, this.cursor.x - num(0, 1)); return; }
    if (final === 'H' || final === 'f') {
      const row = num(0, 1), col = num(1, 1);
      this.cursor.y = Math.max(0, Math.min(this.rows - 1, row - 1));
      this.cursor.x = Math.max(0, Math.min(this.cols - 1, col - 1));
      return;
    }
    if (final === 'G') { this.cursor.x = Math.max(0, Math.min(this.cols - 1, num(0, 1) - 1)); return; }
    if (final === 'd') { this.cursor.y = Math.max(0, Math.min(this.rows - 1, num(0, 1) - 1)); return; }
    if (final === 's') { this.saved = { x: this.cursor.x, abs: this.base + this.cursor.y }; return; }
    if (final === 'u') {
      if (this.saved) {
        this.cursor.x = Math.max(0, Math.min(this.cols - 1, this.saved.x));
        this.cursor.y = Math.max(0, Math.min(this.rows - 1, this.saved.abs - this.base));
      }
      return;
    }
    if (priv && final === 'h') {
      const p = num(0, 0);
      if (p === 25) this.cursorVisible = true;
      if (p === 1049) {
        this.alt = { lines: this.lines, top: this.top, cursor: { ...this.cursor }, cursorVisible: this.cursorVisible };
        this.lines = [];
        this.top = 0;
        this.cursor = { x: 0, y: 0 };
        this.full = true;
      }
      return;
    }
    if (priv && final === 'l') {
      const p = num(0, 0);
      if (p === 25) this.cursorVisible = false;
      if (p === 1049 && this.alt) {
        this.lines = this.alt.lines;
        this.top = this.alt.top;
        this.cursor = { ...this.alt.cursor };
        this.cursorVisible = this.alt.cursorVisible;
        this.alt = null;
        this.full = true;
      }
      return;
    }
  }

  sgr(parts) {
    const c = this.cur;
    if (parts.length === 0 || parts[0] === '') parts = ['0'].concat(parts.slice(1));
    let i = 0;
    for (; i < parts.length; i++) {
      const p = parts[i] === '' ? 0 : parseInt(parts[i], 10);
      if (!Number.isFinite(p)) continue;
      if (p === 0) {
        c.fg = null; c.bg = null; c.bold = false; c.dim = false; c.italic = false; c.underline = false; c.inverse = false;
      } else if (p === 1) c.bold = true;
      else if (p === 2) c.dim = true;
      else if (p === 3) c.italic = true;
      else if (p === 4) c.underline = true;
      else if (p === 7) c.inverse = true;
      else if (p === 22) { c.bold = false; c.dim = false; }
      else if (p === 23) c.italic = false;
      else if (p === 24) c.underline = false;
      else if (p === 27) c.inverse = false;
      else if (p >= 30 && p <= 37) c.fg = 'c' + (p - 30);
      else if (p >= 90 && p <= 97) c.fg = 'c' + (p - 90 + 8);
      else if (p >= 40 && p <= 47) c.bg = 'c' + (p - 40);
      else if (p >= 100 && p <= 107) c.bg = 'c' + (p - 100 + 8);
      else if (p === 39) c.fg = null;
      else if (p === 49) c.bg = null;
      else if (p === 38 || p === 48) {
        const kind = parts[i + 1] === '' ? 0 : parseInt(parts[i + 1], 10);
        if (kind === 5) {
          const n = paramNum(parts, i + 2, 0);
          const col = 'c' + Math.max(0, Math.min(255, n));
          if (p === 38) c.fg = col; else c.bg = col;
          i += 2;
        } else if (kind === 2) {
          const col = hex(paramNum(parts, i + 2, 0), paramNum(parts, i + 3, 0), paramNum(parts, i + 4, 0));
          if (p === 38) c.fg = col; else c.bg = col;
          i += 4;
        } else i += 1;
      }
    }
  }

  oscEnd() {
    const t = this.osc;
    const semi = t.indexOf(';');
    if (semi < 0) return;
    const head = t.slice(0, semi);
    if (head === '0' || head === '2') this.title = t.slice(semi + 1);
  }

  resize(cols, rows) {
    cols = Math.max(1, cols | 0);
    rows = Math.max(1, rows | 0);
    for (let i = 0; i < this.lines.length; i++) {
      const l = this.lines[i] || this.newLine();
      const n = new Array(cols);
      for (let x = 0; x < cols; x++) n[x] = x < l.length ? l[x] : { ch: ' ', s: null };
      this.lines[i] = n;
    }
    while (this.lines.length < this.top + rows) this.lines.push(this.newLine());
    while (this.top > this.scrollback) { this.lines.shift(); this.top--; }
    this.cols = cols;
    this.rows = rows;
    this.cursor.x = Math.max(0, Math.min(cols - 1, this.cursor.x));
    this.cursor.y = Math.max(0, Math.min(rows - 1, this.cursor.y));
    this.full = true;
  }

  text() {
    return this.lines.map((l) => {
      let s = '';
      if (l) for (const c of l) s += c.ch;
      return s.replace(/\s+$/, '');
    }).join('\n');
  }

  takeDirty() {
    const d = this.dirty;
    this.dirty = new Set();
    return d;
  }
}

function keyToData(e) {
  const k = e.key;
  if (e.ctrlKey && e.shiftKey && (k === 'C' || k === 'c')) return null;
  if (e.ctrlKey && e.shiftKey && (k === 'V' || k === 'v')) return null;
  if (e.ctrlKey && !e.altKey) {
    if (k.length === 1 && k >= 'a' && k <= 'z') return String.fromCharCode(k.charCodeAt(0) - 96);
    if (k.length === 1 && k >= 'A' && k <= 'Z') return String.fromCharCode(k.charCodeAt(0) - 64);
  }
  switch (k) {
    case 'Enter': return '\r';
    case 'Backspace': return '\x7f';
    case 'Tab': return '\t';
    case 'Escape': return '\x1b';
    case 'ArrowUp': return '\x1b[A';
    case 'ArrowDown': return '\x1b[B';
    case 'ArrowRight': return '\x1b[C';
    case 'ArrowLeft': return '\x1b[D';
    case 'Home': return '\x1b[H';
    case 'End': return '\x1b[F';
    case 'Delete': return '\x1b[3~';
    case 'PageUp': return '\x1b[5~';
    case 'PageDown': return '\x1b[6~';
    default: break;
  }
  if (e.altKey && k && k.length > 0) return '\x1b' + k;
  if (e.ctrlKey || e.metaKey) {
    if (k && k.length === 1) return k;
    return null;
  }
  if (k && k.length === 1) return k;
  return null;
}

class TermView {
  constructor(element, screen) {
    this.el = element;
    this.screen = screen;
    this.el.classList.add('term');
    this.lineEls = [];
    this.meter = null;
    this.atBottom = true;
    screen.full = true;
    screen.takeDirty();
    this.render();
    this.el.addEventListener('scroll', () => {
      const was = this.atBottom;
      this.atBottom = this.scrollAtBottom();
      if (!was && this.atBottom) this.render();
    });
  }

  scrollAtBottom() {
    const el = this.el;
    return el.scrollHeight - el.scrollTop - el.clientHeight <= 4;
  }

  measure() {
    if (!this.meter || !this.meter.isConnected) {   // a full repaint empties the element, the meter with it
      this.meter = document.createElement('span');
      this.meter.textContent = 'M';
      this.meter.style.cssText = 'position:absolute;visibility:hidden;white-space:pre;font:inherit;';
      this.el.appendChild(this.meter);
    }
    const w = this.meter.getBoundingClientRect().width || 8;
    const h = this.meter.getBoundingClientRect().height || 16;
    const cs = getComputedStyle(this.el);
    const padX = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight);
    const padY = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom);
    const cols = Math.max(1, Math.floor((this.el.clientWidth - padX) / w));
    const rows = Math.max(1, Math.floor((this.el.clientHeight - padY) / h));
    return { cols, rows };
  }

  render() {
    const s = this.screen;
    if (s.full) {
      this.el.textContent = '';
      this.lineEls = [];
      s.full = false;
      s.takeDirty();
      for (let i = 0; i < s.lines.length; i++) this.paintLine(i);
      this.cursorLine = s.base + s.cursor.y;
      if (this.atBottom) this.el.scrollTop = this.el.scrollHeight;
      return;
    }
    const d = s.takeDirty();
    // the cursor is drawn into its line: the line it left and the line it is on are repainted too
    const now = s.base + s.cursor.y;
    if (this.cursorLine != null && this.cursorLine !== now && this.cursorLine < s.lines.length) d.add(this.cursorLine);
    d.add(now);
    this.cursorLine = now;
    for (const i of d) if (i < s.lines.length) this.paintLine(i);
    if (this.atBottom) this.el.scrollTop = this.el.scrollHeight;
  }

  paintLine(i) {
    const s = this.screen;
    let el = this.lineEls[i];
    if (!el) {
      el = document.createElement('div');
      el.className = 'trow';
      this.lineEls[i] = el;
      const next = this.lineEls[i + 1] || null;
      if (next && next.parentNode === this.el) this.el.insertBefore(el, next);
      else this.el.appendChild(el);
    }
    const line = s.lines[i];
    el.textContent = '';
    const cx = s.base + s.cursor.y === i && s.cursorVisible ? s.cursor.x : -1;
    let cur = null;
    let span = null;
    for (let x = 0; x < line.length; x++) {
      const cell = line[x];
      const key = styleKey(cell.s);
      if (key !== cur || x === cx) {
        span = document.createElement('span');
        if (x === cx) span.className = 'tc';
        applyStyle(span, cell.s);
        el.appendChild(span);
        cur = x === cx ? key + '|c' : key;
      }
      span.textContent += cell.ch;
    }
    if (cx >= line.length) {
      const sp = document.createElement('span');
      sp.className = 'tc';
      applyStyle(sp, line.length ? line[line.length - 1].s : null);
      sp.textContent = ' ';
      el.appendChild(sp);
    }
  }
}

function styleKey(st) {
  if (!st) return '';
  return [st.fg, st.bg, st.bold ? 1 : 0, st.dim ? 1 : 0, st.italic ? 1 : 0, st.underline ? 1 : 0, st.inverse ? 1 : 0].join('|');
}

function cssColor(c, fallback) {
  if (!c) return fallback;
  if (c[0] === '#') return c;
  const n = parseInt(c.slice(1), 10);
  if (!Number.isFinite(n)) return fallback;
  return n < 16 ? 'var(--t' + n + ')' : term256(n);
}

function applyStyle(el, st) {
  const fg = st ? st.fg : null;
  const bg = st ? st.bg : null;
  let f = cssColor(fg, 'var(--tfg)');
  let b = cssColor(bg, 'var(--tbg)');
  if (st && st.inverse) { const t = f; f = b; b = t; }
  el.style.color = f;
  el.style.background = b;
  el.style.fontWeight = st && st.bold ? '600' : '';
  el.style.opacity = st && st.dim ? '.6' : '';
  el.style.fontStyle = st && st.italic ? 'italic' : '';
  el.style.textDecoration = st && st.underline ? 'underline' : '';
}

if (typeof module !== 'undefined') module.exports = { Screen, keyToData };
else { window.TermScreen = Screen; window.keyToData = keyToData; window.TermView = TermView; }
})();
