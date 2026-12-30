#!/usr/bin/env python3
"""Loopback Sidecar HTTP server and zero-dependency Web UI for Memory Vault.

Follows Antigravity Sidecar guidelines:
- Binds strictly to 127.0.0.1 on ANTIGRAVITY_SIDECAR_WEB_PORT (fallback SIDECAR_PORT / PORT / 0).
- Serves Antigravity's sidecar_sdk/preload.js at /preload.js.
- Enforces timing-safe ANTIGRAVITY_SIDECAR_UI_TOKEN auth on /api/* when configured.
- Zero external dependencies; DOM UI uses createElement/textContent only (no innerHTML/eval).
"""

from __future__ import annotations

import hmac
import json
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))

from lib.store import MemoryStore, VALID_CATEGORIES  # noqa: E402

VERSION = os.environ.get("MEMORY_VAULT_VERSION", "1.3.1")
MAX_BODY_BYTES = 256 * 1024
ALLOWED_HOSTNAMES = {"127.0.0.1", "localhost", "[::1]"}


def _find_preload_js() -> str:
    candidates = []
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_data:
        candidates.append(Path(app_data) / "lib" / "node_modules" / "sidecar_sdk" / "preload.js")
    candidates.append(Path.home() / ".gemini" / "antigravity" / "lib" / "node_modules" / "sidecar_sdk" / "preload.js")
    for p in candidates:
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
    return ""


