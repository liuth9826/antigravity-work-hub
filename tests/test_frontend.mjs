import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, '..');
const require = createRequire(import.meta.url);
const esbuild = require(path.join(root, 'ui', 'node_modules', 'esbuild'));

function loadEsmAsCjs(entryPath) {
  const bundle = esbuild.buildSync({
    entryPoints: [entryPath],
    bundle: true,
    format: 'cjs',
    write: false,
  });
  const mod = { exports: {} };
  new Function('module', 'exports', bundle.outputFiles[0].text)(mod, mod.exports);
  return mod.exports;
}

const { buildInjectedHtml, TAILWIND_URL_RE } = loadEsmAsCjs(path.join(root, 'ui', 'src', 'frame_bridge.js'));
const { renderMarkdown } = loadEsmAsCjs(path.join(root, 'ui', 'src', 'markdown.js'));

// 1. Built app.html exists and stays lightweight (Tailwind is lazy-loaded).
const appHtmlPath = path.join(root, 'ui', 'dist', 'app.html');
assert.ok(fs.existsSync(appHtmlPath), 'ui/dist/app.html missing');
const appHtml = fs.readFileSync(appHtmlPath, 'utf-8');
const appSizeKb = Buffer.byteLength(appHtml) / 1024;
console.log(`[ui] app.html size: ${appSizeKb.toFixed(1)} KB`);
assert.ok(appSizeKb < 360, `app.html unexpectedly large: ${appSizeKb} KB`);
assert.ok(!appHtml.includes('gstatic.com/antigravity/web/dev/tailwindcss.min.js'), 'app.html must not reference remote Tailwind directly');

// 2. TAILWIND_URL_RE has no stateful /g flag.
const sampleTwTag = '<script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>';
assert.equal(TAILWIND_URL_RE.global, false, 'TAILWIND_URL_RE must not carry /g flag');
assert.equal(TAILWIND_URL_RE.test(sampleTwTag), true);
assert.equal(TAILWIND_URL_RE.test(sampleTwTag), true);

// 3. Synthetic pre-mounted and dynamic HTML roadmap bridge checks.
const vendorTw = '/* tailwind fixture */';
const premountedFixture = `<!doctype html><html><head>${sampleTwTag}<title>Demo</title></head><body><button data-tab="overview">Overview</button><div data-tab-panel="overview">Hello</div><script>const safeStorage={getItem(){return null;}};window.switchTab=function(){};</script></body></html>`;
const injectedPre = buildInjectedHtml(premountedFixture, 'demo_rm', { k: 'v' }, 'dark', {}, vendorTw);
assert.ok(!TAILWIND_URL_RE.test(injectedPre), 'Remote Tailwind tag must be replaced');
assert.ok(injectedPre.includes('wh-local-tailwind'), 'Missing local Tailwind inline script');
assert.ok(injectedPre.includes('wh:find'), 'Missing cross-tab search bridge');
for (const cssVar of ['--sidebar:', '--placeholder:', '--accent:', '--link:', '--chart-6:']) {
  assert.ok(injectedPre.includes(cssVar), `Missing CSS var ${cssVar}`);
}
assert.ok(injectedPre.includes("classList.toggle('light'"), 'Missing light class toggle');
assert.ok(injectedPre.includes("new Event('themechange')"), 'Missing themechange dispatch');

const dynamicFixture = '<!doctype html><html><head></head><body><div id="tabs"></div><script>function renderTabs(){}</script></body></html>';
const injectedDyn = buildInjectedHtml(dynamicFixture, 'dyn_rm', {}, 'light', {}, vendorTw);
assert.ok(injectedDyn.includes('wh:find') && injectedDyn.includes('__DYNAMIC_MODE__'), 'Dynamic renderTabs search bridge missing');

// 4. Dollar-sign replacement patterns in persisted storage must not corrupt <head> injection.
const weirdPayload = { dollar: "$& $` $' $$ $1" };
const injectedDollar = buildInjectedHtml('<!doctype html><html><head><title>X</title></head><body></body></html>', 'dollar_rm', weirdPayload, 'light', {}, '');
assert.ok(injectedDollar.includes('$\\u0026 $` $\' $$ $1'), 'Persisted storage containing $-patterns was corrupted during head injection');
assert.ok(!injectedDollar.includes('<title>X</title><title>X</title>'), 'Replacement pattern duplicated head content');
assert.equal((injectedDollar.match(/<head>/gi) || []).length, 1, 'Expected single <head> tag');

// 5. Markdown rendering keeps backtick code intact, drops file:// links, and wraps unclosed fences.
const mdCode = renderMarkdown('Use `*not_em*` and `[label](https://example.com)` and [bad](file:///etc/passwd).');
assert.ok(mdCode.includes('<code>*not_em*</code>'), `Inline code corrupted: ${mdCode}`);
assert.ok(mdCode.includes('<code>[label](https://example.com)</code>'), `Inline link syntax in code corrupted: ${mdCode}`);
assert.ok(!mdCode.includes('href="file://'), `file:// link must be dropped: ${mdCode}`);

const mdUnclosed = renderMarkdown('```py\nprint(1)');
assert.ok(mdUnclosed.includes('md-code-block'), `Unclosed fence missing .md-code-block: ${mdUnclosed}`);
assert.ok(mdUnclosed.includes('print(1)'), `Unclosed fence lost content: ${mdUnclosed}`);

console.log('ALL SELF-CONTAINED FRONTEND CHECKS PASSED');
