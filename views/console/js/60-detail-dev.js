/* ActiveReply 控制台 · 详情与开发者页（C46/r37 拆分自 app.js） */
"use strict";

async function showMemory(memoryId) {
  const requestId = ++detailRequestSeq;
  try {
    const data = await callApi("GET", `rag/${encodeURIComponent(memoryId)}`);
    if (requestId !== detailRequestSeq) return;
    const rules = state.rag.rules || {};
    const meta =
      data.extra_metadata && typeof data.extra_metadata === "object"
        ? data.extra_metadata
        : {};
    const reason = String(data.archive_reason || "");
    const archiveText = data.archived
      ? `${data.archived_at_iso || "-"}（${ARCHIVE_REASON_LABELS[reason] || "已归档"}）`
      : data.expired
        ? "已过期，等待维护任务（每小时）归档"
        : data.valid_until
          ? `有效期 ${String(data.valid_until_iso || "").slice(0, 19)} 到期后 1 小时内`
          : `低价值且 ${Number(rules.archive_days ?? 30)} 天未访问时（维护任务每小时）`;
    const validityText = data.valid_until
      ? `${String(data.valid_until_iso || "").slice(0, 19)}${
          data.expired
            ? "（已过期）"
            : typeof data.days_left === "number"
              ? `（剩 ${Math.max(0, data.days_left)} 天）`
              : ""
        }`
      : "永久（该类型不写有效期）";
    const kind = String(data.kind || "fact").toLowerCase();
    const needsReview = Boolean(
      data.kind_needs_review ?? meta.kind_needs_review
    );
    const atoms = Array.isArray(data.atoms) ? data.atoms : [];
    const topics = Array.isArray(meta.topics)
      ? meta.topics.map(String).filter(Boolean)
      : [];
    const entities = Array.isArray(meta.entities)
      ? meta.entities.map(String).filter(Boolean)
      : [];
    const childTags = atoms.flatMap((atom) => {
      const childMeta =
        atom.extra_metadata && typeof atom.extra_metadata === "object"
          ? atom.extra_metadata
          : {};
      const values = [];
      if (Array.isArray(childMeta.topics)) values.push(...childMeta.topics);
      if (Array.isArray(childMeta.entities)) values.push(...childMeta.entities);
      return values.map(String).filter(Boolean);
    });
    const tags = [...new Set([...topics, ...entities, ...childTags])].slice(0, 12);
    const isAtomDetail = Boolean(meta.episode_id);
    const kindBadge = memoryKindBadge(data, isAtomDetail);
    // r5（PR-07/PR-08）：详情展示来源、可见范围与低质量标记。
    const visibility = memoryVisibility(data);
    const visibilityMeta =
      MEMORY_VISIBILITY_BADGES[visibility] || MEMORY_VISIBILITY_BADGES.global;
    const originLabel = String(
      data.origin_label ||
        (String(data.group_id || "").trim()
          ? String(data.group_name || data.group_id).trim()
          : String(data.group_scope || "").trim()
            ? "群聊"
            : "全局")
    ).trim();
    const qualityBadge = memoryQualityBadge(data);
    const createdAt = String(data.created_at_iso || "-").replace("T", " ").slice(0, 19);
    const updatedAt = String(
      data.updated_at_iso || data.memory_time_iso || data.created_at_iso || "-"
    )
      .replace("T", " ")
      .slice(0, 19);
    const persona = String(meta.persona_name || meta.persona_id || "").trim();
    const origin = String(meta.origin || "").trim();
    const facts = atoms.length
      ? atoms
      : kind === "episode"
        ? []
        : [{ memory_id: data.memory_id, kind, content: data.content, extra_metadata: meta }];
    const factsHtml = facts.length
      ? `<ul class="detail-facts">${facts
          .map((fact) => {
            const factMeta =
              fact.extra_metadata && typeof fact.extra_metadata === "object"
                ? fact.extra_metadata
                : {};
            return `<li class="detail-fact">
              <span class="mono muted">#${escapeHtml(fact.memory_id)}</span>
              ${memoryKindBadge(fact, true)}
              <span>${escapeHtml(fact.content)}</span>
            </li>`;
          })
          .join("")}</ul>`
      : '<p class="muted">暂无原子事实</p>';
    const tagsHtml = tags.length
      ? `<div class="detail-tags">${tags
          .map((tag) => `<span class="detail-tag">${escapeHtml(tag)}</span>`)
          .join("")}</div>`
      : '<p class="muted">无主题标签</p>';
    const episodeHtml = data.episode
      ? `<section class="detail-section"><h4>所属事件</h4>
          <a class="detail-link" href="#" data-detail="${escapeHtml(
            data.episode.memory_id
          )}">#${escapeHtml(data.episode.memory_id)} ${escapeHtml(
            data.episode.content || ""
          )}</a></section>`
      : "";
    const timeline = [
      `写入：${data.created_at_iso || "-"}${
        data.memory_time_iso
          ? `（发生 ${String(data.memory_time_iso).replace("T", " ").slice(0, 19)}）`
          : ""
      }`,
      `重要性：原始 ${Number(data.importance ?? 0).toFixed(2)} → 当前有效 ${Number(
        data.effective_importance ?? data.importance ?? 0
      ).toFixed(2)}`,
      `召回：${formatNumber(data.access_count || 0)} 次${
        data.last_access_iso
          ? `（最近 ${String(data.last_access_iso).replace("T", " ").slice(0, 19)}）`
          : ""
      }`,
      `有效期：${validityText}`,
      `预计归档：${archiveText}`,
      data.archived
        ? `归档时间：${data.archived_at_iso || "-"}（原因：${
            ARCHIVE_REASON_LABELS[reason] || "已归档"
          }）`
        : "",
    ].filter(Boolean);

    $("detail-title").textContent = "记忆详情";
    $("detail-body").classList.add("detail-rich");
    $("detail-body").innerHTML = `
      <div class="detail-hero">
        <div class="detail-hero-id mono">#${escapeHtml(data.memory_id || memoryId)}</div>
        <div class="detail-hero-badges">${kindBadge}${qualityBadge}
          <span class="pill type-${escapeHtml(
            MEMORY_TYPE_CLASSES.has(String(data.memory_type || "").toLowerCase())
              ? String(data.memory_type).toLowerCase()
              : "unknown"
          )}">${escapeHtml(data.memory_type || "group")}</span>
        </div>
      </div>
      <section class="detail-section">
        <h4>基本信息</h4>
        <div class="detail-meta-grid">
          <div><span>会话 ID</span><strong class="mono">${escapeHtml(origin || "-")}</strong></div>
          <div><span>人格 ID</span><strong>${escapeHtml(persona || "未记录")}</strong></div>
          <div><span>创建时间</span><strong class="mono">${escapeHtml(createdAt)}</strong></div>
          <div><span>更新时间</span><strong class="mono">${escapeHtml(updatedAt)}</strong></div>
          <div><span>置信度</span><strong>${Number(meta.confidence ?? 0).toFixed(2)}</strong></div>
          <div><span>群范围</span><strong class="mono">${escapeHtml(
            String(data.group_scope || "").trim() || "全局"
          )}</strong></div>
          <div><span>来源</span><strong>${escapeHtml(originLabel || "-")}</strong></div>
          <div><span>可见范围</span><strong>${visibilityMeta.label}</strong></div>
        </div>
      </section>
      <section class="detail-section">
        <h4>分类复核</h4>
        <div class="detail-kind-editor">
          <select id="detail-kind-select" class="input" aria-label="记忆类型">
            ${Object.entries(MEMORY_KIND_BADGES)
              .map(
                ([value, badge]) =>
                  `<option value="${value}" ${value === kind ? "selected" : ""}>${badge.label}</option>`
              )
              .join("")}
          </select>
          <div class="detail-kind-actions">
            <button id="detail-kind-save" class="primary small-btn" type="button">保存类型</button>
            <button id="detail-kind-reviewed" class="ghost small-btn" type="button">标记已复核</button>
          </div>
        </div>
        <p class="muted small">
          分类置信度：${
            meta.kind_confidence !== undefined
              ? Number(meta.kind_confidence).toFixed(2)
              : "未记录"
          }${meta.kind_reason ? ` · ${escapeHtml(String(meta.kind_reason))}` : ""}${
            meta.kind_review_suggested
              ? ` · 建议 ${escapeHtml(String(meta.kind_review_suggested))}`
              : ""
          }${needsReview ? " · 当前待复核" : ""}
        </p>
      </section>
      <section class="detail-section">
        <h4>关键事实</h4>
        ${factsHtml}
      </section>
      ${episodeHtml}
      <section class="detail-section">
        <h4>主题</h4>
        ${tagsHtml}
      </section>
      <section class="detail-section">
        <h4>正文</h4>
        <p class="detail-content">${escapeHtml(data.content || "")}</p>
      </section>
      <section class="detail-section">
        <h4>遗忘时间线</h4>
        <pre class="detail-timeline mono">${escapeHtml(timeline.join("\n"))}</pre>
      </section>
      <details class="detail-raw">
        <summary>原始记录</summary>
        <div class="raw-json-card">
          <div class="raw-json-head"><span>JSON</span><button type="button" class="raw-copy" data-copy-raw>复制</button></div>
          <pre class="raw-json mono">${highlightJson(JSON.stringify(data, null, 2))}</pre>
        </div>
      </details>`;
    $("detail-body").querySelectorAll("[data-detail]").forEach((link) => {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        void showMemory(link.dataset.detail);
      });
    });
    $("detail-body").querySelectorAll("[data-copy-raw]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await copyTextToClipboard(JSON.stringify(data, null, 2));
          toast("原始 JSON 已复制");
        } catch {
          toast("复制失败，请长按选择", true);
        }
      });
    });
    const saveKind = async (markReviewed, useSelected = true) => {
      const select = $("detail-kind-select");
      const nextKind = useSelected && select ? select.value : kind;
      if (!nextKind) return;
      try {
        await callApi(
          "POST",
          `rag/${encodeURIComponent(data.memory_id || memoryId)}/kind`,
          {
            kind: nextKind,
            expected_kind: kind,
            mark_reviewed: markReviewed,
          }
        );
        toast(useSelected ? "类型已保存并标记已复核" : "已标记复核");
        await Promise.all([loadRagStats(false), loadRagList()]);
        await showMemory(data.memory_id || memoryId);
      } catch (error) {
        toastError(error, "修改类型失败，请重试");
      }
    };
    $("detail-kind-save")?.addEventListener("click", () => void saveKind(true, true));
    $("detail-kind-reviewed")?.addEventListener("click", () => void saveKind(true, false));
    openDetailPanel();
  } catch (error) {
    toastError(error, "加载详情失败，请重试");
  }
}

