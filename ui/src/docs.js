import { buildBridgeVarsCss, buildInjectedHtml } from './frame_bridge.js';
import { esc, renderMarkdownWithToc } from './markdown.js';

const MAX_LRU_IFRAMES = 6;
const MAX_DOC_CACHE = 20;

export function createDocsController(ctx) {
  const s = {
    data: null,
    selectedKey: null,
    selectedPath: null,
    viewMode: 'overview', // 'overview' | 'detail'
    category: 'all',
    format: 'all',
    query: '',
    searchMode: 'title', // 'title' | 'full'
    fullResults: null, // map key -> {matchCount, snippet}
    sidebarCollapsed: false,
    drawerOpen: false,
    tocOpen: true,
    syncing: false,
    vendorTailwindJs: '',
    vendorFetchStarted: false,
    indocOpen: false,
    indocQuery: '',
    mdMarks: [],
    mdIdx: 0,
    activeIframeKey: null,
  };

  // LRU iframe pool: cacheKey -> { iframe, roadmapKey }
  const iframePool = new Map();
  // docCache: cacheKey -> payload
  const docCache = new Map();
  let hoverTimer = null;
  let prefetchInFlight = 0;
  let searchTimer = null;
  let loadToken = 0;

  const $ = (id) => document.getElementById(id);

  function fmtSize(bytes) {
    if (!bytes || bytes < 1024) return `${bytes || 0} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function catLabel(cat) {
    return cat === 'roadmap' ? 'Roadmap' : cat === 'learning' ? '沉淀' : '文档';
  }
  function catClass(cat) {
    return cat === 'roadmap' ? 'badge-cat-roadmap' : cat === 'learning' ? 'badge-cat-learning' : 'badge-cat-doc';
  }

  function getItems() {
    return s.data?.items || [];
  }
  function getSelectedItem() {
    return s.selectedKey ? (getItems().find((x) => x.key === s.selectedKey) || null) : null;
  }

  async function ensureVendorTailwind() {
    if (s.vendorTailwindJs || s.vendorFetchStarted) return s.vendorTailwindJs;
    s.vendorFetchStarted = true;
    try {
      const res = await ctx.callTool('app_get_vendor_asset', { name: 'tailwindcss' });
      if (res?.ok && res.content) s.vendorTailwindJs = res.content;
      else s.vendorFetchStarted = false;
    } catch (_) {
      s.vendorFetchStarted = false;
    }
    return s.vendorTailwindJs;
  }

  function update(data) {
    if (!data || !Array.isArray(data.items)) return;
    s.data = data;
    const badge = $('nav-docs-badge');
    if (badge) badge.textContent = String(data.stats?.visibleCount ?? data.items.filter((x) => !x.isHidden).length);
    renderSidebar();
    if (s.viewMode === 'overview') renderOverview();
    else {
      const cur = getSelectedItem();
      if (cur) renderDetailToolbar(cur);
      else { s.viewMode = 'overview'; renderOverview(); }
    }
  }

  async function refreshList() {
    const data = await ctx.callTool('app_list_roadmaps', { include_hidden: true });
    if (data && Array.isArray(data.items)) {
      update(data);
      ctx.toast('已刷新文档列表');
    }
  }

  function getFilteredItems() {
    const q = s.query.trim().toLowerCase();
    return getItems().filter((item) => {
      const cat = item.category || 'doc';
      if (s.category === 'hidden') {
        if (!item.isHidden) return false;
      } else {
        if (item.isHidden) return false;
        if (s.category !== 'all' && cat !== s.category) return false;
        if (s.format === 'html' && item.ext !== 'html') return false;
        if (s.format === 'md' && item.ext !== 'md') return false;
        if (s.format === 'archived' && !item.isArchived) return false;
      }
      if (q) {
        if (s.searchMode === 'full' && s.fullResults) {
          return Boolean(s.fullResults[item.key]);
        }
        const hay = `${item.title} ${item.filename} ${item.summary} ${item.latestSourceLabel} ${item.conversationId || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderSidebar() {
    const stats = s.data?.stats || {};
    const allItems = getItems();
    const visible = allItems.filter((x) => !x.isHidden);
    $('sidebar-stats').textContent = `${stats.visibleCount ?? visible.length} 份 · ${stats.totalFiles ?? allItems.length} 文件`;

    document.querySelectorAll('#category-row .filter-pill').forEach((btn) => {
      const c = btn.dataset.category;
      btn.classList.toggle('active', c === s.category);
      if (c === 'all') btn.textContent = `全部(${stats.visibleCount ?? visible.length})`;
      else if (c === 'roadmap') btn.textContent = `Roadmap(${stats.roadmapCount ?? 0})`;
      else if (c === 'doc') btn.textContent = `文档(${stats.docCount ?? 0})`;
      else if (c === 'learning') btn.textContent = `沉淀(${stats.learningCount ?? 0})`;
      else if (c === 'hidden') btn.textContent = stats.hiddenCount ? `隐藏(${stats.hiddenCount})` : '隐藏';
    });

    $('format-row')?.classList.toggle('hidden', s.category === 'hidden');
    document.querySelectorAll('#format-row .format-chip').forEach((btn) => btn.classList.toggle('active', btn.dataset.format === s.format));
    $('docs-mode-title')?.classList.toggle('active', s.searchMode === 'title');
    $('docs-mode-full')?.classList.toggle('active', s.searchMode === 'full');

    const items = getFilteredItems();
    $('docs-search-count').textContent = s.query.trim() ? `${items.length} 份命中` : '';
    const list = $('roadmap-list');
    if (!items.length) {
      list.innerHTML = '<div class="empty-box">没有匹配的文档</div>';
    } else {
      list.innerHTML = items.map((item) => {
        const active = s.viewMode === 'detail' && item.key === s.selectedKey;
        const cat = item.category || 'doc';
        const uc = item.uniqueVersionCount ?? item.versionCount;
        const hit = (s.searchMode === 'full' && s.fullResults) ? s.fullResults[item.key] : null;
        return `<button class="rm-item ${active ? 'active' : ''}" data-key="${esc(item.key)}">
          <div class="rm-item-top">
            <span class="rm-item-title">${item.isPinned ? '📌 ' : ''}${esc(item.title)}</span>
            ${item.savedStateKeys?.length ? '<span class="dot-saved" title="已持久化进度"></span>' : ''}
          </div>
          <div class="rm-item-meta">
            <span class="badge ${catClass(cat)}">${catLabel(cat)}</span>
            <span class="badge badge-${esc(item.ext)}">${esc(item.ext.toUpperCase())}</span>
            ${cat === 'roadmap' && item.isArchived ? '<span class="badge badge-ok">已归档</span>' : ''}
            ${uc > 1 ? `<span class="badge">${uc} 版</span>` : ''}
            ${hit ? `<span class="badge badge-warn">${hit.matchCount} 处</span>` : ''}
            <span class="rm-time">${esc((item.mtimeText || '').slice(5))}</span>
          </div>
          ${hit?.snippet ? `<div class="rm-snippet">${esc(hit.snippet)}</div>` : ''}
        </button>`;
      }).join('');

      list.querySelectorAll('.rm-item').forEach((btn) => {
        const key = btn.dataset.key;
        btn.addEventListener('click', () => openDoc(key, null, s.searchMode === 'full' && s.query.trim() ? s.query.trim() : ''));
        btn.addEventListener('mouseenter', () => {
          if (hoverTimer) clearTimeout(hoverTimer);
          hoverTimer = setTimeout(() => prefetchDoc(key), 100);
        });
      });
    }
    renderDirDrawer();
  }

  async function prefetchDoc(key) {
    if (prefetchInFlight >= 2) return;
    const item = getItems().find((x) => x.key === key);
    if (!item) return;
    const ck = `${item.latestPath}::${item.mtime}`;
    if (docCache.has(ck)) return;
    prefetchInFlight++;
    try {
      const payload = await ctx.callTool('app_get_roadmap', { path: item.latestPath, key: item.key });
      if (payload && !payload.error) putDocCache(ck, payload);
    } catch (_) {} finally {
      prefetchInFlight--;
    }
  }

  function putDocCache(ck, payload) {
    docCache.delete(ck);
    docCache.set(ck, payload);
    if (docCache.size > MAX_DOC_CACHE) {
      const oldest = docCache.keys().next().value;
      docCache.delete(oldest);
    }
  }

  function renderDirDrawer() {
    const box = $('dir-list');
    if (!box) return;
    const rows = [
      `<div class="dir-row"><span class="badge badge-ok">归档</span><span class="dir-path">${esc(s.data?.archiveDir || '~/roadmaps')}</span></div>`,
      `<div class="dir-row"><span class="badge">内置</span><span class="dir-path">${esc(s.data?.brainDir || '~/.gemini/antigravity/brain')}</span></div>`,
      ...(s.data?.extraDirs || []).map((d) => `<div class="dir-row"><span class="badge badge-html">扩展</span><span class="dir-path">${esc(d)}</span><button class="icon-btn tiny dir-remove" data-dir="${esc(d)}">×</button></div>`),
    ];
    box.innerHTML = rows.join('');
    box.querySelectorAll('.dir-remove').forEach((btn) => btn.addEventListener('click', () => updatePrefs({ action: 'remove_dir', dir_path: btn.dataset.dir })));
  }

  function renderOverview() {
    const stats = s.data?.stats || {};
    const visible = getItems().filter((x) => !x.isHidden);
    const lastSync = s.data?.lastSync ? s.data.lastSync.replace('T', ' ').slice(0, 16) : '尚未同步';

    $('detail-toolbar').classList.add('hidden');
    $('history-banner').classList.add('hidden');
    $('indoc-search-bar').classList.add('hidden');
    $('iframe-pool').classList.add('hidden');
    $('md-viewer').classList.add('hidden');
    $('doc-toc-panel').classList.add('hidden');
    $('loading-overlay').classList.add('hidden');
    const ov = $('overview-pane');
    ov.classList.remove('hidden');

    const sections = [
      { title: '置顶文档', items: visible.filter((x) => x.isPinned) },
      { title: 'Roadmap 看板', items: visible.filter((x) => x.category === 'roadmap') },
      { title: '生成文档与交互图', items: visible.filter((x) => x.category === 'doc') },
      { title: '沉淀提案', items: visible.filter((x) => x.category === 'learning') },
    ].filter((sec) => sec.items.length > 0);

    const archiveDirLabel = s.data?.archiveDir || '~/roadmaps';
    ov.innerHTML = `<div class="ov-wrap">
      <div class="ov-header">
        <div>
          <h1>Roadmaps &amp; 文档中心</h1>
          <p class="muted" style="margin:3px 0 0;font-size:12px;">离线 Tailwind 预览 · 跨隐藏 Tab 搜索 · 本地持久化进度</p>
        </div>
        <div style="display:flex;gap:6px;">
          <button class="btn btn-primary" id="ov-sync-btn">同步 Roadmap 到 ${esc(archiveDirLabel)}</button>
          <button class="btn" id="ov-refresh-btn">重新扫描</button>
        </div>
      </div>
      <div class="kpi-grid">
        <div class="kpi-card"><div class="kpi-label">全部活跃文档</div><div class="kpi-value">${visible.length}</div><div class="kpi-sub">Roadmap ${stats.roadmapCount ?? 0} · 文档 ${stats.docCount ?? 0} · 沉淀 ${stats.learningCount ?? 0}</div></div>
        <div class="kpi-card"><div class="kpi-label">文件格式</div><div class="kpi-value" style="font-size:19px;">HTML ${stats.htmlCount ?? 0} · MD ${stats.mdCount ?? 0}</div><div class="kpi-sub">共 ${stats.totalFiles ?? 0} 个文件</div></div>
        <div class="kpi-card"><div class="kpi-label">已归档 Roadmap</div><div class="kpi-value">${stats.archivedCount ?? 0} / ${stats.roadmapCount ?? 0}</div><div class="kpi-sub">最近同步：${esc(lastSync)}</div></div>
        <div class="kpi-card"><div class="kpi-label">跨会话进度</div><div class="kpi-value">${visible.filter((x) => x.savedStateKeys?.length).length}</div><div class="kpi-sub">份看板已持久化状态</div></div>
      </div>
      ${sections.map((sec) => `<div class="ov-section-title">${esc(sec.title)}（${sec.items.length}）</div>
        <div class="card-grid">${sec.items.map((item) => `<div class="ov-card" data-key="${esc(item.key)}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
            <div style="display:flex;gap:4px;flex-wrap:wrap;">
              <span class="badge ${catClass(item.category)}">${catLabel(item.category)}</span>
              <span class="badge badge-${esc(item.ext)}">${esc(item.ext.toUpperCase())}</span>
              ${item.category === 'roadmap' && item.isArchived ? '<span class="badge badge-ok">已归档</span>' : ''}
            </div>
            <span class="muted" style="font-size:11px;">${esc(item.mtimeText)}</span>
          </div>
          <div class="ov-card-title">${esc(item.title)}</div>
          <div class="muted" style="font-size:11.5px;">${esc(item.filename)} · ${esc(item.latestSourceLabel)} · ${fmtSize(item.sizeBytes)}</div>
          ${item.summary ? `<div class="ov-card-summary">${esc(item.summary)}</div>` : ''}
        </div>`).join('')}</div>`).join('')}
    </div>`;

    $('ov-sync-btn')?.addEventListener('click', syncArchive);
    $('ov-refresh-btn')?.addEventListener('click', refreshList);
    ov.querySelectorAll('.ov-card').forEach((c) => c.addEventListener('click', () => openDoc(c.dataset.key)));
  }

  function renderDetailToolbar(item) {
    $('detail-toolbar').classList.remove('hidden');
    $('btn-expand-sidebar').classList.toggle('hidden', !s.sidebarCollapsed);
    const cat = item.category || 'doc';
    const cb = $('detail-cat-badge');
    cb.textContent = catLabel(cat);
    cb.className = `badge ${catClass(cat)}`;
    $('detail-title').textContent = item.title;
    const eb = $('detail-ext-badge');
    eb.textContent = item.ext.toUpperCase();
    eb.className = `badge badge-${esc(item.ext)}`;

    // Fold identical-hash versions (show mirrorSources inline).
    const versions = (item.versions || []).filter((v) => !v.sameAsNewer || v.path === s.selectedPath);
    const sel = $('version-select');
    if (versions.length) {
      sel.innerHTML = versions.map((v) => {
        const tag = v.isLatest ? '最新' : '历史';
        const mirror = (v.mirrorSources && v.mirrorSources.length) ? `（另存于 ${v.mirrorSources.join(', ')}）` : '';
        return `<option value="${esc(v.path)}" ${v.path === s.selectedPath ? 'selected' : ''}>${tag} · ${esc(v.mtimeText)} · ${esc(v.sourceLabel)}${esc(mirror)}</option>`;
      }).join('');
      sel.classList.remove('hidden');
    } else {
      sel.classList.add('hidden');
    }

    $('btn-toggle-toc').classList.toggle('hidden', item.ext !== 'md');
    $('btn-pin').textContent = item.isPinned ? '取消置顶' : '置顶';
    $('btn-hide').textContent = item.isHidden ? '恢复显示' : '隐藏';
    $('btn-ask-agent').classList.toggle('hidden', !ctx.canMessage());
    $('btn-open-file').classList.toggle('hidden', !ctx.canMessage());

    const curVer = (item.versions || []).find((v) => v.path === s.selectedPath);
    if (curVer && !curVer.isLatest) {
      $('history-banner').classList.remove('hidden');
      $('history-banner-text').textContent = `正在预览历史版本（${curVer.mtimeText} · ${curVer.sourceLabel}）`;
    } else {
      $('history-banner').classList.add('hidden');
    }
  }

  function showPerf(text) {
    const b = $('doc-perf-badge');
    if (!b) return;
    b.textContent = text;
    b.classList.remove('hidden');
  }

  function touchIframePool(ck) {
    const entry = iframePool.get(ck);
    if (!entry) return;
    iframePool.delete(ck);
    iframePool.set(ck, entry);
  }

  function showPoolIframe(ck) {
    const pool = $('iframe-pool');
    pool.classList.remove('hidden');
    for (const [k, entry] of iframePool.entries()) {
      entry.iframe.classList.toggle('hidden', k !== ck);
    }
    s.activeIframeKey = ck;
  }

  function evictIframePoolIfNeeded() {
    while (iframePool.size >= MAX_LRU_IFRAMES) {
      const oldestKey = iframePool.keys().next().value;
      const entry = iframePool.get(oldestKey);
      if (entry?.iframe?.parentNode) entry.iframe.parentNode.removeChild(entry.iframe);
      iframePool.delete(oldestKey);
    }
  }

  async function openDoc(key, pathOverride = null, autoFindQuery = '') {
    let item = getItems().find((x) => x.key === key);
    if (!item) {
      await refreshList();
      item = getItems().find((x) => x.key === key);
    }
    if (!item) {
      ctx.toast(`未找到文档：${key}`, 'warn');
      return;
    }
    const targetPath = pathOverride || item.latestPath;
    const ck = `${targetPath}::${item.mtime}`;
    s.viewMode = 'detail';
    s.selectedKey = item.key;
    s.selectedPath = targetPath;
    renderSidebar();
    renderDetailToolbar(item);
    $('overview-pane').classList.add('hidden');

    const t0 = performance.now();
    const token = ++loadToken;

    // Fast path: LRU iframe pool hit (0ms switch, preserves tab & scroll!).
    if (item.ext === 'html' && iframePool.has(ck)) {
      $('md-viewer').classList.add('hidden');
      $('doc-toc-panel').classList.add('hidden');
      $('loading-overlay').classList.add('hidden');
      touchIframePool(ck);
      showPoolIframe(ck);
      showPerf(`⚡ ${(performance.now() - t0).toFixed(1)}ms LRU 秒切`);
      if (autoFindQuery) openInDocSearch(autoFindQuery);
      return;
    }

    $('md-viewer').classList.add('hidden');
    $('doc-toc-panel').classList.add('hidden');
    $('iframe-pool').classList.add('hidden');
    $('loading-overlay').classList.remove('hidden');
    $('loading-overlay').textContent = '正在加载…';

    try {
      let payload = docCache.get(ck);
      if (!payload) {
        payload = await ctx.callTool('app_get_roadmap', { path: targetPath, key: item.key });
        if (payload && !payload.error) putDocCache(ck, payload);
      }
      if (token !== loadToken) return;
      if (!payload || payload.error) {
        $('loading-overlay').textContent = payload?.error || '读取文档失败';
        return;
      }

      if (payload.ext === 'html') {
        const tw = await ensureVendorTailwind();
        if (token !== loadToken) return;
        evictIframePoolIfNeeded();
        const iframe = document.createElement('iframe');
        iframe.sandbox = 'allow-scripts';
        iframe.title = item.title;
        let settled = false;
        const finishLoad = () => {
          if (settled) return;
          settled = true;
          if (token === loadToken) {
            $('loading-overlay').classList.add('hidden');
            showPerf(`${tw ? '⚡ 本地Tailwind ' : ''}${Math.round(performance.now() - t0)}ms`);
            if (autoFindQuery) openInDocSearch(autoFindQuery);
          }
        };
        const fallbackTimer = setTimeout(finishLoad, 1500);
        iframe.addEventListener('load', () => { clearTimeout(fallbackTimer); finishLoad(); });
        iframe.srcdoc = buildInjectedHtml(payload.content, item.key, payload.storage || {}, ctx.getTheme(), ctx.getHostVars(), tw);
        $('iframe-pool').appendChild(iframe);
        iframePool.set(ck, { iframe, roadmapKey: item.key });
        showPoolIframe(ck);
      } else {
        $('loading-overlay').classList.add('hidden');
        const { html, headings } = renderMarkdownWithToc(payload.content);
        const md = $('md-viewer');
        md.innerHTML = `<div class="md-meta-bar"><div class="md-meta-row"><span class="badge ${catClass(item.category)}">${catLabel(item.category)}</span><span class="mono">${esc(item.filename)}</span><span>·</span><span>${esc(item.latestSourceLabel)}</span><span>·</span><span>更新 ${esc(payload.mtimeText || item.mtimeText)}</span><span>·</span><span>${fmtSize(payload.sizeBytes || item.sizeBytes)}</span></div></div><article class="md-article">${html}</article>`;
        md.classList.remove('hidden');

        const tocPanel = $('doc-toc-panel');
        const tocList = $('doc-toc-list');
        if (headings.length >= 2) {
          tocList.innerHTML = headings.map((h) => `<button type="button" class="toc-item lvl-${h.level}" data-toc="${esc(h.id)}">${esc(h.text)}</button>`).join('');
          tocList.querySelectorAll('[data-toc]').forEach((btn) => {
            btn.addEventListener('click', () => md.querySelector(`#${btn.dataset.toc}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
          });
          tocPanel.classList.toggle('hidden', !s.tocOpen);
        } else {
          tocPanel.classList.add('hidden');
        }
        showPerf(`⚡ ${Math.round(performance.now() - t0)}ms`);
        if (autoFindQuery) openInDocSearch(autoFindQuery);
      }
    } catch (err) {
      if (token !== loadToken) return;
      $('loading-overlay').textContent = `加载失败：${err?.message || err}`;
    }
  }

  // ---- In-document search (MD local TreeWalker + HTML iframe postMessage) ----
  function clearMdMarks() {
    for (const m of s.mdMarks) {
      if (!m?.parentNode) continue;
      const txt = document.createTextNode(m.textContent || '');
      m.parentNode.replaceChild(txt, m);
      if (txt.parentNode?.normalize) txt.parentNode.normalize();
    }
    s.mdMarks = [];
    s.mdIdx = 0;
  }

  function runMdFind(query) {
    clearMdMarks();
    const article = $('md-viewer')?.querySelector('.md-article');
    const q = (query || '').trim();
    if (!q || !article) {
      $('indoc-match-count').textContent = '0 / 0';
      $('indoc-hidden-pill').classList.add('hidden');
      $('indoc-tab-chips').innerHTML = '';
      return;
    }
    const qLow = q.toLowerCase();
    const walker = document.createTreeWalker(article, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const p = node.parentElement;
        if (!p || p.tagName === 'MARK' || p.tagName === 'SCRIPT' || p.tagName === 'STYLE') return NodeFilter.FILTER_REJECT;
        return (node.nodeValue || '').toLowerCase().includes(qLow) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
      },
    });
    const nodes = [];
    let n;
    while ((n = walker.nextNode())) nodes.push(n);
    for (const tn of nodes) {
      const val = tn.nodeValue || '';
      const low = val.toLowerCase();
      let idx = 0, pos = low.indexOf(qLow, idx);
      if (pos === -1) continue;
      const frag = document.createDocumentFragment();
      while (pos !== -1) {
        if (pos > idx) frag.appendChild(document.createTextNode(val.slice(idx, pos)));
        const mk = document.createElement('mark');
        mk.className = 'wh-hit';
        mk.textContent = val.slice(pos, pos + q.length);
        frag.appendChild(mk);
        s.mdMarks.push(mk);
        idx = pos + q.length;
        pos = low.indexOf(qLow, idx);
      }
      if (idx < val.length) frag.appendChild(document.createTextNode(val.slice(idx)));
      tn.parentNode?.replaceChild(frag, tn);
    }
    stepMdFind(0);
  }

  function stepMdFind(delta) {
    if (!s.mdMarks.length) { $('indoc-match-count').textContent = '0 / 0'; return; }
    s.mdIdx = (s.mdIdx + delta + s.mdMarks.length) % s.mdMarks.length;
    s.mdMarks.forEach((m, i) => { m.className = i === s.mdIdx ? 'wh-hit-active' : 'wh-hit'; });
    s.mdMarks[s.mdIdx].scrollIntoView({ behavior: 'smooth', block: 'center' });
    $('indoc-match-count').textContent = `${s.mdIdx + 1} / ${s.mdMarks.length}`;
    $('indoc-hidden-pill').classList.add('hidden');
    $('indoc-tab-chips').innerHTML = '';
  }

  function activeIframe() {
    return s.activeIframeKey ? iframePool.get(s.activeIframeKey)?.iframe || null : null;
  }

  function openInDocSearch(initialQuery = '') {
    if (s.viewMode !== 'detail') return;
    s.indocOpen = true;
    $('indoc-search-bar').classList.remove('hidden');
    const inp = $('indoc-search-input');
    if (initialQuery) {
      inp.value = initialQuery;
      s.indocQuery = initialQuery;
    }
    inp.focus();
    inp.select();
    triggerInDocFind();
  }

  function closeInDocSearch() {
    s.indocOpen = false;
    s.indocQuery = '';
    $('indoc-search-bar').classList.add('hidden');
    $('indoc-search-input').value = '';
    $('indoc-hidden-pill').classList.add('hidden');
    $('indoc-tab-chips').innerHTML = '';
    clearMdMarks();
    const fr = activeIframe();
    if (fr?.contentWindow) fr.contentWindow.postMessage({ type: 'wh:find-clear' }, '*');
  }

  function triggerInDocFind() {
    const item = getSelectedItem();
    if (!item) return;
    if (item.ext === 'html') {
      const fr = activeIframe();
      if (fr?.contentWindow) fr.contentWindow.postMessage({ type: 'wh:find', query: s.indocQuery }, '*');
    } else {
      runMdFind(s.indocQuery);
    }
  }

  function stepInDocFind(delta) {
    const item = getSelectedItem();
    if (!item) return;
    if (item.ext === 'html') {
      const fr = activeIframe();
      if (fr?.contentWindow) fr.contentWindow.postMessage({ type: 'wh:find-step', delta }, '*');
    } else {
      stepMdFind(delta);
    }
  }

  function handleFrameMessage(ev) {
    let matchedEntry = null;
    for (const entry of iframePool.values()) {
      if (ev.source === entry.iframe.contentWindow) { matchedEntry = entry; break; }
    }
    if (!matchedEntry) return;
    const d = ev.data;
    if (!d || d.source !== 'roadmap-hub-frame') return;

    if (d.type === 'ls-update') {
      ctx.callTool('app_set_storage', {
        roadmap_key: matchedEntry.roadmapKey,
        op: d.op,
        storage_key: d.storageKey ?? null,
        value: d.value ?? null,
      }).catch(() => {});
    } else if (d.type === 'copy-text' && typeof d.text === 'string') {
      ctx.copyText(d.text, '已复制到剪贴板');
    } else if (d.type === 'open-search') {
      openInDocSearch();
    } else if (d.type === 'search-state') {
      if (ev.source !== activeIframe()?.contentWindow) return;
      $('indoc-match-count').textContent = d.total > 0 ? `${Number(d.current) || 0} / ${Number(d.total) || 0}` : '0 / 0';
      const hp = $('indoc-hidden-pill');
      const hiddenCount = Number(d.hiddenCount) || 0;
      if (hiddenCount > 0) {
        hp.textContent = `含隐藏 Tab 命中 (${hiddenCount})`;
        hp.classList.remove('hidden');
      } else {
        hp.classList.add('hidden');
      }
      const chips = $('indoc-tab-chips');
      if (Array.isArray(d.tabs) && d.tabs.length > 0) {
        chips.innerHTML = d.tabs.map((t) => {
          const cnt = Number(t.count) || 0;
          return `<button type="button" class="badge badge-warn" style="cursor:pointer;" data-jump-tab="${esc(t.key)}">${esc(t.label)} (${cnt})</button>`;
        }).join('');
        chips.querySelectorAll('[data-jump-tab]').forEach((b) => {
          b.addEventListener('click', () => activeIframe()?.contentWindow?.postMessage({ type: 'wh:find-jump-tab', tabKey: b.dataset.jumpTab }, '*'));
        });
      } else {
        chips.innerHTML = '';
      }
      if (d.switchedTabLabel) ctx.toast(`已自动切换至：${String(d.switchedTabLabel)}`, 'ok');
    }
  }

  function broadcastTheme(theme, hostVars) {
    const css = buildBridgeVarsCss(theme, hostVars);
    for (const entry of iframePool.values()) {
      try { entry.iframe.contentWindow?.postMessage({ type: 'roadmap-hub:theme', css, theme }, '*'); } catch (_) {}
    }
  }

  async function syncArchive() {
    if (s.syncing) return;
    s.syncing = true;
    try {
      const payload = await ctx.callTool('app_sync_archive', {});
      if (payload?.data) update(payload.data);
      const sync = payload?.sync;
      const targetDir = sync?.archiveDir || s.data?.archiveDir || '~/roadmaps';
      ctx.toast(`已同步 ${targetDir}（更新 ${sync?.copied?.length ?? 0}，跳过 ${sync?.skipped?.length ?? 0}）`, 'ok');
    } catch (err) {
      ctx.toast(`同步失败：${err?.message || err}`, 'error');
    } finally {
      s.syncing = false;
    }
  }

  async function updatePrefs(args) {
    const payload = await ctx.callTool('app_update_prefs', args);
    if (!payload?.ok) { ctx.toast(payload?.error || '操作失败', 'error'); return; }
    if (payload.data) update(payload.data);
  }

  async function runSidebarFullSearch() {
    const q = s.query.trim();
    if (s.searchMode !== 'full' || !q) {
      s.fullResults = null;
      renderSidebar();
      return;
    }
    const res = await ctx.callTool('app_search_docs', { query: q, category: s.category === 'hidden' ? null : (s.category === 'all' ? null : s.category) });
    const map = {};
    for (const r of (res?.results || [])) map[r.key] = r;
    s.fullResults = map;
    renderSidebar();
  }

  function wire() {
    $('btn-overview').addEventListener('click', () => { s.viewMode = 'overview'; renderSidebar(); renderOverview(); });
    $('btn-refresh-docs').addEventListener('click', refreshList);
    $('btn-sync').addEventListener('click', syncArchive);
    $('btn-toggle-sidebar').addEventListener('click', () => {
      s.sidebarCollapsed = !s.sidebarCollapsed;
      $('view-docs').classList.toggle('sidebar-collapsed', s.sidebarCollapsed);
      $('btn-expand-sidebar').classList.toggle('hidden', !s.sidebarCollapsed);
    });
    $('btn-expand-sidebar').addEventListener('click', () => {
      s.sidebarCollapsed = false;
      $('view-docs').classList.remove('sidebar-collapsed');
      $('btn-expand-sidebar').classList.add('hidden');
    });
    $('search-input').addEventListener('input', (e) => {
      s.query = e.target.value || '';
      if (s.searchMode === 'full') {
        if (searchTimer) clearTimeout(searchTimer);
        searchTimer = setTimeout(runSidebarFullSearch, 200);
      } else {
        s.fullResults = null;
        renderSidebar();
      }
    });
    $('docs-mode-title').addEventListener('click', () => { s.searchMode = 'title'; s.fullResults = null; renderSidebar(); });
    $('docs-mode-full').addEventListener('click', () => { s.searchMode = 'full'; runSidebarFullSearch(); });
    document.querySelectorAll('#category-row .filter-pill').forEach((btn) => {
      btn.addEventListener('click', () => { s.category = btn.dataset.category; if (s.searchMode === 'full') runSidebarFullSearch(); else renderSidebar(); });
    });
    document.querySelectorAll('#format-row .format-chip').forEach((btn) => {
      btn.addEventListener('click', () => { s.format = btn.dataset.format; renderSidebar(); });
    });
    $('md-viewer').addEventListener('click', (e) => {
      const btn = e.target.closest('.md-code-copy');
      if (!btn) return;
      const code = btn.closest('.md-code-block')?.querySelector('code');
      if (code) ctx.copyText(code.textContent || '', '已复制代码块');
    });
    $('btn-dirs-toggle').addEventListener('click', () => { s.drawerOpen = !s.drawerOpen; $('dir-drawer').classList.toggle('hidden', !s.drawerOpen); });
    $('btn-add-dir').addEventListener('click', async () => {
      const inp = $('add-dir-input');
      const val = (inp.value || '').trim();
      if (!val) return;
      await updatePrefs({ action: 'add_dir', dir_path: val });
      inp.value = '';
    });
    $('version-select').addEventListener('change', (e) => { if (s.selectedKey && e.target.value) openDoc(s.selectedKey, e.target.value); });
    $('btn-back-latest').addEventListener('click', () => { const it = getSelectedItem(); if (it) openDoc(it.key, it.latestPath); });
    $('btn-pin').addEventListener('click', () => { const it = getSelectedItem(); if (it) updatePrefs({ action: 'toggle_pin', key: it.key }); });
    $('btn-hide').addEventListener('click', () => { const it = getSelectedItem(); if (it) updatePrefs({ action: 'toggle_hide', key: it.key }); });
    $('btn-copy-path').addEventListener('click', () => { const p = s.selectedPath || getSelectedItem()?.latestPath; if (p) ctx.copyText(p, '已复制文件路径'); });
    $('btn-toggle-toc').addEventListener('click', () => { s.tocOpen = !s.tocOpen; $('doc-toc-panel').classList.toggle('hidden', !s.tocOpen); });
    $('btn-open-indoc-search').addEventListener('click', () => openInDocSearch());
    $('indoc-search-input').addEventListener('input', (e) => { s.indocQuery = e.target.value || ''; triggerInDocFind(); });
    $('indoc-search-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); stepInDocFind(e.shiftKey ? -1 : 1); }
    });
    $('btn-indoc-prev').addEventListener('click', () => stepInDocFind(-1));
    $('btn-indoc-next').addEventListener('click', () => stepInDocFind(1));
    $('btn-indoc-clear').addEventListener('click', closeInDocSearch);
    $('btn-open-file').addEventListener('click', async () => {
      const p = s.selectedPath || getSelectedItem()?.latestPath;
      if (!p) return;
      await ctx.openFileInAuxPane(p);
    });
    $('btn-ask-agent').addEventListener('click', async () => {
      const it = getSelectedItem();
      if (!it) return;
      const p = s.selectedPath || it.latestPath;
      const txt = it.category === 'roadmap' ? `请结合当前项目真实进度，帮我刷新这份 Roadmap：${p}` : `请帮我查看或更新这份文档：${p}`;
      await ctx.sendMessage(txt);
    });

    window.addEventListener('message', handleFrameMessage);
  }

  return {
    wire,
    update,
    refreshList,
    openDoc,
    ensureVendorTailwind,
    broadcastTheme,
    openInDocSearch,
    closeInDocSearch,
    isIndocOpen: () => s.indocOpen,
  };
}
