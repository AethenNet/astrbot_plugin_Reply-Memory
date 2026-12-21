/* ActiveReply 控制台 · 事件绑定与启动（C46/r37 拆分自 app.js） */
"use strict";

function wrapContentViews() {
  document.querySelectorAll("#main-pane > .content").forEach((content) => {
    if (content.parentElement?.classList.contains("content-viewport")) return;
    const viewport = document.createElement("div");
    viewport.className = "content-viewport";
    content.parentNode.insertBefore(viewport, content);
    viewport.appendChild(content);
  });
}

/* 内部滚动列表的上下淡入淡出遮罩（对齐模板 shell.js 的 can-scroll-up/down）。 */
const scrollMaskTargets = [];
const groupSearchBatcher = createRafBatcher(() => renderGroupList());
const scrollMaskBatcher = createRafBatcher(() => refreshScrollMasks());

/** C3：群搜索 input 用 rAF 合并同一帧内的多次输入，不改变每帧可见结果。 */
function scheduleGroupSearchRender() {
  groupSearchBatcher.schedule();
}

function updateScrollMask(el) {
  if (!el) return;
  const max = el.scrollHeight - el.clientHeight;
  el.classList.toggle("can-scroll-up", el.scrollTop > 2);
  el.classList.toggle("can-scroll-down", max > 2 && el.scrollTop < max - 2);
}

function registerScrollMask(el) {
  if (!el || scrollMaskTargets.indexOf(el) !== -1) return;
  scrollMaskTargets.push(el);
  const maskBatcher = createRafBatcher(() => updateScrollMask(el));
  el.addEventListener("scroll", () => maskBatcher.schedule(), { passive: true });
}

function refreshScrollMasks() {
  document
    .querySelectorAll(".group-items-scroll, .drawer-groups")
    .forEach((el) => {
      registerScrollMask(el);
      updateScrollMask(el);
    });
}

function scheduleScrollMasks() {
  scrollMaskBatcher.schedule();
}

function initScrollFx() {
  const drawerGroups = document.querySelector(".drawer-groups");
  if (drawerGroups) {
    let timer = 0;
    drawerGroups.addEventListener(
      "scroll",
      () => {
        drawerGroups.classList.add("is-scrolling");
        clearTimeout(timer);
        timer = window.setTimeout(() => {
          drawerGroups.classList.remove("is-scrolling");
        }, 700);
      },
      { passive: true }
    );
  }
  const detailBody = document.getElementById("detail-body");
  if (detailBody) {
    let detailTimer = 0;
    detailBody.addEventListener(
      "scroll",
      () => {
        detailBody.classList.add("is-scrolling");
        clearTimeout(detailTimer);
        detailTimer = window.setTimeout(() => {
          detailBody.classList.remove("is-scrolling");
        }, 700);
      },
      { passive: true }
    );
  }
  if (typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(scheduleScrollMasks);
    document
      .querySelectorAll(".group-items-scroll, .drawer-groups, #group-items")
      .forEach((el) => ro.observe(el));
  }
  if (typeof MutationObserver === "function") {
    const mo = new MutationObserver(scheduleScrollMasks);
    ["group-items", "drawer-groups"].forEach((id) => {
      const node = document.getElementById(id);
      if (node) mo.observe(node, { childList: true, subtree: true });
    });
  }
  window.addEventListener("resize", scheduleScrollMasks, { passive: true });
  scheduleScrollMasks();
}

