(function () {
  const tokenMeta = document.querySelector('meta[name="mv-token"]');
  const UI_TOKEN = tokenMeta ? (tokenMeta.getAttribute('content') || '') : '';
  const CAT_LABELS = {
    preference: '偏好',
    pitfall: '踩坑',
    decision: '决策',
    context: '背景',
  };
  const CHIPS = [
    { id: 'all', label: '全部' },
    { id: 'preference', label: '偏好' },
    { id: 'pitfall', label: '踩坑' },
    { id: 'decision', label: '决策' },
    { id: 'context', label: '背景' },
    { id: 'auto', label: '仅自动捕获' },
  ];

  const state = {
    overview: null,
    memories: [],
    observations: [],
    archived: [],
    tombstones: [],
    mirrorText: '',
    scopeFilter: '',
    chip: 'all',
    query: '',
    expandedId: null,
    view: 'list', // 'list' | 'observations' | 'archived' | 'mirror' | 'tombstones'
    composerOpen: false,
    editing: null,
  };

  const scopeSelect = document.getElementById('mv-scope-select');
  const addBtn = document.getElementById('mv-add-btn');
  const obsBtn = document.getElementById('mv-obs-btn');
  const archiveBtn = document.getElementById('mv-archive-btn');
  const mirrorBtn = document.getElementById('mv-mirror-btn');
  const tombBtn = document.getElementById('mv-tomb-btn');
  const refreshBtn = document.getElementById('mv-refresh-btn');
  const errEl = document.getElementById('mv-error');
  const filterBar = document.getElementById('mv-filterbar');
  const searchInput = document.getElementById('mv-search');
  const chipsEl = document.getElementById('mv-chips');
  const bodyEl = document.getElementById('mv-body');
  const statsText = document.getElementById('mv-stats-text');

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === 'className') node.className = v;
        else if (k === 'textContent') node.textContent = v;
        else if (k === 'value') node.value = v;
        else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2).toLowerCase(), v);
        else if (v !== undefined && v !== null) node.setAttribute(k, String(v));
      }
    }
    if (Array.isArray(children)) {
      for (const c of children) {
        if (typeof c === 'string') node.appendChild(document.createTextNode(c));
        else if (c) node.appendChild(c);
      }
    }
    return node;
  }

  function setError(msg) {
    errEl.textContent = msg || '';
    errEl.hidden = !msg;
  }

  async function api(path, opts) {
    const next = Object.assign({}, opts);
    next.headers = Object.assign({}, (opts && opts.headers) || {});
    if (UI_TOKEN) next.headers['x-sidecar-token'] = UI_TOKEN;
    if (next.method && next.method !== 'GET' && !next.headers['Content-Type']) {
      next.headers['Content-Type'] = 'application/json';
    }
    const res = await fetch(path, next);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    return data;
  }

  function scopeLabel(scope) {
    if (!scope || scope === 'global') return '全局';
    const parts = scope.split(/[\\/]/).filter(Boolean);
    return parts.length ? parts[parts.length - 1] : scope;
  }

  let reqSeq = 0;

  async function refreshAll() {
    const seq = ++reqSeq;
    try {
      setError('');
      const overview = await api('/api/overview');
      if (seq !== reqSeq) return;
      state.overview = overview;
      if (state.view === 'mirror') {
        const m = await api('/api/mirror');
        if (seq !== reqSeq) return;
        state.mirrorText = m.markdown || '';
      } else if (state.view === 'observations') {
        const o = await api('/api/observations');
        if (seq !== reqSeq) return;
        state.observations = o.observations || [];
      } else if (state.view === 'archived') {
        const a = await api('/api/archived');
        if (seq !== reqSeq) return;
        state.archived = a.memories || [];
      } else if (state.view === 'tombstones') {
        const t = await api('/api/tombstones');
        if (seq !== reqSeq) return;
        state.tombstones = t.tombstones || [];
      } else {
        const params = new URLSearchParams();
        if (state.scopeFilter) params.set('scope', state.scopeFilter);
        if (state.chip === 'auto') params.set('only_auto', '1');
        else if (state.chip !== 'all') params.set('category', state.chip);
        if (state.query.trim()) params.set('q', state.query.trim());
        const res = await api('/api/memories?' + params.toString());
        if (seq !== reqSeq) return;
        state.memories = res.memories || [];
      }
      if (seq !== reqSeq) return;
      render();
    } catch (e) {
      if (seq !== reqSeq) return;
      setError(e.message || String(e));
    }
  }

  function renderScopeSelect() {
    scopeSelect.textContent = '';
    scopeSelect.appendChild(el('option', { value: '', textContent: '全部作用域' }));
    const scopes = Object.keys((state.overview && state.overview.by_scope) || {});
    scopes.sort((a, b) => (a === 'global' ? -1 : b === 'global' ? 1 : a.localeCompare(b)));
    for (const s of scopes) {
      const cnt = state.overview.by_scope[s] || 0;
      scopeSelect.appendChild(el('option', { value: s, textContent: scopeLabel(s) + ' (' + cnt + ')' }));
    }
    scopeSelect.value = state.scopeFilter;
  }

  function renderChips() {
    chipsEl.textContent = '';
    for (const ch of CHIPS) {
      chipsEl.appendChild(el('button', {
        className: 'mv-panel-chip',
        type: 'button',
        'data-active': state.chip === ch.id ? 'true' : 'false',
        textContent: ch.label,
        onClick: () => {
          state.chip = ch.id;
          void refreshAll();
        },
      }));
    }
  }

  function renderComposer() {
    const item = state.editing || {
      category: 'preference',
      importance: 4,
      scope: state.scopeFilter || 'global',
      key: '',
      title: '',
      content: '',
      evidence: '',
      tags: [],
    };

    const catSel = el('select', { className: 'mv-panel-input' }, [
      el('option', { value: 'preference', textContent: '偏好 (preference)' }),
      el('option', { value: 'pitfall', textContent: '踩坑 (pitfall)' }),
      el('option', { value: 'decision', textContent: '决策 (decision)' }),
      el('option', { value: 'context', textContent: '背景 (context)' }),
    ]);
    catSel.value = item.category || 'preference';

    const impSel = el('select', { className: 'mv-panel-input', style: 'max-width:96px' }, [
      el('option', { value: '5', textContent: '★5 铁律' }),
      el('option', { value: '4', textContent: '★4 高频' }),
      el('option', { value: '3', textContent: '★3 常规' }),
      el('option', { value: '2', textContent: '★2 参考' }),
    ]);
    impSel.value = String(item.importance || 4);

    const titleInput = el('input', { className: 'mv-panel-input', placeholder: '标题（简短易扫读）', value: item.title || '' });
    const keyInput = el('input', { className: 'mv-panel-input', placeholder: '语义 key（可选，如 pref.pkg_manager）', value: item.key || '' });
    const scopeInput = el('input', { className: 'mv-panel-input', placeholder: 'global 或项目路径', value: item.scope || 'global' });
    const tagsInput = el('input', { className: 'mv-panel-input', placeholder: '标签（逗号分隔）', value: (item.tags || []).join(', ') });
    const evidenceInput = el('input', { className: 'mv-panel-input', placeholder: '依据锚点（可选，如触发命令 / 文件路径 / 错误特征）', value: item.evidence || '' });
    const contentInput = el('textarea', { className: 'mv-panel-textarea', placeholder: '正文（踩坑建议写：现象 / 根因 / 避坑方案）' });
    contentInput.value = item.content || '';

    const saveBtn = el('button', {
      className: 'mv-panel-btn mv-panel-btn-primary',
      type: 'button',
      textContent: state.editing ? '保存修改' : '写入记忆',
      onClick: async () => {
        try {
          setError('');
          const payload = {
            category: catSel.value,
            importance: Number(impSel.value),
            title: titleInput.value.trim(),
            key: keyInput.value.trim() || null,
            scope: scopeInput.value.trim() || 'global',
            tags: tagsInput.value,
            evidence: evidenceInput.value.trim(),
            content: contentInput.value.trim(),
          };
          if (state.editing && state.editing.id != null) {
            payload.id = state.editing.id;
          }
          await api('/api/memories', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
          state.composerOpen = false;
          state.editing = null;
          await refreshAll();
        } catch (e) {
          setError(e.message || String(e));
        }
      },
    });

    const cancelBtn = el('button', {
      className: 'mv-panel-btn',
      type: 'button',
      textContent: '取消',
      onClick: () => {
        state.composerOpen = false;
        state.editing = null;
        render();
      },
    });

    return el('div', { className: 'mv-panel-composer' }, [
      el('div', { className: 'mv-panel-formrow' }, [catSel, impSel]),
      titleInput,
      el('div', { className: 'mv-panel-formrow' }, [keyInput, scopeInput]),
      tagsInput,
      evidenceInput,
      contentInput,
      el('div', { className: 'mv-panel-actions' }, [saveBtn, cancelBtn]),
    ]);
  }

  function renderList() {
    if (state.composerOpen) {
      bodyEl.appendChild(renderComposer());
    }
    if (!state.memories.length) {
      bodyEl.appendChild(el('div', { className: 'mv-panel-empty', textContent: '当前筛选下暂无记忆。日常对话会自动沉淀偏好与踩坑，也可以点右上角 + 手动记一条。' }));
      return;
    }
    for (const m of state.memories) {
      const isAuto = Array.isArray(m.tags) && m.tags.includes('auto-captured');
      const expanded = state.expandedId === m.id;
      const headChildren = [
        el('span', { className: 'mv-panel-dot', 'data-cat': m.category }),
        el('span', { className: 'mv-panel-rowtext', textContent: m.title }),
      ];
      if (isAuto) headChildren.push(el('span', { className: 'mv-panel-badge mv-panel-badge-auto', textContent: 'auto' }));
      headChildren.push(el('span', { className: 'mv-panel-badge', textContent: '★' + m.importance }));
      headChildren.push(el('span', { className: 'mv-panel-badge', textContent: scopeLabel(m.scope) }));

      const rowChildren = [
        el('button', {
          className: 'mv-panel-rowhead',
          type: 'button',
          onClick: () => {
            state.expandedId = expanded ? null : m.id;
            render();
          },
        }, headChildren),
      ];

      if (expanded) {
        const metaParts = [
          '#' + m.id,
          CAT_LABELS[m.category] || m.category,
          m.key ? ('key=' + m.key) : '',
          m.tags && m.tags.length ? ('tags=' + m.tags.join(',')) : '',
          'hits=' + (m.hit_count || 0),
          m.updated_at || '',
        ].filter(Boolean);

        const btns = [
          el('button', {
            className: 'mv-panel-btn',
            type: 'button',
            textContent: '编辑',
            onClick: () => {
              state.editing = m;
              state.composerOpen = true;
              render();
            },
          }),
        ];
        if (isAuto) {
          btns.push(el('button', {
            className: 'mv-panel-btn mv-panel-btn-primary',
            type: 'button',
            textContent: '转正 (★4)',
            onClick: async () => {
              await api('/api/memories/' + m.id + '/promote', { method: 'POST' });
              await refreshAll();
            },
          }));
        }
        if (Number(m.importance || 0) < 5) {
          btns.push(el('button', {
            className: 'mv-panel-btn',
            type: 'button',
            textContent: '归档',
            title: '移入冷归档，退出常规召回（可随时恢复）',
            onClick: async () => {
              try {
                setError('');
                await api('/api/memories/' + m.id + '/archive', { method: 'POST' });
                if (state.expandedId === m.id) state.expandedId = null;
                await refreshAll();
              } catch (e) {
                setError(e.message || String(e));
              }
            },
          }));
        }
        btns.push(el('button', {
          className: 'mv-panel-btn mv-panel-btn-warn',
          type: 'button',
          textContent: '删除',
          onClick: async () => {
            await api('/api/memories/' + m.id + '?forget=0', { method: 'DELETE' });
            if (state.expandedId === m.id) state.expandedId = null;
            await refreshAll();
          },
        }));
        btns.push(el('button', {
          className: 'mv-panel-btn mv-panel-btn-danger',
          type: 'button',
          textContent: '永久遗忘',
          title: '删除并写入 SHA-256 墓碑，防止后台自动采集复生',
          onClick: async () => {
            await api('/api/memories/' + m.id + '?forget=1', { method: 'DELETE' });
            if (state.expandedId === m.id) state.expandedId = null;
            await refreshAll();
          },
        }));

        const detailNodes = [
          el('div', { className: 'mv-panel-meta', textContent: metaParts.join(' · ') }),
          el('pre', { className: 'mv-panel-pre', textContent: m.content }),
        ];
        if (m.evidence) {
          detailNodes.push(el('div', { className: 'mv-panel-meta', textContent: '依据: ' + m.evidence }));
        }
        detailNodes.push(el('div', { className: 'mv-panel-actions' }, btns));
        rowChildren.push(el('div', { className: 'mv-panel-detail' }, detailNodes));
      }

      bodyEl.appendChild(el('div', { className: 'mv-panel-row' }, rowChildren));
    }
  }

  function renderObservations() {
    if (!state.observations.length) {
      bodyEl.appendChild(el('div', { className: 'mv-panel-empty', textContent: '观察池目前为空。跨会话隐式偏好会在首次出现时暂存于此（0 Token 消耗），在 ≥ 2 个不同对话框得到印证后自动转正。' }));
      return;
    }
    for (const o of state.observations) {
      const sampleText = Array.isArray(o.samples) && o.samples.length ? ('样本: ' + o.samples.join(' / ')) : '';
      bodyEl.appendChild(el('div', { className: 'mv-panel-row', style: 'padding: 8px 10px;' }, [
        el('div', { style: 'display:flex; align-items:center; gap:6px; margin-bottom:4px;' }, [
          el('span', { className: 'mv-panel-dot', 'data-cat': o.category }),
          el('span', { className: 'mv-panel-rowtext', textContent: o.title }),
          el('span', { className: 'mv-panel-badge mv-panel-badge-auto', textContent: o.evidence_count + '/2 对话' }),
        ]),
        el('div', { className: 'mv-panel-meta', textContent: o.facet_key + ' · ' + (o.last_seen_at || '') }),
        el('pre', { className: 'mv-panel-pre', textContent: o.content + (sampleText ? ('\n' + sampleText) : '') }),
        el('div', { className: 'mv-panel-actions' }, [
          el('button', {
            className: 'mv-panel-btn mv-panel-btn-primary',
            type: 'button',
            textContent: '提前转正 (★4)',
            onClick: async () => {
              await api('/api/observations/' + o.id + '/promote', { method: 'POST' });
              await refreshAll();
            },
          }),
          el('button', {
            className: 'mv-panel-btn mv-panel-btn-danger',
            type: 'button',
            textContent: '忽略并拉黑',
            onClick: async () => {
              await api('/api/observations/' + o.id + '/dismiss', { method: 'POST' });
              await refreshAll();
            },
          }),
        ]),
      ]));
    }
  }

  function renderArchived() {
    const barActions = [
      el('button', {
        className: 'mv-panel-btn mv-panel-btn-primary',
        type: 'button',
        textContent: '立即归档扫描',
        title: '按冷门策略归档 0 命中低星级/自动捕获条目（★5 核心铁律受豁免保护）',
        onClick: async () => {
          try {
            setError('');
            await api('/api/archive/sweep', { method: 'POST', body: JSON.stringify({}) });
            await refreshAll();
          } catch (e) {
            setError(e.message || String(e));
          }
        },
      }),
    ];
    if (state.archived.length) {
      let armed = false;
      let armTimer = null;
      const purgeBtn = el('button', {
        className: 'mv-panel-btn mv-panel-btn-danger',
        type: 'button',
        textContent: '清空全部归档',
        onClick: async () => {
          if (!armed) {
            armed = true;
            purgeBtn.textContent = '确认清空 (' + state.archived.length + '条)?';
            clearTimeout(armTimer);
            armTimer = setTimeout(() => {
              armed = false;
              purgeBtn.textContent = '清空全部归档';
            }, 4000);
            return;
          }
          clearTimeout(armTimer);
          armed = false;
          try {
            setError('');
            await api('/api/archive/purge', { method: 'POST', body: JSON.stringify({ forget: false }) });
            await refreshAll();
          } catch (e) {
            setError(e.message || String(e));
          }
        },
      });
      barActions.push(purgeBtn);
    }
    bodyEl.appendChild(el('div', { className: 'mv-panel-row', style: 'padding: 8px 10px; display:flex; align-items:center; justify-content:space-between; gap:6px;' }, [
      el('span', { className: 'mv-panel-meta', style: 'margin:0;', textContent: '冷归档条目退出常规召回（★5 铁律永久豁免）' }),
      el('div', { className: 'mv-panel-actions' }, barActions),
    ]));

    if (!state.archived.length) {
      bodyEl.appendChild(el('div', { className: 'mv-panel-empty', textContent: '暂无归档条目。低星级/自动捕获且长期 0 命中的条目会由后台自动归档降冷。' }));
      return;
    }
    for (const m of state.archived) {
      const nodes = [
        el('div', { style: 'display:flex; align-items:center; gap:6px; margin-bottom:4px;' }, [
          el('span', { className: 'mv-panel-dot', 'data-cat': m.category }),
          el('span', { className: 'mv-panel-rowtext', textContent: m.title }),
          el('span', { className: 'mv-panel-badge', textContent: '★' + m.importance }),
          el('span', { className: 'mv-panel-badge', textContent: scopeLabel(m.scope) }),
        ]),
        el('div', { className: 'mv-panel-meta', textContent: '#' + m.id + ' · 归档于 ' + (m.archived_at || '') + ' · hits=' + (m.hit_count || 0) }),
        el('pre', { className: 'mv-panel-pre', textContent: m.content }),
      ];
      if (m.evidence) {
        nodes.push(el('div', { className: 'mv-panel-meta', textContent: '依据: ' + m.evidence }));
      }
      nodes.push(el('div', { className: 'mv-panel-actions' }, [
        el('button', {
          className: 'mv-panel-btn mv-panel-btn-primary',
          type: 'button',
          textContent: '恢复',
          onClick: async () => {
            await api('/api/memories/' + m.id + '/unarchive', { method: 'POST' });
            await refreshAll();
          },
        }),
        el('button', {
          className: 'mv-panel-btn mv-panel-btn-warn',
          type: 'button',
          textContent: '彻底清理',
          onClick: async () => {
            await api('/api/memories/' + m.id + '?forget=0', { method: 'DELETE' });
            await refreshAll();
          },
        }),
        el('button', {
          className: 'mv-panel-btn mv-panel-btn-danger',
          type: 'button',
          textContent: '清理并遗忘',
          onClick: async () => {
            await api('/api/memories/' + m.id + '?forget=1', { method: 'DELETE' });
            await refreshAll();
          },
        }),
      ]));
      bodyEl.appendChild(el('div', { className: 'mv-panel-row', style: 'padding: 8px 10px;' }, nodes));
    }
  }

  function renderMirror() {
    const wrap = el('div', { style: 'padding: 10px;' }, [
      el('div', { className: 'mv-panel-meta', textContent: (state.overview && state.overview.mirror_path) || '~/.gemini/memory-vault/MEMORIES.md' }),
      el('pre', { className: 'mv-panel-pre', textContent: state.mirrorText || '(空)' }),
    ]);
    bodyEl.appendChild(wrap);
  }

  function renderTombstones() {
    if (!state.tombstones.length) {
      bodyEl.appendChild(el('div', { className: 'mv-panel-empty', textContent: '暂无永久遗忘墓碑。点击某条记忆的“永久遗忘”后会记录在此，防止后台自动采集再次抓回。' }));
      return;
    }
    for (const t of state.tombstones) {
      bodyEl.appendChild(el('div', { className: 'mv-panel-row', style: 'padding: 8px 10px; display:flex; align-items:center; gap:8px;' }, [
        el('div', { style: 'flex:1; min-width:0;' }, [
          el('div', { style: 'font-weight:500; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;', textContent: t.preview || t.hash }),
          el('div', { className: 'mv-panel-meta', style: 'margin:0;', textContent: t.hash.slice(0, 16) + '… · ' + t.created_at }),
        ]),
        el('button', {
          className: 'mv-panel-btn',
          type: 'button',
          textContent: '解除',
          onClick: async () => {
            await api('/api/tombstones/' + encodeURIComponent(t.hash), { method: 'DELETE' });
            await refreshAll();
          },
        }),
      ]));
    }
  }

  function render() {
    renderScopeSelect();
    renderChips();
    addBtn.setAttribute('data-active', state.composerOpen ? 'true' : 'false');
    obsBtn.setAttribute('data-active', state.view === 'observations' ? 'true' : 'false');
    archiveBtn.setAttribute('data-active', state.view === 'archived' ? 'true' : 'false');
    mirrorBtn.setAttribute('data-active', state.view === 'mirror' ? 'true' : 'false');
    tombBtn.setAttribute('data-active', state.view === 'tombstones' ? 'true' : 'false');
    filterBar.hidden = state.view !== 'list';

    bodyEl.textContent = '';
    if (state.view === 'observations') renderObservations();
    else if (state.view === 'archived') renderArchived();
    else if (state.view === 'mirror') renderMirror();
    else if (state.view === 'tombstones') renderTombstones();
    else renderList();

    if (state.overview) {
      statsText.textContent =
        '共 ' + state.overview.total +
        ' 条 · 观察中 ' + (state.overview.observing_count || 0) +
        ' · 归档 ' + (state.overview.archived_count || 0) +
        ' · 墓碑 ' + state.overview.tombstone_count;
    }
  }

  scopeSelect.addEventListener('change', () => {
    state.scopeFilter = scopeSelect.value;
    void refreshAll();
  });
  addBtn.addEventListener('click', () => {
    state.view = 'list';
    state.editing = null;
    state.composerOpen = !state.composerOpen;
    render();
  });
  obsBtn.addEventListener('click', () => {
    state.view = state.view === 'observations' ? 'list' : 'observations';
    void refreshAll();
  });
  archiveBtn.addEventListener('click', () => {
    state.view = state.view === 'archived' ? 'list' : 'archived';
    void refreshAll();
  });
  mirrorBtn.addEventListener('click', () => {
    state.view = state.view === 'mirror' ? 'list' : 'mirror';
    void refreshAll();
  });
  tombBtn.addEventListener('click', () => {
    state.view = state.view === 'tombstones' ? 'list' : 'tombstones';
    void refreshAll();
  });
  refreshBtn.addEventListener('click', () => { void refreshAll(); });

  let searchTimer = null;
  searchInput.addEventListener('input', () => {
    state.query = searchInput.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { void refreshAll(); }, 180);
  });

  document.addEventListener('keydown', (ev) => {
    if (ev.key === '/' && document.activeElement !== searchInput && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'TEXTAREA') {
      ev.preventDefault();
      state.view = 'list';
      render();
      searchInput.focus();
    }
  });

  setInterval(() => {
    if (!state.composerOpen && state.view === 'list') {
      void refreshAll();
    }
  }, 15000);

  void refreshAll();
})();
