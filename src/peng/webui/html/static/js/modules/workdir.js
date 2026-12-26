// ==================== 工作目录验证 ====================

/**
 * 剥离路径末尾的分隔符（正斜杠和反斜杠，兼容Windows/Linux路径）
 * 🔧 事务#2156：原正则 /\/+$/ 只剥正斜杠，Windows用户输入的末尾反斜杠（如
 * D:\AI\ComfyUI\）不被剥离，而后端 Path.resolve() 返回的普通目录路径无尾分隔符，
 * 比较误判为"实质不同"→用后端值重写输入框→末尾反斜杠被"自动删除"（约1秒，防抖+fetch往返）
 * 盘符根特例：'D:\'/'D:/' 剥离后为 'D:'，与后端 resolve 保留的 'D:\' 剥离后一致，正确跳过重写
 * @param {string} p - 路径
 * @returns {string} 剥离尾部斜杠后的路径
 */
function _stripTrailingPathSep(p) {
  return p.replace(/[\/\\]+$/, '');
}

/**
 * 验证并设置工作目录（实际切换到后端）
 * @param {string} path - 工作目录路径
 * @param {boolean} confirmed - 确认时机（blur/历史选择/初始化）为true：
 *   远程save_only路径会写历史；输入防抖中间态（false）不写，防止污染历史
 */
async function validateAndSetWorkdir(path, confirmed = false) {
  const workdirInput = document.getElementById('workdir-input');
  if (!workdirInput) return;

  // 空路径视为无效
  if (!path || path.trim() === '') {
    workdirInput.classList.add('invalid');
    state.workdir = null;
    return;
  }

  // 🔧 关键修复：远程nest模式下，保存workdir到远程nest配置
  if (state.remoteNest) {
    workdirInput.classList.remove('invalid');
    console.warn('[WORKDIR-DEBUG] 走远程分支, remoteNest:', state.remoteNest);
    // 🔧 内部统一使用正斜杠，仅UI显示时转换为平台本机格式
    const safePath = path.replace(/\\/g, '/');
    // 🔧 事务#3942：捕获本次目标 nest，await 期间用户可能已切换到其他 nest
    const targetNest = state.remoteNest;
    state.remoteNestRoot = safePath;
    state.workdir = safePath;
    // 🔧 事务#2156：仅当显示值实际变化时才写输入框——
    // 值相同时重写会导致光标跳到末尾（用户输入中被打断），且是末尾反斜杠被"删除"的显式入口
    const displayPath = toNativeDisplayPath(safePath);
    if (displayPath !== workdirInput.value) {
      workdirInput.value = displayPath;
    }
    // 🔧 保存到本地 config.webui.workdir（save_only 跳过路径验证，远程路径本地不存在）
    try {
      // 🔧 事务#3942：带 nest 参数，历史记录归属该 nest，响应 history 为该 nest 的历史
      const saveUrl = `/api/set-workdir?path=${encodeURIComponent(safePath)}&save_only=true` +
        (confirmed ? '&record_history=true' : '') +
        `&nest=${encodeURIComponent(targetNest)}`;
      const response = await fetch(saveUrl, {
        method: 'POST',
      });
      // 🔧 事务#3360：从响应刷新历史工作目录（确认时后端按MRU更新，中间态返回当前值）
      // 🔧 事务#3942：显式归属请求时的 nest（非当前显示 nest 时只更新缓存）
      const result = await response.json();
      if (result && Array.isArray(result.history)) {
        setWorkdirHistory(result.history, targetNest);
      }
    } catch (e) {
      console.warn('保存本地workdir配置失败:', e);
    }
    // 🔧 如果是远程nest（非local），同步到远程端
    if (state.remoteNest !== 'local') {
      try {
        await fetch(`/api/set-workdir?path=${encodeURIComponent(safePath)}&nest=${encodeURIComponent(state.remoteNest)}`, {
          method: 'POST',
        });
      } catch (e) {
        console.warn('保存远程workdir失败:', e);
      }
      try {
        await fetch('/api/nest/set-workdir', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ nest: state.remoteNest, workdir: safePath }),
        });
      } catch (e) {
        console.warn('同步workdir到远程nest.json失败:', e);
      }
    }
    return;
  }

  // 🔧 修复：如果工作目录与当前相同，跳过整个函数（避免频繁调用 loadProjectStructure）
  // 规范化路径：移除尾部斜杠（/和\）后比较
  const normalizedNewPath = _stripTrailingPathSep(path);
  const normalizedCurrentPath = _stripTrailingPathSep(state.workdir || '');
  if (normalizedNewPath === normalizedCurrentPath) {
    // 路径相同，无需切换，直接返回
    return;
  }

  try {
    // 调用后端实际切换工作目录
    const response = await fetch(`/api/set-workdir?path=${encodeURIComponent(path)}`, {
      method: 'POST',
    });
    const result = await response.json();

    if (result.success) {
      workdirInput.classList.remove('invalid');
      state.workdir = result.path;  // 使用解析后的绝对路径
      // 只有路径实质不同时才更新输入框（忽略尾部斜杠差异，/和\均忽略）
      // 🔧 事务#2156：末尾反斜杠必须纳入忽略范围，否则Windows路径每次都会被
      // 后端resolve()的无尾分隔符结果重写，造成"末尾反斜杠被自动删除"
      const normalizedInput = _stripTrailingPathSep(path);
      const normalizedResult = _stripTrailingPathSep(result.path || '');
      if (normalizedResult && normalizedResult !== normalizedInput) {
        workdirInput.value = toNativeDisplayPath(result.path);
      }
      // 🔧 工作目录切换后重新加载项目结构
      loadProjectStructure();
      // 🔧 事务#3360：从响应刷新历史工作目录（后端已按MRU更新）
      if (Array.isArray(result.history)) {
        setWorkdirHistory(result.history);
      }
    } else {
      // 🔧 路径无效（不存在或不是目录），只标红显示，不自动回退
      workdirInput.classList.add('invalid');
      state.workdir = null;
    }
  } catch (error) {
    console.error('设置工作目录失败:', error);
    // 网络错误时标记为无效
    workdirInput.classList.add('invalid');
  }
}