function bindEvents() {
  // C35/F-F2：#rag-body 的 click 委托只在这里注册一次，行数/重绘不再新增监听器。
  // 放在 bindEvents 最前面：后续任一绑定异常也不会让记忆列表点击失效。
  bindRagBodyDelegation();
  // C3：群列表 / 抽屉群列表 / 概览活跃群的点击与头像回退委托。
  bindGroupDelegation();
  initScrollFx();
  $("menu-btn").addEventListener("click", () => {
    if (menuRecoverTriggered) {
      menuRecoverTriggered = false;
      return;
    }
    // r63：线条风格桌面端侧栏常驻，汉堡按钮改为收起/展开侧边栏。
    if (
      document.documentElement.dataset.skin === "lines" &&
      window.matchMedia("(min-width: 900px)").matches &&
      window.AreplySkin?.toggleSidebar
    ) {
      window.AreplySkin.toggleSidebar();
      return;
    }
    if (uiState.overlays.detail) {
      closeDetail();
      return;
    }
    const opened = uiState.overlays.drawer;
    opened ? closeDrawer() : openDrawer();
  });
  state.menuBound = true;
  // r3.3r：长按左上角胶囊 800ms = 强制恢复界面（遮罩/面板/按钮锁卡死时的逃生口）。
  bindMenuLongPressRecovery();
  bindPushGesture();
  bindCloseGesture();
  window.addEventListener("scroll", scheduleScrolledClass, { passive: true });
  // PC 端主页面自身是滚动容器，必须监听它的 scroll 才能切换 Tab 浮标。
  $("main-pane")?.addEventListener("scroll", scheduleScrolledClass, {
    passive: true,
  });
  // resize 处理统一放在 installViewportRecovery（含键盘基线重算）。
  updateScrolledClass();
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      // PC 端侧栏只允许通过汉堡按钮开关。
      if (!isDesktopLayout()) closeDrawer();
      closeDetail();
    }
  });

  document.querySelectorAll(".nav-item").forEach((item) => {
    item.addEventListener("click", () => switchView(item.dataset.view));
  });

  $("drawer-manage-groups").addEventListener("click", () => {
    state.currentGroupId = "";
    switchView("groups");
  });
  $("drawer-settings").addEventListener("click", () => switchView("settings"));

  $("overview-refresh").addEventListener("click", () => void loadOverview(true));
  $("groups-refresh").addEventListener("click", () => void loadGroups(true));
  $("group-search").addEventListener("input", (event) => {
    state.groupSearch = event.target.value;
    scheduleGroupSearchRender();
  });

  $("manual-group-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const groupId = $("manual-group-id").value.trim();
    // C38/F-L10：与后端 _GROUP_ID_RE 保持一致（纯数字 1-20 位，或平台前缀 + 数字）。
    if (!/^(?:[A-Za-z0-9_.-]{1,32}:)?\d{1,20}$/.test(groupId)) {
      toast("请输入合法的群号（纯数字，或「平台前缀:群号」）", true);
      return;
    }
    if (!state.groups.some((item) => item.group_id === groupId)) {
      state.groups.push({
        group_id: groupId,
        name: "",
        independent: false,
        active_reply: false,
      });
    }
    renderGroupList();
    renderDrawerGroups();
    void openGroup(groupId);
  });

  // 未开启独立配置时，群面板里的按钮（分区 Tab / 保存 / 恢复默认）点击都会抖动提示
  $("group-panel").addEventListener(
    "click",
    (event) => {
      if (!state.currentGroup) return;
      if ($("independent-toggle").checked) return;
      const button = event.target.closest("button");
      if (!button) return;
      // 独立配置切换按钮本身不能拦截，否则无法从跟随全局切换到独立。
      if (button.id === "independent-toggle") return;
      // “用户屏蔽”不是群配置覆盖项，不受「先开独立配置」限制
      if (
        button.closest('[data-panel="user_block"]') ||
        (button.classList.contains("tab") && button.dataset.tab === "user_block")
      ) {
        return;
      }
      shakeIndependent();
      if (!button.classList.contains("tab")) {
        // 保存 / 恢复默认：直接拦下，避免重复提示
        event.preventDefault();
        event.stopPropagation();
      }
    },
    true
  );

  // C31/F-M8：方向键 / Home / End 在 Tab 栏内切换并聚焦页签。
  ["group-tabs", "global-tabs", "dev-tabs"].forEach((id) => {
    const root = $(id);
    if (!root) return;
    root.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      const tabs = Array.from(root.querySelectorAll(".tab"));
      const current = tabs.indexOf(document.activeElement);
      if (current < 0) return;
      event.preventDefault();
      let next = current;
      if (event.key === "ArrowLeft") next = (current - 1 + tabs.length) % tabs.length;
      else if (event.key === "ArrowRight") next = (current + 1) % tabs.length;
      else if (event.key === "Home") next = 0;
      else next = tabs.length - 1;
      tabs[next].focus();
      tabs[next].click();
    });
  });
  $("group-tabs").addEventListener("click", (event) => {
    const tab = event.target.closest(".tab");
    if (tab) {
      switchTab(tab.dataset.tab);
      playTabSwitch($("group-form"));
      centerTab(tab);
    }
  });

  $("independent-toggle").addEventListener("change", (event) => {
    const data = state.currentGroup;
    if (!data) return;

    if (!event.target.checked) {
      // 关闭独立配置 = 删除该群配置、回到跟随全局；先还原勾选，等用户确认
      event.target.checked = true;
      void followGlobal(data.group_id);
      return;
    }

    data.independent = true;
    refreshGroupSaveHint();
  });

  $("save-group").addEventListener("click", () => void saveGroup());
  $("reset-group").addEventListener("click", () => void resetGroup());

  // 全局设置：兜底用 document 级事件委托，避免个别环境里逐元素绑定失效
  document.addEventListener(
    "change",
    (event) => {
      const target = event.target;
      if (!target || !target.closest) return;
      if (target.closest("#global-form")) {
        // C24/F-M1：只刷新条件字段显示，不整块重绘（避免丢焦点）。
        // C4：按变更字段路径只刷新受影响的条件行。
        const field = target.closest("[data-global-path]");
        if (field) refreshGlobalConditions(field.dataset.globalPath);
        else refreshGlobalConditions();
        return;
      }
      if (target.closest("#group-form")) {
        refreshConditionalRows();
      }
    },
    true
  );

  $("global-tabs").addEventListener("click", (event) => {
    const tab = event.target.closest(".tab");
    if (tab) {
      switchGlobalTab(tab.dataset.gtab);
      playTabSwitch($("global-form"));
      centerTab(tab);
    }
  });

  $("save-global").addEventListener("click", () => void saveGlobal());
  $("reset-global").addEventListener("click", () => resetGlobalDefaults());

  $("rag-search").addEventListener("click", () => openFilterModal());
  $("filter-apply").addEventListener("click", () => {
    state.rag.memoryType = $("filter-type").value;
    state.rag.kind = $("filter-kind")?.value || "";
    state.rag.needsReview = Boolean($("filter-review")?.checked);
    state.rag.scope = $("filter-scope").value;
    state.rag.identity = $("filter-identity").value;
    state.rag.lifecycle = $("filter-lifecycle")?.value || "";
    // r5：可见范围与低质量筛选。
    state.rag.origin = $("filter-origin")?.value || "";
    state.rag.quality = $("filter-quality")?.value || "";
    state.rag.keyword = $("rag-keyword").value.trim();
    state.rag.role = $("rag-role").value.trim();
    state.rag.page = 1;
    closeFilterModal();
    void loadRagList();
  });
  $("filter-cancel").addEventListener("click", closeFilterModal);
  $("filter-close")?.addEventListener("click", closeFilterModal);
  $("filter-modal")?.addEventListener("click", (event) => {
    if (event.target === $("filter-modal")) closeFilterModal();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeFilterModal();
  });
  // r3.3g：筛选弹窗新增「清空」；清空条件但保留「已归档」开关状态，与空状态按钮共用同一实现。
  $("filter-clear").addEventListener("click", () => {
    clearRagFilters();
    closeFilterModal();
  });
  // r5（PR-03）：召回调试区首次展开时加载最近召回；模拟/清空/刷新按钮。
  $("recall-debug")?.addEventListener("toggle", (event) => {
    const panel = $("recall-debug");
    if (event.target === panel && panel && panel.open) {
      void loadRecallTrace();
    }
  });
  $("recall-debug-run")?.addEventListener("click", () => void runRecallDebug());
  $("recall-debug-clear")?.addEventListener("click", () => {
    const result = $("recall-debug-result");
    if (result) {
      result.classList.add("muted");
      result.textContent =
        "尚未运行。结果只读，不会写入记忆或增加召回计数。";
    }
  });
  $("recall-trace-refresh")?.addEventListener("click", () =>
    void loadRecallTrace(true)
  );
  $("snackbar-undo").addEventListener("click", () => void undoDelete());
  // r3.3：关键词/角色输入框右侧的快捷搜索按钮与两输入框回车，
  // 都按当前输入重查第一页；筛选弹窗仍由「筛选」按钮打开。
  $("rag-quick-search")?.addEventListener("click", quickSearchRag);
  ["rag-keyword", "rag-role"].forEach((id) => {
    const input = $(id);
    if (!input) return;
    input.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      quickSearchRag();
    });
  });
  // r3.3：「已归档」开关切换为只显示归档记录（请求参数 archived_only=1）。
  $("rag-archived-btn")?.addEventListener("click", toggleRagArchived);
  $("rag-select-btn")?.addEventListener("click", () => toggleRagSelectMode());
  $("rag-bulk-cancel")?.addEventListener("click", () => toggleRagSelectMode(false));
  $("rag-bulk-archive")?.addEventListener("click", () => void bulkArchiveSelected());
  $("rag-bulk-delete")?.addEventListener("click", () => void bulkDeleteSelected());
  $("theme-btn").addEventListener("click", () => cycleTheme());
  $("block-add").addEventListener("click", () => void onBlockAddGlobal());
  $("block-scope").addEventListener("change", syncBlockScopeFields);
  syncBlockScopeFields();
  $("block-search").addEventListener("input", (event) => {
    state.blockState.global.search = event.target.value;
    if (event.target.value.trim()) state.blockState.global.expanded = true;
    renderGlobalBlocks();
  });
  $("block-toggle").addEventListener("click", () => {
    state.blockState.global.expanded = !state.blockState.global.expanded;
    renderGlobalBlocks();
  });
  document.addEventListener("click", (event) => {
    const rangeValue = event.target.closest(".range-value");
    if (rangeValue) {
      startRangeValueEdit(rangeValue);
      return;
    }
    const button = event.target.closest("[data-block-remove]");
    if (button) void removeBlockEntry(button);
    // 空状态出口：筛选/搜索无结果时一键清除，不要求用户回上面找输入框。
    if (event.target.closest("[data-rag-clear-filters]")) {
      clearRagFilters();
      return;
    }
    const clearSearch = event.target.closest("[data-block-clear-search]");
    if (clearSearch) {
      clearBlockSearch(clearSearch.dataset.blockClearSearch);
      return;
    }
    if (event.target.closest("[data-rag-exit-archived]")) {
      const archivedBtn = $("rag-archived-btn");
      if (archivedBtn) archivedBtn.click();
    }
  });
  $("auto-memory-toggle").addEventListener("change", () => void toggleAutoMemory());
  $("auto-memory-settings").addEventListener("click", () => {
    state.globalTab = "memory_rag";
    switchView("settings");
  });
  $("rag-prev").addEventListener("click", () => {
    if (state.rag.page <= 1) return;
    state.rag.page -= 1;
    void loadRagList();
  });
  $("rag-next").addEventListener("click", () => {
    if (!state.rag.hasMore) return;
    state.rag.page += 1;
    void loadRagList();
  });
  $("rag-page-size").addEventListener("change", (event) => {
    state.rag.pageSize = Number(event.target.value) || 20;
    state.rag.page = 1;
    void loadRagList();
  });
  // 开发者选项（r3.3）：侧栏扳手按钮进入，密钥校验通过后才展示提示词/自检。
  $("drawer-dev")?.addEventListener("click", () => switchView("dev"));
  $("dev-memory-repair")?.addEventListener("click", () => void repairMemoryKinds());
  $("dev-memory-repair-settings")?.addEventListener("click", () => void openRepairSettings());
  $("repair-settings-cancel")?.addEventListener("click", closeRepairSettings);
  $("repair-settings-save")?.addEventListener("click", () => void saveRepairSettings());
  $("repair-confidence")?.addEventListener("input", () => {
    if ($("repair-confidence-value")) {
      $("repair-confidence-value").textContent = Number(
        $("repair-confidence").value || 0.8
      ).toFixed(2);
    }
  });
  $("dev-tour-replay")?.addEventListener("click", () => startTour(true, "1.1.0"));
  $("dev-tour-replay-beta6")?.addEventListener("click", () => startTour(true, "beta.6"));
  $("dev-tour-replay-beta5")?.addEventListener("click", () => startTour(true, "beta.5"));
  $("tour-next")?.addEventListener("click", () => {
    if (tourStepIndex + 1 < TOUR_STEPS.length) {
      void renderTourStep(tourStepIndex + 1);
    } else {
      closeTour(true);
    }
  });
  $("tour-hit")?.addEventListener("click", () => {
    const step = TOUR_STEPS[tourStepIndex];
    const target = step ? document.querySelector(step.selector) : null;
    if (!target) return;
    const last = tourStepIndex + 1 >= TOUR_STEPS.length;
    if (last) closeTour(true);
    target.click();
    if (!last) {
      window.setTimeout(() => {
        if ($("tour-root") && !$("tour-root").hidden) {
          void renderTourStep(tourStepIndex + 1);
        }
      }, 120);
    }
  });
  $("dev-login")?.addEventListener("click", () => void devLogin());
  document.querySelectorAll("#dev-tabs .tab").forEach((tab) => {
    tab.addEventListener("click", () =>
      switchDevTab(tab.dataset.devTab || "debug")
    );
  });
  $("dev-key")?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    void devLogin();
  });
  $("dev-prompt")?.addEventListener("click", () => void devPromptPreview());
  $("dev-engine-refresh")?.addEventListener("click", () =>
    void loadDevEngineStatus()
  );
  $("dev-atom-backfill")?.addEventListener("click", () =>
    void runDevAtomBackfill()
  );
  // C37/F-L6：显式「深度自检」复选框；Shift+点击保留为快捷方式。
  $("dev-selftest")?.addEventListener("click", (event) =>
    void devSelftest(
      Boolean(event.shiftKey) || Boolean($("dev-selftest-deep")?.checked)
    )
  );
  $("dev-logout")?.addEventListener("click", () => void devLogout());
  $("dev-prompt-save")?.addEventListener("click", () => void saveDevPrompts());
  // 开发者选项的「界面诊断」入口直接打开只读诊断面板（不切页）；界面自愈走长按菜单胶囊。
  $("dev-diag")?.addEventListener("click", () => showUiDiagnostics());
  $("ui-diag-close")?.addEventListener("click", hideUiDiagnostics);
  $("ui-diag-recover")?.addEventListener("click", () => {
    hideUiDiagnostics();
    recoverUiState("diagnostics");
  });
  syncGroupTabAriaControls();
  installButtonFeedback();
}

