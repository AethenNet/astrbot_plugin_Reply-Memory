/* ActiveReply 控制台 · 屏蔽与记忆操作（C46/r37 拆分自 app.js） */
"use strict";

function filterBlocks(entries, keyword) {
  const text = String(keyword || "").trim().toLowerCase();
  if (!text) return entries || [];
  return (entries || []).filter(
    (entry) =>
      String(entry.target || entry.user_id || entry.umo || "")
        .toLowerCase()
        .includes(text) ||
      String(entry.reason || "").toLowerCase().includes(text)
  );
}

/** 按「范围」联动显隐字段：all 只填用户 ID，group 额外填群号，umo 只填会话 UMO。 */
function syncBlockScopeFields() {
  const scopeEl = $("block-scope");
  const scope = scopeEl ? scopeEl.value : "all";
  const fields = [
    ["block-user-field", scope !== "umo"],
    ["block-group-field", scope === "group"],
    ["block-umo-field", scope === "umo"],
  ];
  fields.forEach(([id, visible]) => {
    const el = $(id);
    if (!el) return;
    el.hidden = !visible;
    el.style.display = visible ? "" : "none";
  });
}

function renderGlobalBlocks() {
  const view = state.blockState.global;
  const data = state.blocks || {};
  const entries = filterBlocks(data.global, view.search);
  renderBlockList(
    $("block-global-list"),
    entries,
    "all",
    "",
    view.search ? "没有匹配的屏蔽记录" : "暂无屏蔽记录",
    Boolean(view.search)
  );
  const list = $("block-global-list");
  if (list) list.classList.toggle("collapsed", !view.expanded);
  const toggle = $("block-toggle");
  if (toggle) {
    toggle.textContent = view.expanded ? "折叠" : `展开（${entries.length}）`;
  }
  renderBlockList(
    $("block-umo-ban-list"),
    filterBlocks(data.umo_ban, view.search),
    "umo",
    "",
    view.search ? "没有匹配的会话记录" : "暂无会话级封禁",
    Boolean(view.search)
  );
  applyStructuredRoles($("block-global-list"));
  applyStructuredRoles($("block-umo-ban-list"));
}

function renderGroupBlocks() {
  const view = state.blockState.group;
  const entries = filterBlocks(state.groupBlocks, view.search);
  renderBlockList(
    $("group-block-list"),
    entries,
    "group",
    (state.currentGroup || {}).group_id || "",
    view.search ? "没有匹配的屏蔽记录" : "本群暂无单独屏蔽记录",
    Boolean(view.search)
  );
  const list = $("group-block-list");
  if (list) list.classList.toggle("collapsed", !view.expanded);
  const toggle = $("group-block-toggle");
  if (toggle) {
    toggle.textContent = view.expanded ? "折叠" : `展开（${entries.length}）`;
  }
  applyStructuredRoles($("group-block-list"));
}

async function loadBlocks() {
  const requestId = (state.blocksSeq || 0) + 1;
  state.blocksSeq = requestId;
  try {
    const data = await callApi("GET", "blocks");
    if (requestId !== state.blocksSeq) return;
    state.blocks = data;
    const status = $("block-status");
    status.textContent = data.enabled ? "已启用" : "已关闭";
    status.className = `pill ${data.enabled ? "" : "muted-pill"}`;
    renderGlobalBlocks();
  } catch (error) {
    if (requestId !== state.blocksSeq) return;
    $("block-global-list").innerHTML = `<p class="muted small pad">加载失败：${escapeHtml(
      error.message || "未知错误"
    )}，请刷新重试</p>`;
  }
}

async function loadGroupBlocks() {
  const data = state.currentGroup;
  if (!data) return;
  const groupId = String(data.group_id);
  const requestId = (state.groupBlocksSeq || 0) + 1;
  state.groupBlocksSeq = requestId;
  try {
    const result = await callApi("GET", "blocks", { group_id: groupId });
    if (
      requestId !== state.groupBlocksSeq ||
      String(state.currentGroup?.group_id || "") !== groupId
    ) {
      return;
    }
    state.groupBlocks = result.group || [];
    renderGroupBlocks();
  } catch (error) {
    if (requestId !== state.groupBlocksSeq) return;
    const box = $("group-block-list");
    if (box) {
      box.innerHTML = `<p class="muted small pad">加载失败：${escapeHtml(
        error.message || "未知错误"
      )}，请刷新重试</p>`;
    }
  }
}

async function submitBlock(payload) {
  return callApi("POST", "blocks/add", payload);
}

async function onBlockAddGlobal() {
  const scope = $("block-scope").value;
  const userId = $("block-user").value.trim();
  const reason = $("block-reason").value.trim();
  const groupId = $("block-group").value.trim();
  const umo = $("block-umo").value.trim();
  const duration = $("block-duration").value.trim() || "0";
  if (scope === "umo") {
    if (!umo || /\s/.test(umo)) {
      toast("会话 UMO 应形如 平台:GroupMessage:群号，请修改后重试", true);
      return;
    }
  } else if (!/^[A-Za-z0-9]+$/.test(userId)) {
    toast("用户 ID 只能包含英文字母和数字，请修改后重试", true);
    return;
  } else if (scope === "group" && !groupId) {
    toast("请填写群号", true);
    return;
  }
  // 后端契约：umo 范围只提交 umo；group 范围带 group_id；all 只提交 user_id。
  const payload = { scope, duration, reason };
  if (scope === "umo") {
    payload.umo = umo;
  } else {
    payload.user_id = userId;
    if (scope === "group") payload.group_id = groupId;
  }
  try {
    await submitBlock(payload);
    toast("已添加屏蔽");
    $("block-user").value = "";
    $("block-umo").value = "";
    $("block-reason").value = "";
    $("block-duration").value = "0";
    // 无论加的是全局还是「仅本群」，都重新拉取屏蔽列表：此前只有 scope=all
    // 才刷新，按群添加后页面看起来像没生效（F41）。
    void loadBlocks();
    if (scope === "group") {
      toast(`已加入群 ${groupId} 的屏蔽列表`, false);
      if ((state.currentGroup || {}).group_id === groupId) {
        void loadGroupBlocks();
      }
    }
  } catch (error) {
    toastError(error, "添加失败，请重试");
  }
}

