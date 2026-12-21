/* ActiveReply 控制台 · 按钮锁与界面诊断（C46/r37 拆分自 app.js） */
"use strict";

const BUTTON_SPIN_MS = 1000;
/** 形变回原图标的收尾时长。 */
const BUTTON_MORPH_BACK_MS = 500;
/** 当前处于加载锁状态的按钮：button -> { startedAt, startedAtCount, spinner }。
 *  C49：状态已收敛到 uiState.locks / uiState.lockMonitor，这里只保留说明。 */

/** 把按钮图标替换成可被 Morphicons 操作的 SVG path。 */
function startButtonMorph(button, entry) {
  if (!button || !uiState.locks.has(button) || entry.morphStarted) return;
  const originalIcon = button.querySelector(".icon");
  let iconName = "";
  if (originalIcon) {
    iconName = [...originalIcon.classList]
      .find((name) => name.startsWith("icon-") && name !== "icon")
      ?.slice(5) || "";
  }
  const refreshD = BUTTON_MORPH_PATHS.refresh;
  // 只有原先就有的图标才加载形变起点；其它按钮与 r34 一致用 refresh 兜底。
  const morphIconName = BUTTON_ICON_NAMES.has(iconName) ? iconName : "";
  // C40：图标 path 改为首次进入加载态时按需加载；加载期间保留 CSS 静态图标
  // （btn-loading 自带旋转），不阻塞首屏，也不改变是否显示加载动画。
  if (!refreshD || (morphIconName && BUTTON_MORPH_PATHS[morphIconName] === undefined)) {
    entry.morphStarted = false;
    if (!entry.morphRequested) {
      entry.morphRequested = true;
      void preloadButtonMorphPaths([morphIconName]).then(() => {
        if (uiState.locks.has(button)) startButtonMorph(button, entry);
      });
    }
    return;
  }
  if (!morphicons) {
    entry.morphStarted = false;
    window.setTimeout(() => {
      if (uiState.locks.has(button)) startButtonMorph(button, entry);
    }, 120);
    return;
  }
  entry.morphStarted = true;
  const initialD = BUTTON_MORPH_PATHS[morphIconName] || refreshD;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon morph-icon btn-morph-icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const pathEl = document.createElementNS("http://www.w3.org/2000/svg", "path");
  pathEl.setAttribute("d", initialD);
  svg.appendChild(pathEl);
  if (originalIcon) {
    entry.originalIcon = originalIcon;
    originalIcon.replaceWith(svg);
  } else {
    entry.createdIcon = true;
    entry.morphSvg = svg;
    svg.classList.add("btn-morph-overlay");
    button.classList.add("btn-morph-textless");
    button.appendChild(svg);
  }
  entry.morphSvg = svg;
  entry.originalPathD = initialD;
  if (!entry.spinStartedAt) entry.spinStartedAt = performance.now();
  try {
    const morph = morphicons.createMorph(pathEl, initialD, {
      strokeWidth: 1.8,
      reducedMotion: "user",
    });
    entry.morph = morph;
    morph.morphTo(refreshD);
  } catch (error) {
    // 形变失败时保留刷新图标，由 CSS 继续旋转。
    pathEl.setAttribute("d", refreshD);
  }
}

/** 给按钮加加载锁；同一次点击只登记一次，由 unlockButton 释放。 */
function lockButton(button) {
  if (!button || uiState.locks.has(button)) return;
  const entry = {
    startedAt:
      typeof performance !== "undefined" && performance.now
        ? performance.now()
        : Date.now(),
    startedAtCount: apiStartedCount,
    morphStarted: false,
    morphRequested: false,
    spinStartedAt: 0,
    unlockScheduled: false,
    finishing: false,
  };
  button.classList.add("btn-loading");
  button.setAttribute("aria-busy", "true");
  button.dataset.locking = "1";
  uiState.locks.set(button, entry);
  startButtonMorph(button, entry);
  ensureLockMonitor();
}