def _render_html(token: str) -> str:
    token_json = json.dumps(token or "")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Memory Vault</title>
  <script src="/preload.js"></script>
  <style>
    :root {{
      --mv-bg: var(--vscode-editor-background, var(--agy-bg, #0f172a));
      --mv-surface: var(--vscode-sideBar-background, var(--agy-surface, #162033));
      --mv-hover: var(--vscode-list-hoverBackground, rgba(148, 163, 184, 0.08));
      --mv-border: var(--vscode-panel-border, var(--agy-border, rgba(148, 163, 184, 0.18)));
      --mv-fg: var(--vscode-foreground, var(--agy-fg, #e2e8f0));
      --mv-muted: var(--vscode-descriptionForeground, var(--agy-muted, #94a3b8));
      --mv-accent: var(--vscode-button-background, var(--agy-accent, #38bdf8));
      --mv-accent-fg: var(--vscode-button-foreground, #0f172a);
      --mv-pref: #34d399;
      --mv-pitfall: #fb923c;
      --mv-decision: #38bdf8;
      --mv-context: #a78bfa;
      --mv-danger: #f87171;
      --mv-warn: #fbbf24;
    }}
    * {{ box-sizing: border-box; }}
    [hidden] {{ display: none !important; }}
    html, body {{ height: 100%; margin: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 12.5px;
      background: var(--mv-bg);
      color: var(--mv-fg);
      line-height: 1.45;
      overflow: hidden;
    }}
    .mv-panel-shell {{ display: flex; flex-direction: column; height: 100vh; }}
    .mv-panel-topbar {{
      display: flex; align-items: center; gap: 6px; padding: 8px 10px;
      border-bottom: 1px solid var(--mv-border); flex-shrink: 0;
    }}
    .mv-panel-select {{
      flex: 1; min-width: 0; background: var(--mv-surface); color: var(--mv-fg);
      border: 1px solid var(--mv-border); border-radius: 6px;
      padding: 4px 6px; font-size: 12px; font-weight: 500; font-family: inherit;
    }}
    .mv-panel-iconbtn {{
      height: 26px; min-width: 26px; padding: 0 7px;
      display: inline-flex; align-items: center; justify-content: center;
      background: transparent; color: var(--mv-fg); border: 1px solid var(--mv-border);
      border-radius: 6px; cursor: pointer; font-size: 12px; flex-shrink: 0;
    }}
    .mv-panel-iconbtn:hover {{ background: var(--mv-hover); }}
    .mv-panel-iconbtn[data-active="true"] {{
      background: var(--mv-accent); color: var(--mv-accent-fg); border-color: transparent; font-weight: 600;
    }}
    .mv-panel-filterbar {{
      display: flex; flex-direction: column; gap: 6px; padding: 6px 10px;
      border-bottom: 1px solid var(--mv-border); flex-shrink: 0;
    }}
    .mv-panel-search {{
      width: 100%; background: var(--mv-surface); color: var(--mv-fg);
      border: 1px solid var(--mv-border); border-radius: 6px; padding: 5px 8px;
      font-size: 12px; font-family: inherit; outline: none;
    }}
    .mv-panel-search:focus {{ border-color: var(--mv-accent); }}
    .mv-panel-chips {{ display: flex; gap: 4px; flex-wrap: wrap; }}
    .mv-panel-chip {{
      background: transparent; color: var(--mv-muted); border: 1px solid transparent;
      border-radius: 5px; padding: 2px 7px; font-size: 11px; cursor: pointer;
    }}
    .mv-panel-chip:hover {{ color: var(--mv-fg); background: var(--mv-hover); }}
    .mv-panel-chip[data-active="true"] {{
      color: var(--mv-fg); background: var(--mv-surface); border-color: var(--mv-border); font-weight: 600;
    }}
    .mv-panel-body {{ flex: 1; overflow-y: auto; }}
    .mv-panel-composer {{
      padding: 10px; border-bottom: 1px solid var(--mv-border); background: var(--mv-surface);
      display: flex; flex-direction: column; gap: 6px;
    }}
    .mv-panel-formrow {{ display: flex; gap: 6px; }}
    .mv-panel-input, .mv-panel-textarea {{
      width: 100%; background: var(--mv-bg); color: var(--mv-fg);
      border: 1px solid var(--mv-border); border-radius: 6px;
      padding: 5px 8px; font-size: 12px; font-family: inherit; outline: none;
    }}
    .mv-panel-textarea {{ min-height: 74px; resize: vertical; }}
    .mv-panel-row {{ border-bottom: 1px solid var(--mv-border); }}
    .mv-panel-rowhead {{
      display: flex; align-items: center; gap: 7px; width: 100%; text-align: left;
      background: transparent; color: var(--mv-fg); border: 0; padding: 8px 10px;
      cursor: pointer; font-family: inherit; font-size: 12.5px;
    }}
    .mv-panel-rowhead:hover {{ background: var(--mv-hover); }}
    .mv-panel-dot {{ width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }}
    .mv-panel-dot[data-cat="preference"] {{ background: var(--mv-pref); }}
    .mv-panel-dot[data-cat="pitfall"] {{ background: var(--mv-pitfall); }}
    .mv-panel-dot[data-cat="decision"] {{ background: var(--mv-decision); }}
    .mv-panel-dot[data-cat="context"] {{ background: var(--mv-context); }}
    .mv-panel-rowtext {{
      flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
      font-weight: 500;
    }}
    .mv-panel-badge {{
      font-size: 10.5px; color: var(--mv-muted); border: 1px solid var(--mv-border);
      border-radius: 4px; padding: 0 5px; flex-shrink: 0;
    }}
    .mv-panel-badge-auto {{ color: var(--mv-warn); border-color: rgba(251, 191, 36, 0.45); }}
    .mv-panel-detail {{ padding: 0 10px 10px 24px; }}
    .mv-panel-meta {{ font-size: 11px; color: var(--mv-muted); margin-bottom: 6px; word-break: break-all; }}
    .mv-panel-pre {{
      margin: 0 0 8px; padding: 8px; border-radius: 6px;
      background: var(--mv-surface); border: 1px solid var(--mv-border);
      white-space: pre-wrap; word-break: break-word;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    }}
    .mv-panel-actions {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
    .mv-panel-btn {{
      background: transparent; color: var(--mv-muted); border: 1px solid var(--mv-border);
      border-radius: 5px; padding: 2px 8px; font-size: 11px; cursor: pointer;
    }}
    .mv-panel-btn:hover {{ color: var(--mv-fg); background: var(--mv-hover); }}
    .mv-panel-btn-primary {{
      background: var(--mv-accent); color: var(--mv-accent-fg); border-color: transparent; font-weight: 600;
    }}
    .mv-panel-btn-warn {{ color: var(--mv-warn); border-color: rgba(251, 191, 36, 0.45); }}
    .mv-panel-btn-danger {{ color: var(--mv-danger); border-color: rgba(248, 113, 113, 0.4); }}
    .mv-panel-empty {{ padding: 28px 16px; text-align: center; color: var(--mv-muted); font-size: 12px; }}
    .mv-panel-err {{ padding: 6px 10px; color: var(--mv-danger); font-size: 11.5px; border-bottom: 1px solid var(--mv-border); }}
    .mv-panel-footer {{
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 6px 10px; border-top: 1px solid var(--mv-border);
      font-size: 11px; color: var(--mv-muted); flex-shrink: 0;
    }}
  </style>
</head>
<body>
  <div class="mv-panel-shell" data-agy-ext-root="memory-vault">
    <header class="mv-panel-topbar">
      <select id="mv-scope-select" class="mv-panel-select" aria-label="选择作用域"></select>
      <button id="mv-add-btn" class="mv-panel-iconbtn" type="button" title="新建记忆">+</button>
      <button id="mv-obs-btn" class="mv-panel-iconbtn" type="button" title="查看跨会话观察池（未转正）">观察中</button>
      <button id="mv-mirror-btn" class="mv-panel-iconbtn" type="button" title="查看 MEMORIES.md">MD</button>
      <button id="mv-tomb-btn" class="mv-panel-iconbtn" type="button" title="查看永久遗忘墓碑">墓碑</button>
      <button id="mv-refresh-btn" class="mv-panel-iconbtn" type="button" title="刷新">↻</button>
    </header>

    <div id="mv-error" class="mv-panel-err" hidden></div>

    <div id="mv-filterbar" class="mv-panel-filterbar">
      <input id="mv-search" class="mv-panel-search" type="search" placeholder="搜索偏好、踩坑、标签… ( / )" />
      <div id="mv-chips" class="mv-panel-chips"></div>
    </div>

    <main id="mv-body" class="mv-panel-body"></main>

    <footer class="mv-panel-footer">
      <span id="mv-stats-text">加载中…</span>
      <span>v{VERSION}</span>
    </footer>
  </div>

  <script>
    (function () {{
      const UI_TOKEN = {token_json};
      const CAT_LABELS = {{
        preference: '偏好',
        pitfall: '踩坑',
        decision: '决策',
        context: '背景',
      }};
      const CHIPS = [
        {{ id: 'all', label: '全部' }},
        {{ id: 'preference', label: '偏好' }},
        {{ id: 'pitfall', label: '踩坑' }},
        {{ id: 'decision', label: '决策' }},
        {{ id: 'context', label: '背景' }},
        {{ id: 'auto', label: '仅自动捕获' }},
      ];

      const state = {{
        overview: null,
        memories: [],
        observations: [],
        tombstones: [],
        mirrorText: '',
        scopeFilter: '',
        chip: 'all',
        query: '',
        expandedId: null,
        view: 'list', // 'list' | 'observations' | 'mirror' | 'tombstones'
        composerOpen: false,
        editing: null,
      }};

      const scopeSelect = document.getElementById('mv-scope-select');
      const addBtn = document.getElementById('mv-add-btn');
      const obsBtn = document.getElementById('mv-obs-btn');
      const mirrorBtn = document.getElementById('mv-mirror-btn');
      const tombBtn = document.getElementById('mv-tomb-btn');
      const refreshBtn = document.getElementById('mv-refresh-btn');
      const errEl = document.getElementById('mv-error');
      const filterBar = document.getElementById('mv-filterbar');
      const searchInput = document.getElementById('mv-search');
      const chipsEl = document.getElementById('mv-chips');
      const bodyEl = document.getElementById('mv-body');
      const statsText = document.getElementById('mv-stats-text');

      function el(tag, attrs, children) {{
        const node = document.createElement(tag);
        if (attrs) {{
          for (const [k, v] of Object.entries(attrs)) {{
            if (k === 'className') node.className = v;
            else if (k === 'textContent') node.textContent = v;
            else if (k === 'value') node.value = v;
            else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
            else if (v !== undefined && v !== null) node.setAttribute(k, String(v));
          }}
        }}
        if (Array.isArray(children)) {{
          for (const c of children) {{
            if (typeof c === 'string') node.appendChild(document.createTextNode(c));
            else if (c) node.appendChild(c);
          }}
        }}
        return node;
      }}

      function setError(msg) {{
        errEl.textContent = msg || '';
        errEl.hidden = !msg;
      }}

      async function api(path, opts) {{
        const next = Object.assign({{}}, opts);
        next.headers = Object.assign({{}}, (opts && opts.headers) || {{}});
        if (UI_TOKEN) next.headers['x-sidecar-token'] = UI_TOKEN;
        if (next.method && next.method !== 'GET' && !next.headers['Content-Type']) next.headers['Content-Type'] = 'application/json';
        const res = await fetch(path, next);
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        return data;
      }}

      function scopeLabel(scope) {{
        if (!scope || scope === 'global') return '全局';
        const parts = scope.split(/[\\\\/]/).filter(Boolean);
        return parts.length ? parts[parts.length - 1] : scope;
      }}

      async function refreshAll() {{
        try {{
          setError('');
          state.overview = await api('/api/overview');
          if (state.view === 'mirror') {{
            const m = await api('/api/mirror');
            state.mirrorText = m.markdown || '';
          }} else if (state.view === 'observations') {{
            const o = await api('/api/observations');
            state.observations = o.observations || [];
          }} else if (state.view === 'tombstones') {{
            const t = await api('/api/tombstones');
            state.tombstones = t.tombstones || [];
          }} else {{
            const params = new URLSearchParams();
            if (state.scopeFilter) params.set('scope', state.scopeFilter);
            if (state.chip === 'auto') params.set('only_auto', '1');
            else if (state.chip !== 'all') params.set('category', state.chip);
            if (state.query.trim()) params.set('q', state.query.trim());
            const res = await api('/api/memories?' + params.toString());
            state.memories = res.memories || [];
          }}
          render();
        }} catch (e) {{
          setError(e.message || String(e));
        }}
      }}

      function renderScopeSelect() {{
        scopeSelect.textContent = '';
        scopeSelect.appendChild(el('option', {{ value: '', textContent: '全部作用域' }}));
        const scopes = Object.keys((state.overview && state.overview.by_scope) || {{}});
        scopes.sort((a, b) => (a === 'global' ? -1 : b === 'global' ? 1 : a.localeCompare(b)));
        for (const s of scopes) {{
          const cnt = state.overview.by_scope[s] || 0;
          scopeSelect.appendChild(el('option', {{ value: s, textContent: scopeLabel(s) + ' (' + cnt + ')' }}));
        }}
        scopeSelect.value = state.scopeFilter;
      }}

      function renderChips() {{
        chipsEl.textContent = '';
        for (const ch of CHIPS) {{
          chipsEl.appendChild(el('button', {{
            className: 'mv-panel-chip',
            type: 'button',
            'data-active': state.chip === ch.id ? 'true' : 'false',
            textContent: ch.label,
            onClick: () => {{
              state.chip = ch.id;
              void refreshAll();
            }},
          }}));
        }}
      }}

      function renderComposer() {{
        const item = state.editing || {{
          category: 'preference',
          importance: 4,
          scope: state.scopeFilter || 'global',
          key: '',
          title: '',
          content: '',
          tags: [],
        }};

        const catSel = el('select', {{ className: 'mv-panel-input' }}, [
          el('option', {{ value: 'preference', textContent: '偏好 (preference)' }}),
          el('option', {{ value: 'pitfall', textContent: '踩坑 (pitfall)' }}),
          el('option', {{ value: 'decision', textContent: '决策 (decision)' }}),
          el('option', {{ value: 'context', textContent: '背景 (context)' }}),
        ]);
        catSel.value = item.category || 'preference';

        const impSel = el('select', {{ className: 'mv-panel-input', style: 'max-width:96px' }}, [
          el('option', {{ value: '5', textContent: '★5 铁律' }}),
          el('option', {{ value: '4', textContent: '★4 高频' }}),
          el('option', {{ value: '3', textContent: '★3 常规' }}),
          el('option', {{ value: '2', textContent: '★2 参考' }}),
        ]);
        impSel.value = String(item.importance || 4);

        const titleInput = el('input', {{ className: 'mv-panel-input', placeholder: '标题（简短易扫读）', value: item.title || '' }});
        const keyInput = el('input', {{ className: 'mv-panel-input', placeholder: '语义 key（可选，如 pref.pkg_manager）', value: item.key || '' }});
        const scopeInput = el('input', {{ className: 'mv-panel-input', placeholder: 'global 或项目路径', value: item.scope || 'global' }});
        const tagsInput = el('input', {{ className: 'mv-panel-input', placeholder: '标签（逗号分隔）', value: (item.tags || []).join(', ') }});
        const contentInput = el('textarea', {{ className: 'mv-panel-textarea', placeholder: '正文（踩坑建议写：现象 / 根因 / 避坑方案）' }});
        contentInput.value = item.content || '';

        const saveBtn = el('button', {{
          className: 'mv-panel-btn mv-panel-btn-primary',
          type: 'button',
          textContent: state.editing ? '保存修改' : '写入记忆',
          onClick: async () => {{
            try {{
              setError('');
              await api('/api/memories', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{
                  category: catSel.value,
                  importance: Number(impSel.value),
                  title: titleInput.value.trim(),
                  key: keyInput.value.trim() || null,
                  scope: scopeInput.value.trim() || 'global',
                  tags: tagsInput.value,
                  content: contentInput.value.trim(),
                }}),
              }});
              state.composerOpen = false;
              state.editing = null;
              await refreshAll();
            }} catch (e) {{
              setError(e.message || String(e));
            }}
          }},
        }});

        const cancelBtn = el('button', {{
          className: 'mv-panel-btn',
          type: 'button',
          textContent: '取消',
          onClick: () => {{
            state.composerOpen = false;
            state.editing = null;
            render();
          }},
        }});

        return el('div', {{ className: 'mv-panel-composer' }}, [
          el('div', {{ className: 'mv-panel-formrow' }}, [catSel, impSel]),
          titleInput,
          el('div', {{ className: 'mv-panel-formrow' }}, [keyInput, scopeInput]),
          tagsInput,
          contentInput,
          el('div', {{ className: 'mv-panel-actions' }}, [saveBtn, cancelBtn]),
        ]);
      }}

      function renderList() {{
        if (state.composerOpen) {{
          bodyEl.appendChild(renderComposer());
        }}
        if (!state.memories.length) {{
          bodyEl.appendChild(el('div', {{ className: 'mv-panel-empty', textContent: '当前筛选下暂无记忆。日常对话会自动沉淀偏好与踩坑，也可以点右上角 + 手动记一条。' }}));
          return;
        }}
        for (const m of state.memories) {{
          const isAuto = Array.isArray(m.tags) && m.tags.includes('auto-captured');
          const expanded = state.expandedId === m.id;
          const headChildren = [
            el('span', {{ className: 'mv-panel-dot', 'data-cat': m.category }}),
            el('span', {{ className: 'mv-panel-rowtext', textContent: m.title }}),
          ];
          if (isAuto) headChildren.push(el('span', {{ className: 'mv-panel-badge mv-panel-badge-auto', textContent: 'auto' }}));
          headChildren.push(el('span', {{ className: 'mv-panel-badge', textContent: '★' + m.importance }}));
          headChildren.push(el('span', {{ className: 'mv-panel-badge', textContent: scopeLabel(m.scope) }}));

          const rowChildren = [
            el('button', {{
              className: 'mv-panel-rowhead',
              type: 'button',
              onClick: () => {{
                state.expandedId = expanded ? null : m.id;
                render();
              }},
            }}, headChildren),
          ];

          if (expanded) {{
            const metaParts = [
              '#' + m.id,
              CAT_LABELS[m.category] || m.category,
              m.key ? ('key=' + m.key) : '',
              m.tags && m.tags.length ? ('tags=' + m.tags.join(',')) : '',
              'hits=' + (m.hit_count || 0),
              m.updated_at || '',
            ].filter(Boolean);

            const btns = [
              el('button', {{
                className: 'mv-panel-btn',
                type: 'button',
                textContent: '编辑',
                onClick: () => {{
                  state.editing = m;
                  state.composerOpen = true;
                  render();
                }},
              }}),
            ];
            if (isAuto) {{
              btns.push(el('button', {{
                className: 'mv-panel-btn mv-panel-btn-primary',
                type: 'button',
                textContent: '转正 (★4)',
                onClick: async () => {{
                  await api('/api/memories/' + m.id + '/promote', {{ method: 'POST' }});
                  await refreshAll();
                }},
              }}));
            }}
            btns.push(el('button', {{
              className: 'mv-panel-btn mv-panel-btn-warn',
              type: 'button',
              textContent: '删除',
              onClick: async () => {{
                await api('/api/memories/' + m.id + '?forget=0', {{ method: 'DELETE' }});
                if (state.expandedId === m.id) state.expandedId = null;
                await refreshAll();
              }},
            }}));
            btns.push(el('button', {{
              className: 'mv-panel-btn mv-panel-btn-danger',
              type: 'button',
              textContent: '永久遗忘',
              title: '删除并写入 SHA-256 墓碑，防止后台自动采集复生',
              onClick: async () => {{
                await api('/api/memories/' + m.id + '?forget=1', {{ method: 'DELETE' }});
                if (state.expandedId === m.id) state.expandedId = null;
                await refreshAll();
              }},
            }}));

            rowChildren.push(el('div', {{ className: 'mv-panel-detail' }}, [
              el('div', {{ className: 'mv-panel-meta', textContent: metaParts.join(' · ') }}),
              el('pre', {{ className: 'mv-panel-pre', textContent: m.content }}),
              el('div', {{ className: 'mv-panel-actions' }}, btns),
            ]));
          }}

          bodyEl.appendChild(el('div', {{ className: 'mv-panel-row' }}, rowChildren));
        }}
      }}

      function renderObservations() {{
        if (!state.observations.length) {{
          bodyEl.appendChild(el('div', {{ className: 'mv-panel-empty', textContent: '观察池目前为空。跨会话隐式偏好会在首次出现时暂存于此（0 Token 消耗），在 ≥ 2 个不同对话框得到印证后自动转正。' }}));
          return;
        }}
        for (const o of state.observations) {{
          const sampleText = Array.isArray(o.samples) && o.samples.length ? ('样本: ' + o.samples.join(' / ')) : '';
          bodyEl.appendChild(el('div', {{ className: 'mv-panel-row', style: 'padding: 8px 10px;' }}, [
            el('div', {{ style: 'display:flex; align-items:center; gap:6px; margin-bottom:4px;' }}, [
              el('span', {{ className: 'mv-panel-dot', 'data-cat': o.category }}),
              el('span', {{ className: 'mv-panel-rowtext', textContent: o.title }}),
              el('span', {{ className: 'mv-panel-badge mv-panel-badge-auto', textContent: o.evidence_count + '/2 对话' }}),
            ]),
            el('div', {{ className: 'mv-panel-meta', textContent: o.facet_key + ' · ' + (o.last_seen_at || '') }}),
            el('pre', {{ className: 'mv-panel-pre', textContent: o.content + (sampleText ? ('\\n' + sampleText) : '') }}),
            el('div', {{ className: 'mv-panel-actions' }}, [
              el('button', {{
                className: 'mv-panel-btn mv-panel-btn-primary',
                type: 'button',
                textContent: '提前转正 (★4)',
                onClick: async () => {{
                  await api('/api/observations/' + o.id + '/promote', {{ method: 'POST' }});
                  await refreshAll();
                }},
              }}),
              el('button', {{
                className: 'mv-panel-btn mv-panel-btn-danger',
                type: 'button',
                textContent: '忽略并拉黑',
                onClick: async () => {{
                  await api('/api/observations/' + o.id + '/dismiss', {{ method: 'POST' }});
                  await refreshAll();
                }},
              }}),
            ]),
          ]));
        }}
      }}

      function renderMirror() {{
        const wrap = el('div', {{ style: 'padding: 10px;' }}, [
          el('div', {{ className: 'mv-panel-meta', textContent: (state.overview && state.overview.mirror_path) || '~/.gemini/memory-vault/MEMORIES.md' }}),
          el('pre', {{ className: 'mv-panel-pre', textContent: state.mirrorText || '(空)' }}),
        ]);
        bodyEl.appendChild(wrap);
      }}

      function renderTombstones() {{
        if (!state.tombstones.length) {{
          bodyEl.appendChild(el('div', {{ className: 'mv-panel-empty', textContent: '暂无永久遗忘墓碑。点击某条记忆的“永久遗忘”后会记录在此，防止后台自动采集再次抓回。' }}));
          return;
        }}
        for (const t of state.tombstones) {{
          bodyEl.appendChild(el('div', {{ className: 'mv-panel-row', style: 'padding: 8px 10px; display:flex; align-items:center; gap:8px;' }}, [
            el('div', {{ style: 'flex:1; min-width:0;' }}, [
              el('div', {{ style: 'font-weight:500; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;', textContent: t.preview || t.hash }}),
              el('div', {{ className: 'mv-panel-meta', style: 'margin:0;', textContent: t.hash.slice(0, 16) + '… · ' + t.created_at }}),
            ]),
            el('button', {{
              className: 'mv-panel-btn',
              type: 'button',
              textContent: '解除',
              onClick: async () => {{
                await api('/api/tombstones/' + encodeURIComponent(t.hash), {{ method: 'DELETE' }});
                await refreshAll();
              }},
            }}),
          ]));
        }}
      }}

      function render() {{
        renderScopeSelect();
        renderChips();
        addBtn.setAttribute('data-active', state.composerOpen ? 'true' : 'false');
        obsBtn.setAttribute('data-active', state.view === 'observations' ? 'true' : 'false');
        mirrorBtn.setAttribute('data-active', state.view === 'mirror' ? 'true' : 'false');
        tombBtn.setAttribute('data-active', state.view === 'tombstones' ? 'true' : 'false');
        filterBar.hidden = state.view !== 'list';

        bodyEl.textContent = '';
        if (state.view === 'observations') renderObservations();
        else if (state.view === 'mirror') renderMirror();
        else if (state.view === 'tombstones') renderTombstones();
        else renderList();

        if (state.overview) {{
          statsText.textContent = '共 ' + state.overview.total + ' 条 · 观察中 ' + (state.overview.observing_count || 0) + ' · 墓碑 ' + state.overview.tombstone_count;
        }}
      }}

      scopeSelect.addEventListener('change', () => {{
        state.scopeFilter = scopeSelect.value;
        void refreshAll();
      }});
      addBtn.addEventListener('click', () => {{
        state.view = 'list';
        state.editing = null;
        state.composerOpen = !state.composerOpen;
        render();
      }});
      obsBtn.addEventListener('click', () => {{
        state.view = state.view === 'observations' ? 'list' : 'observations';
        void refreshAll();
      }});
      mirrorBtn.addEventListener('click', () => {{
        state.view = state.view === 'mirror' ? 'list' : 'mirror';
        void refreshAll();
      }});
      tombBtn.addEventListener('click', () => {{
        state.view = state.view === 'tombstones' ? 'list' : 'tombstones';
        void refreshAll();
      }});
      refreshBtn.addEventListener('click', () => {{ void refreshAll(); }});

      let searchTimer = null;
      searchInput.addEventListener('input', () => {{
        state.query = searchInput.value;
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => {{ void refreshAll(); }}, 180);
      }});

      document.addEventListener('keydown', (ev) => {{
        if (ev.key === '/' && document.activeElement !== searchInput && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {{
          ev.preventDefault();
          state.view = 'list';
          render();
          searchInput.focus();
        }}
      }});

      setInterval(() => {{
        if (!state.composerOpen && state.view === 'list') {{
          void refreshAll();
        }}
      }}, 15000);

      void refreshAll();
    }})();
  </script>
</body>
</html>
"""


def create_server(port: int = 0, token: str = "", db_path: Optional[Path] = None) -> ThreadingHTTPServer:
    store = MemoryStore(db_path=db_path)
    preload_js = _find_preload_js()
    html_bytes = _render_html(token).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, data: Any) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length > MAX_BODY_BYTES:
                raise ValueError("Payload too large")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _is_authorized(self, parsed_url: Any) -> bool:
            if not token:
                return True
            if parsed_url.path in ("/", "/preload.js", "/healthz"):
                return True
            provided = (self.headers.get("x-sidecar-token") or "").strip()
            if not provided:
                auth = (self.headers.get("Authorization") or "").strip()
                if auth.lower().startswith("bearer "):
                    provided = auth[7:].strip()
            if not provided:
                qs = parse_qs(parsed_url.query)
                provided = (qs.get("token") or [""])[0].strip()
            return hmac.compare_digest(provided.encode("utf-8"), token.encode("utf-8"))

        def _host_allowed(self) -> bool:
            """Reject DNS-rebinding: a hostile page resolving its own domain to 127.0.0.1 would
            otherwise be same-origin with us and could read `/` (which embeds the UI token)."""
            host = (self.headers.get("Host") or "").strip().lower()
            if not host:
                return True  # HTTP/1.0 clients; browsers always send Host
            if host.startswith("["):
                hostname = host[: host.find("]") + 1]
            else:
                hostname = host.rsplit(":", 1)[0] if ":" in host else host
            return hostname in ALLOWED_HOSTNAMES

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if not self._host_allowed():
                self._send_json(403, {"error": "Forbidden host"})
                return

            if not self._is_authorized(parsed):
                self._send_json(401, {"error": "Unauthorized"})
                return

            # CSRF guard: cross-site forms/fetches can only send "simple" requests without a
            # preflight. Requiring a JSON content type (or a custom header) on mutations forces
            # a CORS preflight, which this server never approves.
            if method in ("POST", "DELETE"):
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json" and not self.headers.get("x-sidecar-token"):
                    self._send_json(415, {"error": "Mutations require Content-Type: application/json"})
                    return

            try:
                if method == "GET" and path == "/healthz":
                    self._send_json(200, {"ok": True, "version": VERSION})
                    return

                if method == "GET" and path == "/preload.js":
                    self._send_bytes(200, "application/javascript; charset=utf-8", preload_js.encode("utf-8"))
                    return

                if method == "GET" and path == "/":
                    self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
                    return

                if method == "GET" and path == "/api/overview":
                    self._send_json(200, store.stats())
                    return

                if method == "GET" and path == "/api/observations":
                    self._send_json(200, {"observations": store.list_observations(status="observing", limit=100)})
                    return

                if method == "POST" and path.startswith("/api/observations/") and path.endswith("/promote"):
                    oid = int(path[len("/api/observations/"):-len("/promote")])
                    res = store.promote_observation(obs_id=oid, importance=4)
                    if res is None:
                        self._send_json(404, {"error": "Observation not found"})
                        return
                    self._send_json(200, res)
                    return

                if method == "POST" and path.startswith("/api/observations/") and path.endswith("/dismiss"):
                    oid = int(path[len("/api/observations/"):-len("/dismiss")])
                    res = store.dismiss_observation(obs_id=oid, forget=True)
                    if res is None:
                        self._send_json(404, {"error": "Observation not found"})
                        return
                    self._send_json(200, {"observation": res})
                    return

                if method == "GET" and path == "/api/mirror":
                    md, _ = store.export_markdown(output_path=None)
                    self._send_json(200, {"markdown": md, "mirror_path": str(store.mirror_path)})
                    return

                if method == "GET" and path == "/api/tombstones":
                    self._send_json(200, {"tombstones": store.list_tombstones(limit=200)})
                    return

                if method == "DELETE" and path.startswith("/api/tombstones/"):
                    h = unquote(path[len("/api/tombstones/"):])
                    removed = store.remove_tombstone(h)
                    self._send_json(200, {"removed": removed})
                    return

                if method == "GET" and path == "/api/memories":
                    q = (qs.get("q") or [""])[0].strip()
                    category = (qs.get("category") or [""])[0].strip() or None
                    scope = (qs.get("scope") or [""])[0].strip() or None
                    only_auto = (qs.get("only_auto") or ["0"])[0] == "1"
                    scopes = [scope] if scope else None
                    include_global = False if (scope and scope != "global") else True
                    if q:
                        rows = store.search(
                            q,
                            category=category,
                            scopes=scopes,
                            include_global=include_global,
                            limit=50,
                            record_hits=False,
                        )
                        if only_auto:
                            rows = [r for r in rows if "auto-captured" in (r.get("tags") or [])]
                    else:
                        rows = store.list_memories(
                            category=category,
                            scopes=scopes,
                            include_global=include_global,
                            only_auto=only_auto,
                            limit=100,
                        )
                    self._send_json(200, {"memories": rows})
                    return

                if method == "POST" and path == "/api/memories":
                    body = self._read_json()
                    cat = body.get("category") or "preference"
                    if cat not in VALID_CATEGORIES:
                        self._send_json(400, {"error": f"Invalid category: {cat}"})
                        return
                    rec, action = store.save(
                        category=cat,
                        title=str(body.get("title") or ""),
                        content=str(body.get("content") or ""),
                        scope=str(body.get("scope") or "global"),
                        key=body.get("key") or None,
                        tags=body.get("tags"),
                        importance=int(body.get("importance") or 4),
                        respect_tombstones=False,
                    )
                    self._send_json(200, {"action": action, "memory": rec})
                    return

                if method == "POST" and path.startswith("/api/memories/") and path.endswith("/promote"):
                    mid_str = path[len("/api/memories/"):-len("/promote")]
                    promoted = store.promote(memory_id=int(mid_str), importance=4)
                    if promoted is None:
                        self._send_json(404, {"error": "Memory not found"})
                        return
                    self._send_json(200, {"memory": promoted})
                    return

                if method == "DELETE" and path.startswith("/api/memories/"):
                    mid_str = path[len("/api/memories/"):]
                    forget = (qs.get("forget") or ["0"])[0] == "1"
                    deleted = store.delete(memory_id=int(mid_str), forget=forget)
                    if deleted is None:
                        self._send_json(404, {"error": "Memory not found"})
                        return
                    self._send_json(200, {"deleted": True, "memory": deleted})
                    return

                self._send_json(404, {"error": "Not found"})
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"error": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    port = int(
        os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
        or os.environ.get("SIDECAR_PORT")
        or os.environ.get("PORT")
        or "0"
    )
    token = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN") or os.environ.get("SIDECAR_TOKEN") or ""
    server = create_server(port=port, token=token)
    actual_port = server.server_address[1]
    sys.stdout.write(f"Memory Vault sidecar listening on http://127.0.0.1:{actual_port}\n")
    sys.stdout.flush()

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