async function onBlockAddGroup() {
  const data = state.currentGroup;
  if (!data) return;
  const userId = $("group-block-user").value.trim();
  const reason = $("group-block-reason").value.trim();
  const duration = $("group-block-duration").value.trim() || "0";
  if (!/^[A-Za-z0-9]+$/.test(userId)) {
    toast("用户 ID 只能包含英文字母和数字，请修改后重试", true);
    return;
  }
  try {
    await submitBlock({
      user_id: userId,
      reason,
      scope: "group",
      group_id: data.group_id,
      duration,
    });
    toast("已在本群屏蔽该用户");
    $("group-block-user").value = "";
    $("group-block-reason").value = "";
    $("group-block-duration").value = "0";
    void loadGroupBlocks();
  } catch (error) {
    toastError(error, "添加失败，请重试");
  }
}

async function removeBlockEntry(button) {
  const target = button.dataset.blockRemove;
  const scope = button.dataset.blockScope || "all";
  const groupId = button.dataset.blockGroup || "";
  button.disabled = true;
  try {
    const payload = { scope, group_id: groupId };
    if (scope === "umo") payload.umo = target;
    else payload.user_id = target;
    await callApi("POST", "blocks/remove", payload);
    toast("已解除屏蔽");
    if (scope === "group") {
      void loadGroupBlocks();
    } else {
      void loadBlocks();
    }
  } catch (error) {
    toastError(error, "解除失败，请重试");
    button.disabled = false;
  }
}

async function loadAutoMemory() {
  // C37/F-L8：序号防乱序。
  const requestId = (state.autoMemorySeq || 0) + 1;
  state.autoMemorySeq = requestId;
  try {
    const data = await callApi("GET", "memory/auto");
    if (requestId !== state.autoMemorySeq) return;
    state.autoMemory = data;
    renderAutoMemory(data);
  } catch (error) {
    if (requestId !== state.autoMemorySeq) return;
    $("auto-memory-body").innerHTML = `<p class="muted small pad">加载失败：${escapeHtml(
      error.message || "未知错误"
    )}，请刷新重试</p>`;
  }
}

/** 展示自动记忆参数、开关状态和关键词/模型的记忆数量统计。 */
function renderAutoMemory(data) {
  if (!data) return;
  const memoryEnabled = data.memory_enabled !== false;
  const enabled = Boolean(data.enabled);
  const toggle = $("auto-memory-toggle");
  toggle.checked = Boolean(enabled && memoryEnabled);
  // 总开关关闭时也要允许从自动记忆页打开，由后端联动两个开关。
  toggle.disabled = false;
  const provider = data.provider_id ? data.provider_id : "跟随当前会话模型";
  const rows = [
    ["抽取模型", provider],
    ["累计消息记忆", `冷却后总结最近 ${data.batch_messages} 条`],
    ["抽取间隔", `${data.interval_minutes} 分钟`],
    ["私聊抽取频率", `每 ${data.private_every_n} 条`],
    ["最低置信度", Number(data.min_confidence).toFixed(2)],
    ["记忆作用域", AUTO_SCOPE_LABELS[data.scope] || data.scope || "-"],
  ];
  $("auto-memory-body").innerHTML = `
    <div class="auto-memory-grid">
      ${rows
        .map(
          ([label, value]) => `
        <div class="auto-memory-item">
          <span class="auto-memory-label">${escapeHtml(label)}</span>
          <span class="auto-memory-value">${escapeHtml(String(value))}</span>
        </div>`
        )
        .join("")}
    </div>
    `;
}

/** 切换自动记忆开关并刷新面板及记忆统计。 */
async function toggleAutoMemory() {
  const current = state.autoMemory;
  if (!current) return;
  const next = !current.enabled;
  const toggle = $("auto-memory-toggle");
  toggle.disabled = true;
  try {
    const data = await callApi("POST", "memory/auto/toggle", { enable: next });
    state.autoMemory = data;
    renderAutoMemory(data);
    toast(next ? "已开启自动记忆" : "已关闭自动记忆");
    void loadRagStats(true);
    if (state.view === "settings") void loadGlobal();
  } catch (error) {
    toastError(error, "切换失败，请重试");
  } finally {
    toggle.disabled = false;
    toggle.checked = Boolean(state.autoMemory?.enabled);
  }
}

/** 记忆来源筛选值的中文名（与筛选弹窗选项一致）。 */
const RAG_SOURCE_LABELS = {
  personal: "个人",
  group: "群聊",
  private: "私聊",
  unknown: "未知",
};

