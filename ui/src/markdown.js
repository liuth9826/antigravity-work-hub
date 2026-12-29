// Markdown renderer with heading anchors (TOC), alerts, tables, task lists, and copy buttons on ALL code blocks.

export function esc(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function renderMarkdownWithToc(md) {
  const lines = String(md || '').replace(/\r\n/g, '\n').split('\n');
  const out = [];
  const headings = [];
  let headingIdx = 0;
  let inCode = false;
  let codeLang = '';
  let codeBuf = [];
  let inUl = false;
  let inOl = false;
  let inTable = false;
  let tableHeaderDone = false;
  let bqBuf = [];

  const ALERT_LABELS = {
    NOTE: '说明 (NOTE)',
    TIP: '提示 (TIP)',
    IMPORTANT: '重要 (IMPORTANT)',
    WARNING: '注意 (WARNING)',
    CAUTION: '警示 (CAUTION)',
  };

  const closeLists = () => {
    if (inUl) { out.push('</ul>'); inUl = false; }
    if (inOl) { out.push('</ol>'); inOl = false; }
  };
  const closeTable = () => {
    if (inTable) { out.push('</tbody></table></div>'); inTable = false; tableHeaderDone = false; }
  };
  const renderCodeBlock = (lang, linesBuf) => {
    const joined = linesBuf.join('\n');
    const label = lang.toLowerCase() === 'mermaid' ? 'Mermaid 图表源码' : (lang || 'code');
    return `<div class="md-code-block"><div class="md-code-head"><span>${esc(label)}</span><button type="button" class="md-code-copy">复制</button></div><pre><code class="lang-${esc(lang)}">${esc(joined)}</code></pre></div>`;
  };
  const inlineFmt = (s) => {
    const codes = [];
    let t = esc(s).replace(/`([^`]+)`/g, (_, inner) => {
      const idx = codes.length;
      codes.push(`<code>${inner}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });
    t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    t = t.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    t = t.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    t = t.replace(/\*([^*]+)\*/g, '<em>$1</em>');
    return t.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codes[Number(idx)] || '');
  };
  const plainText = (s) => String(s || '').replace(/`([^`]+)`/g, '$1').replace(/\*\*([^*]+)\*\*/g, '$1').replace(/\[([^\]]+)\]\([^)]+\)/g, '$1').trim();

  const closeBlockquote = () => {
    if (!bqBuf.length) return;
    const first = bqBuf[0];
    const alertMatch = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i.exec(first);
    if (alertMatch) {
      const kind = alertMatch[1].toUpperCase();
      const bodyLines = [];
      if (alertMatch[2]) bodyLines.push(alertMatch[2]);
      bodyLines.push(...bqBuf.slice(1));
      const bodyHtml = bodyLines
        .filter((l) => l.trim().length > 0)
        .map((l) => `<p>${inlineFmt(l)}</p>`)
        .join('');
      out.push(
        `<div class="md-alert md-alert-${kind.toLowerCase()}"><div class="md-alert-title">${ALERT_LABELS[kind] || kind}</div><div class="md-alert-body">${bodyHtml}</div></div>`
      );
    } else {
      const bodyHtml = bqBuf
        .filter((l) => l.trim().length > 0)
        .map((l) => `<p>${inlineFmt(l)}</p>`)
        .join('');
      out.push(`<blockquote>${bodyHtml}</blockquote>`);
    }
    bqBuf = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim().startsWith('```')) {
      if (!inCode) {
        closeBlockquote();
        closeLists();
        closeTable();
        inCode = true;
        codeLang = line.trim().slice(3).trim();
        codeBuf = [];
      } else {
        out.push(renderCodeBlock(codeLang, codeBuf));
        inCode = false;
        codeLang = '';
        codeBuf = [];
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(line);
      continue;
    }
    const trimmed = line.trim();
    if (!trimmed) {
      closeBlockquote();
      closeLists();
      closeTable();
      continue;
    }
    if (trimmed.startsWith('>')) {
      closeLists();
      closeTable();
      bqBuf.push(trimmed.replace(/^>\s?/, ''));
      continue;
    } else {
      closeBlockquote();
    }
    if (/^---+$/.test(trimmed) || /^\*\*\*+$/.test(trimmed)) {
      closeLists();
      closeTable();
      out.push('<hr>');
      continue;
    }
    if (trimmed.startsWith('|') && trimmed.endsWith('|') && trimmed.includes('|')) {
      closeLists();
      const cells = trimmed.slice(1, -1).split('|').map((c) => c.trim());
      if (cells.every((c) => /^:?-+:?$/.test(c))) continue;
      if (!inTable) {
        out.push('<div class="md-table-wrap"><table><thead><tr>');
        out.push(cells.map((c) => `<th>${inlineFmt(c)}</th>`).join(''));
        out.push('</tr></thead><tbody>');
        inTable = true;
        tableHeaderDone = true;
      } else if (tableHeaderDone) {
        out.push('<tr>' + cells.map((c) => `<td>${inlineFmt(c)}</td>`).join('') + '</tr>');
      }
      continue;
    } else {
      closeTable();
    }

    const hm = /^(#{1,6})\s+(.*)$/.exec(trimmed);
    if (hm) {
      closeLists();
      const lvl = hm[1].length;
      const anchor = `md-h-${headingIdx++}`;
      if (lvl <= 3) {
        headings.push({ id: anchor, level: lvl, text: plainText(hm[2]) });
      }
      out.push(`<h${lvl} id="${anchor}">${inlineFmt(hm[2])}</h${lvl}>`);
      continue;
    }
    const ulm = /^[-*+]\s+(.*)$/.exec(trimmed);
    if (ulm) {
      if (inOl) { out.push('</ol>'); inOl = false; }
      if (!inUl) { out.push('<ul>'); inUl = true; }
      const itemText = ulm[1];
      if (/^\[[ xX]\]\s+/.test(itemText)) {
        const checked = /^\[[xX]\]/.test(itemText);
        out.push(`<li class="md-task"><span class="md-check ${checked ? 'done' : ''}">${checked ? '✓' : ''}</span>${inlineFmt(itemText.replace(/^\[[ xX]\]\s+/, ''))}</li>`);
      } else {
        out.push(`<li>${inlineFmt(itemText)}</li>`);
      }
      continue;
    }
    const olm = /^\d+\.\s+(.*)$/.exec(trimmed);
    if (olm) {
      if (inUl) { out.push('</ul>'); inUl = false; }
      if (!inOl) { out.push('<ol>'); inOl = true; }
      out.push(`<li>${inlineFmt(olm[1])}</li>`);
      continue;
    }
    closeLists();
    out.push(`<p>${inlineFmt(trimmed)}</p>`);
  }
  closeBlockquote();
  closeLists();
  closeTable();
  if (inCode) {
    out.push(renderCodeBlock(codeLang, codeBuf));
  }
  return { html: out.join('\n'), headings };
}

export function renderMarkdown(md) {
  return renderMarkdownWithToc(md).html;
}
