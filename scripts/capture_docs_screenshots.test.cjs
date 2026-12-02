const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const { mergeCaptureManifest, publishCaptures } = require('./capture_docs_screenshots.cjs');

const oldMetadata = {
  capturedAt: '2026-11-16T20:05:18Z',
  appVersion: '271026.0',
  mode: 'old demo',
  viewport: { width: 1440, height: 1000 },
};
const newMetadata = {
  capturedAt: '2026-12-02T16:01:28Z',
  appVersion: '021226.0',
  mode: 'current demo',
  viewport: { width: 1440, height: 1000 },
};
const hash = text => crypto.createHash('sha256').update(text).digest('hex');

test('merge preserves untouched animation and per-file provenance, replacing captured files once', () => {
  const previous = { ...oldMetadata, captures: [
    { filename: 'transfer-lifecycle-dark.gif', sha256: hash('original animation'), frameCount: 10 },
    { filename: 'live-diagnostics.jpg', sha256: hash('old diagnostic'), appVersion: '011226.1' },
    { filename: 'untouched.jpg', sha256: hash('untouched'), capturedAt: '2026-12-01T10:00:00Z' },
  ] };
  const updated = mergeCaptureManifest(previous, newMetadata, [
    { filename: 'live-diagnostics.jpg', sha256: hash('new diagnostic') },
  ]);
  assert.equal(updated.captures.length, 3);
  assert.deepEqual(updated.captures[0], { ...oldMetadata, ...previous.captures[0] });
  assert.deepEqual(updated.captures[1], { ...oldMetadata, ...previous.captures[2] });
  assert.deepEqual(updated.captures[2], { ...newMetadata, filename: 'live-diagnostics.jpg', sha256: hash('new diagnostic') });
});

test('publish validates retained and new files before replacing any evidence', () => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'capture-manifest-test-'));
  try {
    const staged = fs.mkdtempSync(path.join(directory, '.staged-'));
    fs.writeFileSync(path.join(directory, 'transfer-lifecycle-dark.gif'), 'original animation');
    fs.writeFileSync(path.join(directory, 'live-diagnostics.jpg'), 'old diagnostic');
    const previous = { ...oldMetadata, captures: [
      { filename: 'transfer-lifecycle-dark.gif', sha256: hash('original animation') },
      { filename: 'live-diagnostics.jpg', sha256: hash('old diagnostic') },
    ] };
    const previousJson = JSON.stringify(previous);
    fs.writeFileSync(path.join(directory, 'capture-manifest.json'), previousJson);
    fs.writeFileSync(path.join(staged, 'live-diagnostics.jpg'), 'new diagnostic');
    assert.throws(() => publishCaptures(directory, staged, newMetadata, [
      { filename: 'live-diagnostics.jpg', sha256: hash('wrong hash') },
    ]), /Capture hash mismatch/);
    assert.equal(fs.readFileSync(path.join(directory, 'live-diagnostics.jpg'), 'utf8'), 'old diagnostic');
    assert.equal(fs.readFileSync(path.join(directory, 'capture-manifest.json'), 'utf8'), previousJson);
    publishCaptures(directory, staged, newMetadata, [
      { filename: 'live-diagnostics.jpg', sha256: hash('new diagnostic') },
    ]);
    assert.equal(fs.readFileSync(path.join(directory, 'live-diagnostics.jpg'), 'utf8'), 'new diagnostic');
    assert.equal(fs.readFileSync(path.join(directory, 'transfer-lifecycle-dark.gif'), 'utf8'), 'original animation');
    const manifest = JSON.parse(fs.readFileSync(path.join(directory, 'capture-manifest.json'), 'utf8'));
    assert.equal(manifest.captures[0].capturedAt, oldMetadata.capturedAt);
    assert.equal(manifest.captures[1].capturedAt, newMetadata.capturedAt);
  } finally {
    fs.rmSync(directory, { recursive: true, force: true });
  }
});