const RAG_KIND_LABELS = {
  fact: "事实",
  episode: "事件",
  plan: "计划",
  preference: "偏好",
  relation: "关系",
  experience: "经验",
};

/** 参与者身份筛选值的中文名（与筛选弹窗选项一致）。 */
const RAG_IDENTITY_LABELS = {
  owner: "所有者",
  group_owner: "群主",
  group_admin: "群管理",
  member: "群成员",
};

/** 生命周期筛选值的中文名（与筛选弹窗选项一致）。 */
const RAG_LIFECYCLE_LABELS = {
  expiring: "即将过期",
  expired: "已过期",
  stale: "低价值将归档",
  cold: "长期未访问",
};

/** r5（PR-08）：可见范围筛选值的中文名（与筛选弹窗选项一致）。 */
const RAG_ORIGIN_LABELS = {
  global: "全局",
  private: "私聊",
  cross_group: "跨群参与者",
  session: "本会话",
};

/** r5（PR-07）：记忆质量筛选值的中文名。 */
const RAG_QUALITY_LABELS = {
  low: "低质量",
};

/** r5（PR-08）：可见范围徽标（固定文案与固定类名，值来自后端枚举）。 */
const MEMORY_VISIBILITY_BADGES = {
  session: { label: "本会话", cls: "vis-session" },
  cross_group: { label: "参与者跨群", cls: "vis-cross-group" },
  private: { label: "私聊", cls: "vis-private" },
  global: { label: "全局", cls: "vis-global" },
};

/** 按后端 visibility 枚举生成可见范围徽标；未知值不渲染，避免注入类名。 */
function memoryVisibilityBadge(item) {
  const value =
    item && typeof item.visibility === "string" ? item.visibility : "";
  const meta = MEMORY_VISIBILITY_BADGES[value];
  if (!meta) return "";
  return `<span class="pill vis-badge ${meta.cls}">${meta.label}</span>`;
}

/** r5（PR-07）：低质量记忆徽标。 */
function memoryQualityBadge(item) {
  const quality =
    item && typeof item.quality === "string"
      ? item.quality
      : item && item.extra_metadata && item.extra_metadata.quality
        ? String(item.extra_metadata.quality)
        : "";
  if (quality !== "low") return "";
  return '<span class="pill quality-low" title="低置信度或分类待复核，召回升权会降低">低质量</span>';
}

/**
 * 兼容旧后端的可见范围推断（详情接口在旧版本可能没有 visibility 字段）：
 * 私聊作用域 → private；空作用域有参与者 → cross_group；空作用域 → global；
 * 其余群作用域 → session。与 page_api._memory_visibility 口径一致。
 */
function memoryVisibility(item) {
  const data = item && typeof item === "object" ? item : {};
  if (typeof data.visibility === "string" && MEMORY_VISIBILITY_BADGES[data.visibility]) {
    return data.visibility;
  }
  const scope = String(data.group_scope || "").trim();
  if (scope.toLowerCase().includes(":private:")) return "private";
  if (!scope) {
    return Array.isArray(data.related_role_ids) && data.related_role_ids.length
      ? "cross_group"
      : "global";
  }
  return "session";
}

/**
 * 把规范作用域显示成无平台前缀的群号：
 *   ``SnowLuma:996392557`` → ``996392557``；
 *   ``SnowLuma:private:10001`` → ``私聊 10001``；空作用域返回空串。
 */
function ragScopeLabel(scope) {
  const text = String(scope || "").trim();
  if (!text) return "";
  if (text === "__global__") return "全局";
  const parts = text.split(":").filter((part) => part);
  if (!parts.length) return text;
  const tail = parts[parts.length - 1];
  if (parts.some((part) => String(part).toLowerCase() === "private")) {
    return `私聊 ${tail}`;
  }
  return tail;
}

/**
 * 汇总「筛选弹窗」里生效的条件，供按钮显示与 title 提示。
 * 关键词/角色输入框本身已经展示内容，不重复放进按钮文案。
 * 输出顺序：参与者身份 → 记忆来源 → 群号，例如「群主 群聊 996392557」。
 */
function ragFilterSummary() {
  const parts = [];
  if (state.rag.identity) {
    parts.push(RAG_IDENTITY_LABELS[state.rag.identity] || state.rag.identity);
  }
  if (state.rag.memoryType) {
    parts.push(RAG_SOURCE_LABELS[state.rag.memoryType] || state.rag.memoryType);
  }
  if (state.rag.kind) {
    parts.push(RAG_KIND_LABELS[state.rag.kind] || state.rag.kind);
  }
  if (state.rag.needsReview) parts.push("待复核");
  if (state.rag.scope) {
    const scopeLabel = ragScopeLabel(state.rag.scope);
    if (scopeLabel) parts.push(scopeLabel);
  }
  if (state.rag.lifecycle) {
    parts.push(
      RAG_LIFECYCLE_LABELS[state.rag.lifecycle] || state.rag.lifecycle
    );
  }
  // r5：可见范围与低质量筛选也计入按钮摘要。
  if (state.rag.origin) {
    parts.push(RAG_ORIGIN_LABELS[state.rag.origin] || state.rag.origin);
  }
  if (state.rag.quality) {
    parts.push(RAG_QUALITY_LABELS[state.rag.quality] || state.rag.quality);
  }
  return parts;
}

