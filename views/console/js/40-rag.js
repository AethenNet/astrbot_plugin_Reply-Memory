/* ActiveReply 控制台 · 记忆列表（C46/r37 拆分自 app.js） */
"use strict";

function collectGlobalValues() {
  const values = {};
  state.globalParseErrors = new Set();
  document.querySelectorAll("#global-form [data-global-path]").forEach((input) => {
    const path = input.dataset.globalPath;
    const type = input.dataset.globalType;
    let value;
    if (type === "bool") {
      value = input.checked;
    } else if (type === "int" || type === "float") {
      // r3.3u：用户手输的精确值优先（避免 range 恢复 step 后被吸附）。
      value =
        input.dataset.exactValue !== undefined
          ? Number(input.dataset.exactValue)
          : Number(input.value);
    } else if (type === "list") {
      value = input.value
        .split(/[\n,，]/)
        .map((item) => item.trim())
        .filter(Boolean);
    } else if (type === "dict") {
      // C38/F-L11：JSON 写错时标记错误并阻止保存，不再静默丢弃。
      if (!(state.globalParseErrors instanceof Set)) state.globalParseErrors = new Set();
      try {
        value = JSON.parse(input.value || "{}");
        state.globalParseErrors.delete(path);
        input.classList.remove("invalid");
      } catch (error) {
        value = {};
        state.globalParseErrors.add(path);
        input.classList.add("invalid");
      }
    } else {
      value = input.value;
    }
    setPath(values, path, value);
  });
  // 把当前 DOM 编辑值同步回状态，避免条件字段重绘时用旧值覆盖未保存文本。
  state.globalValues = values;
  return values;
}

