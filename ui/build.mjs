import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import esbuild from 'esbuild';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const srcDir = path.join(__dirname, 'src');
const distDir = path.join(__dirname, 'dist');
const vendorFile = path.join(__dirname, 'vendor', 'tailwindcss.min.js');
const shaFile = path.join(__dirname, 'vendor', 'tailwindcss.sha256');
fs.mkdirSync(distDir, { recursive: true });

// Verify cached vendor Tailwind runtime integrity (kept lazy-loaded, NOT bundled into app.html).
if (fs.existsSync(vendorFile) && fs.existsSync(shaFile)) {
  const actual = crypto.createHash('sha256').update(fs.readFileSync(vendorFile)).digest('hex');
  const expected = fs.readFileSync(shaFile, 'utf-8').trim().split(/\s+/)[0];
  if (expected && actual !== expected) {
    throw new Error(`tailwindcss.min.js SHA-256 mismatch: expected ${expected}, got ${actual}`);
  }
  console.log(`Verified vendor tailwindcss.min.js (sha256=${actual.slice(0, 12)})`);
} else {
  console.warn('Warning: ui/vendor/tailwindcss.min.js missing; run node ui/scripts/fetch-tailwind.mjs');
}

const result = await esbuild.build({
  entryPoints: [path.join(srcDir, 'main.js')],
  bundle: true,
  format: 'iife',
  target: ['es2020'],
  minify: true,
  write: false,
});

const jsCode = result.outputFiles[0].text.replace(/<\/script/gi, '<\\/script');
const template = fs.readFileSync(path.join(srcDir, 'template.html'), 'utf-8');
const html = template.replace('<!-- __BUNDLE_SCRIPT__ -->', () => `<script>${jsCode}</script>`);
const outPath = path.join(distDir, 'app.html');
fs.writeFileSync(outPath, html, 'utf-8');
console.log(`Built ${outPath} (${(Buffer.byteLength(html) / 1024).toFixed(1)} KB)`);