/** 清空记忆筛选条件（保留「已归档」开关与弹窗开关），供筛选弹窗和空状态复用。 */
function clearRagFilters() {
  [
    "filter-type",
    "filter-kind",
    "filter-scope",
    "filter-identity",
    "filter-lifecycle",
    "filter-origin",
    "filter-quality",
    "rag-keyword",
    "rag-role",
  ].forEach((id) => {
    const el = $(id);
    if (el) el.value = "";
  });
  if ($("filter-review")) $("filter-review").checked = false;
  state.rag.memoryType = "";
  state.rag.kind = "";
  state.rag.needsReview = false;
  state.rag.scope = "";
  state.rag.identity = "";
  state.rag.lifecycle = "";
  state.rag.origin = "";
  state.rag.quality = "";
  state.rag.keyword = "";
  state.rag.role = "";
  state.rag.page = 1;
  syncRagFilterButton();
  void loadRagList();
}

/** 清空屏蔽列表搜索（全局 + 群内），供筛选无结果时的空状态按钮复用。 */
function clearBlockSearch(scope) {
  if (scope === "group") {
    state.blockState.group.search = "";
    const groupInput = $("group-block-search");
    if (groupInput) groupInput.value = "";
    renderGroupBlocks();
    return;
  }
  state.blockState.global.search = "";
  const globalInput = $("block-search");
  if (globalInput) globalInput.value = "";
  renderGlobalBlocks();
}

/** 把当前筛选内容同步到「筛选」按钮（无筛选时恢复为「筛选」）。 */
function syncRagFilterButton() {
  const button = $("rag-search");
  const label = $("rag-filter-label");
  if (!button || !label) return;
  const parts = ragFilterSummary();
  const active = parts.length > 0;
  const summary = parts.join(" ");
  button.classList.toggle("has-filters", active);
  label.textContent = active ? summary : "筛选";
  button.title = active ? `当前筛选：${summary}（点击修改）` : "筛选记忆";
  button.setAttribute(
    "aria-label",
    active ? `筛选，当前条件：${summary}` : "筛选记忆"
  );
}

/** 以当前页码、关键词、群范围和角色筛选条件加载记忆列表。 */
/** 记忆列表骨架：尺寸/行距与真实三行卡片一致。 */
function ragSkeletonRows(count = 6) {
  return Array.from(
    { length: count },
    () => `<tr class="mem-row skeleton-mem-row" aria-hidden="true">
      <td colspan="5" class="skeleton-mem-cell">
        <div class="skeleton-mem-card">
          <span class="skeleton skeleton-line skeleton-line-id"></span>
          <span class="skeleton skeleton-line skeleton-line-time"></span>
          <span class="skeleton skeleton-line skeleton-line-scope"></span>
          <span class="skeleton skeleton-arrow"></span>
        </div>
      </td>
    </tr>`
  ).join("");
}

function showRagSkeleton() {
  const body = $("rag-body");
  if (body) body.innerHTML = ragSkeletonRows(6);
}

/** 抽屉群列表骨架：行高与真实群条目一致。 */
function drawerSkeletonRows(count = 5) {
  return Array.from(
    { length: count },
    () => `<div class="drawer-group skeleton-drawer-row" aria-hidden="true">
      <span class="skeleton skeleton-avatar"></span>
      <span class="skeleton skeleton-name"></span>
      <span class="skeleton skeleton-dot"></span>
    </div>`
  ).join("");
}

function showGroupsSkeleton() {
  const drawer = $("drawer-groups");
  if (drawer) drawer.innerHTML = drawerSkeletonRows(5);
  const list = $("group-items");
  if (list) {
    list.innerHTML = `<div class="skeleton-group-list">${Array.from(
      { length: 5 },
      () => `<div class="group-item skeleton-group-item" aria-hidden="true">
        <span class="skeleton skeleton-avatar"></span>
        <span class="skeleton-group-text">
          <span class="skeleton skeleton-name"></span>
          <span class="skeleton skeleton-gid"></span>
        </span>
        <span class="skeleton skeleton-dot"></span>
      </div>`
    ).join("")}</div>`;
  }
}

