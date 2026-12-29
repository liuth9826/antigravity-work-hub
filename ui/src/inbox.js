import { esc } from './markdown.js';

const BUCKET_META = {
  needs_you: { label: '待我处理', icon: '◆', badgeCls: 'badge-err', desc: '拍板 / 确认 / 出错' },
  in_progress: { label: '进行中', icon: '●', badgeCls: 'badge-info', desc: '运行中或步骤未完' },
  review: { label: '待验收', icon: '◎', badgeCls: 'badge-warn', desc: '已产出待核对' },
  archivable: { label: '可归档', icon: '○', badgeCls: '', desc: '已读静默 / 完结' },
};
const BUCKET_ORDER = ['needs_you', 'in_progress', 'review', 'archivable'];

export function createInboxController(ctx) {
  const s = {
    data: null,
    bucketFilter: 'all',
    projectFilter: 'all',
    query: '',
    layout: 'board', // 'board' | 'list'
    showRawTitles: false,
    showArchived: false,
    selectedIds: new Set(),
    drawerId: null,
  };

  const $ = (id) => document.getElementById(id);

  function getTasks() {
    return s.data?.tasks || [];
  }

  function filteredTasks() {
    const q = s.query.trim().toLowerCase();
    return getTasks().filter((t) => {
      if (s.showArchived ? !t.archived : t.archived) return false;
      if (s.projectFilter !== 'all' && t.projectName !== s.projectFilter) return false;
      if (!s.showArchived && s.bucketFilter !== 'all' && t.bucket !== s.bucketFilter) return false;
      if (q) {
        const hay = `${t.fullTitle} ${t.coreTitle} ${t.rawTitle} ${t.reasonText} ${t.aiSummary || ''} ${t.aiNextAction || ''} ${t.lastAssistantSnippet} ${t.lastUserInput} ${t.projectName} ${t.shortId}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function update(data) {
    if (!data) return;
    s.data = data;
    const needs = data.counts?.needs_you ?? 0;
    const badge = $('nav-needs-badge');
    if (badge) badge.textContent = String(needs);
    ctx.updateStatusPills(data.sync, data.deepseek);
    render();
    if (s.drawerId) {
      const still = getTasks().find((x) => x.conversationId === s.drawerId);
      if (still) renderDrawer(still);
      else closeDrawer();
    }
  }

  async function refresh(includeArchived = s.showArchived) {
    const res = await ctx.callTool('app_list_tasks', { include_archived: includeArchived, refresh: true });
    if (res) update(res);
  }

  async function runAction(cid, action, extra = {}) {
    const res = await ctx.callTool('app_update_task', { conversation_id: cid, action, ...extra });
    if (!res?.ok) {
      ctx.toast(res?.error || '操作失败', 'error');
      return;
    }
    if (res.inbox) update(res.inbox);
    const sr = res.syncResult || {};
    if (action === 'archive') ctx.toast(sr.synced ? '已归档并同步原生侧栏' : '已归档（已入待同步队列）', 'ok');
    else if (action === 'set_title') ctx.toast(sr.synced ? '已锁定核心名并写回原生侧栏' : '已锁定核心名（已入待同步队列）', 'ok');
    else if (action === 'toggle_pin' || action === 'pin') ctx.toast(sr.synced ? '已同步置顶到原生侧栏' : '已更新置顶（已入待同步队列）', 'ok');
    else if (action === 'ack') ctx.toast('已标记验收并移至可归档', 'ok');
    else ctx.toast('已更新', 'ok');
  }

  async function runBatch(ids, action) {
    if (!ids.length) return;
    const res = await ctx.callTool('app_batch_tasks', { conversation_ids: ids, action });
    if (!res?.ok) {
      ctx.toast(res?.error || '批量操作失败', 'error');
      return;
    }
    s.selectedIds.clear();
    if (res.inbox) update(res.inbox);
    const suffix = res.queued > 0 ? `（其中 ${res.queued} 条待同步原生侧栏）` : '（已同步原生侧栏）';
    ctx.toast(`已处理 ${res.count} 条${suffix}`, 'ok');
  }

  function renderCard(t) {
    const meta = BUCKET_META[t.bucket] || BUCKET_META.review;
    const checked = s.selectedIds.has(t.conversationId);
    const titleText = s.showRawTitles ? t.rawTitle : t.fullTitle;
    const showOrig = !s.showRawTitles && t.rawTitle && t.rawTitle !== t.coreTitle;
    const pct = t.stepsTotal > 0 ? Math.round((t.stepsDone / t.stepsTotal) * 100) : null;
    const snippet = t.lastErrorText ? t.lastErrorText : (t.aiSummary ? `✨ ${t.aiSummary}` : (t.lastAssistantSnippet || t.lastUserInput || t.reasonText));
    const docChips = (t.linkedDocs || []).slice(0, 2).map((d) =>
      `<button type="button" class="doc-chip" data-open-doc="${esc(d.key)}" title="${esc(d.title)}">📄 ${esc(d.filename || d.title)}</button>`
    ).join('');

    return `
      <article class="task-card ${checked ? 'selected' : ''}" data-card-id="${esc(t.conversationId)}">
        <div class="task-top">
          <div class="task-top-left">
            <input type="checkbox" data-check-id="${esc(t.conversationId)}" ${checked ? 'checked' : ''} style="cursor:pointer;" />
            <span class="badge ${meta.badgeCls}">${esc(t.reasonText || meta.label)}</span>
            ${t.pinned ? '<span class="badge badge-pin">置顶</span>' : ''}
            ${t.coreTitleLocked ? '<span title="核心任务名已锁定">🔒</span>' : ''}
            ${t.subagentRunningCount > 0 ? `<span class="badge badge-info">子任务 ${t.subagentRunningCount}</span>` : ''}
          </div>
          <span class="muted" style="font-size:11px;white-space:nowrap;">${esc(t.timeLabel)}</span>
        </div>
        <div>
          <div class="task-title">${esc(titleText)}</div>
          ${showOrig ? `<div class="task-sub" title="${esc(t.rawTitle)}">原：${esc(t.rawTitle)}</div>` : ''}
        </div>
        ${pct !== null ? `
          <div>
            <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-bottom:3px;">
              <span>步骤进度</span><span>${t.stepsDone}/${t.stepsTotal} (${pct}%)</span>
            </div>
            <div class="progress-bar"><div class="progress-fill ${pct === 100 ? 'done' : ''}" style="width:${pct}%"></div></div>
          </div>
        ` : ''}
        ${snippet ? `<p class="task-snippet">${esc(snippet)}</p>` : ''}
        <div class="task-foot">
          <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;min-width:0;">
            <span class="badge">${esc(t.projectName)}</span>
            ${docChips}
          </div>
          <span class="muted mono" style="font-size:11px;">${esc(t.shortId)}</span>
        </div>
      </article>
    `;
  }

  function renderList(items) {
    if (!items.length) return '<div class="empty-box">当前筛选条件下没有匹配的对话。</div>';
    return `
      <div class="list-wrap"><div class="list-scroll">
        <table class="task-table">
          <thead><tr>
            <th style="width:30px;">选</th><th>状态</th><th>标题（${s.showRawTitles ? '原生原标题' : '两段式规范名'}）</th>
            <th>进度</th><th>最后卡点 / 回复摘要</th><th>项目 / 文档</th><th style="text-align:right;">操作</th>
          </tr></thead>
          <tbody>
            ${items.map((t) => {
              const meta = BUCKET_META[t.bucket] || BUCKET_META.review;
              const checked = s.selectedIds.has(t.conversationId);
              const titleText = s.showRawTitles ? t.rawTitle : t.fullTitle;
              const snippet = t.lastErrorText ? t.lastErrorText : (t.aiSummary ? `✨ ${t.aiSummary}` : (t.lastAssistantSnippet || t.lastUserInput || ''));
              return `<tr data-card-id="${esc(t.conversationId)}">
                <td><input type="checkbox" data-check-id="${esc(t.conversationId)}" ${checked ? 'checked' : ''} /></td>
                <td style="white-space:nowrap;"><span class="badge ${meta.badgeCls}">${meta.icon} ${meta.label}</span></td>
                <td style="max-width:250px;"><div style="font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${t.pinned ? '📌 ' : ''}${t.coreTitleLocked ? '🔒 ' : ''}${esc(titleText)}</div></td>
                <td style="white-space:nowrap;font-variant-numeric:tabular-nums;" class="muted">${t.stepsTotal > 0 ? `${t.stepsDone}/${t.stepsTotal}` : esc(t.timeLabel)}</td>
                <td style="max-width:260px;"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" class="muted">${esc(snippet)}</div></td>
                <td><span class="badge">${esc(t.projectName)}</span> ${(t.linkedDocs || []).slice(0, 1).map((d) => `<button type="button" class="doc-chip" data-open-doc="${esc(d.key)}">📄 ${esc(d.filename || d.key)}</button>`).join('')}</td>
                <td style="text-align:right;white-space:nowrap;">
                  ${t.archived
                    ? `<button type="button" class="btn" data-quick-action="unarchive" data-cid="${esc(t.conversationId)}">恢复</button>`
                    : `<button type="button" class="btn" data-quick-action="toggle_pin" data-cid="${esc(t.conversationId)}">${t.pinned ? '取消置顶' : '置顶'}</button> <button type="button" class="btn" data-quick-action="archive" data-cid="${esc(t.conversationId)}">归档</button>`}
                </td>
              </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div></div>
    `;
  }

  function render() {
    const root = $('view-inbox');
    if (!root) return;
    if (!s.data) {
      root.innerHTML = '<div class="empty-box">正在加载活跃对话与状态…</div>';
      return;
    }
    const counts = s.data.counts || {};
    const projects = s.data.projects || [];
    const items = filteredTasks();
    const archivableIds = getTasks().filter((t) => !t.archived && t.bucket === 'archivable').map((t) => t.conversationId);

    const kpiHtml = BUCKET_ORDER.map((bk) => {
      const m = BUCKET_META[bk];
      const act = !s.showArchived && s.bucketFilter === bk;
      return `<button type="button" class="kpi-card ${act ? 'active' : ''}" data-kpi="${bk}">
        <div class="kpi-label"><span>${m.icon} ${m.label}</span>${act ? '<span class="badge badge-info">已筛</span>' : ''}</div>
        <div class="kpi-value">${counts[bk] ?? 0}</div>
        <div class="kpi-sub">${m.desc}</div>
      </button>`;
    }).join('');

    const projectHtml = [
      `<button type="button" class="filter-pill ${s.projectFilter === 'all' ? 'active' : ''}" data-proj="all">全部项目 ${counts.total_active ?? 0}</button>`,
      ...projects.map((p) => `<button type="button" class="filter-pill ${s.projectFilter === p.name ? 'active' : ''}" data-proj="${esc(p.name)}">${esc(p.name)} ${p.count}</button>`),
    ].join('');

    const batchHtml = s.selectedIds.size > 0
      ? `<div class="batch-bar">
          <span style="font-weight:500;">已选 ${s.selectedIds.size} 条对话</span>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn" id="btn-batch-pin">批量置顶</button>
            <button type="button" class="btn" id="btn-batch-retitle">DeepSeek 优化标题</button>
            <button type="button" class="btn btn-primary" id="btn-batch-archive">批量归档</button>
            <button type="button" class="btn" id="btn-batch-clear">取消</button>
          </div>
        </div>`
      : '';

    let contentHtml = '';
    if (s.showArchived || s.layout === 'list') {
      contentHtml = renderList(items);
    } else {
      const cols = s.bucketFilter === 'all' ? BUCKET_ORDER : [s.bucketFilter];
      contentHtml = `<div class="board-grid ${cols.length === 1 ? 'single' : ''}">
        ${cols.map((bk) => {
          const m = BUCKET_META[bk];
          const colItems = items.filter((t) => t.bucket === bk);
          return `<div class="board-col">
            <div class="board-col-head"><span>${m.icon} ${m.label}</span><span class="badge ${m.badgeCls}">${colItems.length}</span></div>
            ${colItems.length ? colItems.slice(0, 60).map(renderCard).join('') : '<div class="empty-box">暂无任务</div>'}
          </div>`;
        }).join('')}
      </div>`;
    }

    root.innerHTML = `
      <div class="kpi-grid">${kpiHtml}</div>
      <div class="inbox-controls">
        <div class="ctrl-row">
          <div class="pill-strip">${projectHtml}</div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <input id="inbox-search" class="search-box" type="search" value="${esc(s.query)}" placeholder="搜索任务、原标题、卡点..." style="width:210px;" />
            <div class="seg-toggle">
              <button type="button" class="seg-btn ${s.layout === 'board' ? 'active' : ''}" id="btn-lay-board">看板 4 栏</button>
              <button type="button" class="seg-btn ${s.layout === 'list' ? 'active' : ''}" id="btn-lay-list">紧凑列表</button>
            </div>
            <button type="button" class="btn" id="btn-refresh-inbox" title="刷新会话">↻</button>
          </div>
        </div>
        <div class="ctrl-row sep">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn" id="btn-toggle-raw">${s.showRawTitles ? '切回规范标题' : '对比原生原标题'}</button>
            <button type="button" class="btn" id="btn-open-retitle-modal">✨ DeepSeek 批量优化标题</button>
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <button type="button" class="btn" id="btn-toggle-archived">${s.showArchived ? '← 返回活跃收件箱' : `已归档 (${counts.archived ?? 0})`}</button>
            <button type="button" class="btn" id="btn-archive-all-stale" ${archivableIds.length === 0 || s.showArchived ? 'disabled' : ''}>一键归档“可归档”项 (${archivableIds.length})</button>
          </div>
        </div>
        ${batchHtml}
      </div>
      ${contentHtml}
    `;

    // Wire events
    root.querySelectorAll('[data-kpi]').forEach((el) => {
      el.addEventListener('click', () => {
        s.showArchived = false;
        const bk = el.dataset.kpi;
        s.bucketFilter = s.bucketFilter === bk ? 'all' : bk;
        render();
      });
    });
    root.querySelectorAll('[data-proj]').forEach((el) => {
      el.addEventListener('click', () => {
        s.projectFilter = el.dataset.proj;
        render();
      });
    });
    $('inbox-search')?.addEventListener('input', (e) => {
      s.query = e.target.value || '';
      const pos = e.target.selectionStart;
      render();
      const inp = $('inbox-search');
      if (inp) { inp.focus(); try { inp.setSelectionRange(pos, pos); } catch (_) {} }
    });
    $('btn-lay-board')?.addEventListener('click', () => { s.layout = 'board'; render(); });
    $('btn-lay-list')?.addEventListener('click', () => { s.layout = 'list'; render(); });
    $('btn-toggle-raw')?.addEventListener('click', () => { s.showRawTitles = !s.showRawTitles; render(); });
    $('btn-refresh-inbox')?.addEventListener('click', async () => { await refresh(); ctx.toast('已刷新任务收件箱'); });
    $('btn-toggle-archived')?.addEventListener('click', async () => {
      s.showArchived = !s.showArchived;
      s.selectedIds.clear();
      await refresh(s.showArchived);
    });
    $('btn-archive-all-stale')?.addEventListener('click', () => runBatch(archivableIds, 'archive'));
    $('btn-open-retitle-modal')?.addEventListener('click', () => {
      const cands = filteredTasks().filter((t) => !t.coreTitleLocked && t.coreTitleSource !== 'deepseek').slice(0, 20);
      ctx.openRetitleModal(cands.map((x) => x.conversationId), cands.length);
    });
    $('btn-batch-pin')?.addEventListener('click', () => runBatch(Array.from(s.selectedIds), 'pin'));
    $('btn-batch-archive')?.addEventListener('click', () => runBatch(Array.from(s.selectedIds), 'archive'));
    $('btn-batch-clear')?.addEventListener('click', () => { s.selectedIds.clear(); render(); });
    $('btn-batch-retitle')?.addEventListener('click', () => {
      const ids = Array.from(s.selectedIds);
      ctx.openRetitleModal(ids, ids.length);
    });

    root.querySelectorAll('[data-check-id]').forEach((cb) => {
      cb.addEventListener('click', (e) => {
        e.stopPropagation();
        const id = cb.dataset.checkId;
        if (cb.checked) s.selectedIds.add(id);
        else s.selectedIds.delete(id);
        render();
      });
    });
    root.querySelectorAll('[data-open-doc]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        ctx.openDocByKey(btn.dataset.openDoc);
      });
    });
    root.querySelectorAll('[data-quick-action]').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        runAction(btn.dataset.cid, btn.dataset.quickAction);
      });
    });
    root.querySelectorAll('[data-card-id]').forEach((el) => {
      el.addEventListener('click', () => openDrawer(el.dataset.cardId));
    });
  }

  function openDrawer(cid) {
    const task = getTasks().find((t) => t.conversationId === cid);
    if (!task) return;
    s.drawerId = cid;
    renderDrawer(task);
    $('drawer-overlay').classList.remove('hidden');
  }

  function closeDrawer() {
    s.drawerId = null;
    $('drawer-overlay').classList.add('hidden');
  }

  function renderDrawer(t) {
    const meta = BUCKET_META[t.bucket] || BUCKET_META.review;
    const b = $('drawer-bucket-badge');
    b.className = `badge ${meta.badgeCls}`;
    b.textContent = `${meta.icon} ${meta.label}`;
    $('drawer-id-label').textContent = `${t.projectName} · ${t.shortId}`;

    const stepsHtml = (t.steps || []).length
      ? `<div>
          <div class="field-label" style="margin-bottom:6px;">执行步骤（update_steps · ${t.stepsDone}/${t.stepsTotal}）</div>
          <div style="display:flex;flex-direction:column;gap:4px;">
            ${t.steps.map((st) => `<div class="step-row ${st.done ? 'done' : ''}"><span>${st.done ? '✓' : '○'}</span><span>${esc(st.text)}</span></div>`).join('')}
          </div>
        </div>`
      : '';

    const docsHtml = (t.linkedDocs || []).length
      ? `<div style="display:flex;flex-direction:column;gap:5px;">
          ${t.linkedDocs.map((d) => `<button type="button" class="btn" style="text-align:left;display:flex;justify-content:space-between;align-items:center;" data-drawer-doc="${esc(d.key)}">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">📄 ${esc(d.title || d.filename)}</span><span class="badge badge-info">打开 →</span>
          </button>`).join('')}
        </div>`
      : '<div class="muted" style="font-size:12px;">当前会话暂无关联 Roadmap / 报告</div>';

    $('drawer-body').innerHTML = `
      <div style="display:flex;flex-direction:column;gap:6px;">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
          <span class="field-label">核心任务名（前缀 ${esc(t.prefix || '无')} 自动持续更新）</span>
          <button type="button" class="badge ${t.coreTitleLocked ? 'badge-ok' : ''}" id="dr-toggle-lock" style="cursor:pointer;">
            ${t.coreTitleLocked ? '🔒 已锁核心名' : '🔓 未锁定'}
          </button>
        </div>
        <div style="display:flex;gap:6px;">
          <input id="dr-title-input" class="search-box" type="text" value="${esc(t.coreTitle)}" style="flex:1;" />
          <button type="button" class="btn btn-primary" id="dr-save-title">保存并锁定</button>
          <button type="button" class="btn" id="dr-regen-title" title="用 AI 重新生成标题与摘要">✨</button>
        </div>
        <div class="muted" style="font-size:11px;">原标题：${esc(t.rawTitle)} · 来源：${esc(t.coreTitleSource)}</div>
      </div>

      <div style="display:flex;flex-direction:column;gap:6px;">
        <span class="field-label">手动切换分诊栏（下次新提问自动恢复动态）</span>
        <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:5px;">
          ${BUCKET_ORDER.map((bk) => {
            const m = BUCKET_META[bk];
            return `<button type="button" class="btn ${t.bucket === bk ? 'btn-primary' : ''}" data-dr-bucket="${bk}">${m.icon} ${m.label}</button>`;
          }).join('')}
        </div>
      </div>

      ${(t.aiSummary || t.aiNextAction) ? `
      <div style="display:flex;flex-direction:column;gap:5px;">
        <span class="field-label">✨ AI 任务摘要与建议</span>
        <div style="padding:10px 12px;border-radius:9px;background:var(--accent-soft);border:1px solid color-mix(in srgb, var(--accent) 28%, transparent);font-size:12px;line-height:1.55;">
          ${t.aiSummary ? `<div style="margin-bottom:${t.aiNextAction ? '4px' : '0'};">${esc(t.aiSummary)}</div>` : ''}
          ${t.aiNextAction ? `<div class="muted">下一步：${esc(t.aiNextAction)}</div>` : ''}
        </div>
      </div>
      ` : ''}

      <div style="display:flex;flex-direction:column;gap:5px;">
        <span class="field-label">状态依据 &amp; 末尾卡点</span>
        <div style="padding:10px 12px;border-radius:9px;background:var(--subtle);border:1px solid var(--border);font-size:12px;line-height:1.55;">
          <div style="font-weight:600;margin-bottom:4px;">${esc(t.reasonText)} · ${esc(t.timeLabel)}</div>
          ${t.lastErrorText ? `<div style="color:var(--err);margin-bottom:4px;">报错：${esc(t.lastErrorText)}</div>` : ''}
          <div>${esc(t.lastAssistantSnippet || t.lastUserInput || '暂无更多摘要')}</div>
        </div>
      </div>

      ${stepsHtml}

      <div style="display:flex;flex-direction:column;gap:5px;">
        <span class="field-label">关联文档（点击直达高速预览）</span>
        ${docsHtml}
      </div>
    `;

    $('drawer-foot').innerHTML = `
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        <button type="button" class="btn" id="dr-pin">${t.pinned ? '取消置顶' : '📌 置顶定位'}</button>
        <button type="button" class="btn" id="dr-copy">📋 复制标题 (⌘K)</button>
        ${!t.archived ? `<button type="button" class="btn" id="dr-ack">✓ 标记验收</button>` : ''}
      </div>
      ${t.archived
        ? `<button type="button" class="btn btn-primary" id="dr-unarchive">恢复</button>`
        : `<button type="button" class="btn btn-danger" id="dr-archive">📦 归档</button>`}
    `;

    $('dr-save-title').addEventListener('click', () => {
      const val = ($('dr-title-input').value || '').trim();
      if (val) runAction(t.conversationId, 'set_title', { core_title: val });
    });
    $('dr-toggle-lock').addEventListener('click', () => runAction(t.conversationId, 'toggle_lock'));
    $('dr-regen-title').addEventListener('click', async () => {
      ctx.toast('正在用 AI 生成标题与摘要…');
      const res = await ctx.callTool('app_regen_title', { conversation_id: t.conversationId });
      if (res?.inbox) update(res.inbox);
      const r = res?.result || {};
      ctx.toast(r.ok ? `已生成：${r.core_title}` : `已降级为规则标题（${r.error || '无 Key'}）`, r.ok ? 'ok' : 'warn');
    });
    $('drawer-body').querySelectorAll('[data-dr-bucket]').forEach((btn) => {
      btn.addEventListener('click', () => runAction(t.conversationId, 'set_bucket', { bucket: btn.dataset.drBucket }));
    });
    $('drawer-body').querySelectorAll('[data-drawer-doc]').forEach((btn) => {
      btn.addEventListener('click', () => {
        closeDrawer();
        ctx.openDocByKey(btn.dataset.drawerDoc);
      });
    });
    $('dr-pin').addEventListener('click', () => runAction(t.conversationId, 'toggle_pin'));
    $('dr-copy').addEventListener('click', () => ctx.copyText(t.coreTitle, '已复制核心名，按 Cmd+K 粘贴定位'));
    $('dr-ack')?.addEventListener('click', () => runAction(t.conversationId, 'ack'));
    $('dr-archive')?.addEventListener('click', () => { runAction(t.conversationId, 'archive'); closeDrawer(); });
    $('dr-unarchive')?.addEventListener('click', () => runAction(t.conversationId, 'unarchive'));
  }

  return { update, refresh, render, closeDrawer, isDrawerOpen: () => Boolean(s.drawerId) };
}