/** 解锁单个按钮并清理加载态标记。 */
function finishButtonUnlock(button, entry) {
  entry.finishing = true;
  button.classList.add("btn-morph-back");
  const backD = entry.originalPathD;
  const refreshD = BUTTON_MORPH_PATHS.refresh;
  if (entry.morph && backD && refreshD && backD !== refreshD) {
    try {
      entry.morph.morphTo(backD);
    } catch (error) {
      // 形变回退失败时直接恢复原图标。
    }
  }
  window.setTimeout(() => {
    if (entry.morph) entry.morph.destroy();
    if (entry.morphSvg) {
      if (entry.originalIcon) entry.morphSvg.replaceWith(entry.originalIcon);
      else entry.morphSvg.remove();
    }
    button.classList.remove("btn-loading", "btn-morph-back", "btn-morph-textless");
    button.removeAttribute("aria-busy");
    delete button.dataset.locking;
    uiState.locks.delete(button);
    if (!uiState.locks.size && uiState.lockMonitor) {
      window.clearTimeout(uiState.lockMonitor);
      uiState.lockMonitor = 0;
    }
  }, BUTTON_MORPH_BACK_MS);
}

/** 解锁单个按钮；若图标还在转，先转完完整一圈再形变回原图标。 */
function unlockButton(button) {
  const entry = uiState.locks.get(button);
  if (!entry) {
    button.classList.remove("btn-loading", "btn-morph-back", "btn-morph-textless");
    button.removeAttribute("aria-busy");
    delete button.dataset.locking;
    return;
  }
  if (entry.finishing || entry.unlockScheduled) return;
  if (entry.morphSvg) {
    const now =
      typeof performance !== "undefined" && performance.now
        ? performance.now()
        : Date.now();
    const started = entry.spinStartedAt || now;
    const elapsed = Math.max(0, now - started);
    let wait = 0;
    if (elapsed < BUTTON_SPIN_MS) {
      wait = BUTTON_SPIN_MS - elapsed;
    } else {
      const remainder = elapsed % BUTTON_SPIN_MS;
      wait = remainder < 40 ? 0 : BUTTON_SPIN_MS - remainder;
    }
    entry.unlockScheduled = true;
    if (wait > 0) {
      window.setTimeout(() => finishButtonUnlock(button, entry), wait + 10);
      return;
    }
  }
  finishButtonUnlock(button, entry);
}

/**
 * 释放满足条件的按钮锁：至少展示 1 秒，且本按钮触发的接口请求已经结束。
 * 若点击没有发出请求（如前端校验失败），只受最短时长约束。
 */
function releaseFinishedButtonLocks() {
  const now =
    typeof performance !== "undefined" && performance.now
      ? performance.now()
      : Date.now();
  uiState.locks.forEach((entry, button) => {
    const elapsed = now - entry.startedAt;
    if (elapsed < BUTTON_LOCK_MIN_MS) return;
    const requestStarted = apiStartedCount > entry.startedAtCount;
    if (requestStarted && apiInFlight > 0 && elapsed < BUTTON_LOCK_MAX_MS) {
      return;
    }
    unlockButton(button);
  });
  if (!uiState.locks.size) {
    uiState.lockMonitor = 0;
    return;
  }
  // C34：仍有加载锁时用 setTimeout 链继续自查（不再用常驻 interval）。
  uiState.lockMonitor = window.setTimeout(releaseFinishedButtonLocks, 120);
}

/** C34/F-M11：只有存在加载锁时用 setTimeout 链自查，不再常驻 120ms interval。 */
function ensureLockMonitor() {
  if (uiState.lockMonitor || !uiState.locks.size) return;
  uiState.lockMonitor = window.setTimeout(releaseFinishedButtonLocks, 120);
}

/**
 * 键盘视口恢复（r3.3v）：Android WebView 在收起软键盘后偶尔不重算可视视口，
 * 表现为点击偏移或下半屏点不动。任何 input/textarea 失焦后，若焦点已回落到
 * body，则分两次（键盘动画中/结束后）触发 resize 并原地重设滚动位置，强制重算。
 */