async function loadRagList() {
  const requestId = (state.rag.requestId || 0) + 1;
  state.rag.requestId = requestId;
  setListBusy($("rag-body"), true);
  // 仅首次加载显示骨架；筛选、翻页、刷新保留当前列表。
  if (!state.rag.loadedOnce) showRagSkeleton();
  if (state.rag.selectMode) {
    state.rag.selected.clear();
    syncRagBulkBar();
  }
  syncRagFilterButton();
  const params = {
    page: state.rag.page,
    page_size: state.rag.pageSize,
  };
  if (state.rag.keyword) params.keyword = state.rag.keyword;
  if (state.rag.scope) params.group_scope = state.rag.scope;
  if (state.rag.role) params.role_id = state.rag.role;
  if (state.rag.memoryType) params.memory_type = state.rag.memoryType;
  if (state.rag.kind) params.kind = state.rag.kind;
  if (state.rag.needsReview) params.needs_review = 1;
  // r3.3m：「已归档」视图下生命周期筛选无意义（后端也会忽略，这里同步隐藏）。
  if (state.rag.lifecycle && !state.rag.archivedOnly) {
    params.lifecycle = state.rag.lifecycle;
  }
  if (state.rag.identity) params.identity = state.rag.identity;
  // r5（PR-08/PR-07）：来源可见范围与低质量筛选由后端 SQL 过滤。
  if (state.rag.origin) params.origin = state.rag.origin;
  if (state.rag.quality) params.quality = state.rag.quality;
  // r3.3：只查看已归档记录时传 archived_only，不再使用旧的 include_archived。
  if (state.rag.archivedOnly) params.archived_only = 1;
  try {
    const data = await callApi("GET", "rag/list", params);
    // 慢请求不能覆盖后来的筛选/翻页结果。
    if (requestId !== state.rag.requestId) return;
    state.rag.total = Number(data.total || 0);
    state.rag.hasMore = Boolean(data.has_more);
    const totalPages = Math.max(1, Math.ceil(state.rag.total / state.rag.pageSize));
    // r3.3m：删除/归档最后一页的最后一条后，页码自动回收到有效范围。
    if (state.rag.page > totalPages && !state.rag.clamping) {
      state.rag.clamping = true;
      state.rag.page = totalPages;
      try {
        await loadRagList();
      } finally {
        state.rag.clamping = false;
      }
      return;
    }
    state.rag.items = Array.isArray(data.items) ? data.items : [];
    state.rag.loadedOnce = true;
    renderRagRows(state.rag.items);
    applyStructuredRoles($("rag-body"));
    $("rag-page-info").textContent = `第 ${state.rag.page} / ${totalPages} 页 · 共 ${formatNumber(
      state.rag.total
    )} 条`;
    $("rag-prev").disabled = state.rag.page <= 1;
    $("rag-next").disabled = !state.rag.hasMore;
    announceLoad(`已加载 ${state.rag.total} 条记忆`);
  } catch (error) {
    if (requestId === state.rag.requestId) {
      toastError(error, "加载记忆列表失败，请重试");
    }
  } finally {
    // 准备阶段异常也不会让列表永久 aria-busy；过期请求交给更新的请求复位。
    if (requestId === state.rag.requestId) setListBusy($("rag-body"), false);
  }
}

/** 从关键词/角色输入框同步筛选条件，并从第一页重查（r3.3 快捷搜索）。 */
function quickSearchRag() {
  const keyword = $("rag-keyword");
  const role = $("rag-role");
  state.rag.keyword = keyword ? keyword.value.trim() : state.rag.keyword;
  state.rag.role = role ? role.value.trim() : state.rag.role;
  state.rag.page = 1;
  void loadRagList();
}

/** 同步「已归档」按钮的高亮态与 aria-pressed。 */
function syncRagArchivedButton() {
  const button = $("rag-archived-btn");
  if (!button) return;
  const active = Boolean(state.rag.archivedOnly);
  button.classList.toggle("active", active);
  button.setAttribute("aria-pressed", active ? "true" : "false");
}

/** 切换「已归档」过滤：只看归档记录或回到正常列表（r3.3）。 */
function toggleRagArchived() {
  if (state.rag.selectMode) {
    state.rag.selectMode = false;
    state.rag.selected.clear();
  }
  state.rag.archivedOnly = !state.rag.archivedOnly;
  if (state.rag.archivedOnly) {
    // r3.3m：已归档视图与生命周期筛选互斥，避免组合出恒空结果。
    state.rag.lifecycle = "";
    const select = $("filter-lifecycle");
    if (select) select.value = "";
  }
  state.rag.page = 1;
  syncRagArchivedButton();
  // 退出批量选择时同步刷新选择按钮/批量栏，避免按钮残留 active 高亮。
  syncRagBulkBar();
  void loadRagList();
}

/** 同步批量选择按钮与批量操作栏的状态。 */
function syncRagSelectButton() {
  const button = $("rag-select-btn");
  if (!button) return;
  const active = Boolean(state.rag.selectMode);
  button.classList.toggle("active", active);
  button.setAttribute("aria-pressed", active ? "true" : "false");
  button.title = active ? "退出批量选择" : "批量选择";
}

function syncRagBulkBar() {
  const bar = $("rag-bulk-bar");
  if (bar) bar.hidden = !state.rag.selectMode;
  const count = state.rag.selected.size;
  const countLabel = $("rag-bulk-count");
  if (countLabel) countLabel.textContent = `已选 ${count} 条`;
  const archiveBtn = $("rag-bulk-archive");
  if (archiveBtn) {
    archiveBtn.textContent = state.rag.archivedOnly ? "取消归档" : "归档";
    archiveBtn.disabled = count === 0;
  }
  const deleteBtn = $("rag-bulk-delete");
  if (deleteBtn) deleteBtn.disabled = count === 0;
  // 无论批量栏是否存在都要同步选择按钮，避免按钮状态卡死。
  syncRagSelectButton();
}

/** 进入/退出批量选择模式；进入时清空旧选择。 */
function toggleRagSelectMode(force) {
  const next = typeof force === "boolean" ? force : !state.rag.selectMode;
  if (next === state.rag.selectMode) {
    // 即使状态没变也重新同步，修复历史遗留的 active 高亮卡住。
    syncRagBulkBar();
    return;
  }
  state.rag.selectMode = next;
  state.rag.selected.clear();
  // 先同步按钮，再重绘；即使渲染异常也不会把按钮高亮卡住。
  syncRagSelectButton();
  try {
    renderRagRows(state.rag.items);
    applyStructuredRoles($("rag-body"));
  } finally {
    syncRagBulkBar();
    syncRagSelectButton();
  }
}