/* ------------------------------------------------------------------ */
/* 启动                                                                */
/* ------------------------------------------------------------------ */
/* ------------------------------------------------------------------ */
/* 漫游式引导                                                          */
/* ------------------------------------------------------------------ */
const TOUR_VERSION = "1.1.0";
let activeTourVersion = TOUR_VERSION;
let TOUR_SEEN_KEY = `activeReply.tour.${activeTourVersion}`;
let tourStepIndex = 0;

// 历史版本的引导步骤保留在代码里，服务端 tour_seen 也按版本分别记录；
// 升级只切换当前 TOUR_VERSION，不覆盖旧版本引导数据。
const TOUR_STEPS_BETA5 = [
  {
    selector: "#menu-btn",
    title: "从侧边栏开始",
    text: "先打开侧边栏，开发者选项的入口在这里。",
    before: () => closeDrawer(),
  },
  {
    selector: "#drawer-dev",
    title: "开发者选项",
    text: "侧边栏底部的扳手按钮就是开发者选项；记忆修复不需要开发者密钥。",
    before: () => openDrawer(),
  },
  {
    selector: "#dev-memory-repair",
    title: "记忆修复",
    text: "在这里扫描并修复被误标为「事实」的事件、计划、偏好和关系，以及群主/群管身份，先预览再确认，不会直接改库。",
    before: () => switchView("dev"),
  },
];