/** 键盘视口恢复：键盘收起后恢复滚动位置并强制重算命中区。 */
/** 键盘视口恢复：键盘收起后恢复滚动位置并强制重算命中区。 */
function installViewportRecovery() {
  const viewport = window.visualViewport;
  let keyboardOpen = false;
  let stabilizeTimer = 0;

  if (viewport) {
    const onViewportChange = () => {
      if (isKeyboardViewportOpen()) {
        keyboardOpen = true;
        clearTimeout(stabilizeTimer);
        return;
      }
      if (!keyboardOpen) {
        scheduleBaselineRefresh();
        return;
      }
      clearTimeout(stabilizeTimer);
      stabilizeTimer = window.setTimeout(() => {
        keyboardOpen = false;
        scheduleBaselineRefresh();
      }, 160);
    };
    viewport.addEventListener("resize", onViewportChange, { passive: true });
  }

  // r69：轻点输入框才唤起键盘，滑动不弹；按下时不聚焦、不滚动页面。
  // - pointerdown/pointermove 只判断是否发生滑动（阈值 8px）；
  // - pointerup 时才聚焦（focus({preventScroll:true})），键盘由 focus 唤起，
  //   不再恢复/改写 scrollY，输入框被键盘遮挡也保持页面原位；
  // - 手指划过输入框不会触发聚焦。
  const TAP_MOVE_TOLERANCE = 8;
  let tapCandidate = null;

  const focusableSelector = 'input, textarea, [contenteditable="true"]';

  document.addEventListener(
    "pointerdown",
    (event) => {
      if (event.pointerType === "mouse") {
        tapCandidate = null;
        return;
      }
      const target =
        event.target instanceof Element
          ? event.target.closest(focusableSelector)
          : null;
      if (!target || target.disabled) {
        tapCandidate = null;
        return;
      }
      tapCandidate = {
        target,
        x: Number(event.clientX) || 0,
        y: Number(event.clientY) || 0,
        moved: false,
      };
    },
    { capture: true, passive: true }
  );

  document.addEventListener(
    "pointermove",
    (event) => {
      if (!tapCandidate) return;
      const dx = (Number(event.clientX) || 0) - tapCandidate.x;
      const dy = (Number(event.clientY) || 0) - tapCandidate.y;
      if (Math.hypot(dx, dy) > TAP_MOVE_TOLERANCE) tapCandidate.moved = true;
    },
    { capture: true, passive: true }
  );

  document.addEventListener(
    "pointerup",
    (event) => {
      const candidate = tapCandidate;
      tapCandidate = null;
      if (!candidate || candidate.moved || event.pointerType === "mouse") {
        return;
      }
      const target = candidate.target;
      if (!(target instanceof Element) || !target.isConnected) return;
      if (document.activeElement === target) return;
      try {
        target.focus({ preventScroll: true });
      } catch (error) {
        target.focus();
      }
    },
    { capture: true, passive: true }
  );

  document.addEventListener(
    "pointercancel",
    () => {
      tapCandidate = null;
    },
    true
  );

  // 记录键盘状态与诊断历史；不做滚动位置恢复。
  document.addEventListener(
    "focusin",
    (event) => {
      const target = event.target;
      if (!target) return;
      const tag = String(target.tagName || "").toUpperCase();
      if (tag === "INPUT" || tag === "TEXTAREA" || target.isContentEditable) {
        keyboardOpen = true;
        recordUiSample("focusin");
      }
    },
    true
  );
  document.addEventListener(
    "focusout",
    (event) => {
      const target = event.target;
      if (!target) return;
      const tag = String(target.tagName || "").toUpperCase();
      if (tag !== "INPUT" && tag !== "TEXTAREA") return;
      keyboardOpen = false;
      recordUiSample("focusout");
    },
    true
  );

  // C34/F-M11：诊断历史只在诊断面板打开时采样（见 showUiDiagnostics），
  // 这里只保留关键事件采样，避免页面常驻 1s 定时器。
  window.addEventListener("scroll", () => scheduleUiSample("scroll"), {
    passive: true,
  });
  window.addEventListener("resize", () => scheduleUiSample("resize"), {
    passive: true,
  });

  // 键盘基线：初始、真实 resize（含旋转/地址栏变化）后重算。
  scheduleBaselineRefresh();
  window.addEventListener(
    "resize",
    () => {
      scheduleScrolledClass();
      scheduleBaselineRefresh();
    },
    { passive: true }
  );

  window.addEventListener("orientationchange", () => {
    uiState.keyboard.baselineHeight = 0;
    window.setTimeout(() => {
      scheduleBaselineRefresh();
      refreshTopbarHeight();
    }, 300);
  });
}
const FEEDBACK_SELECTOR = [
  "#save-group",
  "#save-global",
  "#reset-group",
  "#reset-global",
  "#overview-refresh",
  "#groups-refresh",
  "#rag-search",
  "#rag-prev",
  "#rag-next",
  "#auto-memory-toggle",
  "#block-add",
  "#group-block-add",
  "[data-delete]",
  "[data-archive]",
  "[data-unarchive]",
  "[data-purge]",
  "[data-block-remove]",
  "[data-feedback]",
].join(",");