/** 提交收集后的全局设置，展示写盘警告，并刷新配置及概览。 */
async function saveGlobal() {
  if (state.globalParseErrors instanceof Set && state.globalParseErrors.size) {
    toast("有字段的 JSON 格式不正确，请修正后再保存", true);
    return;
  }
  const button = $("save-global");
  button.disabled = true;
  $("global-hint").textContent = "保存中…";
  try {
    const saveVersion = state.globalEditVersion || 0;
    const result = await callApi("POST", "config/save", {
      values: collectGlobalValues(),
    });
    if ((state.globalEditVersion || 0) !== saveVersion) {
      // 保存期间又有输入：保留当前表单和 dirty 状态，不能重绘覆盖。
      $("global-hint").textContent = "已保存；保存期间的新修改尚未提交";
      toast("已保存，但有新修改尚未提交");
      return;
    }
    state.globalDirty = false;
    state.globalDirtyPaths = new Set();
    setSaveDirty("save-global", false);
    const savedHint = result.warning
      ? `已保存，但写盘失败：${result.warning}`
      : "已保存，立即生效";
    toast(result.warning ? "已保存（写盘失败，仅本次运行生效）" : "全局配置已保存");
    await loadGlobal();
    await loadOverview();
    // loadGlobal 会重绘表单；提示写在重绘之后才不会被清掉。
    $("global-hint").textContent = savedHint;
  } catch (error) {
    $("global-hint").textContent = "";
    toastError(error, "保存失败，请重试");
  } finally {
    button.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* 记忆 RAG                                                            */
/* ------------------------------------------------------------------ */
/** 渲染「当前遗忘规则」摘要：TTL、衰减、归档阈值与巩固周期（r3.3l）。 */
function renderRagRules(rules) {
  const box = $("rag-rules");
  if (!box) return;
  if (!rules || typeof rules !== "object") {
    box.textContent = "";
    return;
  }
  const base = rules.ttl_base || {};
  const days = (value) => (Number(value) > 0 ? `${Number(value)}天` : "永久");
  const ttlText = rules.ttl_adaptive
    ? `TTL 计划${days(base.plan)} / 事件${days(base.episode)} / 偏好${days(
        base.preference
      )} / 关系${days(base.relation)} / 事实${days(base.fact)}（自适应）`
    : "TTL 使用旧版按类型硬过期";
  const decayText = rules.decay_enable
    ? `重要性每天衰减 ${(Number(rules.decay_rate || 0) * 100).toFixed(
        2
      )}%（下限 ${Number(rules.decay_floor || 0).toFixed(2)}）`
    : "重要性不随时间衰减";
  const archiveText = rules.archive_enable
    ? `低价值（有效重要性 ≤ ${Number(rules.archive_importance || 0).toFixed(
        2
      )}）且 ${Number(rules.archive_days)} 天未访问归档`
    : "低价值归档关闭";
  const retention = Number(rules.archive_retention_days || 0);
  const retentionText =
    retention > 0 ? `归档保留 ${retention} 天后物理清理` : "归档永久保留";
  const consolidation = rules.consolidation_enable
    ? `每 ${Number(rules.consolidation_interval_days)} 天巩固一次`
    : "巩固关闭";
  box.innerHTML =
    "<b>遗忘规则：</b>" +
    [ttlText, decayText, archiveText, retentionText, consolidation]
      .map((text) => escapeHtml(text))
      .join(" · ");
}

/** 加载记忆统计；需要筛选器选项时同时更新可用群作用域。 */
async function loadRagStats(updateScopes = false) {
  // C37/F-L8：旧响应不能覆盖新状态（快速刷新/切页时的乱序保护）。
  const requestId = (state.rag.statsSeq || 0) + 1;
  state.rag.statsSeq = requestId;
  try {
    const data = await callApi("GET", "rag/stats");
    if (requestId !== state.rag.statsSeq) return;
    const stats = data.stats || {};
    if (updateScopes) {
      state.rag.scopes = data.group_scopes || [];
      const select = $("filter-scope");
      if (select) {
        select.innerHTML = [
          `<option value="">全部群范围</option>`,
          // r3.3j：可单独筛选全局层记忆（群作用域为空）。
          `<option value="__global__">全局</option>`,
          ...state.rag.scopes.map((scope) => {
            const scopeLabel = ragScopeLabel(scope) || scope;
            return `<option value="${escapeHtml(scope)}">${escapeHtml(
              scopeLabel
            )}</option>`;
          }),
        ].join("");
      }
    }
    state.rag.rules = data.rules || null;
    renderRagRules(state.rag.rules);
    renderStatsTray(stats);
    renderSourceCard(stats);
  } catch (error) {
    toastError(error, "加载记忆统计失败，请重试");
  }
}

/** 渲染「记忆统计」托盘：默认折叠，展开后 4 列小卡片。 */
function renderStatsTray(stats) {
  const card = $("rag-stats-card");
  if (!card) return;
  const sources = stats.source_counts || {};
  const span = stats.oldest_memory_time_iso
    ? `${String(stats.oldest_memory_time_iso).slice(0, 10)} 起`
    : "-";
  const items = [
    ["记忆总数", formatNumber(stats.total_memories), ""],
    ["群范围数", formatNumber(stats.group_scope_count), "不同 scope"],
    ["角色数", formatNumber(stats.role_count), "关联角色 ID"],
    ["今日新增", formatNumber(stats.today), ""],
    ["关键词记忆", formatNumber(sources.keyword), ""],
    ["模型抽取", formatNumber(sources.model), ""],
    // r3.3k：遗忘可见性（即将过期 / 已过期未归档 / 已归档）。
    ["即将过期", formatNumber(stats.expiring_soon), "7 天内"],
    ["已过期未归档", formatNumber(stats.expired_active), "等待归档"],
    ["已归档", formatNumber(stats.archived_count), "不再召回"],
    // r3.3l：最近 7 天新归档（遗忘）数量与原因分布。
    [
      "本周遗忘",
      formatNumber(stats.weekly_forgotten),
      Object.entries(stats.weekly_by_reason || {})
        .map(
          ([reason, count]) =>
            `${ARCHIVE_REASON_LABELS[reason] || escapeHtml(String(reason))} ${formatNumber(
              count
            )}`
        )
        .join(" · "),
    ],
  ];
  const expanded = card.dataset.expanded === "1";
  card.innerHTML = `
    <button id="stats-card-toggle" class="source-card-head" type="button">
      <span><b>记忆统计</b><span class="muted small">总数 / 来源 / 时间跨度</span></span>
      <span class="pill">${formatNumber(stats.total_memories)} 条</span>
      <span class="icon source-caret icon-arrow-right" aria-hidden="true"></span>
    </button>
    <div class="source-tray ${expanded ? "open" : ""}">
      <div class="stats-grid-mini">
        <div class="mini-card time-span-card">
          <span class="mini-label">时间跨度</span>
          <b class="mini-value">${escapeHtml(span)}</b>
          <span class="mini-hint">${escapeHtml(
            stats.latest_memory_time_iso
              ? `最近 ${String(stats.latest_memory_time_iso).slice(0, 10)}`
              : "暂无记录"
          )}</span>
        </div>
        ${items
          .map(
            ([label, value, hint]) => `
          <div class="mini-card">
            <span class="mini-label">${label}</span>
            <b class="mini-value">${value}</b>
            ${hint ? `<span class="mini-hint">${hint}</span>` : ""}
          </div>`
          )
          .join("")}
      </div>
    </div>`;
  $("stats-card-toggle").addEventListener("click", () => {
    const next = card.dataset.expanded !== "1";
    card.dataset.expanded = next ? "1" : "0";
    card.querySelector(".source-tray").classList.toggle("open", next);
  });
}

/** 渲染「记忆来源」卡片与可展开托盘。 */
function renderSourceCard(stats) {
  const card = $("rag-source-card");
  if (!card) return;
  const types = stats.type_counts || {};
  const rows = [
    ["个人", Number(types.personal || 0), "personal"],
    ["群聊", Number(types.group || 0), "group"],
    ["私聊", Number(types.private || 0), "private"],
    ["未知", Number(types.unknown || 0), "unknown"],
  ];
  // 徽标展示真实合计；除零兜底只能用在进度条宽度上，否则 0 条会显示成 1 条。
  const total = rows.reduce((sum, row) => sum + row[1], 0);
  const barScale = total || 1;
  const expanded = card.dataset.expanded === "1";
  card.innerHTML = `
    <button id="source-card-toggle" class="source-card-head" type="button">
      <span><b>记忆来源</b><span class="muted small">个人 / 群聊 / 私聊 / 未知</span></span>
      <span class="pill">${formatNumber(total)} 条</span>
      <span class="icon source-caret icon-arrow-right" aria-hidden="true"></span>
    </button>
    <div class="source-tray ${expanded ? "open" : ""}">
      ${rows
        .map(
          ([label, count, kind]) => `
        <div class="source-row${count === 0 ? " is-zero" : ""}">
          <span class="source-dot ${kind}"></span>
          <span class="source-label">${label}</span>
          <span class="source-count">${formatNumber(count)}</span>
          <span class="source-bar"><i class="${kind}" style="width:${count === 0 ? 0 : (count / barScale) * 100}%"></i></span>
        </div>`
        )
        .join("")}
    </div>`;
  $("source-card-toggle").addEventListener("click", () => {
    const next = card.dataset.expanded !== "1";
    card.dataset.expanded = next ? "1" : "0";
    card.querySelector(".source-tray").classList.toggle("open", next);
  });
}

/** 记忆类型白名单：只有已知枚举才能拼进 CSS 类名（F44）。 */
const MEMORY_TYPE_CLASSES = new Set(["personal", "group", "private"]);

/** 归档原因文案（由服务端写入 archive_reason；旧数据为空）。 */
const ARCHIVE_REASON_LABELS = {
  expired: "过期",
  stale: "低价值",
  consolidation: "巩固",
  manual: "手动",
};

/** 角色徽标：值来自记忆元数据，只使用固定文案与固定类名，避免被投毒。 */
const ROLE_BADGES = {
  owner: { label: "所有者", cls: "role-owner" },
  group_owner: { label: "群主", cls: "role-group_owner" },
  group_admin: { label: "群管", cls: "role-group_admin" },
  member: { label: "群成员", cls: "role-member" },
};

/** 稳定参与者标签：昵称#后四位；没有身份记录时用「用户#后四位」。 */
function participantLabel(id, participantIdentities) {
  const target = String(id || "").trim();
  if (!target) return "-";
  const list = Array.isArray(participantIdentities) ? participantIdentities : [];
  const found = list.find(
    (entry) => entry && String(entry.sender_id || "").trim() === target
  );
  if (!found) return `用户#${target.slice(-4)}`;
  if (found.is_bot) return "我";
  const name = String(found.display_name || "").trim();
  if (!name || name === target) return `用户#${target.slice(-4)}`;
  return `${name}#${target.slice(-4)}`;
}

/** 渲染「徽标 + 稳定参与者标签」列表；所有文本都必须转义（F02）。 */
function renderRoleBadges(roleIds, identities, participantIdentities) {
  const ids = Array.isArray(roleIds) ? roleIds : [];
  if (!ids.length) return '<span class="muted">-</span>';
  const map = identities && typeof identities === "object" ? identities : {};
  const badges = ids.map((id) => {
    const role = String(map[id] || "member");
    const meta = ROLE_BADGES[role] || ROLE_BADGES.member;
    const label = participantLabel(id, participantIdentities);
    return (
      '<span class="role-badge">' +
      `<span class="pill ${meta.cls}">${escapeHtml(meta.label)}</span>` +
      `<span class="mono role-id">${escapeHtml(label)}</span>` +
      "</span>"
    );
  });
  return `<span class="mem-role-badges">${badges.join("")}</span>`;
}

/** 记忆 kind 的固定徽标：只允许白名单，避免记忆内容注入类名。 */
const MEMORY_KIND_BADGES = {
  episode: { label: "事件", cls: "kind-episode" },
  plan: { label: "计划", cls: "kind-plan" },
  preference: { label: "偏好", cls: "kind-preference" },
  relation: { label: "关系", cls: "kind-relation" },
  experience: { label: "经验", cls: "kind-experience" },
  fact: { label: "事实", cls: "kind-fact" },
};

function memoryKindBadge(item, isAtom) {
  const kind = String(item.kind || "fact").toLowerCase();
  const meta = MEMORY_KIND_BADGES[kind] || MEMORY_KIND_BADGES.fact;
  const extra = item.extra_metadata || {};
  const confidence = item.kind_confidence ?? extra.kind_confidence;
  const reason = item.kind_reason ?? extra.kind_reason;
  const reviewSuggested =
    item.kind_review_suggested ?? extra.kind_review_suggested;
  const reviewReason = item.kind_review_reason ?? extra.kind_review_reason;
  const needsReview = Boolean(
    item.kind_needs_review ?? extra.kind_needs_review
  );
  const details = [];
  if (confidence !== undefined && confidence !== null) {
    details.push(`置信度 ${Number(confidence).toFixed(2)}`);
  }
  if (reason) details.push(String(reason));
  if (reviewSuggested) details.push(`建议 ${reviewSuggested}`);
  if (reviewReason) details.push(String(reviewReason));
  const title = details.length ? ` title="${escapeHtml(details.join(" · "))}"` : "";
  const atom = isAtom ? '<span class="pill atom-mark">原子</span>' : "";
  const review = needsReview
    ? '<span class="pill kind-review">待复核</span>'
    : "";
  return `<span class="pill ${meta.cls}"${title}>${meta.label}</span>${atom}${review}`;
}

function memoryEpisodeId(extraMetadata) {
  const raw = extraMetadata && extraMetadata.episode_id;
  const id = Number(raw);
  return Number.isInteger(id) && id > 0 ? id : null;
}

/** 卡片时间：2026-11-07T08:50:56 -> 2026-11-7 08:50:56。 */
function formatMemoryCardTime(value) {
  const text = String(value || "").replace("T", " ");
  const match = text.match(
    /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})/
  );
  if (!match) return text.slice(0, 19) || "-";
  const [, year, month, day, hour, minute] = match;
  // UI58：卡片只需分钟精度；当年的记忆省略年份。
  const prefix =
    Number(year) === new Date().getFullYear()
      ? `${Number(month)}-${Number(day)}`
      : `${year}-${Number(month)}-${Number(day)}`;
  return `${prefix} ${hour}:${minute}`;
}