/** 切换单条记忆的勾选状态。 */
function toggleRagSelected(memoryId) {
  const id = String(memoryId);
  if (!id) return;
  if (state.rag.selected.has(id)) state.rag.selected.delete(id);
  else state.rag.selected.add(id);
  const row = document.querySelector(
    `.mem-row[data-mem-row="${CSS.escape(id)}"]`
  );
  const selected = state.rag.selected.has(id);
  row?.classList.toggle("selected", selected);
  const check = row?.querySelector("[data-select]");
  if (check) {
    check.classList.toggle("checked", selected);
    check.setAttribute("aria-pressed", selected ? "true" : "false");
  }
  syncRagBulkBar();
}

/** 批量归档/取消归档已选记忆。 */
/** C33/F-M10：限流并发执行（默认 4），返回与输入同序的结果。 */
async function runLimited(items, limit, fn) {
  const list = Array.from(items || []);
  const results = new Array(list.length);
  if (!list.length) return results;
  let cursor = 0;
  const workerCount = Math.min(Math.max(1, limit), list.length);
  const workers = Array.from({ length: workerCount }, async () => {
    while (cursor < list.length) {
      const index = cursor;
      cursor += 1;
      results[index] = await fn(list[index], index);
    }
  });
  await Promise.all(workers);
  return results;
}

/** 批量操作执行期禁用批量栏，避免并发点击。 */
function setBulkButtonsDisabled(disabled) {
  document
    .querySelectorAll("#rag-bulk-bar button, [id^='rag-bulk']")
    .forEach((button) => {
      if (button.id === "rag-bulk-cancel") {
        button.disabled = disabled;
        return;
      }
      button.disabled = disabled;
    });
}

async function bulkArchiveSelected() {
  const ids = [...state.rag.selected];
  if (!ids.length) return;
  const archivedMode = state.rag.archivedOnly;
  const verb = archivedMode ? "取消归档" : "归档";
  const confirmed = await askConfirm(
    `${verb}已选的 ${ids.length} 条记忆？`,
    { danger: false, okText: verb }
  );
  if (!confirmed) return;
  setBulkButtonsDisabled(true);
  let results = [];
  try {
    // C33/F-M10：前端限流 4 路并发，避免串行 N 次请求。
    results = await runLimited(ids, 4, async (id) => {
      try {
        await callApi(
          "POST",
          `rag/${encodeURIComponent(id)}/${archivedMode ? "unarchive" : "archive"}`,
          {}
        );
        return true;
      } catch {
        return false;
      }
    });
  } finally {
    setBulkButtonsDisabled(false);
  }
  const ok = results.filter((item) => item === true).length;
  const failed = ids.length - ok;
  state.rag.selected.clear();
  state.rag.selectMode = false;
  renderRagRows(state.rag.items);
  applyStructuredRoles($("rag-body"));
  syncRagBulkBar();
  await loadRagStats(false);
  await loadRagList();
  toast(
    failed
      ? `${verb}完成 ${ok} 条，失败 ${failed} 条`
      : `已${verb} ${ok} 条`
  );
}

/** 批量删除已选记忆（进入回收站，可单条撤销）。 */
async function bulkDeleteSelected() {
  const ids = [...state.rag.selected];
  if (!ids.length) return;
  const confirmed = await askConfirm(
    `删除已选的 ${ids.length} 条记忆？删除后进入回收站。`,
    { danger: true, okText: "删除" }
  );
  if (!confirmed) return;
  const trashIds = [];
  setBulkButtonsDisabled(true);
  let results = [];
  try {
    results = await runLimited(ids, 4, async (id) => {
      try {
        const data = await callApi(
          "POST",
          `rag/${encodeURIComponent(id)}/delete`,
          {}
        );
        return data && data.trash_id ? data.trash_id : true;
      } catch {
        return false;
      }
    });
  } finally {
    setBulkButtonsDisabled(false);
  }
  for (const item of results) {
    if (typeof item === "number" && item > 0) trashIds.push(item);
  }
  const ok = results.filter((item) => item === true || typeof item === "number").length;
  const failed = ids.length - ok;
  state.rag.selected.clear();
  state.rag.selectMode = false;
  renderRagRows(state.rag.items);
  applyStructuredRoles($("rag-body"));
  syncRagBulkBar();
  await loadRagStats(false);
  await loadRagList();
  showSnackbar(
    failed ? `已删除 ${ok} 条，失败 ${failed} 条` : `已删除 ${ok} 条`,
    trashIds
  );
}

/* r5（PR-03）：召回调试台与最近召回轨迹。接口只读，不写记忆、不增加访问计数。 */

/** 召回过滤原因键的固定文案；未知键原样展示（后端可能新增原因）。 */
const RECALL_FILTER_REASON_LABELS = {
  below_similarity: "相似度不足",
  episode_aggregated: "事件聚合",
  mmr_dedup: "MMR 去重",
  budget: "字数预算",
  empty_content: "空内容",
  limit: "条数上限",
};

function recallFilterReasonLabel(key) {
  const text = String(key || "");
  return RECALL_FILTER_REASON_LABELS[text] || text || "未知";
}

/** 调试结果里的浮点展示；非法值显示 "-"。 */
function recallNumber(value, digits = 0) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "-";
  return digits > 0 ? parsed.toFixed(digits) : String(Math.round(parsed));
}

/** 渲染单条召回轨迹的时间：支持秒级时间戳与 ISO 字符串。 */
function recallTraceTime(value) {
  const text = String(value ?? "").trim();
  if (!text) return "-";
  if (/^\d+(\.\d+)?$/.test(text)) return formatClockTime(Number(text));
  return text.replace("T", " ").slice(0, 19);
}