/** C49：诊断面板计时器、采样历史与采样开关都收敛在 uiState.diagnostics。 */

/** 记录一条视口历史（诊断用，保留最近 20 秒）。 */
function recordUiSample(reason = "") {
  if (document.hidden) return;
  const vv = window.visualViewport;
  const active = document.activeElement;
  uiState.diagnostics.history.push({
    t: Date.now(),
    y: Math.round(window.scrollY || 0),
    inner: Math.round(window.innerHeight || 0),
    vh: vv ? Math.round(vv.height) : 0,
    top: vv ? Math.round(vv.offsetTop) : 0,
    pageTop: vv ? Math.round(vv.pageTop) : 0,
    active: active
      ? `${active.tagName}${active.id ? `#${active.id}` : ""}`
      : "body",
    reason,
  });
  if (uiState.diagnostics.history.length > 80) uiState.diagnostics.history.shift();
}

function scheduleUiSample(reason = "") {
  // r70：诊断面板关闭时不做滚动/缩放采样，避免每帧白读视口几何、白记历史；
  // 面板打开期间 startUiHistorySampler 的 1s tick 与 renderUiDiagnostics 不受影响。
  if (!uiState.diagnostics.open) return;
  if (uiState.diagnostics.sampleRaf) return;
  uiState.diagnostics.sampleRaf = requestAnimationFrame(() => {
    uiState.diagnostics.sampleRaf = 0;
    recordUiSample(reason);
  });
}

function startUiHistorySampler() {
  if (uiState.diagnostics.historyTimer) return;
  uiState.diagnostics.sampling = true;
  // 诊断采样只需要低频趋势；400ms 会持续读取布局属性，提升到 1s 降低开销。
  uiState.diagnostics.historyTimer = window.setInterval(() => recordUiSample("tick"), 1000);
}

/** C34：关闭诊断面板时停止采样，避免离开后仍有常驻定时器。 */
function stopUiHistorySampler() {
  if (!uiState.diagnostics.historyTimer) return;
  window.clearInterval(uiState.diagnostics.historyTimer);
  uiState.diagnostics.historyTimer = 0;
  uiState.diagnostics.sampling = false;
}

function formatUiHistory() {
  const now = Date.now();
  const rows = uiState.diagnostics.history.slice(-10).map((item) => {
    const dt = ((item.t - now) / 1000).toFixed(1);
    const reason = item.reason && item.reason !== "tick" ? ` ${item.reason}` : "";
    return `t${dt}s y=${item.y} vh=${item.vh}/${item.inner} top=${item.top} pt=${item.pageTop} ${item.active}${reason}`;
  });
  return rows.length ? rows.join("\n") : "（无历史）";
}

