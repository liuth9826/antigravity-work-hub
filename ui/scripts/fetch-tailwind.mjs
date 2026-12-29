import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const vendorDir = path.resolve(__dirname, '../vendor');
const targetFile = path.join(vendorDir, 'tailwindcss.min.js');
const shaFile = path.join(vendorDir, 'tailwindcss.sha256');
const SOURCE_URL = process.env.TAILWIND_SOURCE_URL || 'https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js';

function sha256Hex(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

fs.mkdirSync(vendorDir, { recursive: true });

if (fs.existsSync(targetFile) && fs.existsSync(shaFile)) {
  const existing = fs.readFileSync(targetFile);
  const expected = fs.readFileSync(shaFile, 'utf-8').trim().split(/\s+/)[0];
  const actual = sha256Hex(existing);
  if (expected && actual === expected && existing.length > 100000) {
    console.log(`tailwindcss.min.js already cached & verified (${(existing.length / 1024).toFixed(1)} KB, sha256=${actual.slice(0, 12)})`);
    process.exit(0);
  }
}

console.log(`Fetching ${SOURCE_URL} ...`);
const resp = await fetch(SOURCE_URL, { signal: AbortSignal.timeout(15000) });
if (!resp.ok) {
  throw new Error(`Failed to fetch Tailwind runtime: HTTP ${resp.status}`);
}
const buf = Buffer.from(await resp.arrayBuffer());
if (buf.length < 100000) {
  throw new Error(`Unexpectedly small Tailwind runtime: ${buf.length} bytes`);
}
const hex = sha256Hex(buf);
const tmp = `${targetFile}.tmp.${process.pid}`;
try {
  fs.writeFileSync(tmp, buf);
  fs.renameSync(tmp, targetFile);
  fs.writeFileSync(shaFile, `${hex}  tailwindcss.min.js\n`, 'utf-8');
} catch (err) {
  try { fs.unlinkSync(tmp); } catch (_) {}
  throw err;
}
console.log(`Saved ${targetFile} (${(buf.length / 1024).toFixed(1)} KB, sha256=${hex.slice(0, 12)})`);