// ==================== 历史工作目录下拉框（事务#3360） ====================
// 带输入的标准下拉框（combobox）：输入框与内嵌箭头一体化，
// 历史（MRU 排序）按 nest 分别记录显示（事务#3942：每个 nest 独立上限20条），
// 数据由后端 /api/set-workdir 持久化维护。
// 交互：focus/箭头展开显示全部、输入实时过滤、选择项生效、外部点击/Esc关闭。

// 🔧 当前过滤关键字（模块级）：打开时清空显示全部，输入时更新，响应刷新保持视图
let _workdirHistoryFilter = '';

/**
 * 当前工作目录历史的 nest 归属键（事务#3942：历史按 nest 分别记录显示）
 * state.remoteNest 为 null 表示本地（'local'），否则为远程 nest 名
 * @returns {string}
 */
function _workdirHistoryNestKey() {
  const nest = (typeof state !== 'undefined' && state.remoteNest) || null;
  return (nest && nest !== 'local') ? nest : 'local';
}

/**
 * 缓存按 nest 分组的历史并刷新当前 nest 的显示（事务#3942）
 * @param {Object<string, string[]>} byNest - {nest名: [路径...]}
 */
function setWorkdirHistoryByNest(byNest) {
  if (typeof state === 'undefined') return;
  const clean = {};
  if (byNest && typeof byNest === 'object') {
    for (const [nest, list] of Object.entries(byNest)) {
      if (!Array.isArray(list)) continue;
      clean[nest] = list.filter((p) => typeof p === 'string' && p.trim() !== '');
    }
  }
  state.workdirHistoryByNest = clean;
  state.workdirHistory = clean[_workdirHistoryNestKey()] || [];
  _renderWorkdirHistory(_workdirHistoryFilter);
}

/**
 * 从当前 nest 的分组缓存重建 state.workdirHistory（切换 nest 后调用，事务#3942）
 */
function _refreshWorkdirHistoryForNest() {
  const byNest = (typeof state !== 'undefined' && state.workdirHistoryByNest) || {};
  const list = byNest[_workdirHistoryNestKey()] || [];
  setWorkdirHistory(list);
}

/**
 * 历史去重同构键（与后端 _workdir_history_key 一致）：
 * 统一斜杠方向+剥尾分隔符；Windows 风格路径（盘符/UNC）再大小写折叠
 * （Windows 文件系统大小写不敏感），POSIX 路径精确比较（大小写敏感）
 * @param {string} p - 历史路径
 * @returns {string} 去重比较键
 */
function _workdirHistoryDedupKey(p) {
  let k = typeof toPathStyleDisplay === 'function' ? toPathStyleDisplay(p) : p;
  k = k.replace(/[\/\\]+$/, '');
  if (/^[A-Za-z]:/.test(k) || k.startsWith('\\\\')) {
    return k.toLowerCase();
  }
  return k;
}