/** 采集当前视口/滚动/iframe/键盘状态，用于定位点击偏移根因（r3.3x）。 */
function collectUiDiagnostics() {
  const lines = [];
  const vv = window.visualViewport;
  const focused = document.activeElement;
  const frame = (() => {
    try {
      return window.frameElement;
    } catch (error) {
      return null;
    }
  })();
  const parentInfo = (() => {
    try {
      if (!window.parent || window.parent === window) return "无（顶层页面）";
      const ph = window.parent.innerHeight;
      const pv = window.parent.visualViewport;
      return `parent.innerHeight=${ph} parent.vv=${pv ? Math.round(pv.height) : "-"}`;
    } catch (error) {
      return "跨域不可读";
    }
  })();
  lines.push(`viewport = ${window.innerWidth} × ${window.innerHeight} @${window.devicePixelRatio}x`);
  lines.push(
    `visualViewport = ${vv ? `${Math.round(vv.width)} × ${Math.round(vv.height)}` : "不支持"}`
  );
  if (vv) {
    lines.push(
      `  offsetTop=${Math.round(vv.offsetTop)} pageTop=${Math.round(vv.pageTop)} scale=${vv.scale.toFixed(3)}`
    );
  }
  lines.push(`scrollY=${Math.round(window.scrollY)} scrollX=${Math.round(window.scrollX)}`);
  lines.push(
    `docEl.clientHeight=${document.documentElement.clientHeight} body.scrollHeight=${document.body.scrollHeight}`
  );
  lines.push(`iframe = ${parentInfo}`);
  if (frame) {
    try {
      const rect = frame.getBoundingClientRect();
      lines.push(
        `frameRect = x${Math.round(rect.left)} y${Math.round(rect.top)} ${Math.round(rect.width)} × ${Math.round(rect.height)}`
      );
    } catch (error) {
      lines.push("frameRect = 不可读");
    }
  }
  lines.push(
    `activeElement = ${focused ? `${focused.tagName}${focused.id ? `#${focused.id}` : ""}` : "body"}`
  );
  lines.push(`isKeyboardViewportOpen = ${isKeyboardViewportOpen()}`);
  lines.push(`keyboardBaseline = ${uiState.keyboard.baselineHeight}`);
  lines.push(`body.class = ${Array.from(document.body.classList).join(" ") || "-"}`);
  const scrim = $("scrim");
  lines.push(
    `drawer=${uiState.overlays.drawer} detail=${uiState.overlays.detail} scrim=${scrim?.classList.contains("show")}`
  );
  lines.push(
    `pane.is-pushed=${$("main-pane")?.classList.contains("is-pushed")} panel-closing=${document.body.classList.contains("panel-closing")}`
  );
  const topbar = getComputedStyle(document.documentElement).getPropertyValue("--topbar-h");
  const tabsFade = getComputedStyle(document.documentElement).getPropertyValue("--tabs-fade-h");
  lines.push(`--topbar-h=${topbar || "-"} --tabs-fade-h=${tabsFade || "-"}`);
  lines.push("");
  lines.push("最近视口历史（y=scrollY vh/inner=视口高 top/pageTop=visualViewport偏移）:");
  lines.push(formatUiHistory());
  return lines.join("\n");
}

function renderUiDiagnostics() {
  // C49：面板是否打开只看 uiState.diagnostics.open（overlays.uiDiag 的只读视图）。
  if (!uiState.diagnostics.open) return;
  const pre = $("ui-diag-text");
  if (pre) pre.textContent = collectUiDiagnostics();
}

function showUiDiagnostics() {
  const modal = $("ui-diag");
  if (!modal) return;
  openDialog(modal);
  renderUiDiagnostics();
  // C34：诊断面板打开时才启动历史采样。
  startUiHistorySampler();
  clearInterval(uiState.diagnostics.renderTimer);
  uiState.diagnostics.renderTimer = window.setInterval(renderUiDiagnostics, 500);
}

function hideUiDiagnostics() {
  clearInterval(uiState.diagnostics.renderTimer);
  uiState.diagnostics.renderTimer = 0;
  stopUiHistorySampler();
  const modal = $("ui-diag");
  if (!modal) return;
  closeDialog(modal);
}

let menuRecoverTriggered = false;
let menuLongPressTimer = 0;
let menuLongPressStart = null;

/** 长按菜单胶囊触发界面自愈；点击事件会被吞掉，避免同时开关抽屉。 */
function bindMenuLongPressRecovery() {
  const button = $("menu-btn");
  if (!button) return;
  const cancel = () => {
    clearTimeout(menuLongPressTimer);
    menuLongPressTimer = 0;
    menuLongPressStart = null;
  };
  button.addEventListener("pointerdown", (event) => {
    // C37/F-L7：每次按下都复位长按恢复标记，避免上一次误触后菜单永久失效。
    menuRecoverTriggered = false;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    menuLongPressStart = { x: event.clientX, y: event.clientY };
    clearTimeout(menuLongPressTimer);
    menuLongPressTimer = window.setTimeout(() => {
      if (!menuLongPressStart) return;
      menuRecoverTriggered = true;
      recoverUiState("long-press");
      toast("界面已恢复");
    }, 800);
  });
  button.addEventListener("pointermove", (event) => {
    if (!menuLongPressStart) return;
    if (
      Math.abs(event.clientX - menuLongPressStart.x) > 12 ||
      Math.abs(event.clientY - menuLongPressStart.y) > 12
    ) {
      cancel();
    }
  });
  button.addEventListener("pointerup", cancel);
  button.addEventListener("pointercancel", cancel);
  button.addEventListener("pointerleave", cancel);
  // 阻止 Android 长按弹出的文本选择菜单，确保长按手势归我们处理。
  button.addEventListener("contextmenu", (event) => event.preventDefault());
  button.addEventListener("selectstart", (event) => event.preventDefault());
}