/** 打开记忆详情/自检抽屉：和汉堡菜单一样从左侧挤出主页面。 */
let closeDetailTimer = 0;

function openDetailPanel() {
  if (document.activeElement && document.activeElement !== document.body) {
    document.activeElement.blur?.();
  }
  const detail = $("detail");
  if (!isDesktopLayout() && isDrawerOpen()) closeDrawer();
  clearTimeout(closeDetailTimer);
  closeDetailTimer = 0;
  document.body.classList.remove("detail-closing");
  const openingPane = $("main-pane");
  if (openingPane) openingPane.classList.remove("is-closing");
  if (!uiState.overlays.detail) {
    uiState.scroll.pushY = window.scrollY || 0;
  }
  window.scrollTo(0, 0);
  updateScrolledClass();
  $("main-pane").classList.add("is-pushed");
  setContentScrollOffset(uiState.scroll.pushY);
  document.body.classList.add("detail-open");
  detail.classList.add("open");
  uiState.overlays.detail = true;
  detail.setAttribute("aria-hidden", "false");
  setDialogInert(detail, false);
  $("scrim").classList.add("show");
  // 详情侧栏没有自己的 ×：汉堡按钮变成 ×，并用它关闭
  setMenuMorph(true);
  $("menu-btn").setAttribute("aria-expanded", "true");
  $("menu-btn").setAttribute("aria-label", "关闭详情");
}

