import { createRequire } from 'module';
const require = createRequire(import.meta.url);
const { Screen, keyToData } = require('../web/term.js');
import test from 'node:test';
import assert from 'node:assert/strict';

test('plain text and wrapping at cols', () => {
  const s = new Screen(5, 4);
  s.write('abcdefg');
  assert.equal(s.text(), 'abcde\nfg');
  assert.deepEqual(s.cursor, { x: 2, y: 1 });
});

test('carriage return overwrites', () => {
  const s = new Screen(10, 3);
  s.write('hello\rHEllo');
  assert.equal(s.text(), 'HEllo');
});

test('newline scrolls and scrollback keeps older lines', () => {
  const s = new Screen(6, 2, 3);
  s.write('aaa\r\nbbb\r\nccc');
  assert.equal(s.text(), 'aaa\nbbb\nccc');
  assert.equal(s.cursor.y, 1);
  const t = new Screen(6, 2, 1);
  t.write('one\r\ntwo\r\nthree\r\nfour');
  assert.equal(t.text(), 'two\nthree\nfour');
});

test('SGR red bold then reset', () => {
  const s = new Screen(10, 2);
  s.write('\x1b[1;31mR\x1b[0mn');
  const line = s.lines[s.top];
  assert.equal(line[0].ch, 'R');
  assert.equal(line[0].s.fg, 'c1');
  assert.equal(line[0].s.bold, true);
  assert.equal(line[1].ch, 'n');
  assert.equal(line[1].s, null);
});

test('256 and truecolour', () => {
  const s = new Screen(10, 2);
  s.write('\x1b[38;5;200m\x1b[48;5;17mab\x1b[38;2;10;20;30mcd');
  const line = s.lines[s.top];
  assert.equal(line[0].s.fg, 'c200');
  assert.equal(line[0].s.bg, 'c17');
  assert.equal(line[2].s.fg, '#0a141e');
});

test('K and J erase', () => {
  const s = new Screen(8, 4);
  s.write('abcdef\r\nghijkl\r\nmnopqr');
  s.write('\x1b[1;1H');
  s.write('\x1b[K');
  assert.equal(s.text(), '\nghijkl\nmnopqr');
  s.write('\x1b[3;3H\x1b[0J');
  const t = s.text();
  assert.equal(t.split('\n')[1], 'ghijkl');
  assert.equal(t.split('\n')[2], 'mn');
});

test('cursor moves H and A B C D', () => {
  const s = new Screen(10, 5);
  s.write('\x1b[3;4H');
  assert.deepEqual(s.cursor, { x: 3, y: 2 });
  s.write('\x1b[2A\x1b[B\x1b[C');
  assert.deepEqual(s.cursor, { x: 4, y: 1 });
  s.write('\x1b[2D');
  assert.deepEqual(s.cursor, { x: 2, y: 1 });
});

test('escape sequence split over two writes', () => {
  const s = new Screen(10, 2);
  s.write('a\x1b[1;3');
  s.write('1mX');
  const line = s.lines[s.top];
  assert.equal(line[1].ch, 'X');
  assert.equal(line[1].s.bold, true);
  assert.equal(line[1].s.fg, 'c1');
});

test('OSC title', () => {
  const s = new Screen(10, 2);
  s.write('\x1b]0;my title\x07');
  assert.equal(s.title, 'my title');
  s.write('\x1b]2;other\x1b\\');
  assert.equal(s.title, 'other');
});

test('alternate screen enter and leave restores main text', () => {
  const s = new Screen(12, 3);
  s.write('main line\r\nsecond');
  s.write('\x1b[?1049h');
  s.write('alt');
  assert.equal(s.text(), 'alt');
  s.write('\x1b[?1049l');
  assert.equal(s.text(), 'main line\nsecond');
});

test('keyToData', () => {
  const e = (o) => Object.assign({ key: '', ctrlKey: false, altKey: false, shiftKey: false, metaKey: false }, o);
  assert.equal(keyToData(e({ key: 'Enter' })), '\r');
  assert.equal(keyToData(e({ key: 'c', ctrlKey: true })), '\x03');
  assert.equal(keyToData(e({ key: 'ArrowUp' })), '\x1b[A');
  assert.equal(keyToData(e({ key: 'ArrowDown' })), '\x1b[B');
  assert.equal(keyToData(e({ key: 'C', ctrlKey: true, shiftKey: true })), null);
  assert.equal(keyToData(e({ key: 'a' })), 'a');
});