/** 渲染分路候选表（词法/向量通道共用）。 */
function recallCandidateTable(title, channel) {
  const data = channel && typeof channel === "object" ? channel : {};
  const candidates = Array.isArray(data.candidates) ? data.candidates : [];
  const skip = data.skip_reason
    ? ` · 跳过原因：${escapeHtml(String(data.skip_reason))}`
    : "";
  const rows = candidates.length
    ? candidates
        .map((candidate) => {
          const item = candidate && typeof candidate === "object" ? candidate : {};
          const score = recallNumber(item.score, 3);
          const excerpt = escapeHtml(String(item.excerpt || ""));
          return `<tr><td class="mono">${escapeHtml(
            String(item.id ?? "-")
          )}</td><td class="mono">${score}</td><td class="recall-excerpt">${
            excerpt || '<span class="muted">-</span>'
          }</td></tr>`;
        })
        .join("")
    : '<tr><td colspan="3" class="muted center pad">无候选</td></tr>';
  return `<section class="recall-channel">
    <div class="recall-channel-head">
      <b>${escapeHtml(title)}</b>
      <span class="muted small">${data.ran ? "已执行" : "未执行"} · 候选 ${formatNumber(
        data.count
      )} · Top ${recallNumber(data.top, 3)}${skip}</span>
    </div>
    <table class="table recall-table">
      <thead><tr><th>ID</th><th>分数</th><th>摘要</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
  </section>`;
}

/** 渲染模拟召回结果：规则/模式/分路候选/过滤原因/最终卡片/字数/耗时。 */
function renderRecallDebug(data) {
  const container = $("recall-debug-result");
  if (!container) return;
  const result = data && typeof data === "object" ? data : {};
  const channels =
    result.channels && typeof result.channels === "object" ? result.channels : {};
  const filters =
    result.filters && typeof result.filters === "object" ? result.filters : {};
  const filterRows = Object.keys(filters).length
    ? Object.entries(filters)
        .map(
          ([key, count]) =>
            `<span class="pill recall-filter-pill">${escapeHtml(
              recallFilterReasonLabel(key)
            )} ${formatNumber(count)}</span>`
        )
        .join("")
    : '<span class="muted small">无</span>';
  const selected = Array.isArray(result.selected) ? result.selected : [];
  const selectedHtml = selected.length
    ? selected
        .map((entry) => {
          const item = entry && typeof entry === "object" ? entry : {};
          const kind = String(item.kind || "");
          const kindLabel = MEMORY_KIND_BADGES[kind]
            ? MEMORY_KIND_BADGES[kind].label
            : kind || "-";
          return `<li class="recall-selected-item">
            <span class="mono muted">#${escapeHtml(String(item.id ?? "-"))}</span>
            <span class="pill">${escapeHtml(kindLabel)}</span>
            <span class="pill">${escapeHtml(String(item.origin_label || "-"))}</span>
            <p class="recall-selected-line">${escapeHtml(
              String(item.card_line || "")
            )}</p>
            ${
              item.content_excerpt
                ? `<p class="muted small recall-selected-excerpt">${escapeHtml(
                    String(item.content_excerpt)
                  )}</p>`
                : ""
            }
          </li>`;
        })
        .join("")
    : '<li class="muted small">没有选中任何记忆</li>';
  const degraded = result.degraded
    ? '<span class="pill pill-warn">降级</span>'
    : "";
  const cacheHit = result.cache_hit ? '<span class="pill">缓存命中</span>' : "";
  container.classList.remove("muted");
  container.innerHTML = `
    <div class="recall-debug-summary-row">
      <span class="pill">${result.rules_hit ? "规则命中" : "规则未命中"}</span>
      <span class="pill">模式 ${escapeHtml(String(result.mode || "-"))}</span>
      <span class="pill">融合 ${formatNumber(result.fused_count)}</span>
      <span class="pill">重排 Top ${recallNumber(result.rerank_top, 3)}</span>
      <span class="pill">注入 ${formatNumber(result.inject_chars)} 字</span>
      <span class="pill">耗时 ${recallNumber(result.elapsed_ms, 1)} ms</span>
      ${degraded}${cacheHit}
      <span class="muted small mono">hash ${escapeHtml(
        String(result.query_hash || "-")
      )}</span>
    </div>
    <div class="recall-filter-row"><span class="muted small">过滤原因：</span>${filterRows}</div>
    ${
      result.inject_preview
        ? `<details class="recall-inject-preview"><summary>实际注入预览<span class="muted small">${formatNumber(
            result.inject_chars
          )} 字</span></summary><pre class="mono">${escapeHtml(
            String(result.inject_preview)
          )}</pre></details>`
        : ""
    }
    <div class="recall-channels">
      ${recallCandidateTable("词法通道", channels.lexical)}
      ${recallCandidateTable("向量通道", channels.vector)}
    </div>
    <section class="recall-selected">
      <div class="recall-channel-head"><b>最终注入卡片</b><span class="muted small">${
        selected.length
      } 条</span></div>
      <ul class="recall-selected-list">${selectedHtml}</ul>
    </section>`;
}