/** 关闭记忆详情/自检抽屉：与抽屉关闭保持同一套 0.5s 回位动画与延迟滚动恢复。 */
function closeDetail() {
  const detail = $("detail");
  const pane = $("main-pane");
  const wasOpen = uiState.overlays.detail;
  if (!wasOpen && !(detail && detail.classList.contains("open"))) {
    if (document.body.classList.contains("detail-closing")) return;
    document.body.classList.remove("detail-closing");
    document.body.classList.remove("detail-open");
    if (detail) detail.classList.remove("open");
    if (pane) {
      pane.classList.remove("is-pushed");
      pane.classList.remove("is-closing");
    }
    if ($("scrim")) $("scrim").classList.remove("show");
    setContentScrollOffset(0);
    updateScrolledClass();
    return;
  }
  // 桌面端侧栏与详情可同时打开：此时只关闭详情，保留侧栏与其推挤布局，
  // 胶囊留在侧栏打开位置；再点一次胶囊才关闭侧栏并归位。
  const keepDrawer = Boolean(uiState.overlays.drawer);
  if (!keepDrawer) beginPanelClose();
  clearTimeout(closeDetailTimer);
  detail.classList.remove("open");
  uiState.overlays.detail = false;
  detail.setAttribute("aria-hidden", "true");
  setDialogInert(detail, true);
  if (!keepDrawer && pane) {
    pane.classList.add("is-closing");
    pane.classList.remove("is-pushed");
  }
  document.body.classList.remove("detail-open");
  document.body.classList.add("detail-closing");
  if (keepDrawer) {
    $("menu-btn").setAttribute("aria-expanded", "true");
    $("menu-btn").setAttribute("aria-label", "关闭菜单");
  } else {
    $("scrim").classList.remove("show");
    setMenuMorph(false);
    $("menu-btn").setAttribute("aria-expanded", "false");
    $("menu-btn").setAttribute("aria-label", "打开菜单");
  }
  closeDetailTimer = window.setTimeout(() => {
    closeDetailTimer = 0;
    document.body.classList.remove("detail-closing");
    if (keepDrawer) {
      updateScrolledClass();
      return;
    }
    if (pane) pane.classList.remove("is-closing");
    if (wasOpen) window.scrollTo(0, uiState.scroll.pushY);
    setContentScrollOffset(0);
    updateScrolledClass();
  }, 520);
  updateScrolledClass();
}