/** 等记忆列表的首条真实记录（排除骨架）；空库超时返回 null。 */
async function waitForTourMemoryRow(timeoutMs = 3000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const body = document.getElementById("rag-body");
    const busy = body && body.getAttribute("aria-busy") === "true";
    const row =
      body && !busy
        ? body.querySelector("tr.mem-row:not(.skeleton-mem-row)")
        : null;
    if (row) return row;
    await new Promise((resolve) => setTimeout(resolve, 120));
  }
  return null;
}

/** 等记忆详情浮层出现（已打开立即返回）；超时返回 null。 */
async function waitForMemPopover(timeoutMs = 2000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const pop = document.querySelector(".mem-popover.is-open");
    if (pop) return pop;
    await new Promise((resolve) => requestAnimationFrame(() => resolve()));
  }
  return null;
}

/** 等目标元素可见（有布局盒、未被 visibility 或 aria-hidden 隐藏）；超时返回 null。 */
async function waitForVisibleTarget(selector, timeoutMs = 2000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    const node = document.querySelector(selector);
    if (
      node &&
      node.getClientRects().length > 0 &&
      getComputedStyle(node).visibility !== "hidden" &&
      !node.closest('[aria-hidden="true"]')
    ) {
      return node;
    }
    await new Promise((resolve) => requestAnimationFrame(() => resolve()));
  }
  return null;
}

