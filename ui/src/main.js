import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { createDocsController } from './docs.js';
import { createInboxController } from './inbox.js';

const app = new App({ name: 'Work Hub', version: '2.0.0' }, {});

const state = {
  activeView: 'inbox',
  hostTheme: 'light',
  hostVars: {},
  caps: {},
  syncInfo: null,
  deepseekInfo: null,
  llmInfo: null,
  pendingRetitleIds: [],
};

const KEY_SET_CMD = 'workhub-ctl config-llm --set-key';

function previewEndpoint(rawUrl) {
  let u = String(rawUrl || '').trim().replace(/\/+$/, '');
  if (!u) u = 'https://api.deepseek.com';
  if (u.endsWith('/chat/completions')) return u;
  if (/\/v\d+$/.test(u)) return `${u}/chat/completions`;
  return `${u}/v1/chat/completions`;
}

const $ = (id) => document.getElementById(id);

let toastTimer = null;
function toast(msg, kind = 'info') {
  const el = $('toast');
  if (!el) return;
  el.textContent = msg;
  el.dataset.kind = kind;
  el.classList.add('show');
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}

async function copyText(text, label = '已复制') {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      toast(label, 'ok');
      return true;
    }
  } catch (_) {}
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    toast(ok ? label : '复制失败', ok ? 'ok' : 'error');
    return ok;
  } catch (_) {
    toast('复制失败', 'error');
    return false;
  }
}

function parseToolJson(res) {
  if (res?.structuredContent) return res.structuredContent;
  try {
    const txt = res?.content?.[0]?.text;
    if (txt) return JSON.parse(txt);
  } catch (_) {}
  return null;
}

async function callTool(name, args = {}) {
  const res = await app.callServerTool({ name, arguments: args });
  return parseToolJson(res);
}

function updateStatusPills(sync, deepseek, llm) {
  if (sync) {
    state.syncInfo = sync;
    const sp = $('pill-sync');
    const pending = sync.pending_outbox || 0;
    if (sync.mode === 'direct_all' || sync.mode === 'direct_sidecar') {
      sp.className = 'pill-status ok';
      sp.textContent = `● ${sync.label}${pending ? ` · 队列 ${pending}` : ''}`;
    } else if (sync.mode === 'direct_hook_worker' || sync.mode === 'direct_mcp') {
      sp.className = 'pill-status warn';
      sp.textContent = `● ${sync.label}${pending ? ` · 待写回 ${pending}` : ''}`;
    } else {
      sp.className = pending > 0 ? 'pill-status warn' : 'pill-status';
      sp.textContent = pending > 0 ? `● 待同步原生侧栏 (${pending})` : '● 本地队列模式';
    }
  }
  const info = llm || deepseek;
  if (info) {
    state.deepseekInfo = info;
    state.llmInfo = {
      base_url: info.base_url || state.llmInfo?.base_url || 'https://api.deepseek.com',
      model: info.model || state.llmInfo?.model || 'deepseek-chat',
      thinking_mode: info.thinking_mode || state.llmInfo?.thinking_mode || 'auto',
      endpoint: info.endpoint || previewEndpoint(info.base_url || state.llmInfo?.base_url || 'https://api.deepseek.com'),
      configured: Boolean(info.configured),
      source: info.source || 'none',
    };
    const dp = $('pill-deepseek');
    if (state.llmInfo.configured) {
      dp.className = 'pill-status ok';
      dp.textContent = `✨ ${state.llmInfo.model}`;
      dp.title = `AI 命名已就绪（${state.llmInfo.base_url} · 思考：${state.llmInfo.thinking_mode} · 来源：${state.llmInfo.source}），点击修改`;
    } else {
      dp.className = 'pill-status';
      dp.textContent = '⚙ 配置 AI 命名模型';
      dp.title = '未配置 API Key，点击配置 Base URL / 模型与 Keychain 命令';
    }
  }
}

function updateEndpointPreview() {
  const el = $('llm-endpoint-preview');
  const inp = $('llm-base-url');
  if (el && inp) {
    el.textContent = `请求地址：${previewEndpoint(inp.value)}`;
  }
}