let snackbarTimer = null;
let snackbarTrash = null;

/** 显示带撤销按钮的 Snackbar，并用 4 秒进度条提示剩余时间。 */
function showSnackbar(text, trashId = null) {
  const bar = $("snackbar-bar");
  $("snackbar-text").textContent = text;
  $("snackbar").classList.add("show");
  if (Array.isArray(trashId)) {
    const ids = trashId.map((id) => Number(id)).filter((id) => id > 0);
    snackbarTrash = ids.length ? ids : null;
  } else {
    snackbarTrash = trashId;
  }
  if (bar) {
    bar.classList.remove("countdown");
    bar.style.width = "";
    void bar.offsetWidth;
    bar.classList.add("countdown");
  }
  clearTimeout(snackbarTimer);
  snackbarTimer = setTimeout(hideSnackbar, 4000);
}

function hideSnackbar() {
  $("snackbar").classList.remove("show");
  const bar = $("snackbar-bar");
  if (bar) bar.classList.remove("countdown");
  snackbarTrash = null;
}

async function undoDelete() {
  if (!snackbarTrash) {
    hideSnackbar();
    return;
  }
  const trashIds = Array.isArray(snackbarTrash)
    ? snackbarTrash
    : [snackbarTrash];
  hideSnackbar();
  let ok = 0;
  let failed = 0;
  for (const trashId of trashIds) {
    try {
      await callApi("POST", "rag/restore", { trash_id: trashId });
      ok += 1;
    } catch {
      failed += 1;
    }
  }
  toast(
    failed ? `已撤销 ${ok} 条，失败 ${failed} 条` : `已撤销删除 ${ok} 条`
  );
  await loadRagStats(false);
  await loadRagList();
}

/** 确认删除指定记忆，成功后显示可撤销 Snackbar。 */
async function deleteMemory(memoryId) {
  const confirmed = await askConfirm(`删除记忆 #${memoryId}？`, {
    danger: true,
    okText: "删除",
  });
  if (!confirmed) return;
  try {
    const data = await callApi(
      "POST",
      `rag/${encodeURIComponent(memoryId)}/delete`,
      {}
    );
    showSnackbar(`已删除记忆 #${memoryId}`, data.trash_id);
    await loadRagStats(false);
    await loadRagList();
  } catch (error) {
    toastError(error, "删除失败，请重试");
  }
}

/** 归档指定记忆（r3.3）：归档后不再参与召回，可在「已归档」中恢复或彻底删除。 */
async function archiveMemory(memoryId) {
  const confirmed = await askConfirm(
    `归档记忆 #${memoryId}？归档后不再参与召回，可在「已归档」中取消归档恢复。`,
    { okText: "归档" }
  );
  if (!confirmed) return;
  try {
    await callApi("POST", `rag/${encodeURIComponent(memoryId)}/archive`, {});
    toast("已归档");
    await loadRagStats(false);
    await loadRagList();
  } catch (error) {
    toastError(error, "归档失败，请重试");
  }
}

/** 取消归档并恢复指定记忆（r3.3）：后端会按 TTL 自适应重算有效期。 */
async function unarchiveMemory(memoryId) {
  try {
    await callApi("POST", `rag/${encodeURIComponent(memoryId)}/unarchive`, {});
    toast("已取消归档");
    await loadRagStats(false);
    await loadRagList();
  } catch (error) {
    toastError(error, "取消归档失败，请重试");
  }
}

/** 彻底删除已归档记忆（r3.3）：物理删除、不进回收站，需二次确认。 */
async function purgeMemory(memoryId) {
  const confirmed = await askConfirm(
    `彻底删除记忆 #${memoryId}？将直接从数据库移除，不进入回收站，之后只能靠备份恢复。`,
    { danger: true, okText: "彻底删除" }
  );
  if (!confirmed) return;
  try {
    await callApi("POST", `rag/${encodeURIComponent(memoryId)}/purge`, {
      confirm: 1,
    });
    toast("已彻底删除");
    await loadRagStats(false);
    await loadRagList();
  } catch (error) {
    toastError(error, "彻底删除失败，请重试");
  }
}