const TOUR_STEPS_BETA6 = [
  {
    selector: "#rag-body",
    title: "待复核记录",
    text: "带「待复核」的记忆先在这里找。顶部「筛选」里还有「只看待复核」开关，可只显示需要人工确认的记录。",
    before: () => {
      closeDrawer();
      closeDetail();
      closeFilterModal();
      switchView("rag");
    },
  },
  {
    selector: "#rag-body tr.mem-row:not(.skeleton-mem-row)",
    title: "展开记忆",
    text: "点这条记忆（或行尾箭头）展开记录。",
    before: async () => {
      closeDrawer();
      closeDetail();
      closeFilterModal();
      switchView("rag");
      const row = await waitForTourMemoryRow();
      if (!row) {
        toast("暂无可复核记忆，已跳过本次引导", true);
        closeTour(true);
        return;
      }
      if (typeof closeMemPop === "function") closeMemPop(true);
      row.click();
      await waitForMemPopover();
    },
  },
  {
    selector: ".mem-popover [data-detail]",
    title: "打开记忆详情",
    text: "展开后点眼睛图标，进入「记忆详情」。",
    before: async () => {
      closeDrawer();
      closeDetail();
      switchView("rag");
      // switchView 会触发列表重绘；等重绘完成再展开，否则 click 命中的
      // 是即将被替换的旧行，浮层里的眼睛图标仍然不可见。
      const row = await waitForTourMemoryRow();
      if (!row) {
        toast("暂无可复核记忆，已跳过本次引导", true);
        closeTour(true);
        return;
      }
      if (!document.querySelector(".mem-popover.is-open")) {
        row.click();
        await waitForMemPopover();
      }
    },
  },
  {
    selector: "#detail-kind-select",
    title: "分类复核",
    text: "详情底部的「分类复核」：选类型 → 保存类型；确认无误后点「标记已复核」。",
    before: async () => {
      closeDrawer();
      closeFilterModal();
      switchView("rag");
      const row = await waitForTourMemoryRow();
      if (!row) {
        toast("暂无可复核记忆，已跳过本次引导", true);
        closeTour(true);
        return;
      }
      if (!document.querySelector(".mem-popover.is-open")) {
        row.click();
        await waitForMemPopover();
      }
      const button = document.querySelector(".mem-popover [data-detail]");
      const memoryId = button?.dataset.detail || row.dataset.memRow;
      if (typeof closeMemPop === "function") closeMemPop(true);
      if (memoryId) await showMemory(memoryId);
      await waitForVisibleTarget("#detail-kind-select");
    },
  },
];

