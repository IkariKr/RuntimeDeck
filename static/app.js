/**
 * AI Runtime Dashboard - Offline WebUI Application
 * Pure vanilla JS interaction controller:
 * - 3-second polling
 * - GPU hardware cards rendering
 * - Managed instances with alive / stale status badges
 * - Profile and GPU selection controls with default_gpu auto-linkage
 * - Profile management script editor with local Batch highlighting/completion
 * - Dirty draft tracking, save confirmation, revision-aware PUT handling
 * - Explicit start with error handling
 * - Confirm stop with stale_cleaned notifications
 * - Error alerts
 * - Standalone capability
 */

(function () {
  const BATCH_COMPLETIONS = [
    { label: 'call', insert: 'call ', detail: '调用另一个 Batch 脚本' },
    { label: 'cd', insert: 'cd ', detail: '切换工作目录' },
    { label: 'echo', insert: 'echo ', detail: '输出提示信息' },
    { label: 'if', insert: 'if ', detail: '条件判断' },
    { label: 'set', insert: 'set ', detail: '设置环境变量' },
    { label: 'setlocal', insert: 'setlocal', detail: '开启局部环境' },
    { label: 'start', insert: 'start ', detail: '启动进程' },
    { label: 'title', insert: 'title ', detail: '设置窗口标题' },
    { label: 'endlocal', insert: 'endlocal', detail: '结束局部环境' },
    { label: 'exit', insert: 'exit ', detail: '退出脚本' }
  ];
  const PINNED_STORAGE_KEY = 'runtimeDeck.pinnedProfiles';
  const RECENT_STORAGE_KEY = 'runtimeDeck.recentProfiles';

  function loadStoredProfileList(storageKey) {
    try {
      const raw = window.localStorage.getItem(storageKey);
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed.map((item) => String(item)) : [];
    } catch (_) {
      return [];
    }
  }

  function saveStoredProfileList(storageKey, list) {
    try {
      window.localStorage.setItem(storageKey, JSON.stringify(list));
    } catch (_) {
      // Ignore storage quota / privacy mode errors
    }
  }

  const state = {
    status: { gpus: [], instances: {}, errors: [] },
    config: { gpus: {}, profiles: {} },
    selectedProfile: '',
    selectedGpu: '',
    profileFilter: {
      query: '',
      gpu: 'all',
      capability: 'all'
    },
    pinnedProfiles: loadStoredProfileList(PINNED_STORAGE_KEY),
    recentProfiles: loadStoredProfileList(RECENT_STORAGE_KEY),
    activeGroupTab: '全部',
    inspectorTab: 'params',
    expandedInstanceId: null,
    groupManagerOpen: false,
    groupActionPending: false,
    lastPickerStatusSig: '',
    launchParamValues: {},
    launchParamSchema: [],
    launchParamDirty: {},
    pollTimer: null,
    isStarting: false,
    isStopping: false,
    gpuProcesses: {},
    gpuProcessLoading: {},
    gpuProcessErrors: {},
    expandedGpu: null,
    gpuProcessRequestId: 0,
    gpuContextMenu: { open: false, gpuIndex: null, process: null, x: 0, y: 0 },
    gpuKillPending: false,
    script: {
      profile: '',
      value: '',
      savedValue: '',
      revision: null,
      loading: false,
      saving: false,
      editable: false,
      loadSequence: 0,
      saveSequence: 0,
      loadController: null,
      savingProfile: '',
      editGeneration: 0,
      latestSaveByProfile: {},
      drafts: {},
      completions: [],
      completionIndex: 0,
      searchVisible: false,
      searchQuery: '',
      searchMatches: [],
      searchIndex: -1,
      searchHideTimer: null,
      suppressSearchFocus: false
    }
  };

  function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function getSortedProfileKeys(profiles) {
    if (!profiles || typeof profiles !== 'object') return [];
    return Object.keys(profiles).sort((aKey, bKey) => {
      const pA = profiles[aKey] || {};
      const pB = profiles[bKey] || {};
      const nameA = String(pA.name || aKey).trim();
      const nameB = String(pB.name || bKey).trim();
      const cmp = nameA.localeCompare(nameB, 'zh-Hans-CN', { sensitivity: 'base', numeric: true });
      if (cmp !== 0) return cmp;
      return aKey.localeCompare(bKey, 'zh-Hans-CN', { sensitivity: 'base', numeric: true });
    });
  }

  function inferProfileEngine(key, profile) {
    const mp = (profile && profile.managed_process) || {};
    const text = [
      key,
      profile && profile.name,
      profile && profile.model_id,
      mp.executable,
      mp.role,
      mp.process_role
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase();
    if (text.includes('strata')) return 'Strata';
    if (text.includes('comfy')) return 'ComfyUI';
    if (text.includes('llama')) return 'llama.cpp';
    return '其他';
  }

  function inferProfileModalities(key, profile, engine) {
    const modalities = [];
    const tags = Array.isArray(profile && profile.tags) ? profile.tags.map((t) => String(t).toLowerCase()) : [];
    const lp = Array.isArray(profile && profile.launch_params) ? profile.launch_params : [];
    const modeParam = lp.find((item) => item && item.key === 'mode' && Array.isArray(item.options));
    const modeTokens = modeParam ? modeParam.options.map((o) => String(o).toLowerCase()) : [];
    const nameLower = String((profile && profile.name) || key || '').toLowerCase();

    const hasVision = tags.includes('vision')
      || modeTokens.some((m) => m.includes('vision'))
      || nameLower.includes('vision')
      || nameLower.includes('vl ');
    const hasText = tags.includes('text')
      || modeTokens.some((m) => m.includes('text'))
      || nameLower.includes('text');

    if (hasVision) modalities.push('Vision');
    if (hasText || (!hasVision && engine !== 'ComfyUI')) modalities.push('Text');
    if (engine === 'ComfyUI' || tags.includes('绘图')) modalities.push('绘图');
    return Array.from(new Set(modalities));
  }

  function extractProfileMeta(key, profile) {
    const p = profile || {};
    const mp = p.managed_process || {};
    const engine = inferProfileEngine(key, p);
    const gpu = p.default_gpu ? String(p.default_gpu) : '';
    const port = p.port || mp.port || null;
    const modalities = inferProfileModalities(key, p, engine);
    const tags = Array.isArray(p.tags) ? p.tags.map((t) => String(t)) : [];
    const category = p.category && String(p.category).trim()
      ? String(p.category).trim()
      : '未分组';
    const contextSize = p.context_size && p.context_size !== '-' ? String(p.context_size) : '';
    const kvQuant = p.kv_quant && p.kv_quant !== '-' ? String(p.kv_quant) : '';
    const searchParts = [
      key,
      p.name,
      p.model_id,
      gpu,
      port ? String(port) : '',
      contextSize,
      kvQuant,
      engine,
      category,
      ...tags,
      ...modalities
    ];
    return {
      key,
      profile: p,
      name: String(p.name || key),
      gpu,
      port,
      engine,
      modalities,
      tags,
      category,
      contextSize,
      kvQuant,
      searchText: searchParts.filter(Boolean).join(' ').toLowerCase()
    };
  }

  function getRunningPortMap() {
    const byProfile = {};
    const byPort = {};
    const instances = (state.status && state.status.instances) || {};
    const profiles = (state.config && state.config.profiles) || {};
    Object.keys(instances).forEach((id) => {
      const inst = instances[id] || {};
      const profKey = inst.profile || '';
      if (profKey) {
        if (!byProfile[profKey]) byProfile[profKey] = [];
        byProfile[profKey].push(Object.assign({ id }, inst));
      }
      const pCfg = profiles[profKey] || {};
      const port = inst.port || pCfg.port || (pCfg.managed_process && pCfg.managed_process.port) || null;
      if (port !== null && port !== undefined) {
        const portKey = String(port);
        if (!byPort[portKey]) byPort[portKey] = [];
        byPort[portKey].push(inst);
      }
    });
    return { byProfile, byPort };
  }

  function getStatusSignature() {
    const instances = (state.status && state.status.instances) || {};
    return Object.keys(instances)
      .sort()
      .map((id) => {
        const inst = instances[id] || {};
        return `${id}:${inst.profile || ''}:${inst.port || ''}`;
      })
      .join('|');
  }

  function isProfilePinned(key) {
    return state.pinnedProfiles.includes(key);
  }

  function togglePinnedProfile(key) {
    if (!key) return;
    if (isProfilePinned(key)) {
      state.pinnedProfiles = state.pinnedProfiles.filter((item) => item !== key);
    } else {
      state.pinnedProfiles = [key, ...state.pinnedProfiles];
    }
    saveStoredProfileList(PINNED_STORAGE_KEY, state.pinnedProfiles);
    renderProfileQuickSection();
    renderProfilePickerList();
  }

  function recordRecentProfile(key) {
    if (!key) return;
    state.recentProfiles = [key, ...state.recentProfiles.filter((item) => item !== key)].slice(0, 5);
    saveStoredProfileList(RECENT_STORAGE_KEY, state.recentProfiles);
    renderProfileQuickSection();
  }

  function matchesProfileFilter(meta) {
    const filter = state.profileFilter || {};
    if (filter.gpu && filter.gpu !== 'all' && meta.gpu !== filter.gpu) {
      return false;
    }
    const cap = filter.capability || 'all';
    if (cap !== 'all') {
      if (cap === 'Vision' || cap === 'Text' || cap === '绘图') {
        if (!meta.modalities.includes(cap)) return false;
      } else if (cap === 'Strata' || cap === 'llama.cpp') {
        if (meta.engine !== cap) return false;
      }
    }
    const q = String(filter.query || '').trim().toLowerCase();
    if (q) {
      const tokens = q.split(/\s+/).filter(Boolean);
      for (let i = 0; i < tokens.length; i += 1) {
        if (!meta.searchText.includes(tokens[i])) return false;
      }
    }
    return true;
  }

  async function requestJson(url, options = {}) {
    const res = await fetch(url, options);
    const text = await res.text();
    let body = {};
    if (text) {
      try {
        body = JSON.parse(text);
      } catch (_) {
        body = { detail: text };
      }
    }
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      if (typeof body.detail === 'string') {
        msg = body.detail;
      } else if (body.detail && typeof body.detail.message === 'string') {
        msg = body.detail.message;
      } else if (typeof body.message === 'string') {
        msg = body.message;
      }
      const error = new Error(msg);
      error.status = res.status;
      error.body = body;
      throw error;
    }
    return body;
  }

  function scriptEndpoint(profileKey) {
    return `/api/profiles/${encodeURIComponent(profileKey)}/script`;
  }

  function scriptResponseValue(body, profileKey) {
    const profile = (state.config.profiles || {})[profileKey] || {};
    return String(body.content ?? body.script ?? body.value ?? profile.script ?? '');
  }

  function scriptResponseRevision(body, profileKey) {
    const profile = (state.config.profiles || {})[profileKey] || {};
    const revision = body.revision ?? body.current_revision ?? body.version ?? profile.revision ?? null;
    return revision === null || revision === undefined ? null : revision;
  }

  function scriptResponseEditable(body) {
    return body && body.editable === true;
  }

  function isScriptDirty() {
    return Boolean(state.script.profile) && state.script.value !== state.script.savedValue;
  }

  function saveScriptDraft() {
    if (!state.script.profile) return;
    state.script.drafts[state.script.profile] = {
      value: state.script.value,
      savedValue: state.script.savedValue,
      revision: state.script.revision
    };
  }

  function clearScriptDraft(profileKey) {
    if (profileKey) delete state.script.drafts[profileKey];
  }

  function setScriptStatus(message, kind) {
    const status = document.getElementById('scriptStatus');
    if (!status) return;
    status.textContent = message;
    status.classList.remove('is-error', 'is-success', 'is-loading');
    if (kind) status.classList.add(`is-${kind}`);
  }

  function updateScriptEditorState() {
    const textarea = document.getElementById('scriptTextarea');
    const saveButton = document.getElementById('btnSaveScript');
    const reloadButton = document.getElementById('btnReloadScript');
    const badge = document.getElementById('scriptDirtyBadge');
    const readonlyBadge = document.getElementById('scriptReadOnlyBadge');
    const dirty = isScriptDirty();
    const editable = Boolean(state.script.editable);

    if (textarea) {
      if (textarea.value !== state.script.value) textarea.value = state.script.value;
      textarea.readOnly = !editable;
      textarea.setAttribute('aria-readonly', String(!editable));
      textarea.setAttribute('aria-label', state.script.profile
        ? `${state.script.profile} Profile Batch 启动脚本`
        : 'Profile Batch 启动脚本');
    }
    if (saveButton) {
      saveButton.disabled = !state.script.profile || !editable || !dirty || state.script.loading || state.script.saving;
      saveButton.textContent = state.script.saving ? '保存中…' : '保存脚本';
    }
    if (reloadButton) reloadButton.disabled = !state.script.profile || state.script.loading || state.script.saving;
    if (badge) {
      badge.hidden = !dirty;
      badge.textContent = dirty ? '未保存' : '已保存';
      badge.classList.toggle('is-clean', !dirty);
    }
    const tabDot = document.getElementById('scriptTabDirtyDot');
    if (tabDot) tabDot.hidden = !dirty;
    if (readonlyBadge) readonlyBadge.hidden = !state.script.profile || editable;
    renderScriptHighlight();
  }

  function highlightBatch(source) {
    const lines = String(source || '').split('\n');
    return lines.map((line) => {
      const leading = line.match(/^\s*/)[0];
      const rest = line.slice(leading.length);
      if (/^(?:rem(?:\s|$)|::)/i.test(rest)) {
        return `${escapeHtml(leading)}<span class="syntax-comment">${escapeHtml(rest)}</span>`;
      }

      const commentAt = rest.search(/(?:^|[&|])\s*(?:::|rem(?:\s|$))/i);
      const codePart = commentAt >= 0 ? rest.slice(0, commentAt) : rest;
      const commentPart = commentAt >= 0 ? rest.slice(commentAt) : '';
      let html = escapeHtml(codePart);
      html = html.replace(/(%~?[0-9A-Za-z_*?]+%|%%?[A-Za-z_][A-Za-z0-9_]*|%[0-9]+)/g,
        '<span class="syntax-variable">$1</span>');
      html = html.replace(/(^|[&|]\s*)(@?(?:call|cd|chcp|cls|copy|del|dir|echo|else|endlocal|exit|for|goto|if|pause|popd|pushd|set|setlocal|start|title|where))(?=\s|$)/gi,
        '$1<span class="syntax-keyword">$2</span>');
      if (commentPart) html += `<span class="syntax-comment">${escapeHtml(commentPart)}</span>`;
      return `${escapeHtml(leading)}${html}`;
    }).join('\n');
  }

  function renderScriptHighlight() {
    const code = document.getElementById('scriptHighlightCode');
    if (!code) return;
    code.innerHTML = `${highlightBatch(state.script.value)}\n`;
    syncScriptScroll();
  }

  function syncScriptScroll() {
    const textarea = document.getElementById('scriptTextarea');
    const highlight = document.getElementById('scriptHighlight');
    if (!textarea || !highlight) return;
    highlight.scrollTop = textarea.scrollTop;
    highlight.scrollLeft = textarea.scrollLeft;
  }

  function currentScriptPrefix() {
    const textarea = document.getElementById('scriptTextarea');
    if (!textarea) return null;
    const beforeCursor = state.script.value.slice(0, textarea.selectionStart);
    const line = beforeCursor.slice(beforeCursor.lastIndexOf('\n') + 1);
    const match = line.match(/^\s*[@]?([A-Za-z]*)$/);
    return match ? match[1] : null;
  }

  function setScriptSearchStatus(message, kind) {
    const status = document.getElementById('scriptSearchStatus');
    if (!status) return;
    status.textContent = message;
    status.classList.remove('is-error', 'is-success');
    if (kind) status.classList.add(`is-${kind}`);
  }

  function resetScriptSearch(clearQuery = false) {
    state.script.searchMatches = [];
    state.script.searchIndex = -1;
    if (clearQuery) {
      state.script.searchQuery = '';
      const input = document.getElementById('scriptSearchInput');
      if (input) input.value = '';
    }
    setScriptSearchStatus('输入文本后点击确定');
  }

  function invalidateScriptSearch() {
    state.script.searchQuery = '';
    state.script.searchMatches = [];
    state.script.searchIndex = -1;
    if (state.script.searchVisible) setScriptSearchStatus('输入文本后点击确定');
  }

  function scheduleHideScriptSearch() {
    if (state.script.searchHideTimer) clearTimeout(state.script.searchHideTimer);
    state.script.searchHideTimer = setTimeout(() => {
      const editor = document.getElementById('scriptEditor');
      const activeElement = document.activeElement;
      if (editor && !editor.matches(':hover') && !editor.contains(activeElement)) hideScriptSearch(false);
      state.script.searchHideTimer = null;
    }, 160);
  }

  function showScriptSearch(focusInput = true) {
    const bar = document.getElementById('scriptSearchBar');
    const input = document.getElementById('scriptSearchInput');
    if (!bar || !input) return;
    if (state.script.searchHideTimer) clearTimeout(state.script.searchHideTimer);
    state.script.searchVisible = true;
    bar.hidden = false;
    if (focusInput) {
      input.focus();
      input.select();
    }
  }

  function hideScriptSearch(restoreEditorFocus = true) {
    const bar = document.getElementById('scriptSearchBar');
    const textarea = document.getElementById('scriptTextarea');
    state.script.searchVisible = false;
    state.script.suppressSearchFocus = true;
    if (bar) bar.hidden = true;
    if (state.script.searchHideTimer) {
      clearTimeout(state.script.searchHideTimer);
      state.script.searchHideTimer = null;
    }
    if (restoreEditorFocus && textarea && !textarea.readOnly) textarea.focus();
  }

  function collectScriptSearchMatches(query) {
    const matches = [];
    if (!query) return matches;
    const source = state.script.value;
    let offset = 0;
    while (offset <= source.length - query.length) {
      const start = source.indexOf(query, offset);
      if (start === -1) break;
      matches.push({ start, end: start + query.length });
      offset = start + Math.max(query.length, 1);
    }
    return matches;
  }

  function selectScriptSearchMatch(index) {
    const textarea = document.getElementById('scriptTextarea');
    const match = state.script.searchMatches[index];
    if (!textarea || !match) return false;
    state.script.searchIndex = index;
    textarea.focus();
    textarea.setSelectionRange(match.start, match.end);
    syncScriptScroll();
    setScriptSearchStatus(`第 ${index + 1}/${state.script.searchMatches.length} 个匹配`, 'success');
    return true;
  }

  function searchScript(direction = 1) {
    const input = document.getElementById('scriptSearchInput');
    if (!input) return false;
    const query = input.value;
    const previousQuery = state.script.searchQuery;
    state.script.searchQuery = query;
    hideScriptCompletions();
    if (!query) {
      resetScriptSearch();
      setScriptSearchStatus('请输入搜索内容', 'error');
      input.focus();
      return false;
    }
    const queryChanged = query !== previousQuery;
    if (queryChanged) {
      state.script.searchMatches = collectScriptSearchMatches(query);
      state.script.searchIndex = direction > 0 ? -1 : state.script.searchMatches.length;
    }
    if (state.script.searchMatches.length === 0) {
      setScriptSearchStatus('未找到匹配', 'error');
      input.focus();
      return false;
    }
    const nextIndex = (state.script.searchIndex + direction + state.script.searchMatches.length)
      % state.script.searchMatches.length;
    return selectScriptSearchMatch(nextIndex);
  }

  function hideScriptCompletions() {
    const list = document.getElementById('scriptCompletionList');
    if (list) list.hidden = true;
    state.script.completions = [];
    state.script.completionIndex = 0;
  }

  function renderScriptCompletions() {
    const list = document.getElementById('scriptCompletionList');
    if (!list) return;
    list.innerHTML = state.script.completions.map((item, index) => `
      <li role="option" aria-selected="${index === state.script.completionIndex ? 'true' : 'false'}" class="script-completion-item${index === state.script.completionIndex ? ' is-active' : ''}" data-completion-index="${index}">
        <strong>${escapeHtml(item.label)}</strong><span>${escapeHtml(item.detail)}</span>
      </li>`).join('');
    list.hidden = state.script.completions.length === 0;
  }

  function showScriptCompletions(prefix) {
    if (prefix === null || prefix === undefined) {
      hideScriptCompletions();
      return;
    }
    const normalized = String(prefix).toLowerCase();
    state.script.completions = BATCH_COMPLETIONS.filter((item) => !normalized || item.label.startsWith(normalized));
    state.script.completionIndex = 0;
    renderScriptCompletions();
  }

  function insertScriptCompletion(index) {
    const textarea = document.getElementById('scriptTextarea');
    const item = state.script.completions[index];
    if (!textarea || !item) return false;
    const cursor = textarea.selectionStart;
    const before = state.script.value.slice(0, cursor);
    const lineStart = before.lastIndexOf('\n') + 1;
    const linePrefix = before.slice(lineStart);
    const commandMatch = linePrefix.match(/^(\s*@?)([A-Za-z]*)$/);
    if (!commandMatch) return false;
    const tokenStart = lineStart + commandMatch[1].length;
    const replacement = item.insert;
    state.script.value = `${state.script.value.slice(0, tokenStart)}${replacement}${state.script.value.slice(cursor)}`;
    textarea.value = state.script.value;
    const newCursor = tokenStart + replacement.length;
    textarea.setSelectionRange(newCursor, newCursor);
    saveScriptDraft();
    updateScriptEditorState();
    hideScriptCompletions();
    return true;
  }

  function isCurrentScriptLoad(requestId, profileKey) {
    return requestId === state.script.loadSequence && state.script.profile === profileKey;
  }

  async function loadProfileScript(profileKey, options = {}) {
    if (state.script.loadController) state.script.loadController.abort();
    const requestId = ++state.script.loadSequence;

    if (!profileKey) {
      state.script.profile = '';
      state.script.value = '';
      state.script.savedValue = '';
      state.script.revision = null;
      state.script.editable = false;
      state.script.loading = false;
      state.script.saving = false;
      state.script.savingProfile = '';
      state.script.loadController = null;
      updateScriptEditorState();
      setScriptStatus('没有可加载的 Profile');
      return false;
    }

    const draft = state.script.drafts[profileKey];
    const controller = new AbortController();
    state.script.loadController = controller;
    state.script.profile = profileKey;
    invalidateScriptSearch();
    state.script.value = draft && !options.force ? draft.value : '';
    state.script.savedValue = draft && !options.force ? (draft.savedValue ?? '') : '';
    state.script.revision = draft && !options.force ? (draft.revision ?? null) : null;
    state.script.editable = false;
    state.script.loading = true;
    state.script.saving = false;
    state.script.savingProfile = '';
    state.script.conflict = false;
    updateScriptEditorState();
    setScriptStatus(`正在加载 ${profileKey} 脚本…`, 'loading');

    try {
      const body = await requestJson(scriptEndpoint(profileKey), {
        headers: { Accept: 'application/json' },
        cache: 'no-store',
        signal: controller.signal
      });
      if (!isCurrentScriptLoad(requestId, profileKey)) return false;

      // Auto-parsed launch-param hints (scripts forwarding %* with known flags)
      if (!getDeclaredLaunchParams().length && Array.isArray(body.launch_param_hints) && body.launch_param_hints.length) {
        renderLaunchParams(body.launch_param_hints);
      }

      const serverValue = scriptResponseValue(body, profileKey);
      const serverRevision = scriptResponseRevision(body, profileKey);
      state.script.editable = scriptResponseEditable(body);
      if (draft && !options.force) {
        state.script.value = draft.value;
        state.script.savedValue = draft.savedValue ?? serverValue;
        state.script.revision = draft.revision ?? serverRevision;
      } else {
        state.script.value = serverValue;
        state.script.savedValue = serverValue;
        state.script.revision = serverRevision;
        clearScriptDraft(profileKey);
      }
      state.script.loading = false;
      state.script.loadController = null;
      updateScriptEditorState();
      if (!state.script.editable) {
        setScriptStatus('当前脚本为只读状态，无法保存', 'success');
      } else {
        setScriptStatus(isScriptDirty() ? '已恢复本地未保存草稿' : `已加载 ${profileKey} 脚本`, isScriptDirty() ? 'loading' : 'success');
      }
      return true;
    } catch (e) {
      if (!isCurrentScriptLoad(requestId, profileKey)) return false;
      state.script.loading = false;
      state.script.loadController = null;
      updateScriptEditorState();
      if (e.name === 'AbortError') return false;
      setScriptStatus(`脚本加载失败：${e.message}`, 'error');
      return false;
    }
  }

  function updateSavedScriptDraft(profileKey, requestContent, savedValue, revision) {
    const draft = state.script.drafts[profileKey];
    if (!draft) return;
    draft.savedValue = savedValue;
    draft.revision = revision;
    state.script.drafts[profileKey] = draft;
    if (draft.value === requestContent && draft.value === savedValue) clearScriptDraft(profileKey);
  }

  async function saveProfileScript() {
    if (state.script.saving || state.script.loading || !state.script.profile || !state.script.editable || !isScriptDirty()) return false;
    const profileKey = state.script.profile;
    const requestContent = state.script.value;
    const requestRevision = state.script.revision;
    const requestId = ++state.script.saveSequence;
    state.script.saving = true;
    state.script.savingProfile = profileKey;
    state.script.latestSaveByProfile[profileKey] = requestId;
    updateScriptEditorState();
    setScriptStatus('正在保存脚本…', 'loading');
    try {
      const body = await requestJson(scriptEndpoint(profileKey), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content: requestContent, expected_revision: requestRevision })
      });
      const savedValue = scriptResponseValue(body, profileKey);
      const savedRevision = scriptResponseRevision(body, profileKey);
      updateSavedScriptDraft(profileKey, requestContent, savedValue, savedRevision);

      const isCurrentSave = state.script.profile === profileKey
        && state.script.savingProfile === profileKey
        && state.script.saveSequence === requestId;
      if (isCurrentSave) {
        const hasNewEdits = state.script.value !== requestContent;
        state.script.savedValue = savedValue;
        state.script.revision = savedRevision;
        state.script.editable = scriptResponseEditable(body);
        if (!hasNewEdits) state.script.value = savedValue;
        state.script.saving = false;
        state.script.savingProfile = '';
        state.script.conflict = false;
        if (!hasNewEdits) clearScriptDraft(profileKey);
        else saveScriptDraft();
        updateScriptEditorState();
        setScriptStatus(hasNewEdits ? '脚本已保存，保留保存后的新修改' : '脚本已保存', 'success');
      }
      return true;
    } catch (e) {
      const isCurrentSave = state.script.profile === profileKey
        && state.script.savingProfile === profileKey
        && state.script.saveSequence === requestId;
      if (!isCurrentSave) return false;
      state.script.saving = false;
      state.script.savingProfile = '';
      if (e.status === 409) {
        state.script.conflict = true;
        const detail = e.body && e.body.detail;
        const latestRevision = (e.body && (e.body.current_revision ?? e.body.revision ?? e.body.version))
          || (detail && (detail.current_revision ?? detail.revision));
        if (latestRevision !== undefined && latestRevision !== null) state.script.serverRevision = latestRevision;
        setScriptStatus('保存冲突：服务器脚本已更新，请重新加载后再保存。', 'error');
      } else {
        setScriptStatus(`脚本保存失败：${e.message}`, 'error');
      }
      updateScriptEditorState();
      return false;
    }
  }

  function confirmDiscardScriptDraft() {
    if (!isScriptDirty()) return true;
    return window.confirm('当前 Profile 有未保存的脚本修改，确定切换并保留草稿吗？');
  }

  function captureScriptDraftBeforeUnload(event) {
    if (!isScriptDirty()) return;
    saveScriptDraft();
    event.preventDefault();
    event.returnValue = '';
  }

  async function onProfileChange(newProfileKey) {
    const previousProfile = state.selectedProfile;
    if (previousProfile && previousProfile !== newProfileKey && !confirmDiscardScriptDraft()) {
      const profileSelect = document.getElementById('profileSelect');
      if (profileSelect) profileSelect.value = previousProfile;
      return false;
    }
    if (previousProfile && previousProfile !== newProfileKey) saveScriptDraft();
    resetScriptSearch(true);
    state.selectedProfile = newProfileKey;
    applyProfileDefaultGpu();
    renderConfigControls();
    renderLaunchParams(getDeclaredLaunchParams());
    await loadProfileScript(newProfileKey);
    return true;
  }

  async function fetchConfig() {
    try {
      state.config = await requestJson('/api/config');
      const profileKeys = getSortedProfileKeys(state.config.profiles);
      if (profileKeys.length > 0 && (!state.selectedProfile || !state.config.profiles[state.selectedProfile])) {
        state.selectedProfile = profileKeys[0];
      } else if (profileKeys.length === 0) {
        state.selectedProfile = '';
      }
      applyProfileDefaultGpu();
      renderConfigControls();
      renderLaunchParams(getDeclaredLaunchParams());
      await loadProfileScript(state.selectedProfile);
    } catch (e) {
      console.error('获取配置失败', e);
      renderErrors([`获取配置失败: ${e.message}`]);
    }
  }

  function applyProfileDefaultGpu() {
    const profiles = state.config.profiles || {};
    const gpus = state.config.gpus || {};
    const currentProfile = profiles[state.selectedProfile];

    if (currentProfile && currentProfile.default_gpu && gpus[currentProfile.default_gpu]) {
      state.selectedGpu = currentProfile.default_gpu;
      return;
    }

    const gpuKeys = Object.keys(gpus);
    if (gpuKeys.length > 0) {
      state.selectedGpu = gpuKeys[0];
    } else {
      state.selectedGpu = '';
    }
  }

  async function fetchStatus() {
    try {
      state.status = await requestJson('/api/status');
      render();
      if (state.expandedGpu !== null) await fetchGpuProcesses(state.expandedGpu, { silent: true });
    } catch (e) {
      console.error('获取状态失败', e);
      renderErrors([`获取状态失败: ${e.message}`]);
    }
  }

  function gpuProcessEndpoint(gpuIndex) {
    return `/api/gpus/${encodeURIComponent(gpuIndex)}/processes`;
  }

  async function fetchGpuProcesses(gpuIndex, options = {}) {
    const requestId = ++state.gpuProcessRequestId;
    if (!options.silent) {
      state.gpuProcessLoading[gpuIndex] = true;
      state.gpuProcessErrors[gpuIndex] = '';
      renderGpus();
    }
    try {
      const result = await requestJson(gpuProcessEndpoint(gpuIndex));
      if (requestId !== state.gpuProcessRequestId || state.expandedGpu !== gpuIndex) return;
      state.gpuProcesses[gpuIndex] = result.processes || [];
      state.gpuProcessErrors[gpuIndex] = (result.errors || []).join('；');
    } catch (e) {
      if (requestId !== state.gpuProcessRequestId || state.expandedGpu !== gpuIndex) return;
      state.gpuProcesses[gpuIndex] = [];
      state.gpuProcessErrors[gpuIndex] = e.message || '读取 GPU 进程失败';
    } finally {
      if (requestId === state.gpuProcessRequestId) {
        state.gpuProcessLoading[gpuIndex] = false;
        renderGpus();
      }
    }
  }

  function closeGpuContextMenu() {
    state.gpuContextMenu = { open: false, gpuIndex: null, process: null, x: 0, y: 0 };
    const menu = document.getElementById('gpuContextMenu');
    if (menu) menu.hidden = true;
  }

  function openGpuContextMenu(event, gpuIndex, process) {
    event.preventDefault();
    event.stopPropagation();
    const menu = document.getElementById('gpuContextMenu');
    if (!menu) return;
    const menuWidth = 132;
    const menuHeight = 42;
    const x = Math.max(8, Math.min(event.clientX, window.innerWidth - menuWidth - 8));
    const y = Math.max(8, Math.min(event.clientY, window.innerHeight - menuHeight - 8));
    state.gpuContextMenu = { open: true, gpuIndex, process, x, y };
    const killButton = document.getElementById('gpuKillProcess');
    if (killButton) {
      killButton.disabled = process.can_kill === false;
      killButton.textContent = process.can_kill === false ? (process.kill_reason || '不可结束') : '强制结束';
    }
    menu.style.left = `${x}px`;
    menu.style.top = `${y}px`;
    menu.hidden = false;
  }

  async function killSelectedGpuProcess() {
    const target = state.gpuContextMenu.process;
    const gpuIndex = state.gpuContextMenu.gpuIndex;
    if (!target || gpuIndex === null || state.gpuKillPending) return;
    const label = target.name || target.executable || '目标进程';
    if (!window.confirm(`确认强制结束 ${label} (PID ${target.pid})？`)) {
      closeGpuContextMenu();
      return;
    }
    state.gpuKillPending = true;
    const button = document.getElementById('gpuKillProcess');
    if (button) {
      button.disabled = true;
      button.textContent = '结束中…';
    }
    try {
      await requestJson(`/api/gpus/${encodeURIComponent(gpuIndex)}/processes/${encodeURIComponent(target.pid)}/kill`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ create_time: target.create_time })
      });
      closeGpuContextMenu();
      await fetchStatus();
    } catch (e) {
      state.gpuProcessErrors[gpuIndex] = e.message || '强制结束失败';
      closeGpuContextMenu();
      renderGpus();
    } finally {
      state.gpuKillPending = false;
    }
  }

  function toggleGpuProcesses(gpuIndex) {
    closeGpuContextMenu();
    if (state.expandedGpu === gpuIndex) {
      state.expandedGpu = null;
      state.gpuProcessRequestId += 1;
      renderGpus();
      return;
    }
    state.expandedGpu = gpuIndex;
    state.gpuProcesses[gpuIndex] = state.gpuProcesses[gpuIndex] || [];
    fetchGpuProcesses(gpuIndex);
  }

  function onGpuChange(newGpuKey) {
    state.selectedGpu = newGpuKey;
    updateLaunchDefaultsBar();
  }

  async function startInstance(options = {}) {
    if (state.isStarting && !options.isRetry) return;
    const targetProfile = options.profileKey || state.selectedProfile;
    if (!targetProfile) {
      alert('请先选择需要启动的 Profile 预设');
      return;
    }
    const isUsingSelected = targetProfile === state.selectedProfile;
    const profileCfg = (state.config.profiles && state.config.profiles[targetProfile]) || {};
    const targetGpu = isUsingSelected
      ? (state.selectedGpu || undefined)
      : (profileCfg.default_gpu || state.selectedGpu || undefined);
    const targetParams = isUsingSelected ? collectLaunchParams() : undefined;

    state.isStarting = true;
    updateStartButtonState();
    renderProfilePickerList();
    try {
      const payload = {
        profile: targetProfile,
        gpu: targetGpu,
        force_clean_port: Boolean(options.force_clean_port),
        expected_port_pid: options.expected_port_pid !== undefined ? options.expected_port_pid : undefined,
        params: targetParams
      };
      await requestJson('/api/instances/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      recordRecentProfile(targetProfile);
      await fetchStatus();
    } catch (e) {
      const detail = e.body?.detail;
      if (e.status === 409 && detail && detail.conflict === 'port_in_use') {
        const port = detail.port;
        const pid = detail.pid;
        const name = detail.name || '未知进程';
        const canClean = detail.can_force_clean !== false && pid !== null && pid !== undefined;

        if (canClean) {
          const confirmMsg = `【检测到端口冲突】\n` +
            `目标端口 ${port} 已被外部进程占用：\n` +
            `• 进程名: ${name}\n` +
            `• 进程 PID: ${pid}\n\n` +
            `是否由 RuntimeDeck 终止该占用进程并重新拉起服务？`;
          if (window.confirm(confirmMsg)) {
            // User explicitly confirmed: retry with force_clean_port
            return await startInstance({
              profileKey: targetProfile,
              isRetry: true,
              force_clean_port: true,
              expected_port_pid: pid
            });
          }
          return;
        } else {
          alert(`【端口占用警告】\n目标端口 ${port} 已被系统或受保护进程占用 (${name})，无法自动清理，请更换端口或手动释放。`);
          return;
        }
      }
      alert('启动失败: ' + e.message);
    } finally {
      state.isStarting = false;
      updateStartButtonState();
      renderProfilePickerList();
    }
  }

  async function stopInstance(id, name) {
    if (state.isStopping) return;
    const confirmed = window.confirm(`确认关闭实例: ${name}?`);
    if (!confirmed) return;

    state.isStopping = true;
    try {
      const result = await requestJson(`/api/instances/${encodeURIComponent(id)}/stop`, {
        method: 'POST'
      });
      if (result.status === 'stale_cleaned') {
        alert(result.message || '实例状态已过期，已安全清理记录');
      }
      await fetchStatus();
    } catch (e) {
      alert('停止失败: ' + e.message);
    } finally {
      state.isStopping = false;
    }
  }

  async function deleteCurrentProfile() {
    const profileKey = state.selectedProfile;
    if (!profileKey) {
      alert('请先选择需要删除的 Profile 预设');
      return;
    }
    const profileCfg = (state.config.profiles && state.config.profiles[profileKey]) || null;
    const profileName = (profileCfg && profileCfg.name) || profileKey;

    const confirmed = window.confirm(
      `确定要删除 Profile 配置项「${profileName}」吗？\n\n此操作将从 runtimes.json 中移除该配置，但会保留磁盘上的脚本文件。`
    );
    if (!confirmed) return;

    const btnDelete = document.getElementById('btnDeleteProfile');
    if (btnDelete) btnDelete.disabled = true;

    try {
      const result = await requestJson(`/api/profiles/${encodeURIComponent(profileKey)}`, {
        method: 'DELETE'
      });
      alert(result.message || `已成功删除 Profile「${profileName}」配置项`);
      delete state.script.drafts[profileKey];
      delete state.script.latestSaveByProfile[profileKey];
      state.selectedProfile = '';
      await fetchConfig();
      await fetchStatus();
    } catch (e) {
      const detail = e.body?.detail;
      const message = typeof detail === 'string' ? detail : (detail?.message || e.message);
      alert('删除失败: ' + message);
    } finally {
      if (btnDelete) {
        btnDelete.disabled = !state.selectedProfile || Object.keys(state.config.profiles || {}).length === 0;
      }
    }
  }

  function renderErrors(overrideErrors) {
    const errorContainer = document.getElementById('errorContainer');
    if (!errorContainer) return;
    const errors = overrideErrors || state.status.errors || [];
    if (!errors || errors.length === 0) {
      errorContainer.innerHTML = '';
      errorContainer.style.display = 'none';
      return;
    }

    errorContainer.style.display = 'flex';
    errorContainer.innerHTML = errors
      .map(
        (err) => `
        <div class="error-item">
          <span>⚠️</span>
          <span>${escapeHtml(err)}</span>
        </div>`
      )
      .join('');
  }

  function renderGpuProcessPanel(gpu) {
    const gpuIndex = gpu.index;
    if (state.expandedGpu !== gpuIndex) return '';
    if (state.gpuProcessLoading[gpuIndex]) {
      return '<div class="gpu-process-panel"><div class="gpu-process-state">正在读取 GPU 进程…</div></div>';
    }
    const error = state.gpuProcessErrors[gpuIndex];
    const processes = state.gpuProcesses[gpuIndex] || [];
    const errorHtml = error ? `<div class="gpu-process-state is-error">${escapeHtml(error)}</div>` : '';
    const rows = processes.map((process) => `
      <div class="gpu-process-row" data-gpu-process-pid="${escapeHtml(process.pid)}" tabindex="0" aria-label="${escapeHtml(process.name || process.executable || 'GPU 进程')} PID ${escapeHtml(process.pid)}">
        <span class="gpu-process-name" title="${escapeHtml(process.executable || process.name || '')}">${escapeHtml(process.name || process.executable || '未知进程')}</span>
        <span class="gpu-process-meta">PID ${escapeHtml(process.pid)}</span>
        <span class="gpu-process-meta">${process.used_mb === null || process.used_mb === undefined ? '显存未知' : `${escapeHtml(process.used_mb)} MB`}</span>
      </div>`).join('');
    const emptyHtml = !error && processes.length === 0 ? '<div class="gpu-process-state">当前没有检测到 CUDA 计算进程</div>' : '';
    return `<div class="gpu-process-panel" id="gpu-processes-${escapeHtml(gpuIndex)}" role="region" aria-label="GPU ${escapeHtml(gpuIndex)} 进程列表">
      <div class="gpu-process-heading"><span>正在使用 GPU 的进程</span><span class="gpu-process-hint">右键进程可强制结束</span></div>
      ${errorHtml}${emptyHtml}<div class="gpu-process-list">${rows}</div>
    </div>`;
  }

  function renderMemoryCard() {
    const mem = state.status.memory;
    if (!mem || typeof mem !== 'object') return '';
    const usedGb = (mem.used_mb / 1024).toFixed(1);
    const totalGb = (mem.total_mb / 1024).toFixed(1);
    const freeGb = (mem.free_mb / 1024).toFixed(1);
    const percent = Math.min(100, Math.max(0, Math.round(mem.percent)));
    return `
      <div class="gpu-card memory-card" tabindex="-1" role="region" aria-label="系统内存指标">
        <div class="gpu-card-header">
          <span class="gpu-name">系统内存 (RAM)</span>
          <span class="gpu-mem">${usedGb}G / ${totalGb}G</span>
        </div>
        <div class="progress-bar-bg">
          <div class="progress-bar-fill" style="width: ${percent}%;"></div>
        </div>
        <div class="gpu-card-footer">
          <span>使用率: ${escapeHtml(mem.percent)}%</span>
          <span>可用: ${freeGb}G</span>
        </div>
      </div>`;
  }

  function renderGpus() {
    const gpuContainer = document.getElementById('gpuContainer');
    if (!gpuContainer) return;

    const gpus = state.status.gpus || [];
    const memoryCardHtml = renderMemoryCard();

    if (gpus.length === 0) {
      gpuContainer.innerHTML = memoryCardHtml + `
        <div class="gpu-card" style="grid-column: 1 / -1; text-align: center; color: var(--text-muted);">
          未检测到可用的 NVIDIA GPU 设备或驱动监控未就绪
        </div>`;
      return;
    }

    const gpuCardsHtml = gpus
      .map((gpu) => {
        const usedGb = (gpu.used_mb / 1024).toFixed(1);
        const totalGb = (gpu.total_mb / 1024).toFixed(1);
        const freeGb = Math.max(0, (gpu.total_mb - gpu.used_mb) / 1024).toFixed(1);
        const percent = gpu.total_mb > 0 ? Math.min(100, Math.round((gpu.used_mb / gpu.total_mb) * 100)) : 0;
        const expanded = state.expandedGpu === gpu.index;
        return `
        <div class="gpu-card ${expanded ? 'is-expanded' : ''}" data-gpu-index="${escapeHtml(gpu.index)}" tabindex="0" role="button" aria-expanded="${expanded}" aria-controls="gpu-processes-${escapeHtml(gpu.index)}">
          <div class="gpu-card-header">
            <span class="gpu-name">GPU ${escapeHtml(gpu.index)}: ${escapeHtml(gpu.name)}</span>
            <span class="gpu-mem">${usedGb}G / ${totalGb}G</span>
          </div>
          <div class="progress-bar-bg">
            <div class="progress-bar-fill" style="width: ${percent}%;"></div>
          </div>
          <div class="gpu-card-footer">
            <span>利用率: ${escapeHtml(gpu.util_percent)}%</span>
            <span>空闲: ${freeGb}G</span>
          </div>
          ${renderGpuProcessPanel(gpu)}
        </div>`;
      })
      .join('');

    gpuContainer.innerHTML = memoryCardHtml + gpuCardsHtml;

    gpuContainer.querySelectorAll('[data-gpu-index]').forEach((card) => {
      const gpuIndex = Number(card.getAttribute('data-gpu-index'));
      card.addEventListener('click', (event) => {
        if (event.target.closest('.gpu-process-row')) return;
        toggleGpuProcesses(gpuIndex);
      });
      card.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          toggleGpuProcesses(gpuIndex);
        }
      });
      card.querySelectorAll('.gpu-process-row').forEach((row) => {
        const pid = Number(row.getAttribute('data-gpu-process-pid'));
        const process = (state.gpuProcesses[gpuIndex] || []).find((item) => item.pid === pid);
        if (!process) return;
        row.addEventListener('contextmenu', (event) => openGpuContextMenu(event, gpuIndex, process));
      });
    });
  }

  function renderInstanceDetailCard(id, inst) {
    const statusClass = 'alive';
    const profileCfg = (state.config.profiles && state.config.profiles[inst.profile]) || null;
    const managedCfg = (profileCfg && profileCfg.managed_process) || null;

    const processRole = inst.process_role || (managedCfg && (managedCfg.process_role || managedCfg.role)) || 'AI 运行时';
    const executable = inst.managed_executable || (managedCfg && managedCfg.executable) || inst.executable || '未知';
    const managedPid = inst.managed_pid || inst.pid;
    const launcherPid = inst.launcher_pid || (inst.managed_pid && inst.pid && inst.pid !== inst.managed_pid ? inst.pid : null);

    const modelId = inst.model_id || (profileCfg && profileCfg.model_id) || '未知';
    const contextSize = inst.context_size || (profileCfg && profileCfg.context_size) || '未知';
    const kvQuant = inst.kv_quant || (profileCfg && profileCfg.kv_quant) || '未知';
    const port = inst.port || (profileCfg && profileCfg.port) || '未知';
    const launchMode = inst.launch_params && inst.launch_params.mode ? String(inst.launch_params.mode) : '';
    const launchModeBadgeHtml = launchMode
      ? `<span class="badge badge-blue">${escapeHtml(launchMode)}</span>`
      : '';

    let launcherPidHtml = '';
    if (launcherPid) {
      launcherPidHtml = `<span>启动器 PID: <span class="meta-value font-mono">${escapeHtml(launcherPid)}</span></span>`;
    }

    let memoryRssHtml = '';
    if (inst.memory_rss_mb !== null && inst.memory_rss_mb !== undefined) {
      const rssGb = (inst.memory_rss_mb / 1024).toFixed(1);
      const memStr = inst.memory_rss_mb >= 1024 ? `${rssGb} GB (${inst.memory_rss_mb} MB)` : `${inst.memory_rss_mb} MB`;
      memoryRssHtml = `<span>物理内存(RSS): <span class="meta-value font-mono">${escapeHtml(memStr)}</span></span>`;
    }

    return `
      <div class="instance-item">
        <div class="instance-info">
          <div class="instance-title-row ${statusClass}">
            <span class="status-dot ${statusClass}"></span>
            <span class="instance-name">${escapeHtml(inst.name || id)}</span>
            ${launchModeBadgeHtml}
          </div>
          <div class="instance-meta">
            <div class="instance-meta-row">
              <span>GPU: <span class="meta-value">${escapeHtml(inst.gpu || '未知')}</span></span>
              <span>端口: <span class="meta-value font-mono">${escapeHtml(port)}</span></span>
              <span>进程角色: <span class="meta-value">${escapeHtml(processRole)}</span></span>
              <span>模型ID: <span class="meta-value font-mono">${escapeHtml(modelId)}</span></span>
              <span>上下文: <span class="meta-value">${escapeHtml(contextSize)}</span></span>
              <span>KV量化: <span class="meta-value">${escapeHtml(kvQuant)}</span></span>
            </div>
            <div class="instance-meta-row">
              <span>可执行文件: <span class="meta-value font-mono">${escapeHtml(executable)}</span></span>
              ${memoryRssHtml}
              <span>受管进程 PID: <span class="meta-value font-mono">${escapeHtml(managedPid)}</span></span>
              ${launcherPidHtml}
              <span>启动时间: <span class="meta-value">${escapeHtml(inst.started_at || '未知')}</span></span>
            </div>
          </div>
        </div>
        <button class="btn-stop" data-id="${escapeHtml(id)}" data-name="${escapeHtml(inst.name || id)}">
          关闭实例
        </button>
      </div>`;
  }

  function renderInstances() {
    const instanceContainer = document.getElementById('instanceContainer');
    const countBadge = document.getElementById('instanceCountBadge');
    if (!instanceContainer) return;

    const instances = state.status.instances || {};
    const keys = Object.keys(instances);

    if (countBadge) {
      countBadge.textContent = `${keys.length} 运行中`;
    }

    if (keys.length === 0) {
      instanceContainer.innerHTML = `
        <div class="empty-state">当前没有运行中的 AI 进程实例</div>`;
      return;
    }

    instanceContainer.innerHTML = `
      <div class="instance-list">
        ${keys.map((id) => renderInstanceDetailCard(id, instances[id])).join('')}
      </div>`;

    instanceContainer.querySelectorAll('.btn-stop').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.getAttribute('data-id');
        const name = btn.getAttribute('data-name');
        stopInstance(id, name);
      });
    });
  }

  function renderProfileQuickSection() {
    const section = document.getElementById('profileQuickSection');
    const container = document.getElementById('profileQuickChips');
    if (!section || !container) return;

    const profiles = state.config.profiles || {};
    const orderedKeys = [];
    const seen = new Set();

    state.pinnedProfiles.forEach((key) => {
      if (profiles[key] && !seen.has(key)) {
        seen.add(key);
        orderedKeys.push({ key, pinned: true });
      }
    });
    state.recentProfiles.forEach((key) => {
      if (profiles[key] && !seen.has(key) && orderedKeys.length < 5) {
        seen.add(key);
        orderedKeys.push({ key, pinned: false });
      }
    });

    if (orderedKeys.length === 0) {
      section.hidden = true;
      container.innerHTML = '';
      return;
    }

    const runningMap = getRunningPortMap();
    section.hidden = false;
    container.innerHTML = orderedKeys
      .map(({ key, pinned }) => {
        const meta = extractProfileMeta(key, profiles[key]);
        const isSelected = key === state.selectedProfile;
        const isRunning = Boolean(runningMap.byProfile[key] && runningMap.byProfile[key].length);
        const prefix = pinned ? '★' : '🕒';
        const metaBits = [meta.gpu || '', meta.port ? `:${meta.port}` : ''].filter(Boolean).join(' ');
        const statusDot = isRunning ? '<span class="status-dot alive" aria-label="运行中"></span>' : '';
        return `
          <button type="button" class="profile-quick-chip ${isSelected ? 'is-selected' : ''}" data-quick-profile="${escapeHtml(key)}" title="${escapeHtml(meta.name)}">
            ${statusDot}
            <span>${prefix}</span>
            <span class="profile-quick-chip-name">${escapeHtml(meta.name)}</span>
            ${metaBits ? `<span class="profile-quick-chip-meta">${escapeHtml(metaBits)}</span>` : ''}
          </button>`;
      })
      .join('');

    container.querySelectorAll('[data-quick-profile]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.getAttribute('data-quick-profile');
        if (key && key !== state.selectedProfile) onProfileChange(key);
      });
    });
  }

  function renderProfileFilterChips() {
    const container = document.getElementById('profileFilterChips');
    if (!container) return;

    const gpus = state.config.gpus || {};
    const gpuKeys = Object.keys(gpus);
    const filter = state.profileFilter || {};

    const gpuChips = [
      { value: 'all', label: '全部显卡' },
      ...gpuKeys.map((key) => ({ value: key, label: `RTX ${key}` }))
    ];
    const capChips = [
      { value: 'all', label: '全部类型' },
      { value: 'Vision', label: 'Vision' },
      { value: 'Text', label: 'Text' },
      { value: 'Strata', label: 'Strata' },
      { value: 'llama.cpp', label: 'llama.cpp' },
      { value: '绘图', label: '绘图' }
    ];

    const gpuHtml = gpuChips
      .map((chip) => {
        const active = (filter.gpu || 'all') === chip.value;
        return `<button type="button" class="filter-chip ${active ? 'is-active' : ''}" data-filter-gpu="${escapeHtml(chip.value)}" aria-pressed="${active}">${escapeHtml(chip.label)}</button>`;
      })
      .join('');

    const capHtml = capChips
      .map((chip) => {
        const active = (filter.capability || 'all') === chip.value;
        return `<button type="button" class="filter-chip ${active ? 'is-active' : ''}" data-filter-cap="${escapeHtml(chip.value)}" aria-pressed="${active}">${escapeHtml(chip.label)}</button>`;
      })
      .join('');

    container.innerHTML = `
      <div class="segmented-control" role="group" aria-label="显卡筛选">${gpuHtml}</div>
      <div class="segmented-control" role="group" aria-label="能力与引擎筛选">${capHtml}</div>`;

    container.querySelectorAll('[data-filter-gpu]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextVal = btn.getAttribute('data-filter-gpu') || 'all';
        state.profileFilter.gpu = state.profileFilter.gpu === nextVal && nextVal !== 'all' ? 'all' : nextVal;
        renderProfileFilterChips();
        renderProfilePickerList();
      });
    });

    container.querySelectorAll('[data-filter-cap]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const nextVal = btn.getAttribute('data-filter-cap') || 'all';
        state.profileFilter.capability = state.profileFilter.capability === nextVal && nextVal !== 'all' ? 'all' : nextVal;
        renderProfileFilterChips();
        renderProfilePickerList();
      });
    });
  }

  function renderProfileBadges(meta, runningMap, options = {}) {
    const specs = [];
    if (options.includeEngine && meta.engine) {
      specs.push(escapeHtml(meta.engine));
    }
    if (meta.tags && meta.tags.includes('Dual-GPU')) {
      specs.push('Dual-GPU');
    } else if (meta.gpu) {
      specs.push(`RTX ${escapeHtml(meta.gpu)}`);
    }

    const hasVision = meta.modalities.includes('Vision');
    const hasText = meta.modalities.includes('Text');
    if (hasVision && hasText) {
      specs.push('<span class="profile-spec-accent">Vision / Text</span>');
    } else if (hasVision) {
      specs.push('<span class="profile-spec-accent">Vision</span>');
    } else if (meta.modalities.includes('绘图')) {
      specs.push('<span class="profile-spec-accent">ComfyUI</span>');
    } else if (hasText) {
      specs.push('Text');
    }

    if (meta.contextSize) {
      specs.push(escapeHtml(meta.contextSize));
    }
    if (options.includeKv && meta.kvQuant) {
      specs.push(escapeHtml(meta.kvQuant));
    }

    let statusBadgeHtml = '';
    const isSelfRunning = Boolean(runningMap.byProfile[meta.key] && runningMap.byProfile[meta.key].length);
    if (isSelfRunning) {
      if (meta.port !== null && meta.port !== undefined) specs.push(`:${escapeHtml(meta.port)}`);
      statusBadgeHtml = '<span class="badge badge-green">运行中</span>';
    } else if (meta.port !== null && meta.port !== undefined) {
      const portOccupants = runningMap.byPort[String(meta.port)] || [];
      if (portOccupants.length > 0) {
        const holderName = portOccupants[0].name || portOccupants[0].profile || '其他实例';
        statusBadgeHtml = `<span class="badge badge-amber" title="端口 ${escapeHtml(meta.port)} 正被「${escapeHtml(holderName)}」占用">:${escapeHtml(meta.port)} 占用中</span>`;
      } else {
        specs.push(`:${escapeHtml(meta.port)}`);
      }
    }

    const specLineHtml = specs.length ? `<span class="profile-spec-line">${specs.join(' · ')}</span>` : '';
    return `${specLineHtml}${statusBadgeHtml}`;
  }

  function getOrderedConfigGroups() {
    const seen = new Set();
    const groups = [];
    const declared = Array.isArray(state.config.groups) ? state.config.groups : [];
    declared.forEach((item) => {
      const name = String(item || '').trim();
      if (name && name !== '未分组' && !seen.has(name)) {
        seen.add(name);
        groups.push(name);
      }
    });
    const profiles = state.config.profiles || {};
    Object.keys(profiles).forEach((key) => {
      const p = profiles[key] || {};
      const name = String(p.category || '').trim();
      if (name && name !== '未分组' && !seen.has(name)) {
        seen.add(name);
        groups.push(name);
      }
    });
    return groups;
  }

  function setGroupManagerStatus(message, kind) {
    const el = document.getElementById('groupManagerStatus');
    if (!el) return;
    if (!message) {
      el.hidden = true;
      el.textContent = '';
      el.className = 'group-manager-status';
      return;
    }
    el.hidden = false;
    el.textContent = message;
    el.className = `group-manager-status${kind ? ` is-${kind}` : ''}`;
  }

  async function refreshConfigMetadataOnly() {
    const latest = await requestJson('/api/config');
    state.config = latest;
    renderConfigControls();
  }

  async function createGroup(rawName) {
    const name = String(rawName || '').trim();
    if (!name) {
      setGroupManagerStatus('请输入分组名称', 'error');
      return false;
    }
    if (state.groupActionPending) return false;
    state.groupActionPending = true;
    try {
      const res = await requestJson('/api/groups', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name })
      });
      await refreshConfigMetadataOnly();
      const input = document.getElementById('newGroupInput');
      if (input) input.value = '';
      setGroupManagerStatus(res.message || `已新建分组「${name}」`, 'success');
      return true;
    } catch (e) {
      setGroupManagerStatus(`新建分组失败: ${e.message}`, 'error');
      return false;
    } finally {
      state.groupActionPending = false;
    }
  }

  async function renameGroup(oldName) {
    if (!oldName || state.groupActionPending) return false;
    const next = window.prompt(`重命名分组「${oldName}」为：`, oldName);
    if (next === null) return false;
    const trimmed = next.trim();
    if (!trimmed || trimmed === oldName) return false;
    state.groupActionPending = true;
    try {
      const res = await requestJson(`/api/groups/${encodeURIComponent(oldName)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ new_name: trimmed })
      });
      await refreshConfigMetadataOnly();
      setGroupManagerStatus(res.message || `已重命名为「${trimmed}」`, 'success');
      return true;
    } catch (e) {
      setGroupManagerStatus(`重命名失败: ${e.message}`, 'error');
      return false;
    } finally {
      state.groupActionPending = false;
    }
  }

  async function moveGroup(groupName, direction) {
    if (!groupName || state.groupActionPending) return false;
    const groups = getOrderedConfigGroups();
    const idx = groups.indexOf(groupName);
    const targetIdx = idx + direction;
    if (idx < 0 || targetIdx < 0 || targetIdx >= groups.length) return false;
    const reordered = groups.slice();
    const tmp = reordered[idx];
    reordered[idx] = reordered[targetIdx];
    reordered[targetIdx] = tmp;

    state.groupActionPending = true;
    try {
      const res = await requestJson('/api/groups/order', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ groups: reordered })
      });
      await refreshConfigMetadataOnly();
      setGroupManagerStatus(res.message || '已更新分组排序', 'success');
      return true;
    } catch (e) {
      setGroupManagerStatus(`排序失败: ${e.message}`, 'error');
      return false;
    } finally {
      state.groupActionPending = false;
    }
  }

  async function deleteGroup(groupName) {
    if (!groupName || state.groupActionPending) return false;
    const confirmed = window.confirm(`确定删除分组「${groupName}」吗？\n\n该分组下的预设不会被删除，只会移至「未分组」。`);
    if (!confirmed) return false;
    state.groupActionPending = true;
    try {
      const res = await requestJson(`/api/groups/${encodeURIComponent(groupName)}`, {
        method: 'DELETE'
      });
      await refreshConfigMetadataOnly();
      setGroupManagerStatus(res.message || `已删除分组「${groupName}」`, 'success');
      return true;
    } catch (e) {
      setGroupManagerStatus(`删除分组失败: ${e.message}`, 'error');
      return false;
    } finally {
      state.groupActionPending = false;
    }
  }

  async function assignProfileGroup(profileKey, nextCategory) {
    if (!profileKey || state.groupActionPending) return false;
    let targetCategory = nextCategory;
    if (targetCategory === '__new__') {
      const created = window.prompt('请输入新分组名称：', '');
      if (created === null || !created.trim()) {
        renderProfilePickerList();
        renderSelectedProfileSummary();
        return false;
      }
      targetCategory = created.trim();
    }
    state.groupActionPending = true;
    try {
      const res = await requestJson(`/api/profiles/${encodeURIComponent(profileKey)}/group`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ category: targetCategory || null })
      });
      await refreshConfigMetadataOnly();
      setGroupManagerStatus(res.message || '已更新预设分组', 'success');
      return true;
    } catch (e) {
      setGroupManagerStatus(`更新分组失败: ${e.message}`, 'error');
      renderProfilePickerList();
      renderSelectedProfileSummary();
      return false;
    } finally {
      state.groupActionPending = false;
    }
  }

  function buildGroupSelectOptionsHtml(currentCategory) {
    const groups = getOrderedConfigGroups();
    const active = currentCategory && currentCategory !== '未分组' ? currentCategory : '';
    const options = [
      `<option value="" ${active === '' ? 'selected' : ''}>未分组</option>`,
      ...groups.map((g) => `<option value="${escapeHtml(g)}" ${g === active ? 'selected' : ''}>${escapeHtml(g)}</option>`),
      '<option value="__new__">＋ 新建分组...</option>'
    ];
    return options.join('');
  }

  function renderGroupManager() {
    const panel = document.getElementById('groupManagerPanel');
    const toggleBtn = document.getElementById('btnToggleGroupManager');
    const listEl = document.getElementById('groupManagerList');
    if (toggleBtn) {
      toggleBtn.classList.toggle('is-active', state.groupManagerOpen);
      toggleBtn.setAttribute('aria-expanded', String(state.groupManagerOpen));
      toggleBtn.textContent = state.groupManagerOpen ? '完成分组' : '管理分组';
    }
    if (!panel || !listEl) return;
    panel.hidden = !state.groupManagerOpen;
    if (!state.groupManagerOpen) return;

    const groups = getOrderedConfigGroups();
    const profiles = state.config.profiles || {};
    const counts = {};
    Object.keys(profiles).forEach((key) => {
      const cat = String((profiles[key] && profiles[key].category) || '').trim();
      if (cat) counts[cat] = (counts[cat] || 0) + 1;
    });

    if (groups.length === 0) {
      listEl.innerHTML = '<div class="profile-count-label">暂无自定义分组，请在上方输入名称新建。</div>';
      return;
    }

    listEl.innerHTML = groups
      .map((name, idx) => {
        const count = counts[name] || 0;
        return `
          <div class="group-manager-item">
            <div class="group-manager-item-info">
              <span class="group-manager-item-name">${escapeHtml(name)}</span>
              <span class="group-manager-item-count">${count} 个预设</span>
            </div>
            <div class="group-manager-item-actions">
              <button type="button" class="group-item-btn" data-group-move="-1" data-group-name="${escapeHtml(name)}" ${idx === 0 ? 'disabled' : ''} title="上移">↑</button>
              <button type="button" class="group-item-btn" data-group-move="1" data-group-name="${escapeHtml(name)}" ${idx === groups.length - 1 ? 'disabled' : ''} title="下移">↓</button>
              <button type="button" class="group-item-btn" data-group-rename="${escapeHtml(name)}">重命名</button>
              <button type="button" class="group-item-btn is-danger" data-group-delete="${escapeHtml(name)}">删除</button>
            </div>
          </div>`;
      })
      .join('');

    listEl.querySelectorAll('[data-group-move]').forEach((btn) => {
      btn.addEventListener('click', () => {
        moveGroup(btn.getAttribute('data-group-name'), Number(btn.getAttribute('data-group-move')));
      });
    });
    listEl.querySelectorAll('[data-group-rename]').forEach((btn) => {
      btn.addEventListener('click', () => {
        renameGroup(btn.getAttribute('data-group-rename'));
      });
    });
    listEl.querySelectorAll('[data-group-delete]').forEach((btn) => {
      btn.addEventListener('click', () => {
        deleteGroup(btn.getAttribute('data-group-delete'));
      });
    });
  }

  function setInspectorTab(tabName) {
    const nextTab = tabName === 'script' ? 'script' : 'params';
    state.inspectorTab = nextTab;
    const paramsTab = document.getElementById('tabInspectorParams');
    const scriptTab = document.getElementById('tabInspectorScript');
    const paramsPane = document.getElementById('inspectorParamsPane');
    const scriptPane = document.getElementById('scriptEditor');

    if (paramsTab) {
      paramsTab.classList.toggle('is-active', nextTab === 'params');
      paramsTab.setAttribute('aria-selected', String(nextTab === 'params'));
    }
    if (scriptTab) {
      scriptTab.classList.toggle('is-active', nextTab === 'script');
      scriptTab.setAttribute('aria-selected', String(nextTab === 'script'));
    }
    if (paramsPane) paramsPane.hidden = nextTab !== 'params';
    if (scriptPane) scriptPane.hidden = nextTab !== 'script';
    if (nextTab === 'script') {
      updateScriptEditorState();
      syncScriptScroll();
    }
  }

  function renderProfileGroupTabs() {
    const container = document.getElementById('profileGroupTabs');
    if (!container) return;

    const profiles = state.config.profiles || {};
    const keys = Object.keys(profiles);
    const orderedGroups = getOrderedConfigGroups();
    const pinnedCount = state.pinnedProfiles.filter((k) => Boolean(profiles[k])).length;
    const ungroupedCount = keys.filter((k) => !String((profiles[k] && profiles[k].category) || '').trim()).length;

    const tabs = [
      { id: '全部', label: '全部', count: keys.length },
      { id: '★ 常用', label: '★ 常用', count: pinnedCount },
      ...orderedGroups.map((g) => ({
        id: g,
        label: g,
        count: keys.filter((k) => String((profiles[k] && profiles[k].category) || '').trim() === g).length
      }))
    ];
    if (ungroupedCount > 0) {
      tabs.push({ id: '未分组', label: '未分组', count: ungroupedCount });
    }

    if (!tabs.some((t) => t.id === state.activeGroupTab)) {
      state.activeGroupTab = '全部';
    }

    container.innerHTML = tabs
      .map((tab) => {
        const active = tab.id === state.activeGroupTab;
        return `
          <button type="button" class="group-tab-btn ${active ? 'is-active' : ''}" role="tab" aria-selected="${active}" data-group-tab="${escapeHtml(tab.id)}">
            <span>${escapeHtml(tab.label)}</span>
            <span class="group-tab-count">${tab.count}</span>
          </button>`;
      })
      .join('');

    container.querySelectorAll('[data-group-tab]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activeGroupTab = btn.getAttribute('data-group-tab') || '全部';
        renderProfileGroupTabs();
        renderProfilePickerList();
      });
    });
  }

  function renderProfilePickerList() {
    const listEl = document.getElementById('profilePickerList');
    const countEl = document.getElementById('profileCountLabel');
    if (!listEl) return;

    const profiles = state.config.profiles || {};
    const sortedKeys = getSortedProfileKeys(profiles);
    const totalCount = sortedKeys.length;
    const metas = sortedKeys.map((key) => extractProfileMeta(key, profiles[key]));
    const filtered = metas.filter((meta) => {
      if (state.activeGroupTab === '★ 常用') {
        if (!isProfilePinned(meta.key)) return false;
      } else if (state.activeGroupTab && state.activeGroupTab !== '全部') {
        if (meta.category !== state.activeGroupTab) return false;
      }
      return matchesProfileFilter(meta);
    });
    const runningMap = getRunningPortMap();

    if (countEl) {
      countEl.textContent = filtered.length === totalCount
        ? `共 ${totalCount} 个预设`
        : `显示 ${filtered.length} / ${totalCount}`;
    }

    if (totalCount === 0) {
      listEl.innerHTML = '<div class="profile-empty-filter">当前暂无可用预设配置</div>';
      return;
    }

    if (filtered.length === 0) {
      const emptyHint = state.activeGroupTab === '★ 常用'
        ? '暂无置顶预设，点击任意卡片左上角 ☆ 即可加入常用'
        : '没有匹配当前筛选条件的预设';
      listEl.innerHTML = `
        <div class="profile-empty-filter">
          <span>${emptyHint}</span>
          <button type="button" id="btnResetProfileFilter" class="btn-secondary">显示全部预设</button>
        </div>`;
      const resetBtn = document.getElementById('btnResetProfileFilter');
      if (resetBtn) {
        resetBtn.addEventListener('click', () => {
          state.activeGroupTab = '全部';
          state.profileFilter = { query: '', gpu: 'all', capability: 'all' };
          const searchInput = document.getElementById('profileSearchInput');
          const clearBtn = document.getElementById('btnClearProfileSearch');
          if (searchInput) searchInput.value = '';
          if (clearBtn) clearBtn.hidden = true;
          renderProfileGroupTabs();
          renderProfileFilterChips();
          renderProfilePickerList();
        });
      }
      return;
    }

    const groupOrder = getOrderedConfigGroups();
    const groupsMap = {};
    filtered.forEach((meta) => {
      const g = meta.category || '未分组';
      if (!groupsMap[g]) groupsMap[g] = [];
      groupsMap[g].push(meta);
    });

    const orderedGroups = Object.keys(groupsMap).sort((a, b) => {
      if (a === '未分组' && b !== '未分组') return 1;
      if (b === '未分组' && a !== '未分组') return -1;
      const idxA = groupOrder.indexOf(a);
      const idxB = groupOrder.indexOf(b);
      if (idxA !== -1 && idxB !== -1) return idxA - idxB;
      if (idxA !== -1) return -1;
      if (idxB !== -1) return 1;
      return a.localeCompare(b, 'zh-Hans-CN');
    });

    const showGroupHeadings = state.activeGroupTab === '全部' || state.activeGroupTab === '★ 常用';

    listEl.innerHTML = orderedGroups
      .map((groupName) => {
        const itemsHtml = groupsMap[groupName]
          .map((meta) => {
            const isSelected = meta.key === state.selectedProfile;
            const pinned = isProfilePinned(meta.key);
            const badgesHtml = renderProfileBadges(meta, runningMap);
            const inlineGroupSelect = state.groupManagerOpen
              ? `<select class="profile-row-group-select" data-assign-group="${escapeHtml(meta.key)}" aria-label="指定 ${escapeHtml(meta.name)} 所属分组">${buildGroupSelectOptionsHtml(meta.category)}</select>`
              : '';
            return `
              <div class="profile-option-row ${isSelected ? 'is-selected' : ''}" role="option" tabindex="0" aria-selected="${isSelected}" data-profile-key="${escapeHtml(meta.key)}">
                <div class="profile-option-main">
                  <button type="button" class="profile-pin-btn ${pinned ? 'is-pinned' : ''}" data-pin-profile="${escapeHtml(meta.key)}" title="${pinned ? '取消置顶' : '置顶到常用'}" aria-label="${pinned ? '取消置顶' : '置顶到常用'}">${pinned ? '★' : '☆'}</button>
                  <span class="profile-option-title">${escapeHtml(meta.name)}</span>
                </div>
                <div class="profile-option-right">${badgesHtml}${inlineGroupSelect}</div>
              </div>`;
          })
          .join('');

        if (!showGroupHeadings) {
          return `<div class="profile-group-items">${itemsHtml}</div>`;
        }
        return `
          <div class="profile-group">
            <div class="profile-group-heading">${escapeHtml(groupName)} (${groupsMap[groupName].length})</div>
            <div class="profile-group-items">${itemsHtml}</div>
          </div>`;
      })
      .join('');

    listEl.querySelectorAll('[data-pin-profile]').forEach((btn) => {
      btn.addEventListener('click', (event) => {
        event.stopPropagation();
        togglePinnedProfile(btn.getAttribute('data-pin-profile'));
        renderProfileGroupTabs();
      });
    });

    listEl.querySelectorAll('[data-assign-group]').forEach((sel) => {
      sel.addEventListener('click', (event) => event.stopPropagation());
      sel.addEventListener('keydown', (event) => event.stopPropagation());
      sel.addEventListener('change', (event) => {
        event.stopPropagation();
        assignProfileGroup(sel.getAttribute('data-assign-group'), sel.value);
      });
    });

    listEl.querySelectorAll('[data-profile-key]').forEach((row) => {
      row.addEventListener('click', (event) => {
        if (event.target.closest('[data-assign-group], [data-pin-profile]')) return;
        const key = row.getAttribute('data-profile-key');
        if (key && key !== state.selectedProfile) onProfileChange(key);
      });
      row.addEventListener('keydown', (event) => {
        if (event.target.closest('[data-assign-group], [data-pin-profile]')) return;
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          const key = row.getAttribute('data-profile-key');
          if (key && key !== state.selectedProfile) onProfileChange(key);
        }
      });
    });
  }

  function renderSelectedProfileSummary() {
    const summaryEl = document.getElementById('selectedProfileSummary');
    const groupSel = document.getElementById('selectedProfileGroupSelect');
    if (!summaryEl) return;

    const profiles = state.config.profiles || {};
    const profile = profiles[state.selectedProfile];
    if (!profile) {
      summaryEl.innerHTML = '<span class="profile-count-label">未选择预设</span>';
      if (groupSel) groupSel.innerHTML = '';
      return;
    }

    const meta = extractProfileMeta(state.selectedProfile, profile);
    const runningMap = getRunningPortMap();
    const metaHtml = renderProfileBadges(meta, runningMap, { includeEngine: true, includeKv: true });

    summaryEl.innerHTML = `
      <div class="selected-profile-name">${escapeHtml(meta.name)}</div>
      <div class="selected-profile-meta">${metaHtml}</div>`;

    if (groupSel) {
      groupSel.innerHTML = buildGroupSelectOptionsHtml(meta.category);
    }
  }

  function renderConfigControls() {
    const profileSelect = document.getElementById('profileSelect');
    const gpuSelect = document.getElementById('gpuSelect');
    if (!profileSelect || !gpuSelect) return;

    const profiles = state.config.profiles || {};
    const gpus = state.config.gpus || {};

    const sortedProfileKeys = getSortedProfileKeys(profiles);

    profileSelect.innerHTML = sortedProfileKeys
      .map((key) => {
        const p = profiles[key];
        const selected = key === state.selectedProfile ? 'selected' : '';
        return `<option value="${escapeHtml(key)}" ${selected}>${escapeHtml(p.name || key)}</option>`;
      })
      .join('');

    gpuSelect.innerHTML = Object.keys(gpus)
      .map((key) => {
        const g = gpus[key];
        const selected = key === state.selectedGpu ? 'selected' : '';
        return `<option value="${escapeHtml(key)}" ${selected}>${escapeHtml(g.name || key)}</option>`;
      })
      .join('');

    const btnDeleteProfile = document.getElementById('btnDeleteProfile');
    if (btnDeleteProfile) {
      btnDeleteProfile.disabled = Object.keys(profiles).length === 0;
    }

    renderGroupManager();
    renderProfileGroupTabs();
    renderProfileQuickSection();
    renderProfileFilterChips();
    renderProfilePickerList();
    renderSelectedProfileSummary();
  }

  function getDeclaredLaunchParams() {
    const profiles = state.config.profiles || {};
    const prof = profiles[state.selectedProfile];
    return prof && Array.isArray(prof.launch_params) ? prof.launch_params : [];
  }

  function getLaunchParamsSchema() {
    return Array.isArray(state.launchParamSchema) ? state.launchParamSchema : [];
  }

  function renderLaunchParams(schema) {
    const panel = document.getElementById('launchParamsPanel');
    const fields = document.getElementById('launchParamsFields');
    if (!panel || !fields) return;

    const active = Array.isArray(schema) ? schema : [];
    state.launchParamSchema = active;
    if (!active.length) {
      panel.hidden = true;
      fields.innerHTML = '';
      state.launchParamValues = {};
      updateLaunchDefaultsBar();
      return;
    }

    const values = {};
    fields.innerHTML = schema
      .map((item) => {
        const key = String(item.key || '');
        const fid = `lp_${key}`;
        let def = item.default !== undefined && item.default !== null ? String(item.default) : '';
        if (item.type === 'bool') def = def === '1' || def === 'true' ? '1' : '0';
        values[key] = def;
        const label = escapeHtml(item.label || key);
        let control;
        if (item.type === 'bool') {
          control = `<select id="${fid}" class="form-select" data-lp-key="${escapeHtml(key)}" aria-label="${label}">`
            + `<option value="1" ${def === '1' ? 'selected' : ''}>启用</option>`
            + `<option value="0" ${def === '0' ? 'selected' : ''}>禁用</option>`
            + `</select>`;
        } else if (item.type === 'int') {
          const mn = item.min !== undefined && item.min !== null ? ` min="${escapeHtml(String(item.min))}"` : '';
          const mx = item.max !== undefined && item.max !== null ? ` max="${escapeHtml(String(item.max))}"` : '';
          control = `<input id="${fid}" class="form-input" type="number" data-lp-key="${escapeHtml(key)}"`
            + `${mn}${mx} step="1" value="${escapeHtml(def)}" aria-label="${label}">`;
        } else {
          const opts = (item.options || [])
            .map((o) => `<option value="${escapeHtml(String(o))}" ${String(o) === def ? 'selected' : ''}>${escapeHtml(String(o))}</option>`)
            .join('');
          control = `<select id="${fid}" class="form-select" data-lp-key="${escapeHtml(key)}" aria-label="${label}">${opts}</select>`;
        }
        return `<div class="form-field"><label class="form-label" for="${fid}">${label}</label>${control}</div>`;
      })
      .join('');

    state.launchParamValues = values;
    state.launchParamDirty = {};
    panel.hidden = false;
    fields.querySelectorAll('select[data-lp-key], input[data-lp-key]').forEach((el) => {
      const handler = () => {
        const key = el.dataset.lpKey;
        state.launchParamDirty[key] = true;
        state.launchParamValues[key] = el.value;
        if (key === 'mode') {
          schema.forEach((other) => {
            if (!other || !other.key || other.key === 'mode') return;
            const byMode = other.default_by_mode;
            if (byMode && byMode[el.value] !== undefined && !state.launchParamDirty[other.key]) {
              const nextVal = String(byMode[el.value]);
              state.launchParamValues[other.key] = nextVal;
              const targetEl = document.getElementById(`lp_${other.key}`);
              if (targetEl) targetEl.value = nextVal;
            }
          });
        }
        updateLaunchDefaultsBar();
      };
      el.addEventListener('change', handler);
      if (el.tagName === 'INPUT') el.addEventListener('input', handler);
    });
    updateLaunchDefaultsBar();
  }

  function collectLaunchParams() {
    if (!getLaunchParamsSchema().length) return undefined;
    return Object.assign({}, state.launchParamValues);
  }

  function collectDeclaredLaunchParamValues() {
    const declared = getDeclaredLaunchParams();
    if (!declared.length) return {};
    const out = {};
    declared.forEach((item) => {
      if (!item || !item.key) return;
      if (state.launchParamValues[item.key] !== undefined) {
        out[item.key] = String(state.launchParamValues[item.key]);
      } else if (item.default !== undefined && item.default !== null) {
        out[item.key] = String(item.default);
      }
    });
    return out;
  }

  function hasUnsavedLaunchDefaults() {
    const profiles = state.config.profiles || {};
    const prof = profiles[state.selectedProfile];
    if (!prof) return false;

    const savedGpu = prof.default_gpu ? String(prof.default_gpu) : '';
    if (state.selectedGpu && savedGpu && state.selectedGpu !== savedGpu) {
      return true;
    }
    if (state.selectedGpu && !savedGpu) {
      return true;
    }

    const declared = getDeclaredLaunchParams();
    for (let i = 0; i < declared.length; i += 1) {
      const item = declared[i];
      if (!item || !item.key) continue;
      let savedVal = item.default !== undefined && item.default !== null ? String(item.default) : '';
      if (item.type === 'bool') savedVal = savedVal === '1' || savedVal === 'true' ? '1' : '0';
      const curVal = state.launchParamValues[item.key] !== undefined ? String(state.launchParamValues[item.key]) : savedVal;
      if (curVal !== savedVal) return true;
    }
    return false;
  }

  function updateLaunchDefaultsBar(overrideMessage, overrideKind) {
    const statusEl = document.getElementById('launchDefaultsStatus');
    const saveBtn = document.getElementById('btnSaveLaunchDefaults');
    const dirty = hasUnsavedLaunchDefaults();

    if (saveBtn) {
      saveBtn.disabled = !state.selectedProfile || !dirty || state.isSavingLaunchDefaults;
      saveBtn.textContent = state.isSavingLaunchDefaults ? '保存中...' : '保存为默认';
    }
    if (statusEl) {
      if (overrideMessage) {
        statusEl.textContent = overrideMessage;
        statusEl.className = `launch-defaults-status${overrideKind ? ` is-${overrideKind}` : ''}`;
      } else if (dirty) {
        statusEl.textContent = '有未保存的参数修改（点击保存可复用到下次启动）';
        statusEl.className = 'launch-defaults-status is-dirty';
      } else {
        statusEl.textContent = '当前为默认参数';
        statusEl.className = 'launch-defaults-status';
      }
    }
  }

  async function saveLaunchDefaults() {
    const profileKey = state.selectedProfile;
    if (!profileKey || state.isSavingLaunchDefaults) return false;
    state.isSavingLaunchDefaults = true;
    updateLaunchDefaultsBar('正在保存默认参数...', 'dirty');
    try {
      const payload = {
        default_gpu: state.selectedGpu || null,
        params: collectDeclaredLaunchParamValues()
      };
      const res = await requestJson(`/api/profiles/${encodeURIComponent(profileKey)}/launch-defaults`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      await refreshConfigMetadataOnly();
      renderLaunchParams(getDeclaredLaunchParams());
      updateLaunchDefaultsBar(res.message || '已保存为默认参数', 'success');
      return true;
    } catch (e) {
      updateLaunchDefaultsBar(`保存失败: ${e.message}`, 'error');
      return false;
    } finally {
      state.isSavingLaunchDefaults = false;
      const saveBtn = document.getElementById('btnSaveLaunchDefaults');
      if (saveBtn) {
        saveBtn.disabled = !state.selectedProfile || !hasUnsavedLaunchDefaults();
        saveBtn.textContent = '保存为默认';
      }
    }
  }

  function updateStartButtonState() {
    const btnStart = document.getElementById('btnStart');
    if (!btnStart) return;
    if (state.isStarting) {
      btnStart.setAttribute('disabled', 'true');
      btnStart.textContent = '正在启动...';
    } else {
      btnStart.removeAttribute('disabled');
      btnStart.textContent = '显式启动选定服务';
    }
  }

  function render() {
    renderErrors();
    renderGpus();
    renderInstances();
    const statusSig = getStatusSignature();
    if (statusSig !== state.lastPickerStatusSig) {
      state.lastPickerStatusSig = statusSig;
      renderProfileQuickSection();
      renderProfilePickerList();
      renderSelectedProfileSummary();
    }
  }

  async function init() {
    const btnRefresh = document.getElementById('btnRefresh');
    if (btnRefresh) {
      btnRefresh.addEventListener('click', async () => {
        btnRefresh.setAttribute('disabled', 'true');
        await fetchStatus();
        btnRefresh.removeAttribute('disabled');
      });
    }

    const profileSelect = document.getElementById('profileSelect');
    if (profileSelect) {
      profileSelect.addEventListener('change', (e) => {
        onProfileChange(e.target.value);
      });
    }

    const profileSearchInput = document.getElementById('profileSearchInput');
    const btnClearProfileSearch = document.getElementById('btnClearProfileSearch');
    if (profileSearchInput) {
      profileSearchInput.addEventListener('input', (e) => {
        const val = e.target.value || '';
        state.profileFilter.query = val;
        if (btnClearProfileSearch) btnClearProfileSearch.hidden = !val;
        renderProfilePickerList();
      });
      profileSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && profileSearchInput.value) {
          e.preventDefault();
          profileSearchInput.value = '';
          state.profileFilter.query = '';
          if (btnClearProfileSearch) btnClearProfileSearch.hidden = true;
          renderProfilePickerList();
        }
      });
    }
    if (btnClearProfileSearch && profileSearchInput) {
      btnClearProfileSearch.addEventListener('click', () => {
        profileSearchInput.value = '';
        state.profileFilter.query = '';
        btnClearProfileSearch.hidden = true;
        renderProfilePickerList();
        profileSearchInput.focus();
      });
    }

    const btnToggleGroupManager = document.getElementById('btnToggleGroupManager');
    if (btnToggleGroupManager) {
      btnToggleGroupManager.addEventListener('click', () => {
        state.groupManagerOpen = !state.groupManagerOpen;
        if (!state.groupManagerOpen) setGroupManagerStatus('', '');
        renderGroupManager();
        renderProfilePickerList();
      });
    }

    const btnCreateGroup = document.getElementById('btnCreateGroup');
    const newGroupInput = document.getElementById('newGroupInput');
    if (btnCreateGroup && newGroupInput) {
      btnCreateGroup.addEventListener('click', () => createGroup(newGroupInput.value));
      newGroupInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          createGroup(newGroupInput.value);
        }
      });
    }

    const selectedProfileGroupSelect = document.getElementById('selectedProfileGroupSelect');
    if (selectedProfileGroupSelect) {
      selectedProfileGroupSelect.addEventListener('change', () => {
        if (state.selectedProfile) assignProfileGroup(state.selectedProfile, selectedProfileGroupSelect.value);
      });
    }

    const tabInspectorParams = document.getElementById('tabInspectorParams');
    const tabInspectorScript = document.getElementById('tabInspectorScript');
    if (tabInspectorParams) {
      tabInspectorParams.addEventListener('click', () => setInspectorTab('params'));
    }
    if (tabInspectorScript) {
      tabInspectorScript.addEventListener('click', () => setInspectorTab('script'));
    }
    setInspectorTab(state.inspectorTab);

    const scriptTextarea = document.getElementById('scriptTextarea');
    if (scriptTextarea) {
      scriptTextarea.addEventListener('input', (e) => {
        state.script.value = e.target.value;
        invalidateScriptSearch();
        saveScriptDraft();
        updateScriptEditorState();
        setScriptStatus(isScriptDirty() ? '有未保存修改' : '脚本未修改', isScriptDirty() ? 'loading' : 'success');
      });
      scriptTextarea.addEventListener('scroll', syncScriptScroll);
      scriptTextarea.addEventListener('keydown', (e) => {
        if (e.key === 'Tab' && state.script.completions.length) {
          e.preventDefault();
          insertScriptCompletion(state.script.completionIndex);
          return;
        }
        if (e.key === 'Tab') {
          e.preventDefault();
          const start = e.target.selectionStart;
          const end = e.target.selectionEnd;
          state.script.value = `${state.script.value.slice(0, start)}  ${state.script.value.slice(end)}`;
          e.target.value = state.script.value;
          e.target.setSelectionRange(start + 2, start + 2);
          saveScriptDraft();
          updateScriptEditorState();
          return;
        }
        if (e.key === 'ArrowDown' && state.script.completions.length) {
          e.preventDefault();
          state.script.completionIndex = (state.script.completionIndex + 1) % state.script.completions.length;
          renderScriptCompletions();
          return;
        }
        if (e.key === 'ArrowUp' && state.script.completions.length) {
          e.preventDefault();
          state.script.completionIndex = (state.script.completionIndex - 1 + state.script.completions.length) % state.script.completions.length;
          renderScriptCompletions();
          return;
        }
        if (e.key === 'Enter' && state.script.completions.length) {
          e.preventDefault();
          insertScriptCompletion(state.script.completionIndex);
          return;
        }
        if (e.key === 'Escape') {
          hideScriptCompletions();
          return;
        }
        if ((e.key === ' ' || e.code === 'Space') && (e.ctrlKey || e.metaKey)) {
          e.preventDefault();
          showScriptCompletions(currentScriptPrefix());
        }
      });
      scriptTextarea.addEventListener('keyup', (e) => {
        if (['Control', 'Shift', 'Alt', 'Meta', 'ArrowDown', 'ArrowUp', 'Enter', 'Escape', 'Tab'].includes(e.key)) return;
        if (!e.ctrlKey && !e.metaKey && !e.altKey) showScriptCompletions(currentScriptPrefix());
      });
    }

    const scriptEditor = document.getElementById('scriptEditor');
    const scriptSearchBar = document.getElementById('scriptSearchBar');
    const scriptSearchInput = document.getElementById('scriptSearchInput');
    const btnScriptSearch = document.getElementById('btnScriptSearch');
    const btnCloseScriptSearch = document.getElementById('btnCloseScriptSearch');
    if (scriptEditor) {
      scriptEditor.addEventListener('mouseenter', () => {
        state.script.suppressSearchFocus = false;
        showScriptSearch(false);
      });
      scriptEditor.addEventListener('mouseleave', scheduleHideScriptSearch);
      scriptEditor.addEventListener('focusin', () => {
        if (state.script.suppressSearchFocus) return;
        showScriptSearch(false);
      });
      scriptEditor.addEventListener('focusout', scheduleHideScriptSearch);
    }
    if (scriptSearchBar) {
      scriptSearchBar.addEventListener('mouseenter', () => showScriptSearch(false));
      scriptSearchBar.addEventListener('mouseleave', scheduleHideScriptSearch);
    }
    if (scriptSearchInput) {
      scriptSearchInput.addEventListener('input', () => {
        state.script.searchQuery = '';
        state.script.searchMatches = [];
        state.script.searchIndex = -1;
        setScriptSearchStatus(scriptSearchInput.value ? '输入文本后点击确定' : '请输入搜索内容');
      });
      scriptSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          searchScript(e.shiftKey ? -1 : 1);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          hideScriptSearch(true);
        }
      });
    }
    if (btnScriptSearch) btnScriptSearch.addEventListener('click', () => searchScript(1));
    if (btnCloseScriptSearch) btnCloseScriptSearch.addEventListener('click', () => hideScriptSearch(true));
    window.addEventListener('keydown', (e) => {
      if ((e.key || '').toLowerCase() === 'f' && (e.ctrlKey || e.metaKey)) {
        e.preventDefault();
        showScriptSearch(true);
      }
    });

    const completionList = document.getElementById('scriptCompletionList');
    if (completionList) {
      completionList.addEventListener('mousedown', (e) => {
        const item = e.target.closest('[data-completion-index]');
        if (!item) return;
        e.preventDefault();
        insertScriptCompletion(Number(item.getAttribute('data-completion-index')));
      });
    }

    const btnSaveScript = document.getElementById('btnSaveScript');
    if (btnSaveScript) btnSaveScript.addEventListener('click', saveProfileScript);
    const btnReloadScript = document.getElementById('btnReloadScript');
    if (btnReloadScript) btnReloadScript.addEventListener('click', () => loadProfileScript(state.script.profile, { force: true }));

    const gpuSelect = document.getElementById('gpuSelect');
    if (gpuSelect) {
      gpuSelect.addEventListener('change', (e) => {
        onGpuChange(e.target.value);
      });
    }

    const gpuKillProcess = document.getElementById('gpuKillProcess');
    if (gpuKillProcess) gpuKillProcess.addEventListener('click', killSelectedGpuProcess);
    document.addEventListener('pointerdown', (event) => {
      const menu = document.getElementById('gpuContextMenu');
      if (menu && !menu.hidden && !menu.contains(event.target)) closeGpuContextMenu();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeGpuContextMenu();
    });

    const btnStart = document.getElementById('btnStart');
    if (btnStart) {
      btnStart.addEventListener('click', () => {
        startInstance();
      });
    }

    const btnDeleteProfile = document.getElementById('btnDeleteProfile');
    if (btnDeleteProfile) {
      btnDeleteProfile.addEventListener('click', () => {
        deleteCurrentProfile();
      });
    }

    const btnSaveLaunchDefaults = document.getElementById('btnSaveLaunchDefaults');
    if (btnSaveLaunchDefaults) {
      btnSaveLaunchDefaults.addEventListener('click', () => {
        saveLaunchDefaults();
      });
    }

    await fetchConfig();
    await fetchStatus();

    // 3-second polling
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = setInterval(fetchStatus, 3000);
  }

    window.addEventListener('beforeunload', captureScriptDraftBeforeUnload);

    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', init);
    } else {
      init();
    }


  // Export to window for debugging or Alpine compatibility
  window.RuntimeDashboard = {
    state,
    fetchStatus,
    fetchConfig,
    startInstance,
    stopInstance,
    deleteCurrentProfile,
    onProfileChange,
    togglePinnedProfile,
    loadProfileScript,
    saveProfileScript,
    highlightBatch,
    showScriptCompletions,
    render,
    renderInstances
  };
})();