/** 打开筛选弹窗，回填当前筛选条件。 */
function openFilterModal() {
  $("filter-type").value = state.rag.memoryType;
  if ($("filter-kind")) $("filter-kind").value = state.rag.kind;
  $("filter-scope").value = state.rag.scope;
  $("filter-identity").value = state.rag.identity;
  if ($("filter-lifecycle")) $("filter-lifecycle").value = state.rag.lifecycle;
  // r5：可见范围与质量筛选项回填。
  if ($("filter-origin")) $("filter-origin").value = state.rag.origin;
  if ($("filter-quality")) $("filter-quality").value = state.rag.quality;
  const modal = $("filter-modal");
  // 简化视图：每次打开默认收起「更多筛选」。
  const advanced = document.querySelector("#filter-modal .filter-advanced");
  if (advanced) advanced.open = false;
  openDialog(modal);
  // C36/F-L3：回填「只看待复核」。
  if ($("filter-review")) $("filter-review").checked = Boolean(state.rag.needsReview);
}

function closeFilterModal() {
  closeDialog($("filter-modal"));
}

/* ------------------------------------------------------------------ */
/* 开发者选项（r3.3）                                                  */
/* ------------------------------------------------------------------ */
/** 切换开发者页「密钥门槛」与各 Tab 内需要解锁的内容。 */
function setDevAuthed(authed) {
  const gate = $("dev-gate");
  if (gate) gate.hidden = Boolean(authed);
  document.querySelectorAll("[data-dev-auth-content]").forEach((node) => {
    node.hidden = !authed;
  });
  document.querySelectorAll("[data-dev-lock-note]").forEach((node) => {
    node.hidden = Boolean(authed);
  });
  if (!authed) switchDevTab("maintenance");
}

/** 切换开发者选项页内部 Tab（召回调试 / 提示词 / 自检与诊断 / 记忆修复 / 版本引导）。 */
function switchDevTab(key) {
  const tabs = document.querySelectorAll("#dev-tabs .tab");
  if (!tabs.length) return;
  tabs.forEach((tab) => {
    const active = tab.dataset.devTab === key;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.setAttribute("tabindex", active ? "0" : "-1");
  });
  document
    .querySelectorAll("[data-dev-panel]")
    .forEach((panel) => {
      panel.classList.toggle("active", panel.dataset.devPanel === key);
    });
  if (key === "debug" && state.dev.authed) void loadRecallTrace();
  // 记忆引擎状态属于「记忆修复」Tab，进入时刷新。
  if (key === "maintenance" && state.dev.authed) void loadDevEngineStatus();
}

/** 清空开发者令牌与密钥输入，回到「等待输入密钥」的门槛状态。 */
function resetDevGate() {
  state.dev.token = "";
  state.dev.authed = false;
  const input = $("dev-key");
  if (input) input.value = "";
  ["dev-prompt-group", "dev-prompt-private", "dev-model-choice-prompt"].forEach((id) => {
    const area = $(id);
    if (area) area.value = "";
  });
  setDevAuthed(false);
}

/** 开发者接口报「密钥无效/过期」时清令牌并回到门槛；返回是否已处理。 */
function handleDevAuthError(error) {
  const message = String((error && error.message) || "");
  if (!message.includes("开发者密钥")) return false;
  resetDevGate();
  toast("开发者密钥无效或已过期，请重新输入", true);
  const input = $("dev-key");
  if (input) input.focus();
  return true;
}

/** 打开记忆修复设置：从当前全局配置回填。 */
async function openRepairSettings() {
  // 开发者页不会自动加载全局设置；先确认值存在，避免用页面默认值
  // 覆盖用户已保存的修复阈值/反向开关。
  let confidence = getPath(
    state.globalValues,
    "memory_rag.memory_generation.memory_kind_repair_confidence"
  );
  let reverse = getPath(
    state.globalValues,
    "memory_rag.memory_generation.memory_kind_reverse_repair"
  );
  if (confidence === undefined || reverse === undefined) {
    try {
      const data = await callApi("GET", "config");
      state.globalValues = data.values || {};
      if (data.schema) state.schema = data.schema;
      confidence = getPath(
        state.globalValues,
        "memory_rag.memory_generation.memory_kind_repair_confidence"
      );
      reverse = getPath(
        state.globalValues,
        "memory_rag.memory_generation.memory_kind_reverse_repair"
      );
    } catch (error) {
      toastError(error, "读取记忆修复设置失败，请重试");
      return;
    }
  }
  const input = $("repair-confidence");
  if (input) {
    input.value = String(confidence ?? 0.8);
    if (typeof syncRangeFill === "function") syncRangeFill(input);
  }
  if ($("repair-confidence-value")) {
    $("repair-confidence-value").textContent = Number(input?.value || 0.8).toFixed(2);
  }
  if ($("repair-reverse")) $("repair-reverse").checked = Boolean(reverse);
  const modal = $("repair-settings-modal");
  if (modal) {
    openDialog(modal);
    if (typeof syncRangeFills === "function") syncRangeFills(modal);
  }
}