const TOUR_STEPS_V110 = [
  {
    selector: "#skin-btn",
    title: "选择界面风格",
    text: "侧边栏底部的调色板按钮可切换「线条」和「灵动」：线条零动效、更流畅（本版默认），灵动有图标形变与推挤抽屉。选择会保存，下次打开仍然生效。",
    before: () => {
      closeDetail();
      closeFilterModal();
      // 线条桌面端侧栏常驻、线条按钮已可见；其余情况先展开抽屉再定位。
      const button = document.querySelector("#skin-btn");
      const rect = button ? button.getBoundingClientRect() : null;
      const visible =
        rect &&
        rect.width > 0 &&
        rect.right > 8 &&
        rect.left < window.innerWidth - 8;
      if (!visible) openDrawer();
    },
  },
  {
    selector: "#view-blocks .block-form",
    title: "添加屏蔽",
    text: "「屏蔽」页按范围添加记录：填用户 ID、原因和时长后点「添加记录」，保存后立即生效。",
    before: () => {
      closeDrawer();
      closeDetail();
      closeFilterModal();
      switchView("blocks");
    },
  },
  {
    selector: "#block-scope",
    title: "三种生效范围",
    text: "范围可选全部会话、仅指定群或整个会话（UMO）：选「仅指定群」会显示群号，选「整个会话」只需填 UMO，表单字段随范围自动显隐。",
    before: () => {
      closeDrawer();
      switchView("blocks");
    },
  },
  {
    selector: "#block-umo-ban-list",
    title: "会话级名单",
    text: "会话级封禁单独列出，命中后整个会话都不再回复；指令端用 /banumo、/banlist 一次看全。",
    before: () => {
      closeDrawer();
      switchView("blocks");
    },
  },
];

const TOURS = {
  "1.1.0": TOUR_STEPS_V110,
  "beta.5": TOUR_STEPS_BETA5,
  "beta.6": TOUR_STEPS_BETA6,
};
let TOUR_STEPS = TOURS[activeTourVersion];

let tourSeenOnServer = false;

function tourSeen() {
  try {
    if (localStorage.getItem(TOUR_SEEN_KEY) === "1") return true;
  } catch {
    // fall through to server-side state
  }
  return tourSeenOnServer;
}

async function loadTourSeen() {
  if (tourSeen()) return true;
  try {
    const data = await callApi("GET", "tour/state", { version: TOUR_VERSION });
    tourSeenOnServer = Boolean(data && data.seen);
  } catch {
    tourSeenOnServer = false;
  }
  if (tourSeenOnServer) {
    try {
      localStorage.setItem(TOUR_SEEN_KEY, "1");
    } catch {
      // 服务端已经记住，localStorage 不可用不影响结果。
    }
  }
  return tourSeenOnServer;
}

function markTourSeen() {
  tourSeenOnServer = true;
  try {
    localStorage.setItem(TOUR_SEEN_KEY, "1");
  } catch {
    // 服务端文件才是跨重进插件的真正持久化来源。
  }
  void callApi("POST", "tour/seen", { version: activeTourVersion }).catch(
    () => {}
  );
}

function positionTourPopover(target, animate = false) {
  const pop = $("tour-pop");
  if (!pop || !target) return;
  const spotNode = $("tour-spot");
  if (spotNode) spotNode.style.transition = animate ? "" : "none";
  pop.style.transition = animate ? "" : "none";
  const rect = target.getBoundingClientRect();
  const pad = 6;
  const spot = $("tour-spot");
  if (spot) {
    spot.style.top = `${Math.max(4, rect.top - pad)}px`;
    spot.style.left = `${Math.max(4, rect.left - pad)}px`;
    spot.style.width = `${Math.min(window.innerWidth - 8, rect.width + pad * 2)}px`;
    spot.style.height = `${Math.min(window.innerHeight - 8, rect.height + pad * 2)}px`;
  }
  const hit = $("tour-hit");
  if (hit) {
    hit.style.top = `${Math.max(4, rect.top - pad)}px`;
    hit.style.left = `${Math.max(4, rect.left - pad)}px`;
    hit.style.width = `${Math.min(window.innerWidth - 8, rect.width + pad * 2)}px`;
    hit.style.height = `${Math.min(window.innerHeight - 8, rect.height + pad * 2)}px`;
  }
  const popRect = pop.getBoundingClientRect();
  const maxLeft = Math.max(12, window.innerWidth - popRect.width - 12);
  const left = Math.min(maxLeft, Math.max(12, rect.left + rect.width / 2 - popRect.width / 2));
  let top = rect.bottom + 12;
  if (top + popRect.height > window.innerHeight - 12) {
    top = Math.max(12, rect.top - popRect.height - 12);
  }
  pop.style.left = `${left}px`;
  pop.style.top = `${top}px`;
}

function closeTour(markSeen = true) {
  const root = $("tour-root");
  if (root) {
    root.hidden = true;
    root.setAttribute("aria-hidden", "true");
  }
  if (markSeen) markTourSeen();
}

