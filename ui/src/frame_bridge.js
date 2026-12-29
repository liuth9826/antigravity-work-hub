// Bridge injected into sandboxed HTML roadmap preview iframes:
// 1. Replaces remote gstatic Tailwind runtime with locally cached inline script (0 network!).
// 2. Bridges theme CSS variables, fake localStorage persistence, and clipboard copy.
// 3. Implements dual-mode cross-hidden-tab search (static hidden panels + dynamic renderTabs).

export const TAILWIND_URL_RE = /<script\b[^>]*\bsrc=["']https:\/\/www\.gstatic\.com\/antigravity\/web\/dev\/tailwindcss\.min\.js["'][^>]*>\s*<\/script>/i;

function safeJsonForScript(val) {
  return JSON.stringify(val ?? {})
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
}

export function buildBridgeVarsCss(theme, hostVars) {
  const isDark = theme === 'dark';
  const vars = hostVars && typeof hostVars === 'object' ? hostVars : {};
  const isSafeCssVal = (val) => {
    const s = String(val ?? '').trim();
    return Boolean(s) && !/[;{}<>]/.test(s);
  };
  const has = (k) => Object.prototype.hasOwnProperty.call(vars, k) && isSafeCssVal(vars[k]);
  const passthrough = Object.entries(vars)
    .filter(([k, val]) => /^--[a-z0-9-]+$/i.test(k) && isSafeCssVal(val))
    .map(([k, val]) => `${k}:${String(val).trim()}`)
    .join(';');
  const mapVar = (primaryKey, fbExpr) => (has(primaryKey) ? `var(${primaryKey})` : fbExpr);
  const decl = (target, expr) => (has(target) ? '' : `${target}:${expr};`);

  const mapped = [
    decl('--background', mapVar('--color-background-primary', 'Canvas')),
    decl('--card', mapVar('--color-background-secondary', 'var(--background)')),
    decl('--sidebar', mapVar('--color-background-secondary', 'var(--card)')),
    decl('--surface', mapVar('--color-background-secondary', 'var(--card)')),
    decl('--content', mapVar('--color-background-tertiary', 'var(--card)')),
    decl('--border', mapVar('--color-border-primary', 'color-mix(in srgb, var(--foreground) 16%, transparent)')),
    decl('--card-border', mapVar('--color-border-secondary', 'var(--border)')),
    decl('--foreground', mapVar('--color-text-primary', 'CanvasText')),
    decl('--muted-foreground', mapVar('--color-text-secondary', 'color-mix(in srgb, var(--foreground) 68%, transparent)')),
    decl('--placeholder', mapVar('--color-text-tertiary', 'var(--muted-foreground)')),
    decl('--primary', mapVar('--color-background-inverse', 'var(--foreground)')),
    decl('--primary-foreground', mapVar('--color-text-inverse', 'var(--background)')),
    decl('--secondary', mapVar('--color-background-tertiary', 'color-mix(in srgb, var(--foreground) 8%, transparent)')),
    decl('--secondary-foreground', mapVar('--color-text-primary', 'var(--foreground)')),
    decl('--accent', mapVar('--color-background-tertiary', 'color-mix(in srgb, var(--foreground) 8%, transparent)')),
    decl('--link', mapVar('--color-text-info', 'var(--foreground)')),
    decl('--success', mapVar('--color-text-success', 'var(--foreground)')),
    decl('--warning', mapVar('--color-text-warning', 'var(--foreground)')),
    decl('--error', mapVar('--color-text-danger', 'var(--foreground)')),
    decl('--code-foreground', mapVar('--color-text-info', 'var(--foreground)')),
    decl('--chart-1', mapVar('--color-text-info', 'var(--foreground)')),
    decl('--chart-2', mapVar('--color-text-success', 'var(--muted-foreground)')),
    decl('--chart-3', mapVar('--color-text-warning', 'var(--muted-foreground)')),
    decl('--chart-4', mapVar('--color-text-danger', 'var(--muted-foreground)')),
    decl('--chart-5', mapVar('--color-text-secondary', 'var(--muted-foreground)')),
    decl('--chart-6', mapVar('--color-text-tertiary', 'var(--muted-foreground)')),
    decl('--font-sans', mapVar('--font-sans', 'system-ui,-apple-system,sans-serif')),
  ].join('');

  const prefix = passthrough ? `${passthrough};` : '';
  return `:root{color-scheme:${isDark ? 'dark' : 'light'};${prefix}${mapped}}html,body{background:var(--background);color:var(--foreground);font-family:var(--font-sans);margin:0;}mark.wh-hit{background:color-mix(in srgb,var(--warning) 30%,transparent);color:inherit;border-radius:3px;padding:0 1px;}mark.wh-hit-active{background:var(--primary);color:var(--primary-foreground);border-radius:3px;padding:0 2px;outline:2px solid color-mix(in srgb,var(--primary) 40%,transparent);}`;
}

function buildFrameSearchScript() {
  return `(function(){
  var __MARKS__ = [];
  var __IDX__ = 0;
  var __QUERY__ = '';
  var __TAB_ENTRIES__ = [];
  var __DYNAMIC_MODE__ = false;

  function emit(payload){
    if (typeof window.__WH_EMIT__ === 'function') window.__WH_EMIT__(payload);
  }

  function clearMarks(){
    for (var i = 0; i < __MARKS__.length; i++){
      var m = __MARKS__[i];
      if (!m || !m.parentNode) continue;
      var txt = document.createTextNode(m.textContent || '');
      m.parentNode.replaceChild(txt, m);
      if (txt.parentNode && txt.parentNode.normalize) txt.parentNode.normalize();
    }
    __MARKS__ = [];
  }

  function getTabButtons(){
    var btns = Array.prototype.slice.call(document.querySelectorAll('button[data-tab], .tab-btn, [role="tab"]'));
    return btns.filter(function(b){ return !b.disabled; });
  }

  function getPanelContainers(){
    return Array.prototype.slice.call(document.querySelectorAll('[data-tab-panel], .tab-panel, [role="tabpanel"], [id^="tab-"], [id^="panel-"], [id^="view-"]'));
  }

  function findOwningPanel(node){
    var cur = node && node.nodeType === 1 ? node : (node ? node.parentElement : null);
    while (cur && cur !== document.body){
      if (cur.matches && cur.matches('[data-tab-panel], .tab-panel, [role="tabpanel"], [id^="tab-"], [id^="panel-"], [id^="view-"]')){
        return cur;
      }
      cur = cur.parentElement;
    }
    return null;
  }

  function isHiddenEl(el){
    if (!el) return false;
    var cur = el;
    while (cur && cur !== document.body){
      if (cur.classList && cur.classList.contains('hidden')) return true;
      if (cur.style && cur.style.display === 'none') return true;
      try {
        var cs = window.getComputedStyle(cur);
        if (cs && cs.display === 'none') return true;
      } catch(_){}
      cur = cur.parentElement;
    }
    return false;
  }

  function findTabTriggerForPanel(panel){
    if (!panel) return null;
    var pTab = panel.getAttribute && (panel.getAttribute('data-tab-panel') || panel.getAttribute('data-tab'));
    var pid = panel.id || '';
    var shortId = pid.replace(/^(?:tab|panel|view)-/, '');
    var btns = getTabButtons();
    for (var i = 0; i < btns.length; i++){
      var b = btns[i];
      var bt = b.getAttribute('data-tab') || '';
      var ac = b.getAttribute('aria-controls') || '';
      var oc = b.getAttribute('onclick') || '';
      if (pTab && bt === pTab) return {btn: b, key: pTab, label: (b.textContent || pTab).trim()};
      if (pid && ac === pid) return {btn: b, key: pid, label: (b.textContent || pid).trim()};
      if (shortId && bt === shortId) return {btn: b, key: shortId, label: (b.textContent || shortId).trim()};
      if (shortId && oc.indexOf("'" + shortId + "'") !== -1) return {btn: b, key: shortId, label: (b.textContent || shortId).trim()};
      if (pid && oc.indexOf("'" + pid + "'") !== -1) return {btn: b, key: pid, label: (b.textContent || pid).trim()};
    }
    if (typeof window.switchTab === 'function' && (pTab || shortId)){
      return {btn: null, key: pTab || shortId, label: panel.getAttribute('data-tab-label') || pTab || shortId};
    }
    return null;
  }

  function highlightInRoot(root, query){
    var marks = [];
    if (!query || !root) return marks;
    var qLow = query.toLowerCase();
    var qLen = query.length;
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function(node){
        var p = node.parentElement;
        if (!p) return NodeFilter.FILTER_REJECT;
        var tag = p.tagName;
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT' || tag === 'MARK') return NodeFilter.FILTER_REJECT;
        if (!node.nodeValue || node.nodeValue.toLowerCase().indexOf(qLow) === -1) return NodeFilter.FILTER_REJECT;
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    var textNodes = [];
    var n;
    while ((n = walker.nextNode())) textNodes.push(n);
    for (var i = 0; i < textNodes.length; i++){
      var tn = textNodes[i];
      var val = tn.nodeValue || '';
      var low = val.toLowerCase();
      var idx = 0;
      var pos = low.indexOf(qLow, idx);
      if (pos === -1) continue;
      var frag = document.createDocumentFragment();
      while (pos !== -1){
        if (pos > idx) frag.appendChild(document.createTextNode(val.slice(idx, pos)));
        var mk = document.createElement('mark');
        mk.className = 'wh-hit';
        mk.textContent = val.slice(pos, pos + qLen);
        frag.appendChild(mk);
        marks.push(mk);
        idx = pos + qLen;
        pos = low.indexOf(qLow, idx);
      }
      if (idx < val.length) frag.appendChild(document.createTextNode(val.slice(idx)));
      if (tn.parentNode) tn.parentNode.replaceChild(frag, tn);
    }
    return marks;
  }

  function countTextOccurrences(text, query){
    if (!text || !query) return 0;
    var low = text.toLowerCase();
    var qLow = query.toLowerCase();
    var c = 0, pos = 0;
    while ((pos = low.indexOf(qLow, pos)) !== -1){ c++; pos += qLow.length; }
    return c;
  }

  function detectDynamicTabMode(){
    var btns = getTabButtons();
    var panels = getPanelContainers();
    return btns.length >= 2 && panels.length < btns.length;
  }

  function reportState(extra){
    var hiddenCount = 0;
    if (__DYNAMIC_MODE__){
      for (var i = 0; i < __TAB_ENTRIES__.length; i++){
        if (!__TAB_ENTRIES__[i].active) hiddenCount += __TAB_ENTRIES__[i].count;
      }
    } else {
      for (var j = 0; j < __MARKS__.length; j++){
        if (isHiddenEl(__MARKS__[j])) hiddenCount++;
      }
    }
    var total = __DYNAMIC_MODE__
      ? __TAB_ENTRIES__.reduce(function(s, e){ return s + e.count; }, 0)
      : __MARKS__.length;
    emit(Object.assign({
      type: 'search-state',
      query: __QUERY__,
      total: total,
      current: total > 0 ? (__IDX__ + 1) : 0,
      hiddenCount: hiddenCount,
      tabs: __TAB_ENTRIES__.filter(function(e){ return e.count > 0; }).map(function(e){ return {key: e.key, label: e.label, count: e.count}; })
    }, extra || {}));
  }

  function activateMark(index){
    if (__DYNAMIC_MODE__){
      var cursor = 0;
      for (var i = 0; i < __TAB_ENTRIES__.length; i++){
        var entry = __TAB_ENTRIES__[i];
        if (entry.count <= 0) continue;
        if (index < cursor + entry.count){
          var localIdx = index - cursor;
          var switched = !entry.active;
          if (switched && entry.btn){
            entry.btn.click();
          }
          clearMarks();
          __MARKS__ = highlightInRoot(document.body, __QUERY__);
          var target = __MARKS__[localIdx] || __MARKS__[0];
          if (target){
            target.className = 'wh-hit-active';
            try { target.scrollIntoView({behavior:'smooth', block:'center'}); } catch(_){}
          }
          __TAB_ENTRIES__.forEach(function(e){ e.active = (e === entry); });
          reportState(switched ? {switchedTabLabel: entry.label} : {});
          return;
        }
        cursor += entry.count;
      }
      return;
    }

    for (var j = 0; j < __MARKS__.length; j++) __MARKS__[j].className = 'wh-hit';
    var mk = __MARKS__[index];
    if (!mk) return;
    var switchedLabel = '';
    if (isHiddenEl(mk)){
      var panel = findOwningPanel(mk);
      var trig = findTabTriggerForPanel(panel);
      if (trig && trig.btn){
        trig.btn.click();
        switchedLabel = trig.label;
      } else if (trig && typeof window.switchTab === 'function'){
        try { window.switchTab(trig.key); switchedLabel = trig.label; } catch(_){}
      } else if (panel){
        var sibs = getPanelContainers();
        for (var s = 0; s < sibs.length; s++){
          if (sibs[s] !== panel && sibs[s].classList && sibs[s].parentElement === panel.parentElement){
            sibs[s].classList.add('hidden');
          }
        }
        panel.classList.remove('hidden');
        panel.style.display = '';
        switchedLabel = panel.getAttribute('data-tab-label') || panel.id || '隐藏 Tab';
      }
      // Also expand any closed <details> ancestor.
      var det = mk.closest ? mk.closest('details') : null;
      if (det) det.open = true;
    }
    mk.className = 'wh-hit-active';
    requestAnimationFrame(function(){
      if (!document.body.contains(mk)){
        clearMarks();
        __MARKS__ = highlightInRoot(document.body, __QUERY__);
        mk = __MARKS__[index] || __MARKS__[0];
        if (mk) mk.className = 'wh-hit-active';
      }
      if (mk && mk.scrollIntoView){
        try { mk.scrollIntoView({behavior:'smooth', block:'center'}); } catch(_){}
      }
      reportState(switchedLabel ? {switchedTabLabel: switchedLabel} : {});
    });
  }

  function runFind(query){
    clearMarks();
    __QUERY__ = String(query || '').trim();
    __IDX__ = 0;
    __TAB_ENTRIES__ = [];
    if (!__QUERY__){ reportState(); return; }

    __DYNAMIC_MODE__ = detectDynamicTabMode();
    if (__DYNAMIC_MODE__){
      var btns = getTabButtons();
      var origBtn = btns.find(function(b){
        return b.classList.contains('tab-active') || b.getAttribute('aria-selected') === 'true';
      }) || btns[0];
      for (var i = 0; i < btns.length; i++){
        var b = btns[i];
        try { b.click(); } catch(_){}
        var cnt = countTextOccurrences(document.body.innerText || document.body.textContent || '', __QUERY__);
        __TAB_ENTRIES__.push({
          btn: b,
          key: b.getAttribute('data-tab') || ('tab-' + i),
          label: (b.textContent || ('Tab ' + (i + 1))).trim(),
          count: cnt,
          active: false
        });
      }
      if (origBtn) { try { origBtn.click(); } catch(_){} }
      var activeIdx = btns.indexOf(origBtn);
      if (activeIdx >= 0) __TAB_ENTRIES__[activeIdx].active = true;
      var total = __TAB_ENTRIES__.reduce(function(s, e){ return s + e.count; }, 0);
      if (total > 0){
        if (activeIdx >= 0 && __TAB_ENTRIES__[activeIdx].count > 0){
          var offset = 0;
          for (var k = 0; k < activeIdx; k++) offset += __TAB_ENTRIES__[k].count;
          __IDX__ = offset;
        }
        activateMark(__IDX__);
      } else {
        reportState();
      }
      return;
    }

    __MARKS__ = highlightInRoot(document.body, __QUERY__);
    if (__MARKS__.length > 0){
      var firstVis = -1;
      for (var m = 0; m < __MARKS__.length; m++){
        if (!isHiddenEl(__MARKS__[m])) { firstVis = m; break; }
      }
      __IDX__ = firstVis >= 0 ? firstVis : 0;
      activateMark(__IDX__);
    } else {
      reportState();
    }
  }

  function stepFind(delta){
    var total = __DYNAMIC_MODE__
      ? __TAB_ENTRIES__.reduce(function(s, e){ return s + e.count; }, 0)
      : __MARKS__.length;
    if (total <= 0) return;
    __IDX__ = (__IDX__ + delta + total) % total;
    activateMark(__IDX__);
  }

  window.addEventListener('keydown', function(e){
    if ((e.metaKey || e.ctrlKey) && String(e.key || '').toLowerCase() === 'f'){
      e.preventDefault();
      emit({type: 'open-search'});
    } else if (e.key === 'Escape' && __QUERY__){
      clearMarks();
      __QUERY__ = '';
      reportState();
    }
  });

  window.addEventListener('message', function(ev){
    if (ev.source !== window.parent) return;
    var d = ev.data;
    if (!d || typeof d !== 'object') return;
    if (d.type === 'wh:find') runFind(d.query);
    else if (d.type === 'wh:find-step') stepFind(Number(d.delta || 1));
    else if (d.type === 'wh:find-clear'){ clearMarks(); __QUERY__ = ''; __TAB_ENTRIES__ = []; reportState(); }
    else if (d.type === 'wh:find-jump-tab'){
      if (__DYNAMIC_MODE__){
        var offset = 0;
        for (var i = 0; i < __TAB_ENTRIES__.length; i++){
          if (__TAB_ENTRIES__[i].key === d.tabKey){ __IDX__ = offset; activateMark(__IDX__); break; }
          offset += __TAB_ENTRIES__[i].count;
        }
      }
    }
  });
})();`;
}

export function buildInjectedHtml(rawHtml, roadmapKey, savedStorage, theme, hostVars, vendorTailwindJs = '') {
  const cssText = buildBridgeVarsCss(theme, hostVars);
  const initJson = safeJsonForScript(savedStorage || {});
  const rkJson = safeJsonForScript(roadmapKey);

  // Replace remote gstatic Tailwind with local inline script (0 network requests!).
  let html = String(rawHtml || '');
  if (vendorTailwindJs) {
    const escapedTw = vendorTailwindJs.replace(/<\/script/gi, '<\\/script');
    html = html.replace(new RegExp(TAILWIND_URL_RE.source, 'gi'), () => `<script id="wh-local-tailwind">${escapedTw}</script>`);
  }

  const headInjection = `<style id="roadmap-hub-theme">${cssText}</style>
<script>
(function(){
  var __RM_KEY__ = ${rkJson};
  var __STORE__ = Object.assign(Object.create(null), ${initJson});
  try { document.documentElement.classList.toggle('light', ${theme === 'dark' ? 'false' : 'true'}); } catch(_){}
  function emit(payload){
    try { window.parent.postMessage(Object.assign({source:'roadmap-hub-frame', roadmapKey:__RM_KEY__}, payload), '*'); } catch(_){}
  }
  window.__WH_EMIT__ = emit;
  var fakeLS = {
    get length(){ return Object.keys(__STORE__).length; },
    key: function(i){ var ks = Object.keys(__STORE__); return ks[i] !== undefined ? ks[i] : null; },
    getItem: function(k){ k = String(k); return Object.prototype.hasOwnProperty.call(__STORE__, k) ? __STORE__[k] : null; },
    setItem: function(k, v){ k = String(k); v = String(v); __STORE__[k] = v; emit({type:'ls-update', op:'set', storageKey:k, value:v}); },
    removeItem: function(k){ k = String(k); delete __STORE__[k]; emit({type:'ls-update', op:'remove', storageKey:k}); },
    clear: function(){ __STORE__ = Object.create(null); emit({type:'ls-update', op:'clear'}); }
  };
  try {
    Object.defineProperty(window, 'localStorage', { configurable:true, enumerable:true, get:function(){ return fakeLS; } });
  } catch(_){}
  try {
    var origClip = navigator.clipboard && navigator.clipboard.writeText ? navigator.clipboard.writeText.bind(navigator.clipboard) : null;
    if (navigator.clipboard) {
      navigator.clipboard.writeText = function(text){
        if (origClip) {
          return origClip(text).catch(function(){ emit({type:'copy-text', text:String(text)}); });
        }
        emit({type:'copy-text', text:String(text)});
        return Promise.resolve();
      };
    }
  } catch(_){}
  window.addEventListener('message', function(ev){
    if (ev.source !== window.parent) return;
    var d = ev.data;
    if (!d || d.type !== 'roadmap-hub:theme') return;
    var el = document.getElementById('roadmap-hub-theme');
    if (el && typeof d.css === 'string') el.textContent = d.css;
    if (typeof d.theme === 'string') {
      try { document.documentElement.classList.toggle('light', d.theme !== 'dark'); } catch(_){}
    }
    try { window.dispatchEvent(new Event('themechange')); } catch(_){}
  });
})();
</script>`;

  const bodyBridge = `<script>${buildFrameSearchScript()}</script>`;

  if (/<head[^>]*>/i.test(html)) {
    html = html.replace(/<head([^>]*)>/i, (_, attrs) => `<head${attrs}>\n${headInjection}\n`);
  } else if (/<html[^>]*>/i.test(html)) {
    html = html.replace(/<html([^>]*)>/i, (_, attrs) => `<html${attrs}><head>${headInjection}</head>`);
  } else {
    html = `<!doctype html><html><head><meta charset="utf-8">${headInjection}</head><body>${html}</body></html>`;
  }

  if (/<\/body>/i.test(html)) {
    html = html.replace(/<\/body>/i, () => `${bodyBridge}</body>`);
  } else {
    html += bodyBridge;
  }
  return html;
}