function closeRepairSettings() {
  const modal = $("repair-settings-modal");
  if (!modal) return;
  closeDialog(modal);
}

async function saveRepairSettings() {
  const button = $("repair-settings-save");
  if (!button || button.disabled) return;
  const confidence = Number($("repair-confidence")?.value || 0.8);
  const reverse = Boolean($("repair-reverse")?.checked);
  button.disabled = true;
  try {
    await callApi("POST", "config/save", {
      values: {
        "memory_rag.memory_generation.memory_kind_repair_confidence": confidence,
        "memory_rag.memory_generation.memory_kind_reverse_repair": reverse,
      },
    });
    setPath(
      state.globalValues,
      "memory_rag.memory_generation.memory_kind_repair_confidence",
      confidence
    );
    setPath(
      state.globalValues,
      "memory_rag.memory_generation.memory_kind_reverse_repair",
      reverse
    );
    closeRepairSettings();
    toast("记忆修复设置已保存");
  } catch (error) {
    toastError(error, "保存记忆修复设置失败，请重试");
  } finally {
    button.disabled = false;
  }
}

/** 记忆修复：先预览候选，确认后再写库；无需开发者密钥。 */
async function repairMemoryKinds() {
  const button = $("dev-memory-repair");
  if (!button || button.disabled) return;
  button.disabled = true;
  try {
    const preview = await callApi("POST", "rag/repair_kinds", {
      apply: false,
      use_model: true,
    });
    const count = Number(preview.repairable || 0);
    const reviewCount = Number(preview.review_count || 0);
    if (!count) {
      toast(
        reviewCount
          ? `没有高置信度可修复项；${reviewCount} 条置信度不足，尚未处理`
          : "没有需要修复的记忆"
      );
      return;
    }
    const samples = (Array.isArray(preview.items) ? preview.items : [])
      .slice(0, 3)
      .map((item) => `#${item.memory_id} ${item.old_kind} → ${item.new_kind}`)
      .join("；");
    const ok = await askConfirm(
      `发现 ${count} 条可修复记忆${samples ? `：${samples}` : ""}。${reviewCount ? `另有 ${reviewCount} 条低置信度记录待复核。` : ""}\n\n先用规则、再用模型复核后改判类型、重算有效期并修复群身份，是否应用？`,
      { danger: true, okText: "应用修复" }
    );
    if (!ok) return;
    const result = await callApi("POST", "rag/repair_kinds", {
      apply: true,
      use_model: true,
    });
    const marked = Number(result.review_marked || 0);
    toast(
      `已修复 ${Number(result.applied || 0)} 条记忆` +
        (marked ? `，标记待复核 ${marked} 条` : "")
    );
    await Promise.all([loadRagStats(true), loadRagList()]);
  } catch (error) {
    toastError(error, "记忆修复失败，请重试");
  } finally {
    button.disabled = false;
  }
}

/** 开发者登录：用密钥换取限时令牌，成功后展示提示词/自检工具。 */
async function devLogin() {
  const input = $("dev-key");
  const button = $("dev-login");
  // 回车与点击可能连续触发，上一次登录未结束时忽略重复提交。
  if (button && button.disabled) return;
  const key = input ? input.value.trim() : "";
  if (!key) {
    toast("请输入开发者密钥", true);
    if (input) input.focus();
    return;
  }
  if (button) button.disabled = true;
  try {
    const data = await callApi("POST", "dev/login", { key });
    const token = String(data.token || "");
    if (!token) throw new Error("登录失败：未返回开发者令牌");
    state.dev.token = token;
    state.dev.authed = true;
    // 登录成功后立即清空密钥输入框，避免明文停留在 DOM 中。
    if (input) input.value = "";
    setDevAuthed(true);
    switchDevTab("debug");
    toast("已进入开发者选项");
    void loadDevPrompts();
  } catch (error) {
    // 失败时清空输入，避免密钥明文停留在页面上。
    resetDevGate();
    toastError(error, "开发者密钥错误，请重新输入");
    if (input) input.focus();
  } finally {
    if (button) button.disabled = false;
  }
}

/** 退出开发者选项：注销服务端令牌并回到密钥门槛。 */
async function devLogout() {
  const token = state.dev.token;
  resetDevGate();
  try {
    await callApi("POST", "dev/logout", { dev_token: token });
  } catch (error) {
    // 令牌已失效时本地照常退出，不打扰用户。
    console.warn("[ActiveReply] 注销开发者令牌失败", error);
  }
  toast("已退出开发者选项");
}