async function renderTourStep(index) {
  const root = $("tour-root");
  if (!root || root.hidden) return;
  const step = TOUR_STEPS[index];
  if (!step) {
    closeTour(true);
    return;
  }
  tourStepIndex = index;
  try {
    await step.before?.();
  } catch (error) {
    console.warn("[ActiveReply] 引导步骤切换失败", error);
  }
  // before 内可能因空库等原因调用 closeTour(true)，等待后不要重新显示引导。
  if (root.hidden) return;
  await new Promise((resolve) => setTimeout(resolve, 320));
  const target = document.querySelector(step.selector);
  if (!target) {
    if (index + 1 < TOUR_STEPS.length) void renderTourStep(index + 1);
    else closeTour(true);
    return;
  }
  // 引导定位必须等页面/抽屉滚动完成；平滑滚动会让 rect 在动画中过期，
  // 导致聚光灯落在按钮原来的位置。
  target.scrollIntoView({ block: "center", behavior: "auto" });
  await new Promise((resolve) => requestAnimationFrame(() => resolve()));
  await new Promise((resolve) => requestAnimationFrame(() => resolve()));
  await new Promise((resolve) => setTimeout(resolve, 60));
  $("tour-step").textContent = `${index + 1} / ${TOUR_STEPS.length}`;
  $("tour-title").textContent = step.title;
  $("tour-text").textContent = step.text;
  $("tour-next").textContent = index + 1 < TOUR_STEPS.length ? "下一步" : "完成";
  root.hidden = false;
  root.setAttribute("aria-hidden", "false");
  positionTourPopover(target, true);
}

function startTour(force = false, version = TOUR_VERSION) {
  const steps = TOURS[version] || TOURS[TOUR_VERSION];
  if (!steps) return;
  activeTourVersion = version;
  TOUR_STEPS = steps;
  TOUR_SEEN_KEY = `activeReply.tour.${version}`;
  if (!force && tourSeen()) return;
  const root = $("tour-root");
  if (!root) return;
  markTourSeen();
  tourStepIndex = 0;
  root.hidden = false;
  root.setAttribute("aria-hidden", "false");
  void renderTourStep(0);
}

async function maybeStartTour() {
  if (await loadTourSeen()) return;
  window.setTimeout(() => startTour(false), 700);
}

function repositionTour() {
  const root = $("tour-root");
  if (!root || root.hidden) return;
  const step = TOUR_STEPS[tourStepIndex];
  const target = step ? document.querySelector(step.selector) : null;
  if (target) positionTourPopover(target, false);
}

const tourRepositionBatcher = createRafBatcher(() => repositionTour());

function scheduleTourReposition() {
  const root = $("tour-root");
  if (!root || root.hidden) return;
  tourRepositionBatcher.schedule();
}
window.addEventListener("scroll", scheduleTourReposition, {
  passive: true,
  capture: true,
});
window.addEventListener("resize", scheduleTourReposition, { passive: true });

/** 等待 AstrBot bridge、注册主题变化监听，再进入状态概览页。 */
async function init() {
  refreshTopbarHeight();
  try {
    wrapContentViews();
    bindEvents();
  } catch (error) {
    // r3.3r：单个绑定失败不能让整页事件全部失效。
    console.error("[ActiveReply] 事件绑定失败，保留已绑定部分", error);
    bindMenuLongPressRecovery();
    if (!state.menuBound) {
      state.menuBound = true;
      $("menu-btn")?.addEventListener("click", () => {
        const opened = uiState.overlays.drawer;
        opened ? closeDrawer() : openDrawer();
      });
    }
    $("scrim")?.addEventListener("click", () => {
      if (isDesktopLayout()) return;
      if (uiState.overlays.detail) closeDetail();
      else closeDrawer();
    });
    $("theme-btn")?.addEventListener("click", () => cycleTheme());
  }
  installViewportRecovery();
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) recoverUiState("visible");
  });
  window.addEventListener("pageshow", () => recoverUiState("pageshow"));
  state.themeMode = loadThemeMode();
  state.systemDark =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches;
  // C10：Morphicons 延后到首帧绘制后再加载；加载前继续显示静态图标，视觉不变。
  scheduleMorphIconsAfterFirstFrame();
  applyThemeMode(state.themeMode);
  $("drawer-version").textContent = `UI${UI_BUILD}`;
  if (!bridge) {
    document.body.insertAdjacentHTML(
      "afterbegin",
      '<div style="padding:14px 20px;background:#fdeceb;color:#b42318;font-size:13px;">' +
        "未检测到 AstrBot 插件视图环境，请从 AstrBot 面板的插件详情页打开本页面</div>"
    );
    return;
  }
  try {
    const context = await bridge.ready();
    if (context) {
      state.systemDark = Boolean(context.isDark);
      applyThemeMode(state.themeMode);
      document.title = context.pageTitle || "主动回复 · 控制台";
    }
    if (typeof bridge.onContext === "function") {
      bridge.onContext((next) => {
        if (next) {
          state.systemDark = Boolean(next.isDark);
          applyThemeMode(state.themeMode);
        }
      });
    }
  } catch (error) {
    console.warn("bridge.ready failed", error);
  }
  switchView("overview");
  maybeStartTour();
}