/** C39/F-L15：表格行/列表被 CSS 改为 flex 后补回 ARIA 语义（视觉不变）。 */
function applyStructuredRoles(root) {
  if (!root) return;
  root.querySelectorAll("tr.mem-row").forEach((row) => {
    row.setAttribute("role", "row");
    row.querySelectorAll("td").forEach((cell) => cell.setAttribute("role", "cell"));
  });
  root.querySelectorAll("tbody > tr:not(.mem-row)").forEach((row) => {
    row.setAttribute("role", "row");
    row.querySelectorAll("td").forEach((cell) => cell.setAttribute("role", "cell"));
  });
  root.querySelectorAll(".block-item").forEach((item) => {
    item.setAttribute("role", "listitem");
  });
}

/** r70：惰性详情缓存：memory_id -> 详情 HTML 字符串。
 *  渲染时只生成字符串（不生成 DOM），点击记忆行时由 openMemPop 取出并挂到
 *  .mem-popover 浮层；列表里不再生成内联详情占位。 */
let ragDetailHtml = new Map();

/** 渲染分页记忆记录，并为详情、归档/恢复与删除按钮绑定对应操作。 */
function renderRagRows(items) {
  closeMemPop(true);
  const body = $("rag-body");
  // r70：每次重绘重建详情缓存，行被替换后旧字符串随之丢弃。
  ragDetailHtml = new Map();
  const typeLabels = {
    personal: "个人",
    group: "群聊",
    private: "私聊",
  };
  if (!Array.isArray(items) || !items.length) {
    body.closest("table")?.classList.toggle("is-selecting", state.rag.selectMode);
    // 区分「还没记忆」与「筛选无结果」：后者给清除筛选的出口，避免用户找不到筛选条件。
    const filtering =
      Boolean(state.rag.keyword || state.rag.role) ||
      ragFilterSummary().length > 0;
    if (state.rag.archivedOnly) {
      body.innerHTML = filtering
        ? '<tr><td colspan="5" class="muted center pad">没有符合当前筛选的归档记忆 <button type="button" class="link-btn" data-rag-clear-filters>清除筛选</button></td></tr>'
        : '<tr><td colspan="5" class="muted center pad">已归档中暂无记忆 <button type="button" class="link-btn" data-rag-exit-archived>退出已归档</button></td></tr>';
    } else {
      body.innerHTML = filtering
        ? '<tr><td colspan="5" class="muted center pad">没有符合当前筛选的记忆 <button type="button" class="link-btn" data-rag-clear-filters>清除筛选</button></td></tr>'
        : '<tr><td colspan="5" class="muted center pad">还没有记忆；与机器人聊天或开启自动记忆后，会在这里出现</td></tr>';
    }
    body.classList.remove("rag-fade-in");
    void body.offsetWidth;
    if (state.rag.loadedOnce) body.classList.add("rag-fade-in");
    syncRagBulkBar();
    return;
  }
  // 同页内按 episode_id 分组：episode 作为父卡片，原子记忆折叠进父卡片。
  const episodeIds = new Set(
    items
      .filter((item) => String(item.kind || "").toLowerCase() === "episode")
      .map((item) => String(item.memory_id))
  );
  const atomsByEpisode = new Map();
  for (const item of items) {
    const extra = item.extra_metadata && typeof item.extra_metadata === "object"
      ? item.extra_metadata
      : {};
    const episodeId = memoryEpisodeId(extra);
    if (episodeId && episodeIds.has(String(episodeId))) {
      const key = String(episodeId);
      if (!atomsByEpisode.has(key)) atomsByEpisode.set(key, []);
      atomsByEpisode.get(key).push(item);
    }
  }
  const groupedAtomIds = new Set(
    [...atomsByEpisode.values()].flat().map((item) => String(item.memory_id))
  );
  body.innerHTML = items
    .filter((item) => !groupedAtomIds.has(String(item.memory_id)))
    .map((item) => {
      const role = item.sender_role || "member";
      // 记忆类型可能来自被投毒的记忆行：类名只允许已知枚举（F44）。
      const rawType = String(item.memory_type || "group").toLowerCase();
      const type = MEMORY_TYPE_CLASSES.has(rawType) ? rawType : "unknown";
      const superseded = item.superseded_by
        ? '<span class="pill type-invalid">已失效</span>'
        : "";
      // 已归档记忆复用灰色 pill 样式；列表行与展开详情都能看到标记。
      const isArchived = Boolean(item.archived);
      const archiveReason = String(item.archive_reason || "");
      const archived = isArchived
        ? `<span class="pill type-invalid">已归档${
            ARCHIVE_REASON_LABELS[archiveReason]
              ? `·${ARCHIVE_REASON_LABELS[archiveReason]}`
              : ""
          }</span>`
        : "";
      // r3.3k：遗忘可见性（即将过期 / 已过期未归档）。
      const daysLeft =
        typeof item.days_left === "number" ? item.days_left : null;
      let forgettingPill = "";
      if (!isArchived && item.expired) {
        forgettingPill =
          '<span class="pill pill-danger" title="有效期已过，等待维护任务归档">已过期待归档</span>';
      } else if (!isArchived && daysLeft !== null && daysLeft <= 7) {
        forgettingPill = `<span class="pill pill-warn" title="有效期剩余 ${Math.max(
          0,
          daysLeft
        )} 天">剩 ${Math.max(0, daysLeft)} 天</span>`;
      }
      const time = escapeHtml(formatMemoryCardTime(item.memory_time_iso || ""));
      const cardGroupId = String(item.group_id || "").trim();
      const cardGroupName = String(item.group_name || "").trim();
      const cardScope = cardGroupId
        ? `${cardGroupName || "群聊"} ${cardGroupId}`
        : String(item.origin_label || "").trim() || "全局";
      // r5（PR-08/PR-07）：来源列、可见范围徽标与低质量标记。
      const originLabel = String(item.origin_label || "").trim();
      const sourceCell = originLabel ? escapeHtml(originLabel) : "-";
      const visibilityBadge = memoryVisibilityBadge(item);
      const qualityPill = memoryQualityBadge(item);
      const extraMetadata =
        item.extra_metadata && typeof item.extra_metadata === "object"
          ? item.extra_metadata
          : {};
      const identityMap =
        extraMetadata.role_identities &&
        typeof extraMetadata.role_identities === "object"
          ? extraMetadata.role_identities
          : {};
      const identities = { ...identityMap };
      if (item.sender_id && item.sender_role) {
        identities[item.sender_id] = item.sender_role;
      }
      // 角色与 QQ 号分列展示：徽标用固定文案，ID 统一转义（F02）。
      const episodeId = memoryEpisodeId(extraMetadata);
      const isAtom = episodeId !== null;
      const isEpisode = String(item.kind || "").toLowerCase() === "episode";
      const children = isEpisode
        ? atomsByEpisode.get(String(item.memory_id)) || []
        : [];
      const kindBadge = memoryKindBadge(item, isAtom && !isEpisode);
      const atomCount = children.length
        ? `<span class="pill atom-count">+${children.length} 原子</span>`
        : "";
      const orphanAtom =
        isAtom && !episodeIds.has(String(episodeId))
          ? `<span class="muted small mono">↳ #${escapeHtml(episodeId)}</span>`
          : "";
      const childrenHtml = children.length
        ? `<div class="mem-atoms"><div class="mem-atoms-title">原子记忆 · ${children.length} 条</div>${children
            .map((child) => {
              const childMeta =
                child.extra_metadata && typeof child.extra_metadata === "object"
                  ? child.extra_metadata
                  : {};
              return `<div class="mem-atom-card">
                <div class="mem-atom-head">${memoryKindBadge(child, true)}<span class="mono muted">#${escapeHtml(child.memory_id)}</span>
                <span class="muted small">置信度 ${Number(
                  childMeta.confidence ?? 0
                ).toFixed(2)}</span></div>
                <p class="mem-atom-content">${escapeHtml(child.content)}</p>
                <div class="mem-atom-actions">
                  <button class="link-btn icon-action" title="详情" aria-label="详情" data-detail="${escapeHtml(
                    child.memory_id
                  )}">${icon("eye")}</button>
                  <button class="link-btn icon-action" title="原始消息" aria-label="原始消息" data-source="${escapeHtml(
                    child.memory_id
                  )}">${icon("message")}</button>
                  ${
                    child.archived
                      ? `<button class="link-btn icon-action" title="恢复" aria-label="恢复" data-unarchive="${escapeHtml(
                          child.memory_id
                        )}">${icon("reset")}</button>
                         <button class="link-btn icon-action danger" title="彻底删除" aria-label="彻底删除" data-purge="${escapeHtml(
                           child.memory_id
                         )}">${icon("trash")}</button>`
                      : `<button class="link-btn icon-action" title="归档" aria-label="归档" data-archive="${escapeHtml(
                          child.memory_id
                        )}">${icon("archive")}</button>
                         <button class="link-btn icon-action danger" title="删除" aria-label="删除" data-delete="${escapeHtml(
                           child.memory_id
                         )}">${icon("trash")}</button>`
                  }
                </div>
              </div>`;
            })
            .join("")}</div>`
        : "";
      const roleBadges = renderRoleBadges(
        item.related_role_ids,
        identities,
        extraMetadata.participant_identities
      );
      const confidence =
        extraMetadata.confidence !== undefined && extraMetadata.confidence !== null
          ? Number(extraMetadata.confidence).toFixed(2)
          : "-";
      const kindClass =
        MEMORY_KIND_BADGES[String(item.kind || "fact").toLowerCase()]?.cls ||
        MEMORY_KIND_BADGES.fact.cls;
      // UI58：收起态不展示内容，仅保留编号 / 类型 / 状态 / 时间 / 范围；详情由记忆浮层展示。
      const selected = state.rag.selected.has(String(item.memory_id));
      const selectionClass = state.rag.selectMode
        ? ` is-selecting${selected ? " selected" : ""}`
        : "";
      // r70：详情 HTML 只生成字符串并缓存到 ragDetailHtml，由 openMemPop 按需挂到
      // .mem-popover 浮层；列表里不再生成内联详情行或整段详情 DOM。
      const detailInner = `
            <div class="mem-detail-meta mem-meta-line">
              <span class="pill type-${type}">${escapeHtml(
                typeLabels[type] || "未知"
              )}</span>
              ${visibilityBadge}
              ${qualityPill}
              <span class="muted small">置信度：${confidence}</span>
              ${
                item.effective_importance !== undefined
                  ? `<span class="muted small" title="按时间衰减后的有效重要性">重要性：${Number(
                      item.effective_importance
                    ).toFixed(2)}</span>`
                  : ""
              }
            </div>
            <div class="mem-detail-meta mem-meta-line">
              ${
                item.valid_until
                  ? `<span class="muted small">有效期：${escapeHtml(
                      String(item.valid_until_iso || "").slice(0, 10) || "-"
                    )}${
                      item.expired
                        ? "（已过期）"
                        : daysLeft !== null
                          ? `（剩 ${Math.max(0, daysLeft)} 天）`
                          : ""
                    }</span>`
                  : '<span class="muted small">有效期：永久</span>'
              }
              ${superseded}
              ${archived}
            </div>
            <div class="mem-role"><span class="muted small">角色：</span>${roleBadges}</div>
            <p class="mem-detail-content">${escapeHtml(item.content)}</p>
            <div class="mem-detail-actions">
              <div class="mem-action-group" role="group" aria-label="记忆操作">
                <button class="link-btn action-segment" title="详情" aria-label="详情" data-detail="${escapeHtml(
                  item.memory_id
                )}">${icon("eye")}</button>
                <button class="link-btn action-segment" title="原始消息" aria-label="原始消息" data-source="${escapeHtml(
                  item.memory_id
                )}">${icon("message")}</button>
                ${
                  isArchived
                    ? `<button class="link-btn action-segment" title="恢复" aria-label="恢复" data-unarchive="${escapeHtml(
                        item.memory_id
                      )}">${icon("reset")}</button>
                <button class="link-btn action-segment danger" title="彻底删除" aria-label="彻底删除" data-purge="${escapeHtml(
                  item.memory_id
                )}">${icon("trash")}</button>`
                    : `<button class="link-btn action-segment" title="归档" aria-label="归档" data-archive="${escapeHtml(
                        item.memory_id
                      )}">${icon("archive")}</button>
                <button class="link-btn action-segment danger" title="删除" aria-label="删除" data-delete="${escapeHtml(
                  item.memory_id
                )}">${icon("trash")}</button>`
                }
              </div>
            </div>
            ${childrenHtml}
          `;
      ragDetailHtml.set(String(item.memory_id), detailInner);
      return `
      <tr class="mem-row ${kindClass}${selectionClass}" data-mem-row="${escapeHtml(item.memory_id)}">
        <td class="mono" data-label="ID">${
          state.rag.selectMode
            ? `<button class="mem-check${selected ? " checked" : ""}" type="button" data-select="${escapeHtml(
                item.memory_id
              )}" aria-pressed="${selected ? "true" : "false"}" aria-label="选择记忆 ${escapeHtml(
                item.memory_id
              )}"><span class="icon icon-select" aria-hidden="true"></span></button>`
            : ""
        }<span class="mem-id-prefix">ID：</span><span class="mem-id-value">${escapeHtml(
          item.memory_id
        )}</span>${kindBadge}${atomCount}${forgettingPill}${archived}${orphanAtom}</td>
        <td class="mono small" data-label="时间">${time}</td>
        <td class="mono small" data-label="来源" hidden></td>
        <td class="mono" data-label="群范围">${escapeHtml(cardScope)}</td>
        <td class="mem-toggle-cell">
          <button class="icon-btn mem-toggle" type="button" data-toggle="${escapeHtml(
            item.memory_id
          )}" aria-label="展开记忆" aria-expanded="false"><span class="icon icon-arrow-right" aria-hidden="true"></span></button>
        </td>
      </tr>`;
    })
    .join("");

  body.classList.remove("rag-fade-in");
  void body.offsetWidth;
  if (state.rag.loadedOnce) body.classList.add("rag-fade-in");
  body.closest("table")?.classList.toggle("is-selecting", state.rag.selectMode);
  syncRagBulkBar();
}

/**
 * C35/F-F2：记忆列表事件委托。
 *
 * 列表重绘只替换 #rag-body 的 innerHTML，DOM 行会被整体丢弃；这里在容器上
 * 只注册一次 click 监听器（bindEvents 调用），用 closest 按优先级分派：
 *   1. 操作按钮（详情/原始消息/删除/归档/恢复/彻底删除）→ 对应函数，且
 *      不再冒泡成行展开；
 *   2. 批量选择模式整行点击（含行首 data-select 选择框）→ toggleRagSelected；
 *   3. 普通模式整行点击（含行尾 data-toggle 箭头）→ 打开/关闭记忆详情浮层
 *      （灵动 / 线条共用；箭头 open、aria-expanded 与行高亮由浮层脚本同步）。
 * 监听器数量因此不随每页行数增长，重绘也不会重复绑定。
 */
function bindRagBodyDelegation() {
  const body = $("rag-body");
  // 幂等保护：重复调用 bindEvents 也不会注册第二个监听器。
  if (!body || body.dataset.ragDelegate === "1") return;
  body.dataset.ragDelegate = "1";
  body.addEventListener("click", (event) => {
    const target = event.target;
    if (!target || typeof target.closest !== "function") return;
    // 1) 操作按钮优先分派：按钮点击只触发对应操作，不触发行展开。
    const action = target.closest(
      "[data-detail], [data-source], [data-delete], [data-archive], [data-unarchive], [data-purge]"
    );
    if (action) {
      if (action.dataset.detail !== undefined) {
        void showMemory(action.dataset.detail);
      } else if (action.dataset.source !== undefined) {
        void showSource(action.dataset.source);
      } else if (action.dataset.delete !== undefined) {
        void deleteMemory(action.dataset.delete);
      } else if (action.dataset.archive !== undefined) {
        // r3.3：归档记忆可恢复或彻底删除，未归档记忆可归档（删除仍走回收站 + 撤销）。
        void archiveMemory(action.dataset.archive);
      } else if (action.dataset.unarchive !== undefined) {
        void unarchiveMemory(action.dataset.unarchive);
      } else if (action.dataset.purge !== undefined) {
        void purgeMemory(action.dataset.purge);
      }
      return;
    }
    const row = target.closest("tr.mem-row");
    // 骨架行只有占位内容，没有记忆 ID，点击不处理（与 r34 无监听器一致）。
    if (!row || row.classList.contains("skeleton-mem-row")) return;
    const memoryId = row.dataset.memRow;
    if (!memoryId) return;
    // 2) 批量选择模式：整行点击 = 勾选/取消勾选（data-select 按钮走同一路径）。
    if (state.rag.selectMode) {
      toggleRagSelected(memoryId);
      return;
    }
    // 3) 普通模式（灵动 / 线条）：整行点击 = 打开/关闭记忆详情浮层；
    //    箭头 open、aria-expanded 与行高亮由 openMemPop / closeMemPop 同步。
    openMemPop(row, memoryId);
  });
}

/** 把一条原始记录渲染成聊天气泡。 */
function sourceMessageHtml(raw) {
  const text = String(raw || "").trim();
  const match = text.match(
    /^\[([^\]]+)\]\s*(?:\(([^)]*)\))?\s*(#[^\s:]+)?\s*:?\s*([\s\S]*)$/
  );
  if (!match) {
    return `<div class="source-msg source-msg-plain"><p>${escapeHtml(
      text || "（空消息）"
    )}</p></div>`;
  }
  const identity = String(match[1] || "").split("/");
  const time = identity.length >= 3 ? identity.pop() : "";
  const uid = identity.length >= 2 ? identity.pop() : "";
  const name = identity.join("/") || "未知";
  const role = String(match[2] || "").trim();
  const msgId = String(match[3] || "").trim();
  const body = String(match[4] || "").trim();
  return `<article class="source-msg">
    <header class="source-msg-head">
      <span class="source-name">${escapeHtml(name)}</span>
      ${role ? `<span class="source-role">${escapeHtml(role)}</span>` : ""}
      ${time ? `<time class="source-time">${escapeHtml(time)}</time>` : ""}
    </header>
    <p class="source-text">${escapeHtml(body || "（空消息）")}</p>
    <footer class="source-msg-foot">
      ${uid ? `<span>UID ${escapeHtml(uid)}</span>` : ""}
      ${msgId ? `<span>${escapeHtml(msgId)}</span>` : ""}
    </footer>
  </article>`;
}

/** JSON 轻量高亮；输入已转义，避免破坏 HTML。 */
function highlightJson(json) {
  const escaped = escapeHtml(json);
  return escaped
    .replace(/(&quot;.*?&quot;)(\s*:)/g, '<span class="json-key">$1</span>$2')
    .replace(/(:\s*)(&quot;.*?&quot;)/g, '$1<span class="json-string">$2</span>')
    .replace(/(:\s*)(-?\d+(?:\.\d+)?)([,}])/g, '$1<span class="json-number">$2</span>$3')
    .replace(/(:\s*)(true|false)([,}])/g, '$1<span class="json-bool">$2</span>$3')
    .replace(/(:\s*)(null)([,}])/g, '$1<span class="json-null">$2</span>$3');
}

/** 展示记忆关联的原始消息证据。 */
let detailRequestSeq = 0;

async function showSource(memoryId) {
  const requestId = ++detailRequestSeq;
  try {
    const item = await callApi("GET", `rag/${encodeURIComponent(memoryId)}`);
    if (requestId !== detailRequestSeq) return;
    const meta = item.extra_metadata || {};
    // C38/F-L12：quotes 可能是非法类型，先做数组检查再使用。
    const quotes = Array.isArray(meta.quotes)
      ? meta.quotes
      : meta.evidence
        ? [meta.evidence]
        : [];
    const sourceMessages = Array.isArray(meta.source_messages)
      ? meta.source_messages
      : [];
    const extraction = meta.extraction || {};
    const extractionLine = extraction.window
      ? `抽取窗口：${extraction.window} 条 → 有效 ${extraction.filtered} 条 → 送入 ${extraction.model_lines} 条（字数上限 ${extraction.char_limit}${extraction.truncated ? "，已截断" : ""}）`
      : "";
    const selfLine = meta.self_participated ? "机器人参与：是" : "";
    const records = sourceMessages.length ? sourceMessages : quotes;
    const threadHtml = records.length
      ? records.map((record) => sourceMessageHtml(record)).join("")
      : `<div class="source-empty">未记录原文</div>`;
    const summary = [
      ["记忆 ID", `#${escapeHtml(item.memory_id)}`],
      ["来源消息 ID", escapeHtml(item.source_msg_id || "-")],
      ["发送者", escapeHtml(item.sender_id || "-")],
      ["记忆时间", escapeHtml(item.memory_time_iso || "-")],
    ]
      .map(
        ([label, value]) =>
          `<div class="source-summary-item"><span>${label}</span><strong class="mono">${value}</strong></div>`
      )
      .join("");
    $("detail-title").textContent = "原始消息";
    $("detail-body").classList.add("detail-rich");
    $("detail-body").innerHTML = `
      <div class="source-sheet">
        <div class="source-summary">${summary}</div>
        ${extractionLine ? `<div class="source-window">${escapeHtml(extractionLine)}</div>` : ""}
        ${selfLine ? `<div class="source-window">${escapeHtml(selfLine)}</div>` : ""}
        <div class="source-section-title">原始消息记录 <em>${records.length} 条</em></div>
        <div class="source-thread">${threadHtml}</div>
      </div>`;
    openDetailPanel();
  } catch (error) {
    toastError(error, "读取原始消息失败，请重试");
  }
}