function openLlmModal() {
  const info = state.llmInfo || {
    base_url: 'https://api.deepseek.com',
    model: 'deepseek-chat',
    thinking_mode: 'auto',
    configured: false,
    source: 'none',
  };
  $('llm-base-url').value = info.base_url || 'https://api.deepseek.com';
  $('llm-model').value = info.model || 'deepseek-chat';
  $('llm-thinking-mode').value = info.thinking_mode || 'auto';
  updateEndpointPreview();
  const ks = $('llm-key-status');
  if (info.configured) {
    ks.className = 'badge badge-ok';
    ks.textContent = `已配置（${info.source}）`;
  } else {
    ks.className = 'badge badge-warn';
    ks.textContent = '未配置 Key';
  }
  const resBox = $('llm-test-result');
  resBox.classList.add('hidden');
  resBox.textContent = '';
  $('llm-modal-overlay').classList.remove('hidden');
}

function closeLlmModal() {
  $('llm-modal-overlay').classList.add('hidden');
}

function switchView(view) {
  state.activeView = view;
  $('view-inbox').classList.toggle('hidden', view !== 'inbox');
  $('view-docs').classList.toggle('hidden', view !== 'docs');
  $('nav-inbox').classList.toggle('active', view === 'inbox');
  $('nav-docs').classList.toggle('active', view === 'docs');
  if (view === 'docs') {
    docs.ensureVendorTailwind();
  }
}

function openRetitleModal(ids, count) {
  state.pendingRetitleIds = ids || [];
  if (!state.pendingRetitleIds.length) {
    toast('当前筛选范围内没有需要重新命名的未锁定对话', 'info');
    return;
  }
  const info = state.llmInfo || state.deepseekInfo || {};
  const hasKey = Boolean(info.configured);
  const desc = $('modal-desc');
  desc.textContent = '';
  if (hasKey) {
    const modelName = info.model || 'deepseek-chat';
    desc.append('将为 ');
    const b1 = document.createElement('b');
    b1.textContent = String(count);
    desc.append(b1, ' 条未锁定对话调用 ');
    const code = document.createElement('code');
    code.textContent = `${modelName}（思考模式：${info.thinking_mode || 'auto'}）`;
    desc.append(code, ' 生成核心标题与 Work Hub 摘要，全程 0 反重力额度消耗。手工锁定的标题不会被覆盖。');
  } else {
    desc.append('当前未检测到 API Key，本次将使用');
    const b = document.createElement('b');
    b.textContent = '本地规则清洗标题';
    desc.append(b, '。如需启用自定义模型，请点击右上角「配置 AI 命名模型」或运行：');
    desc.append(document.createElement('br'));
    const code = document.createElement('code');
    code.textContent = KEY_SET_CMD;
    desc.append(code);
  }
  $('modal-overlay').classList.remove('hidden');
}

const sharedCtx = {
  callTool,
  toast,
  copyText,
  updateStatusPills,
  openRetitleModal,
  canMessage: () => Boolean(state.caps?.message),
  getTheme: () => state.hostTheme,
  getHostVars: () => state.hostVars,
  openDocByKey: (key) => {
    switchView('docs');
    docs.openDoc(key);
  },
  openFileInAuxPane: async (p) => {
    try {
      const schema = { '~standard': { version: 1, vendor: 'work-hub', validate: (v) => ({ value: v }) } };
      const res = await app.request(
        { method: 'com.google.antigravity/toggle-aux-pane', params: { tabType: 'fileView', uri: `file://${encodeURI(p)}` } },
        schema
      );
      if (res?.isError) await copyText(p, '已改为复制文件路径');
    } catch (_) {
      await copyText(p, '已复制文件路径');
    }
  },
  sendMessage: async (text) => {
    try {
      await app.sendMessage({ role: 'user', content: [{ type: 'text', text }] });
      toast('已发送到对话', 'ok');
    } catch (err) {
      toast(`发送失败：${err?.message || err}`, 'error');
    }
  },
};

const docs = createDocsController(sharedCtx);
const inbox = createInboxController(sharedCtx);