/** 读取开发者选项里的抽取提示词补充层（r3.3n）。 */
async function loadDevPrompts() {
  if (!state.dev.token) return;
  try {
    // POST 走请求体带令牌，令牌不再出现在 URL/query 中。
    const data = await callApi("POST", "dev/prompts", {
      dev_token: state.dev.token,
    });
    const group = $("dev-prompt-group");
    const priv = $("dev-prompt-private");
    const model = $("dev-model-choice-prompt");
    if (group) group.value = String(data.group_prompt || "");
    if (priv) priv.value = String(data.private_prompt || "");
    if (model) model.value = String(data.model_choice_prompt || "");
  } catch (error) {
    if (!handleDevAuthError(error)) {
      toastError(error, "读取提示词失败，请重试");
    }
  }
}

/** 保存开发者选项里的抽取提示词补充层（r3.3n）。 */
async function saveDevPrompts() {
  if (!state.dev.token) {
    resetDevGate();
    toast("请先输入开发者密钥", true);
    return;
  }
  const button = $("dev-prompt-save");
  if (button) button.disabled = true;
  try {
    await callApi("POST", "dev/prompts/save", {
      dev_token: state.dev.token,
      group_prompt: $("dev-prompt-group")?.value || "",
      private_prompt: $("dev-prompt-private")?.value || "",
      model_choice_prompt: $("dev-model-choice-prompt")?.value || "",
    });
    toast("提示词已保存");
  } catch (error) {
    if (!handleDevAuthError(error)) {
      toastError(error, "保存提示词失败，请重试");
    }
  } finally {
    if (button) button.disabled = false;
  }
}

/** C9/N3：开发者页加载记忆引擎诊断状态（POST + body 令牌）。 */
async function loadDevEngineStatus() {
  if (!state.dev.token) {
    resetDevGate();
    toast("请先输入开发者密钥", true);
    return;
  }
  const pre = $("dev-engine-status");
  if (pre) pre.textContent = "正在加载记忆引擎状态…";
  try {
    const data = await callApi("POST", "memory-engine-status", {
      dev_token: state.dev.token,
    });
    const counts = data.counts || {};
    const backfill = data.backfill || {};
    const flags = data.flags || {};
    const lines = [
      "存储版本：" + String(data.store_version == null ? "-" : data.store_version),
      "记忆：" +
        String(counts.memories == null ? "-" : counts.memories) +
        "｜Atom：" +
        String(counts.atoms == null ? "-" : counts.atoms),
      "回填版本：" +
        String(backfill.version == null ? "-" : backfill.version) +
        "｜游标：" +
        String(backfill.cursor == null ? "-" : backfill.cursor),
      "开关：Atom=" +
        (flags.memory_atom_enabled ? "开" : "关") +
        " 影子召回=" +
        (flags.memory_atom_shadow_recall ? "开" : "关"),
    ];
    if (pre) pre.textContent = lines.join("\n");
  } catch (error) {
    if (!handleDevAuthError(error) && pre) {
      pre.textContent = error.message || "加载记忆引擎状态失败";
    }
  }
}

/** C9/N3：开发者页手动触发 Atom 历史回填（可先 dry-run 预演）。 */
async function runDevAtomBackfill() {
  if (!state.dev.token) {
    resetDevGate();
    toast("请先输入开发者密钥", true);
    return;
  }
  const button = $("dev-atom-backfill");
  const dryRun = Boolean(
    $("dev-backfill-dry-run") && $("dev-backfill-dry-run").checked
  );
  const pre = $("dev-engine-status");
  if (button) button.disabled = true;
  try {
    const data = await callApi("POST", "memory-atom-backfill", {
      dev_token: state.dev.token,
      dry_run: dryRun,
      max_batches: 20,
    });
    const lines = [
      "回填完成" + (dryRun ? "（dry-run，未写库）" : ""),
      "本次创建 Atom：" +
        String(data.atoms_created == null ? 0 : data.atoms_created),
      "扫描：" +
        String(data.scanned == null ? "-" : data.scanned) +
        "｜完成：" +
        (data.done ? "是" : "否"),
    ];
    if (pre) pre.textContent = lines.join("\n");
    toast(dryRun ? "回填预演完成" : "历史回填完成");
    if (!dryRun) await loadDevEngineStatus();
  } catch (error) {
    if (!handleDevAuthError(error)) {
      toastError(error, "历史回填失败，请重试");
    }
  } finally {
    if (button) button.disabled = false;
  }
}