/** 用当前输入模拟一次召回，并把结果渲染到调试区。 */
async function runRecallDebug() {
  const textArea = $("recall-debug-text");
  const text = textArea ? textArea.value.trim() : "";
  if (!text) {
    toast("先输入要模拟召回的文本", true);
    textArea?.focus();
    return;
  }
  if (!state.dev.token) {
    resetDevGate();
    toast("请先输入开发者密钥", true);
    return;
  }
  const payload = {
    text,
    scope: ($("recall-debug-scope")?.value || "").trim(),
    sender: ($("recall-debug-sender")?.value || "").trim(),
    kind: ($("recall-debug-kind")?.value || "").trim(),
    dev_token: state.dev.token,
  };
  // C37/F-L8：模拟召回防重入 + 序号，迟到的旧响应不覆盖新结果。
  const runButton = $("recall-debug-run");
  if (runButton && runButton.disabled) return;
  const requestId = (state.rag.debugSeq || 0) + 1;
  state.rag.debugSeq = requestId;
  if (runButton) runButton.disabled = true;
  const container = $("recall-debug-result");
  if (container) {
    container.classList.add("muted");
    container.textContent = "正在模拟召回…";
  }
  try {
    const data = await callApi("POST", "rag-debug", payload);
    if (requestId !== state.rag.debugSeq) return;
    renderRecallDebug(data);
  } catch (error) {
    if (requestId !== state.rag.debugSeq) return;
    if (container) {
      container.classList.add("muted");
      container.textContent = error.message || "模拟召回失败";
    }
    toastError(error, "模拟召回失败，请重试");
  } finally {
    if (runButton) runButton.disabled = false;
  }
}

/** 渲染最近召回轨迹列表。 */
function renderRecallTrace(data) {
  const list = $("recall-trace-list");
  const meta = $("recall-trace-meta");
  if (!list) return;
  const result = data && typeof data === "object" ? data : {};
  const records = Array.isArray(result.records) ? result.records : [];
  if (meta) {
    meta.textContent = result.enabled
      ? `共 ${formatNumber(result.total)} 条 · 最多 ${formatNumber(result.limit)} 条`
      : "召回追踪已关闭（memory_trace_enabled）";
  }
  if (!result.enabled) {
    list.innerHTML =
      '<p class="muted small pad">召回追踪已关闭，可在全局设置中开启后查看</p>';
    return;
  }
  if (!records.length) {
    list.innerHTML =
      '<p class="muted small pad">暂无召回记录（触发一次自动召回后出现）</p>';
    return;
  }
  list.innerHTML = records
    .map((record) => {
      const entry = record && typeof record === "object" ? record : {};
      const filters =
        entry.filter_reasons && typeof entry.filter_reasons === "object"
          ? entry.filter_reasons
          : {};
      const filterText = Object.entries(filters)
        .map(
          ([key, count]) =>
            `${recallFilterReasonLabel(key)} ${formatNumber(count)}`
        )
        .join(" · ");
      const degraded = entry.degraded
        ? '<span class="pill pill-warn">降级</span>'
        : "";
      const cache = entry.cache_hit ? '<span class="pill">缓存</span>' : "";
      const selected = Array.isArray(entry.selected_ids)
        ? entry.selected_ids
        : [];
      return `<article class="recall-trace-item">
        <div class="recall-trace-head">
          <span class="mono">${escapeHtml(recallTraceTime(entry.ts))}</span>
          <span class="pill">${escapeHtml(String(entry.origin || "-"))}</span>
          <span class="pill">${entry.rules_hit ? "规则命中" : "规则未命中"}</span>
          <span class="pill">模式 ${escapeHtml(String(entry.mode || "-"))}</span>
          ${degraded}${cache}
        </div>
        <p class="muted small">词法 ${formatNumber(
          entry.lexical_count
        )} · 向量 ${formatNumber(entry.vector_count)} · 融合 ${formatNumber(
          entry.fused_count
        )} · 重排 Top ${recallNumber(
          entry.rerank_top,
          3
        )} · 注入 ${formatNumber(entry.inject_chars)} 字 · ${recallNumber(
          entry.elapsed_ms,
          1
        )} ms${filterText ? ` · 过滤：${escapeHtml(filterText)}` : ""}</p>
        <p class="muted small">选中 #${escapeHtml(
          selected.join(", ") || "-"
        )} · hash ${escapeHtml(String(entry.query_hash || "-"))}</p>
      </article>`;
    })
    .join("");
}

/** 加载最近召回轨迹；首次展开调试区或手动刷新时调用。 */
async function loadRecallTrace(force = false) {
  if (!force && state.rag.traceLoaded) return;
  const list = $("recall-trace-list");
  // C9/B-M2：轨迹接口改为 POST + body 令牌；未解锁时明确提示。
  if (!state.dev.token) {
    if (list) {
      list.innerHTML =
        '<p class="muted small pad">先解锁开发者模式，再查看最近召回。</p>';
    }
    return;
  }
  if (list) list.innerHTML = '<p class="muted small pad">正在加载最近召回…</p>';
  try {
    const data = await callApi("POST", "rag-trace", {
      limit: 20,
      dev_token: state.dev.token,
    });
    state.rag.traceLoaded = true;
    renderRecallTrace(data);
  } catch (error) {
    if (list) {
      list.innerHTML = `<p class="muted small pad">${escapeHtml(
        error.message || "加载召回轨迹失败"
      )}</p>`;
    }
  }
}

/** 查询并在详情抽屉中展示指定记忆的完整 JSON 内容。 */