/**
 * 界面自愈（r3.3r）：清理卡死时残留的遮罩 / body 状态 / 面板变换，
 * 以及按住不放的按钮锁。C49：覆盖层/滚动/按钮锁状态统一读取 uiState，
 * 仍只由事件入口触发（切视图、长按菜单胶囊、界面诊断、页面恢复可见），
 * 不恢复任何定时巡检（3 秒 watchdog 已在 r34 移除）。
 */
function recoverUiState(reason = "") {
  // 手势拖动中（边缘推开）不要清理内联变换，避免下一次 pointermove 前跳变。
  if (typeof dragState !== "undefined" && dragState) return;
  // 卡死的按钮锁：没有请求在途时全部释放（输入聚焦时也允许释放按钮）。
  if (apiInFlight === 0 && uiState.locks.size) {
    Array.from(uiState.locks.keys()).forEach((button) => unlockButton(button));
  }
  // 输入框聚焦（软键盘可能展开）或滑块数值编辑框打开时不要改布局，
  // 否则会和 WebView 的视口重算互相打架，造成点击偏移。
  if (editingRangeValue) return;
  const focused = document.activeElement;
  if (focused && focused !== document.body) {
    const focusedTag = String(focused.tagName || "").toUpperCase();
    if (focusedTag === "INPUT" || focusedTag === "TEXTAREA") return;
  }
  const drawer = $("drawer");
  const detail = $("detail");
  const scrim = $("scrim");
  const pane = $("main-pane");
  if (!drawer || !detail || !scrim || !pane) return;
  const drawerOpen = uiState.overlays.drawer;
  const detailOpen = uiState.overlays.detail;
  if (drawerOpen && detailOpen) {
    // 手机端两个面板同时打开是非法状态；PC 端保留侧栏，由汉堡按钮控制。
    if (!isDesktopLayout()) {
      closeDrawer();
      return;
    }
  }
  if (!drawerOpen) {
    document.body.classList.remove("drawer-open");
    drawer.setAttribute("aria-hidden", "true");
  }
  if (!detailOpen) {
    document.body.classList.remove("detail-open");
    detail.setAttribute("aria-hidden", "true");
  }
  if (!drawerOpen && !detailOpen) {
    scrim.classList.remove("show");
    pane.classList.remove("is-pushed");
    pane.style.transition = "";
    pane.style.transform = "";
    pane.style.borderRadius = "";
    pane.style.boxShadow = "";
    // 拖拽会给 drawer 写 inline transform/transition；自愈时一并清掉，
    // 否则关闭后抽屉仍可能停在半推开位置。
    drawer.style.transition = "";
    drawer.style.transform = "";
    detail.style.transition = "";
    detail.style.transform = "";
    const veil = document.querySelector(".pane-veil");
    if (veil) {
      veil.style.transition = "";
      veil.style.opacity = "";
    }
    clearFloatingControlsInline();
    setContentScrollOffset(0);
    document.body.classList.remove("panel-closing");
    document.body.classList.remove("detail-closing");
    pane.classList.remove("is-closing");
    if (!uiState.overlays.modal) {
      $("menu-btn").setAttribute("aria-expanded", "false");
    }
  }
}

/* r34/C34：已按用户决定移除 3 秒定时界面巡检（watchdog）。
   recoverUiState 仍由切视图、长按菜单胶囊、界面诊断面板、页面恢复可见等
   事件触发；不再有常驻定时器。 */

function installButtonFeedback() {
  document.addEventListener(
    "click",
    (event) => {
      const button = event.target.closest("button");
      if (!button) return;
      if (button.classList.contains("no-lock")) return;
      if (!button.matches(FEEDBACK_SELECTOR)) return;
      if (button.classList.contains("btn-loading") || button.dataset.locking === "1") {
        // 上一次请求尚未结束：在捕获阶段拦下重复提交，避免重复写配置/删记忆。
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      if (button.disabled) return;
      lockButton(button);
    },
    true
  );
}

/** 给每个主页内容套一层宽度视口，侧栏开合时只动画外层宽度。 */