function applyTheme(ctx) {
  if (!ctx) return;
  if (ctx.theme) {
    state.hostTheme = ctx.theme;
    applyDocumentTheme(ctx.theme);
    document.documentElement.dataset.theme = ctx.theme;
  }
  if (ctx.styles?.variables) {
    state.hostVars = ctx.styles.variables;
    applyHostStyleVariables(ctx.styles.variables);
  }
  docs.broadcastTheme(state.hostTheme, state.hostVars);
}

function hydrate(payload) {
  if (!payload) return;
  if (payload.docs) docs.update(payload.docs);
  if (payload.inbox) {
    inbox.update(payload.inbox);
    updateStatusPills(payload.inbox.sync, payload.inbox.deepseek, payload.inbox.llm);
  }
  if (payload.initialView === 'docs' || payload.initialKey) {
    switchView('docs');
    if (payload.initialKey) docs.openDoc(payload.initialKey);
  } else {
    switchView('inbox');
  }
  // Idle prefetch Tailwind runtime so first HTML click is instantaneous.
  setTimeout(() => docs.ensureVendorTailwind(), 300);
}

function wireShell() {
  $('nav-inbox').addEventListener('click', () => switchView('inbox'));
  $('nav-docs').addEventListener('click', () => switchView('docs'));
  $('btn-close-drawer').addEventListener('click', () => inbox.closeDrawer());
  $('drawer-overlay').addEventListener('click', (e) => { if (e.target.id === 'drawer-overlay') inbox.closeDrawer(); });

  $('pill-sync').addEventListener('click', async () => {
    const sync = state.syncInfo || {};
    if (sync.mode === 'direct_all' || sync.mode === 'direct_mcp') {
      const res = await callTool('app_flush_sync_outbox', {});
      if (res?.inbox) inbox.update(res.inbox);
      toast(`已直连刷写 ${res?.flush?.flushed ?? 0} 条到原生侧栏`, 'ok');
    } else if (sync.mode === 'direct_sidecar') {
      toast(
        (sync.pending_outbox || 0) > 0
          ? `Sidecar 正在后台实时同步（剩余 ${sync.pending_outbox} 条）`
          : 'Sidecar 实时同步已就绪（0 额度消耗）',
        'ok'
      );
    } else if ((sync.pending_outbox || 0) > 0) {
      const cmd = 'workhub-ctl flush';
      await copyText(cmd, '已复制同步命令，请在 Antigravity 终端执行');
    } else {
      toast(`当前模式：${sync.label || '未知'}（暂无待同步项）`);
    }
  });

  $('pill-deepseek').addEventListener('click', () => openLlmModal());

  $('llm-base-url').addEventListener('input', updateEndpointPreview);
  $('llm-cancel').addEventListener('click', closeLlmModal);
  $('llm-modal-overlay').addEventListener('click', (e) => { if (e.target.id === 'llm-modal-overlay') closeLlmModal(); });
  $('llm-copy-key-cmd').addEventListener('click', () => copyText(KEY_SET_CMD, '已复制 Keychain 配置命令，请在终端粘贴执行'));

  $('llm-test').addEventListener('click', async () => {
    const base_url = $('llm-base-url').value.trim();
    const model = $('llm-model').value.trim();
    const thinking_mode = $('llm-thinking-mode').value;
    const box = $('llm-test-result');
    const btn = $('llm-test');
    btn.disabled = true;
    btn.textContent = '测试中…';
    box.classList.remove('hidden');
    box.style.borderColor = 'var(--border)';
    box.style.color = 'var(--muted)';
    box.textContent = `正在请求 ${previewEndpoint(base_url)}（思考：${thinking_mode}）…`;
    try {
      const res = await callTool('app_test_llm', { base_url, model, thinking_mode });
      if (res?.ok) {
        box.style.borderColor = 'color-mix(in srgb, var(--ok) 45%, transparent)';
        box.style.color = 'var(--ok)';
        const detail = [
          `✓ 连接成功（${res.latency_ms} ms · HTTP ${res.status || 200}）`,
          `模型：${res.model}`,
          `思考：${res.thinking_mode || thinking_mode}`,
        ];
        if (typeof res.reasoning_tokens === 'number') detail.push(`思考 Token：${res.reasoning_tokens}`);
        detail.push(`地址：${res.endpoint}`);
        if (res.sample) detail.push(`返回：${res.sample}`);
        box.textContent = detail.join(' · ');
      } else {
        box.style.borderColor = 'color-mix(in srgb, var(--err) 45%, transparent)';
        box.style.color = 'var(--err)';
        box.textContent = `✗ 连接失败：${res?.error || '未知错误'}${res?.endpoint ? `（${res.endpoint}）` : ''}`;
      }
    } catch (err) {
      box.style.borderColor = 'color-mix(in srgb, var(--err) 45%, transparent)';
      box.style.color = 'var(--err)';
      box.textContent = `✗ 请求异常：${err?.message || err}`;
    } finally {
      btn.disabled = false;
      btn.textContent = '测试连接';
    }
  });

  $('llm-save').addEventListener('click', async () => {
    const deepseek_base_url = $('llm-base-url').value.trim();
    const deepseek_model = $('llm-model').value.trim();
    const deepseek_thinking_mode = $('llm-thinking-mode').value;
    const btn = $('llm-save');
    btn.disabled = true;
    try {
      const res = await callTool('app_update_prefs', {
        action: 'set_work_hub_prefs',
        prefs: { deepseek_base_url, deepseek_model, deepseek_thinking_mode },
      });
      if (!res?.ok) {
        toast(res?.error || '保存失败', 'error');
        return;
      }
      updateStatusPills(null, res.deepseek, res.llm);
      closeLlmModal();
      toast(`已保存模型配置：${res.llm?.model || deepseek_model}（${res.llm?.thinking_mode || deepseek_thinking_mode}）`, 'ok');
    } catch (err) {
      toast(`保存失败：${err?.message || err}`, 'error');
    } finally {
      btn.disabled = false;
    }
  });

  $('modal-cancel').addEventListener('click', () => $('modal-overlay').classList.add('hidden'));
  $('modal-confirm').addEventListener('click', async () => {
    $('modal-overlay').classList.add('hidden');
    const ids = state.pendingRetitleIds.slice();
    if (!ids.length) return;
    toast(`正在批量优化 ${ids.length} 条标题…`);
    const res = await callTool('app_batch_retitle', { conversation_ids: ids, limit: ids.length });
    if (res?.inbox) inbox.update(res.inbox);
    toast(`已完成：处理 ${res?.processed ?? 0} 条，更新 ${res?.updated ?? 0} 条`, 'ok');
  });

  window.addEventListener('keydown', (e) => {
    if ((e.metaKey || e.ctrlKey) && String(e.key || '').toLowerCase() === 'f' && state.activeView === 'docs') {
      e.preventDefault();
      docs.openInDocSearch();
    } else if (e.key === 'Escape') {
      if (!$('llm-modal-overlay').classList.contains('hidden')) closeLlmModal();
      else if (!$('modal-overlay').classList.contains('hidden')) $('modal-overlay').classList.add('hidden');
      else if (inbox.isDrawerOpen()) inbox.closeDrawer();
      else if (docs.isIndocOpen()) docs.closeInDocSearch();
    }
  });

  docs.wire();
}

app.ontoolresult = (result) => {
  if (result?.structuredContent) hydrate(result.structuredContent);
};
app.onhostcontextchanged = (ctx) => applyTheme(ctx);

async function boot() {
  wireShell();
  await app.connect();
  state.caps = app.getHostCapabilities() || {};
  applyTheme(app.getHostContext());

  // Fallback load if view opened directly or after reload.
  setTimeout(async () => {
    if (!state.syncInfo) {
      const [h, d, i] = await Promise.all([
        callTool('app_health', {}).catch(() => null),
        callTool('app_list_roadmaps', { include_hidden: true }).catch(() => null),
        callTool('app_list_tasks', { include_archived: false, refresh: true }).catch(() => null),
      ]);
      if (d) docs.update(d);
      if (i) {
        inbox.update(i);
        updateStatusPills(i.sync, i.deepseek, i.llm);
      } else if (h) updateStatusPills(h.sync, h.deepseek, h.llm);
      docs.ensureVendorTailwind();
    }
  }, 160);
}

boot().catch((err) => {
  const root = document.getElementById('view-inbox');
  if (root) root.innerHTML = `<div class="empty-box">初始化失败：${err?.message || err}</div>`;
});
