// Run with: node --test tests/*.test.js
const test = require('node:test');
const assert = require('node:assert/strict');
const g = require('../app/static/videoguard.js');

const bytes = (...parts) => {
  const out = new Uint8Array(64);
  let i = 0;
  for (const p of parts) for (const c of (typeof p === 'string' ? [...p].map((ch) => ch.charCodeAt(0)) : p)) out[i++] = c;
  return out;
};
const file = (name, head, type = '') => new File([head, new Uint8Array(1000)], name, { type });

test('blocks by extension, case-insensitively, and ignores query strings', () => {
  for (const n of ['a.mp4', 'A.MOV', 'x.y.webm', 'clip.3g2', 'v.mkv?download=1']) assert.equal(g.hasExtension(n), true, n);
  for (const n of ['a.png', 'mp4', 'notes.txt', 'archive.zip', 'song.m4a', '']) assert.equal(g.hasExtension(n), false, n);
});

test('sniffs video containers by their first bytes', () => {
  assert.equal(g.sniffVideo(bytes([0, 0, 0, 24], 'ftyp', 'isom')), true);
  assert.equal(g.sniffVideo(bytes([0x1a, 0x45, 0xdf, 0xa3])), true);
  assert.equal(g.sniffVideo(bytes('RIFF', [0, 0, 0, 0], 'AVI ')), true);
  assert.equal(g.sniffVideo(bytes('FLV', [1])), true);
  assert.equal(g.sniffVideo(bytes([0, 0, 1, 0xba])), true);
  assert.equal(g.sniffVideo(bytes('OggS', new Array(20).fill(0), 'theora')), true);
});

test('does not flag images, audio or plain files', () => {
  assert.equal(g.sniffVideo(bytes([0, 0, 0, 24], 'ftyp', 'heic')), false);
  assert.equal(g.sniffVideo(bytes([0, 0, 0, 24], 'ftyp', 'avif')), false);
  assert.equal(g.sniffVideo(bytes([0, 0, 0, 24], 'ftyp', 'M4A ')), false);
  assert.equal(g.sniffVideo(bytes('OggS', new Array(20).fill(0), 'vorbis')), false);
  assert.equal(g.sniffVideo(bytes('\x89PNG\r\n')), false);
  assert.equal(g.sniffVideo(bytes('hello world')), false);
});

test('isVideoFile: extension, MIME type, and a renamed video', async () => {
  assert.equal(await g.isVideoFile(file('movie.mp4', new Uint8Array(4))), true);
  assert.equal(await g.isVideoFile(file('noext', new Uint8Array(4), 'video/quicktime')), true);
  assert.equal(await g.isVideoFile(file('holiday.bin', bytes([0, 0, 0, 24], 'ftyp', 'isom'))), true);
  assert.equal(await g.isVideoFile(file('photo.heic', bytes([0, 0, 0, 24], 'ftyp', 'heic'))), false);
  assert.equal(await g.isVideoFile(file('notes.txt', bytes('hello'), 'text/plain')), false);
});

test('a file that cannot be read is left for the server to judge', async () => {
  const broken = { name: 'x.bin', type: '', slice() { throw new Error('nope'); } };
  assert.equal(await g.isVideoFile(broken), false);
});