/**
 * 执行记忆自检（仅开发者可见）。
 *
 * 默认只读：不向生产库写临时记忆、不调用抽取模型；按住 Shift 点击才运行
 * 深度自检（写删临时记忆 + 调用一次抽取模型），避免日常排障消耗 token（F23）。
 */
async function devSelftest(deep = false) {
  const button = $("dev-selftest");
  if (!state.dev.token) {
    resetDevGate();
    toast("请先输入开发者密钥", true);
    return;
  }
  if (button) button.disabled = true;
  try {
    const data = await callApi("POST", "rag/selftest", {
      deep: deep ? 1 : 0,
      dev_token: state.dev.token,
    });
    const steps = data.steps || [];
    const prompt = data.prompt || null;
    const isDeep = data.mode === "deep";
    const lines = [
      data.passed ? "✅ 存储自检通过" : "❌ 存储自检未通过",
      `模式：${isDeep ? "深度（写临时记忆 + 调用抽取模型）" : "只读（不写库、不调模型）"}`,
      "",
      ...steps.map(
        (step) =>
          `${step.ok ? "✅" : "❌"} ${step.name}${step.detail ? `：${step.detail}` : ""}`
      ),
    ];
    if (prompt) {
      const promptItems = prompt.items || [];
      lines.push(
        "",
        "── 提示词自检 ──",
        prompt.ok
          ? `✅ 解析 ${promptItems.length} 条，证据通过 ${prompt.evidence_ok} 条，${prompt.elapsed_ms}ms`
          : `❌ ${prompt.error || "未解析出记忆"}`,
        `模型：${prompt.model || "-"}｜契约版本 v${prompt.version ?? "-"}`,
        ...promptItems.map(
          (item, index) =>
            `${index + 1}. [${item.kind}] ${item.content}（置信 ${Number(
              item.confidence
            ).toFixed(2)}）`
        )
      );
      if (prompt.raw) lines.push("", "原始输出：", prompt.raw);
    } else {
      lines.push(
        "",
        "── 提示词自检 ──",
        "本次为只读自检，未调用抽取模型；按住 Shift 点击「自检」可运行深度自检。"
      );
    }
    $("detail-title").textContent = "记忆自检";
    $("detail-body").classList.remove("detail-rich");
    $("detail-body").textContent = lines.join("\n");
    openDetailPanel();
    const allOk = Boolean(data.passed) && (!prompt || Boolean(prompt.ok));
    toast(allOk ? "记忆自检通过" : "记忆自检未全部通过", !allOk);
  } catch (error) {
    if (!handleDevAuthError(error)) {
      toastError(error, "自检失败，请重试");
    }
  } finally {
    if (button) button.disabled = false;
  }
}

/** 提示词对照（仅开发者可见）：展示设置里的补充要求与实际发送的提示词。 */
async function devPromptPreview() {
  const button = $("dev-prompt");
  if (!state.dev.token) {
    resetDevGate();
    toast("请先输入开发者密钥", true);
    return;
  }
  if (button) button.disabled = true;
  try {
    const data = await callApi("POST", "config/prompt-preview", {
      kind: "group",
      dev_token: state.dev.token,
    });
    const lines = [
      `版本 v${data.version}｜设置 ${data.configured_chars} 字｜实际发送 ${data.chars} 字`,
      `${data.is_default ? "默认补充" : "自定义补充"}｜多原子：${
        data.multi_atom ? "开" : "关"
      }｜输出契约：${data.contract ? "多条原子" : "单条摘要"}`,
      "",
      "── 你的补充要求（可编辑）──",
      data.supplement || "(空)",
      "",
      "── 系统固定规则（身份/格式/时间/评分/输出契约，不可编辑）──",
      data.system_rules || "(空)",
      "",
      "── 实际发送（补充 + 固定规则，与试跑/抽取一致）──",
      data.prompt || "(空)",
    ];
    $("detail-title").textContent = "提示词对照";
    $("detail-body").classList.remove("detail-rich");
    $("detail-body").textContent = lines.join("\n");
    openDetailPanel();
  } catch (error) {
    if (!handleDevAuthError(error)) {
      toastError(error, "获取提示词失败，请重试");
    }
  } finally {
    if (button) button.disabled = false;
  }
}

/* ------------------------------------------------------------------ */
/* 事件绑定                                                            */
/* ------------------------------------------------------------------ */
/** 按钮加载锁最短展示时长；实际解锁还要等接口请求结束（F42）。 */
const BUTTON_LOCK_MIN_MS = 1000;
/** 兜底上限：极端情况下请求迟迟不结算，也不能让按钮永久卡住。 */
const BUTTON_LOCK_MAX_MS = 6000;
/** 刷新图标转一圈的时长，必须与 CSS 的 areply-icon-spin 保持一致。 */