/**
 * 更新历史工作目录状态并重渲染下拉列表
 * 响应刷新保持当前过滤视图（_workdirHistoryFilter），不因输入框已有值而突变
 * 🔧 事务#3414（风主追加）：同构去重兜底（斜杠方向/大小写不同的实质同一路径
 * 保留首次出现）——后端各出口已去重，此为显示最后关口防御
 * 🔧 事务#3942：nestKey 为该历史所属的 nest（缺省=当前 nest）。响应可能晚于
 * 用户切换 nest 到达，显式归属防止 A nest 的历史写进 B 的分组缓存；非当前 nest
 * 的响应只更新缓存、不改当前显示
 * @param {string[]} history - 历史路径数组（MRU排序，上限20条）
 * @param {string} [nestKey] - 历史所属 nest 归属键（'local' 或远程 nest 名）
 */
function setWorkdirHistory(history, nestKey) {
  // state 为全局顶层 const（不挂 window），typeof 检查防御 state.js 未加载场景
  if (typeof state === 'undefined') return;
  const raw = Array.isArray(history)
    ? history.filter((h) => typeof h === 'string' && h.trim() !== '')
    : [];
  const seen = new Set();
  const deduped = raw.filter((p) => {
    const key = _workdirHistoryDedupKey(p);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const owner = typeof nestKey === 'string' && nestKey ? nestKey : _workdirHistoryNestKey();
  // 同步进分组缓存：切换 nest 再切回时显示的是最新而非 loadConfig 时的旧快照
  if (!state.workdirHistoryByNest || typeof state.workdirHistoryByNest !== 'object') {
    state.workdirHistoryByNest = {};
  }
  state.workdirHistoryByNest[owner] = deduped;
  // 🔧 事务#3942：仅当响应归属当前 nest 时才替换显示，避免切换竞态下串组
  if (owner !== _workdirHistoryNestKey()) return;
  state.workdirHistory = deduped;
  _renderWorkdirHistory(_workdirHistoryFilter);
}

/**
 * 判断路径是否符合当前 nest 平台格式（事务#3942：历史列表只显示本平台路径）
 * 当前 nest 为 Windows → 只认盘符/UNC 开头；Linux/其他 → 只认 / 开头
 * @param {string} p - 历史路径
 * @returns {boolean}
 */
function _isNativePlatformPath(p) {
  if (typeof p !== 'string') return false;
  const s = p.trim();
  const isWin = /^[A-Za-z]:[\\/]/.test(s) || s.startsWith('\\\\') || s.startsWith('//');
  return isCurrentNestWindows() ? isWin : s.startsWith('/') && !s.startsWith('//');
}

/**
 * 渲染历史工作目录下拉列表（支持输入过滤：不区分大小写、斜杠方向互通的子串匹配）
 * @param {string} filter - 过滤关键字（空串显示全部）
 */
function _renderWorkdirHistory(filter) {
  _workdirHistoryFilter = filter || '';
  const list = document.getElementById('workdir-history-list');
  if (!list) return;
  list.innerHTML = '';
  // 🔧 事务#3942：只显示符合当前 nest 平台格式的路径，异平台路径（历史污染）不显示
  const all = (state.workdirHistory || []).filter(_isNativePlatformPath);
  if (all.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'workdir-history-empty';
    empty.textContent = '暂无历史工作目录';
    list.appendChild(empty);
    return;
  }
  const kw = (filter || '').trim().toLowerCase();
  // 🔧 统一斜杠方向后子串匹配：Windows反斜杠显示值（D:\work\fcc）与历史正斜杠（D:/work/fcc）互通，
  // 避免 epyc 等远程nest下输入框为当前目录时过滤失配导致"无匹配的历史目录"
  const kwNorm = kw.replace(/\\/g, '/');
  const matched = kw ? all.filter((p) => p.toLowerCase().replace(/\\/g, '/').includes(kwNorm)) : all;
  if (matched.length === 0) {
    const none = document.createElement('div');
    none.className = 'workdir-history-empty';
    none.textContent = '无匹配的历史目录';
    list.appendChild(none);
    return;
  }
  const current = (state.remoteNest ? state.remoteNestRoot : state.workdir) || '';
  // 🔧 事务#3414：高亮比较统一斜杠方向——存储值（可能反斜杠）与当前值（远程分支为
  // 正斜杠）方向不同时，原直接比较会误判为不同路径导致当前项高亮失效
  const normalizedCurrent = _stripTrailingPathSep(current).replace(/\\/g, '/');
  for (const p of matched) {
    // 🔧 事务#3414：按路径自身风格显示——Windows 风格路径（盘符/UNC开头）统一
    // 反斜杠，POSIX 路径保持正斜杠（存量正斜杠Windows数据在此兜底转换）
    const display = typeof toPathStyleDisplay === 'function' ? toPathStyleDisplay(p) : p;
    const item = document.createElement('div');
    item.className = 'workdir-history-item';
    if (
      normalizedCurrent &&
      _stripTrailingPathSep(p).replace(/\\/g, '/') === normalizedCurrent
    ) {
      item.classList.add('current');
    }
    item.textContent = display;
    item.title = display;
    // mousedown（先于blur/selectstart）触发选择，保证焦点不离开输入框
    item.addEventListener('mousedown', (e) => {
      e.preventDefault();
      _selectWorkdirFromHistory(p);
    });
    list.appendChild(item);
  }
}

/**
 * 切换历史下拉列表显隐
 * @param {boolean|undefined} open - true强制开/false强制关/undefined切换
 */
function _toggleWorkdirHistoryList(open) {
  const list = document.getElementById('workdir-history-list');
  const btn = document.getElementById('workdir-history-btn');
  if (!list || !btn) return;
  const willOpen = typeof open === 'boolean' ? open : !list.classList.contains('open');
  if (willOpen) {
    // 🔧 打开时显示全部历史（清空过滤），不用输入框已有值过滤——
    // 避免 epyc 等远程nest下输入框为当前目录时过滤失配导致"无匹配的历史目录"
    _renderWorkdirHistory('');
    list.classList.add('open');
    btn.classList.add('active');
  } else {
    list.classList.remove('open');
    btn.classList.remove('active');
  }
}

/**
 * 从历史列表选择工作目录：填入输入框并验证生效（确认时机，写历史）
 * 🔧 事务#3414：回填显示按路径自身风格（Windows 风格→反斜杠），与列表显示一致；
 * 生效仍传原始存储值（validateAndSetWorkdir 内部各分支自行兼容斜杠方向）
 * @param {string} path - 历史路径
 */
function _selectWorkdirFromHistory(path) {
  _toggleWorkdirHistoryList(false);
  const workdirInput = document.getElementById('workdir-input');
  if (workdirInput) {
    const displayPath = typeof toPathStyleDisplay === 'function' ? toPathStyleDisplay(path) : path;
    if (displayPath !== workdirInput.value) {
      workdirInput.value = displayPath;
    }
  }
  validateAndSetWorkdir(path, true);
}

/**
 * 绑定历史下拉框事件（标准combobox交互），防重复绑定。
 * 事件时序说明：
 * - 列表项/箭头用 mousedown+preventDefault，保证选择/切换时输入框不失焦，
 *   避免 blur 立即验证（events.js）与列表关闭的竞争
 * - 外部关闭用 mousedown（先于blur），focus 打开列表
 */
function _bindWorkdirHistoryEvents() {
  if (window._workdirHistoryBindDone) return;
  window._workdirHistoryBindDone = true;
  const combobox = document.querySelector('.workdir-combobox');
  const btn = document.getElementById('workdir-history-btn');
  const workdirInput = document.getElementById('workdir-input');

  // 箭头：mousedown 保持输入框焦点，click 切换展开/收起
  if (btn) {
    btn.addEventListener('mousedown', (e) => e.preventDefault());
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      _toggleWorkdirHistoryList();
    });
  }

  // 输入框：聚焦展开全部历史；输入时实时过滤
  if (workdirInput) {
    workdirInput.addEventListener('focus', () => {
      _toggleWorkdirHistoryList(true);
    });
    workdirInput.addEventListener('input', () => {
      // 列表已展开时实时过滤；未展开（如程序设值）不强制打开
      const list = document.getElementById('workdir-history-list');
      if (list && list.classList.contains('open')) {
        _renderWorkdirHistory(workdirInput.value);
      }
    });
  }

  // 点击combobox外部：关闭列表（mousedown 先于 blur，避免与失焦验证竞争）
  document.addEventListener('mousedown', (e) => {
    const list = document.getElementById('workdir-history-list');
    if (!list || !list.classList.contains('open')) return;
    if (combobox && !combobox.contains(e.target)) {
      _toggleWorkdirHistoryList(false);
    }
  });

  // Escape 关闭
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      _toggleWorkdirHistoryList(false);
    }
  });
}

_bindWorkdirHistoryEvents();