const AUTO_SCOPE_LABELS = {
  group_first: "自动",
  global: "仅全局",
  group: "仅本群",
};

/** 获取自动记忆的当前开关、参数和来源统计。 */
/* ------------------------------------------------------------------ */
/* 用户屏蔽                                                             */
/* ------------------------------------------------------------------ */
function renderBlockList(
  container,
  entries,
  scope,
  groupId,
  emptyText,
  emptyAction
) {
  if (!container) return;
  if (!entries || !entries.length) {
    // C50/axe：空状态是普通 <p>，不是 listitem；此时不能保留 role="list"。
    container.removeAttribute("role");
    container.innerHTML = `<p class="muted small pad">${escapeHtml(
      emptyText || "暂无记录"
    )}${
      emptyAction
        ? ` <button type="button" class="link-btn" data-block-clear-search="${escapeHtml(
            scope
          )}">清除搜索</button>`
        : ""
    }</p>`;
    return;
  }
  container.setAttribute("role", "list");
  container.innerHTML = entries
    .map((entry) => {
      const target = entry.target || entry.user_id || entry.umo || "";
      const scopeText =
        entry.scope_text ||
        (entry.umo ? "整个会话" : entry.scope === "all" ? "全部会话" : "仅本群");
      return `
      <div class="block-row">
        <div class="block-row-main">
          <span class="block-user mono">${escapeHtml(target)}</span>
          <span class="pill">${escapeHtml(scopeText)}</span>
          <span class="block-until">${escapeHtml(entry.until_text || "永久")}</span>
        </div>
        <div class="block-row-sub">原因：${escapeHtml(entry.reason || "未说明")}</div>
        <button class="link-btn danger" type="button"
          data-block-remove="${escapeHtml(target)}"
          data-block-scope="${escapeHtml(scope)}"
          data-block-group="${escapeHtml(groupId || "")}">解除</button>
      </div>`;
    })
    .join("");
}