void init();


/* UI40/C32：滑块已选部分着色（--pct 仅外观，由渲染函数显式调用）。
   r85：灵动滑块用缓存的可用轨道宽度驱动 transform，不在每次 input 读取布局。 */
function rangeIsLingdong() {
  return document.documentElement.dataset.skin === "lingdong";
}

function measureRangeSlider(input) {
  if (!input) return 0;
  const wrapper = input.closest && input.closest(".rs-slider");
  if (!wrapper || !rangeIsLingdong()) {
    input._rsTravel = 0;
    return 0;
  }
  const track = wrapper.querySelector(".rs-track");
  const thumb = wrapper.querySelector(".rs-thumb");
  const pos = wrapper.querySelector(".rs-thumb-pos");
  const width = pos
    ? pos.clientWidth
    : Math.max(0, (track ? track.clientWidth : 0) - (thumb ? thumb.offsetWidth : 0));
  if (width > 0) input._rsTravel = width;
  return input._rsTravel || 0;
}

function syncRangeFill(input) {
  if (!input) return;
  const min = Number(input.min || 0);
  const max = Number(input.max || 100);
  const span = max - min || 1;
  const ratio = Math.max(0, Math.min(1, (Number(input.value) - min) / span));
  const pct = (ratio * 100).toFixed(2) + "%";
  if (input.style.getPropertyValue("--pct") !== pct) {
    input.style.setProperty("--pct", pct);
  }
  const wrapper = input.closest && input.closest(".rs-slider");
  if (!wrapper) return;
  if (wrapper.style.getPropertyValue("--pct") !== pct) {
    wrapper.style.setProperty("--pct", pct);
  }
  const atMin = ratio <= 0;
  if ((wrapper.dataset.atMin === "true") !== atMin) {
    if (atMin) wrapper.dataset.atMin = "true";
    else delete wrapper.dataset.atMin;
  }
  if (!rangeIsLingdong()) return;
  let travel = input._rsTravel || 0;
  if (!travel) travel = measureRangeSlider(input);
  if (travel > 0) {
    const x = (ratio * travel).toFixed(2) + "px";
    if (wrapper.style.getPropertyValue("--rs-thumb-x") !== x) {
      wrapper.style.setProperty("--rs-thumb-x", x);
    }
  }
}

/** C32/F-M9：只同步指定容器内的滑块，不再用全局 MutationObserver 全量扫描。 */
function syncRangeFills(root) {
  (root || document).querySelectorAll('input[type="range"]').forEach(syncRangeFill);
}

function invalidateRangeMeasurements() {
  document.querySelectorAll('input[type="range"].rs-input').forEach((input) => {
    input._rsTravel = 0;
  });
  syncRangeFills(document);
}

document.addEventListener("input", (event) => {
  const target = event.target;
  if (target && target.matches && target.matches('input[type="range"]')) {
    syncRangeFill(target);
  }
});

document.addEventListener(
  "pointerdown",
  (event) => {
    const target = event.target;
    if (!target || !target.matches || !target.matches('input[type="range"].rs-input')) return;
    const wrapper = target.closest && target.closest(".rs-slider");
    if (wrapper) wrapper.classList.add("is-pressed");
    measureRangeSlider(target);
    syncRangeFill(target);
  },
  { passive: true, capture: true }
);

function clearPressedRanges() {
  document.querySelectorAll(".rs-slider.is-pressed").forEach((wrapper) => {
    wrapper.classList.remove("is-pressed");
  });
}
window.addEventListener("pointerup", clearPressedRanges, true);
window.addEventListener("pointercancel", clearPressedRanges, true);
window.addEventListener("blur", clearPressedRanges);

document.addEventListener("focusin", (event) => {
  const target = event.target;
  if (!target || !target.matches || !target.matches('input[type="range"].rs-input')) return;
  measureRangeSlider(target);
  syncRangeFill(target);
});

const rangeResizeBatcher = createRafBatcher(() => invalidateRangeMeasurements());
window.addEventListener("resize", () => rangeResizeBatcher.schedule());

/* UI57/C32：同步 color-scheme，阻止手机浏览器对深色页面再做「强制深色」反色。 */
function syncColorScheme() {
  const dark = document.body && document.body.getAttribute("data-theme") === "dark";
  // r38：浅色用 only light，避免 Android WebView 在系统深色时对手动浅色页面
  // 自动深色；深色声明 dark，让原生控件/滚动条跟随深色。
  document.documentElement.style.colorScheme = dark ? "dark" : "only light";
}

syncColorScheme();
syncRangeFills(document);
