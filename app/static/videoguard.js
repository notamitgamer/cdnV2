/*! Spots video files in the browser, before any bytes are uploaded.
 *
 * The server (app/upload_guard.py) refuses videos, but only after the whole file has been sent, so a
 * big video meant a long upload followed by an error. This mirrors that check so the UI can say no up
 * front: by extension, by the browser's MIME type, and by the first bytes of the file (so a renamed
 * video is still caught). Keep BLOCKED_EXTENSIONS and NON_VIDEO_FTYP_BRANDS in sync with the Python
 * lists; tests/test_video_guard_sync.py fails if they drift.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.cdnVideoGuard = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  const BLOCKED_EXTENSIONS = [
    '.mp4', '.m4v', '.mov', '.webm', '.mkv', '.avi', '.wmv',
    '.flv', '.mpg', '.mpeg', '.3gp', '.3g2', '.ogv',
  ];

  // ISO base media ("ftyp") is used for video AND images/audio; only these brands are not video.
  const NON_VIDEO_FTYP_BRANDS = [
    'avif', 'avis', 'heic', 'heix', 'heim', 'heis',
    'mif1', 'msf1', 'M4A ', 'M4B ', 'M4P ', 'crx ',
    'jp2 ', 'jpx ', 'jpm ',
  ];

  const MESSAGE = 'Videos are not allowed on this CDN';

  function extensionOf(name) {
    const base = String(name || '').toLowerCase().split(/[?#]/)[0];
    const dot = base.lastIndexOf('.');
    return dot === -1 ? '' : base.slice(dot);
  }

  const hasExtension = (name) => BLOCKED_EXTENSIONS.includes(extensionOf(name));

  const ascii = (bytes, from, to) => String.fromCharCode.apply(null, Array.from(bytes.slice(from, to)));
  const startsWith = (bytes, sig) => sig.every((b, i) => bytes[i] === b);

  // Same rules as _sniff_video() in app/upload_guard.py, on the first 64 bytes.
  function sniffVideo(bytes) {
    if (bytes.length >= 12 && ascii(bytes, 4, 8) === 'ftyp') {
      return !NON_VIDEO_FTYP_BRANDS.includes(ascii(bytes, 8, 12));
    }
    if (startsWith(bytes, [0x1a, 0x45, 0xdf, 0xa3])) return true;                          // Matroska / WebM
    if (ascii(bytes, 0, 4) === 'RIFF' && ascii(bytes, 8, 12) === 'AVI ') return true;      // AVI
    if (startsWith(bytes, [0x30, 0x26, 0xb2, 0x75, 0x8e, 0x66, 0xcf, 0x11])) return true;  // ASF / WMV
    if (startsWith(bytes, [0x46, 0x4c, 0x56, 0x01])) return true;                          // FLV
    if (startsWith(bytes, [0x00, 0x00, 0x01, 0xba]) || startsWith(bytes, [0x00, 0x00, 0x01, 0xb3])) return true; // MPEG
    if (ascii(bytes, 0, 4) === 'OggS' && ascii(bytes, 0, 64).includes('theora')) return true;
    return false;
  }

  // True when a File looks like a video. Never throws: if the file can't be read the server still checks.
  async function isVideoFile(file) {
    if (hasExtension(file.name)) return true;
    if (/^video\//i.test(file.type || '')) return true;
    try {
      const head = new Uint8Array(await file.slice(0, 64).arrayBuffer());
      return sniffVideo(head);
    } catch (e) {
      return false;
    }
  }

  return { BLOCKED_EXTENSIONS, NON_VIDEO_FTYP_BRANDS, MESSAGE, hasExtension, sniffVideo, isVideoFile };
});
