/* ActiveReply 控制台 · 外壳与主题（C46/r37 拆分自 app.js） */
"use strict";

function setPath(obj, path, value) {
  const keys = String(path).split(".");
  let current = obj;
  for (let i = 0; i < keys.length - 1; i += 1) {
    if (!current[keys[i]] || typeof current[keys[i]] !== "object") {
      current[keys[i]] = {};
    }
    current = current[keys[i]];
  }
  current[keys[keys.length - 1]] = value;
}

/** 固定占位图：任何头像处理失败时的兜底，保证页面渲染不中断。 */
const SAFE_AVATAR_FALLBACK = "./assets/avatar-fallback.svg";

/** 生成 QQ 群头像地址；只接受纯数字群号，其它值回退本地占位图。 */
function avatarUrl(groupId) {
  const gid = String(groupId || "").trim();
  return /^\d{5,20}$/.test(gid)
    ? `https://p.qlogo.cn/gh/${gid}/${gid}/100`
    : "";
}

/** 头像加载失败时使用 views/console/assets 下的静态占位图。 */
function fallbackAvatar(_name) {
  return SAFE_AVATAR_FALLBACK;
}

/* ------------------------------------------------------------------ */
/* 主题                                                                */
/* ------------------------------------------------------------------ */
const THEME_KEY = "areply.theme";
const THEME_CYCLE = ["system", "light", "dark"];
const THEME_LABELS = {
  system: "跟随面板",
  light: "日间模式",
  dark: "夜间模式",
};
const THEME_ICON_CLASSES = {
  system: "icon-theme-system",
  light: "icon-theme-light",
  dark: "icon-theme-dark",
};

/** 将 AstrBot 面板提供的主题状态映射到 body 属性与状态徽标。 */
function applyTheme(isDark) {
  document.body.dataset.theme = isDark ? "dark" : "light";
  document.documentElement.dataset.theme = isDark ? "dark" : "light";
  $("theme-chip").textContent = isDark ? "深色" : "浅色";
}

/** 读取主题偏好：服务端首屏偏好优先，其次本地保存，默认跟随面板。 */
function loadThemeMode() {
  const bootPrefs = window.__AREPLY_UI_PREFS__;
  if (
    bootPrefs &&
    typeof bootPrefs === "object" &&
    THEME_CYCLE.includes(bootPrefs.theme)
  ) {
    return bootPrefs.theme;
  }
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (THEME_CYCLE.includes(saved)) return saved;
  } catch (error) {
    console.warn("读取主题偏好失败", error);
  }
  return "system";
}

/** 把主题图标切换到对应形状（带 Morphicons 形变）。 */
function setThemeIcon(mode) {
  const key = THEME_CYCLE.includes(mode) ? mode : "system";
  if (themeMorph && MORPH_PATHS[`theme-${key}`]) {
    try {
      themeMorph.morphTo(MORPH_PATHS[`theme-${key}`]);
      return;
    } catch (error) {
      themeMorph = null;
    }
  }
  const next = THEME_ICON_CLASSES[key];
  const morphPath = document.getElementById("theme-morph-path");
  if (morphPath && MORPH_PATHS[`theme-${key}`]) {
    morphPath.setAttribute("d", MORPH_PATHS[`theme-${key}`]);
    return;
  }
  const node = $("theme-icon");
  if (!node) return;
  for (const cls of Object.values(THEME_ICON_CLASSES)) {
    node.classList.toggle(cls, cls === next);
  }
}

/** 应用主题模式：system 跟随面板，light/dark 为手动覆盖。 */
function applyThemeMode(mode, persist = false) {
  const nextMode = THEME_CYCLE.includes(mode) ? mode : "system";
  state.themeMode = nextMode;
  document.documentElement.dataset.themeMode = nextMode;
  const isDark =
    nextMode === "dark" || (nextMode === "system" && Boolean(state.systemDark));
  applyTheme(isDark);
  setThemeIcon(nextMode);
  const button = $("theme-btn");
  if (button) {
    button.title = `主题：${THEME_LABELS[nextMode]}（点击切换）`;
    button.setAttribute("aria-label", `当前主题：${THEME_LABELS[nextMode]}，点击切换`);
  }
  if (persist) {
    try {
      localStorage.setItem(THEME_KEY, nextMode);
    } catch (error) {
      console.warn("保存主题偏好失败", error);
    }
    // 主题切换同样写入插件服务端偏好（iframe 的 localStorage 可能不可用）；
    // 服务端回填走 applyThemeMode(mode, false)，避免再次保存形成循环。
    const skinApi = window.AreplySkin;
    if (skinApi && typeof skinApi.savePrefs === "function") {
      void skinApi.savePrefs();
    }
  }
  // C32：data-theme 变化后显式同步 color-scheme，替代 MutationObserver。
  syncColorScheme();
}

/** 循环切换：跟随面板 → 日间 → 夜间 → 跟随面板。 */
function cycleTheme() {
  const index = THEME_CYCLE.indexOf(state.themeMode);
  const next = THEME_CYCLE[(index + 1) % THEME_CYCLE.length];
  applyThemeMode(next, true);
  toast(`主题：${THEME_LABELS[next]}`);
}

/* ------------------------------------------------------------------ */
/* 抽屉与视图切换                                                      */
/* ------------------------------------------------------------------ */
/** 切换主视图与导航选中态，并按页面类型触发对应数据加载。 */
let scrolledRaf = 0;

/** C5：滚动路径缓存（#main-pane 引用与 overflowY），布局状态变化时才重新读取样式。 */
let scrolledPaneCache = null;
let scrolledPaneOverflowKey = "";
let scrolledPaneScrolls = false;

/** C6：灵动页签贴顶缓存（当前视图/页签/胶囊引用与 capBottom），失效见 invalidateTabsAtTopCache。 */
let tabsLayoutCache = null;

function invalidateTabsAtTopCache() {
  tabsLayoutCache = null;
}

window.addEventListener("resize", invalidateTabsAtTopCache, { passive: true });

/** 在 Tab 栏前放一个固定锚点；无论 Tab 是否搬走，都用它的位置判定。 */
function ensureTabsAnchor(head) {
  if (head._tabsAnchor && head._tabsAnchor.isConnected) return head._tabsAnchor;
  const anchor = document.createElement("div");
  anchor.className = "tabs-flow-anchor";
  head.insertAdjacentElement("beforebegin", anchor);
  head._tabsAnchor = anchor;
  return anchor;
}

/** 给离开原位置的 Tab 栏加占位，避免正文跳动。 */
function ensureTabsGap(head, height = 0) {
  let gap = document.createElement("div");
  gap.className = "tabs-flow-gap";
  gap.style.height = `${Math.max(0, Math.round(height))}px`;
  head.insertAdjacentElement("afterend", gap);
  return gap;
}

/** 将 Tab 栏搬回内容流原位置。 */
function restoreTabsHead(head) {
  if (!head || !head._tabsHome) return;
  head._tabsHome.insertBefore(head, head._tabsGap);
  if (head._tabsGap) head._tabsGap.remove();
  delete head._tabsHome;
  delete head._tabsGap;
  head.classList.remove("tabs-in-topbar");
}

function restoreAllTabsHeads() {
  document.querySelectorAll(".sticky-head.tabs-in-topbar").forEach(restoreTabsHead);
}

/** FLIP 包裹：位移用 translate，长度用 Tab 表面的 scaleX 视觉收缩，不裁切、不改布局。 */
function animateTabsChange(head, change) {
  // 减少动效 / 线条皮肤：跳过 FLIP 动画，直接应用变更。
  if (typeof prefersReducedMotion === "function" && prefersReducedMotion()) {
    change();
    return;
  }
  head._tabsBusy = true;
  const oldRect = head.getBoundingClientRect();
  change();
  const newRect = head.getBoundingClientRect();
  if (!oldRect.width || !oldRect.height || !newRect.width || !newRect.height) {
    head._tabsBusy = false;
    return;
  }
  const dx = oldRect.left - newRect.left;
  const dy = oldRect.top - newRect.top;
  const startScale = Math.max(0.2, Math.min(1.8, oldRect.width / newRect.width));
  const surface = head.querySelector(".seg") || head;
  surface.getAnimations?.().forEach((animation) => animation.cancel());
  surface.style.transformOrigin = "left center";
  let finished = false;
  let tabAnimations = [];
  const finish = () => {
    if (finished) return;
    finished = true;
    tabAnimations.forEach((animation) => animation.cancel());
    tabAnimations = [];
    head._tabsBusy = false;
    head.style.transform = "";
    surface.style.transform = "";
    surface.style.transformOrigin = "";
    window.setTimeout(() => updateScrolledClass(), 0);
  };
  if (typeof head.animate === "function") {
    tabAnimations = [
      head.animate(
        [
          { transform: `translate(${dx}px, ${dy}px)` },
          { transform: "translate(0, 0)" },
        ],
        {
          duration: 500,
          easing: "cubic-bezier(0.22, 0.7, 0.2, 1)",
          fill: "both",
        }
      ),
      surface.animate(
        [{ transform: `scaleX(${startScale})` }, { transform: "scaleX(1)" }],
        {
          duration: 500,
          easing: "cubic-bezier(0.22, 0.7, 0.2, 1)",
          fill: "both",
        }
      ),
    ];
    window.setTimeout(finish, 620);
    return;
  }
  head.style.transition = "none";
  head.style.transform = `translate(${dx}px, ${dy}px)`;
  surface.style.transform = `scaleX(${startScale})`;
  void head.offsetWidth;
  requestAnimationFrame(() => {
    head.style.transition = "transform 0.5s cubic-bezier(0.22, 0.7, 0.2, 1)";
    surface.style.transition = "transform 0.5s cubic-bezier(0.22, 0.7, 0.2, 1)";
    head.style.transform = "";
    surface.style.transform = "scaleX(1)";
    head.addEventListener("transitionend", finish, { once: true });
    window.setTimeout(finish, 620);
  });
}

/** 把 Tab 栏搬进浮动顶栏，位于菜单和主题按钮之间。 */
function mountTabsHead(head) {
  if (!head || head._tabsHome) return;
  const home = head.parentElement;
  if (!home) return;
  const topbar = document.querySelector(".floating-controls");
  const theme = topbar ? topbar.querySelector(".topbar-right") : null;
  if (!topbar || !theme) return;
  const oldRect = head.getBoundingClientRect();
  const style = getComputedStyle(head);
  const flowHeight =
    head.offsetHeight +
    (parseFloat(style.marginTop) || 0) +
    (parseFloat(style.marginBottom) || 0);
  ensureTabsAnchor(head);
  const gap = ensureTabsGap(head, flowHeight);
  gap.style.overflowAnchor = "none";
  head.style.overflowAnchor = "none";
  head._tabsHome = home;
  head._tabsGap = gap;
  head.classList.add("tabs-in-topbar");
  animateTabsChange(head, () => {
    topbar.insertBefore(head, theme);
  });
}

/** 滚动事件本身已按帧合并，直接响应，不再额外延迟。 */
function updateTabsAtTop() {
  applyTabsAtTop();
}

/** C6：解析并缓存灵动页签布局引用；仅视图/皮肤/桌面断点/窗口尺寸变化时失效。 */
function currentTabsLayout(desktop) {
  const skin = document.documentElement.dataset.skin || "";
  if (
    tabsLayoutCache &&
    tabsLayoutCache.skin === skin &&
    tabsLayoutCache.desktop === desktop &&
    tabsLayoutCache.active &&
    tabsLayoutCache.active.isConnected &&
    tabsLayoutCache.active.classList.contains("active")
  ) {
    return tabsLayoutCache;
  }
  const active = document.querySelector(".view.active");
  const ownHead = active ? active.querySelector(".sticky-head") : null;
  const mounted = document.querySelector(
    ".floating-controls > .sticky-head.tabs-in-topbar"
  );
  const head =
    ownHead ||
    (mounted && active && mounted._tabsHome && active.contains(mounted._tabsHome)
      ? mounted
      : null);
  const tabs = head ? head.querySelector(".tabs.seg") : null;
  const capsule = document.querySelector(".menu-capsule");
  let mobileTabs = null;
  if (!desktop) {
    restoreAllTabsHeads();
    mobileTabs = active ? active.querySelector(".tabs.seg") : null;
  }
  tabsLayoutCache = {
    active,
    head,
    tabs,
    capsule,
    mobileTabs,
    desktop,
    skin,
    capBottom: 0,
    capBottomValid: false,
    othersRestored: false,
  };
  return tabsLayoutCache;
}

/** C6：固定顶栏胶囊的底部坐标；滚动期间复用缓存，浮层动画期间实时读取。 */
function tabsCapBottom(layout) {
  if (!layout.capsule) return 0;
  const body = document.body;
  if (
    body.classList.contains("drawer-open") ||
    body.classList.contains("detail-open") ||
    body.classList.contains("drawer-closing") ||
    body.classList.contains("detail-closing") ||
    body.classList.contains("panel-closing")
  ) {
    return layout.capsule.getBoundingClientRect().bottom;
  }
  if (!layout.capBottomValid) {
    layout.capBottom = layout.capsule.getBoundingClientRect().bottom;
    layout.capBottomValid = true;
  }
  return layout.capBottom;
}

/** C6：仅在值变化时写 body class 与 --tabs-fade-h，避免每帧改内联样式。 */
function writeTabsAtTop(atTop, fadeHeight) {
  const body = document.body;
  if (body.classList.contains("tabs-at-top") !== atTop) {
    body.classList.toggle("tabs-at-top", atTop);
  }
  if (fadeHeight) {
    if (body.style.getPropertyValue("--tabs-fade-h") !== fadeHeight) {
      body.style.setProperty("--tabs-fade-h", fadeHeight);
    }
  } else if (body.style.getPropertyValue("--tabs-fade-h")) {
    body.style.removeProperty("--tabs-fade-h");
  }
}

/** 根据当前位置决定 Tab 是否搬入/搬出顶栏。 */
function applyTabsAtTop() {
  // r62：线条风格使用内联下划线页签（.tabs-row），不参与顶栏搬移。
  if (document.documentElement.dataset.skin === "lines") return;
  const desktop = isDesktopLayout();
  const layout = currentTabsLayout(desktop);
  const capBottom = tabsCapBottom(layout);

  // 手机端保留原方案：只用原 Tab 位置计算顶部渐隐，不做搬移。
  if (!desktop) {
    const mobileTabs = layout.mobileTabs;
    let atTop = false;
    let fadeH = 0;
    if (mobileTabs) {
      const rect = mobileTabs.getBoundingClientRect();
      atTop = rect.top <= capBottom + rect.height + 8;
      fadeH = Math.max(capBottom + 10, rect.bottom + 10);
    }
    writeTabsAtTop(atTop, atTop ? `${Math.round(fadeH)}px` : "");
    return;
  }

  if (isKeyboardViewportOpen()) return;
  const head = layout.head;
  if (head && head._tabsBusy) return;
  const tabs = layout.tabs;
  if (!tabs || !head) {
    if (!layout.othersRestored) {
      layout.othersRestored = true;
      restoreAllTabsHeads();
    }
    if (document.body.classList.contains("tabs-at-top")) {
      document.body.classList.remove("tabs-at-top");
    }
    return;
  }
  // 切页后旧页的 Tab 可能还挂在顶栏，先搬回旧页（每次布局变化只做一次）。
  if (!layout.othersRestored) {
    layout.othersRestored = true;
    document.querySelectorAll(".sticky-head.tabs-in-topbar").forEach((node) => {
      if (node !== head) restoreTabsHead(node);
    });
  }
  // 直接看固定锚点是否进入顶栏；锚点不随 Tab 搬移而变化。
  // 动画期间的 busy 锁避免同一帧反复触发。
  const anchorRect = ensureTabsAnchor(head).getBoundingClientRect();
  const atTop = anchorRect.top <= capBottom + 8;
  if (atTop && !head._tabsHome) {
    mountTabsHead(head);
  } else if (!atTop && head._tabsHome) {
    animateTabsChange(head, () => restoreTabsHead(head));
  }
  writeTabsAtTop(atTop, atTop ? `${Math.round(capBottom + 10)}px` : "");
}

/**
 * r43：手机端群页顶栏常驻显示群头像 / 群名 / 群号。
 *
 * 不再随滚动自动吸顶、不再隐藏大卡、也不缩小菜单胶囊；顶栏只显示群身份，
 * 操作按钮仍保留在页面内的群信息大卡中。
 */
function syncGroupMiniHead() {
  const mini = $("group-mini-head");
  if (!mini) return;
  const panel = state.view === "groups" ? $("group-panel") : null;
  const show = Boolean(
    state.view === "groups" &&
      !isDesktopLayout() &&
      panel &&
      !panel.classList.contains("hidden") &&
      state.currentGroup
  );
  if (mini.hidden !== !show) mini.hidden = !show;
  const aria = show ? "false" : "true";
  if (mini.getAttribute("aria-hidden") !== aria) {
    mini.setAttribute("aria-hidden", aria);
  }
}

/** C5：主面板滚动容器样式按布局状态缓存，值未变化时不写 body class。 */
function paneScrollsOverflow(pane) {
  const root = document.documentElement;
  const key = [
    isDesktopLayout() ? "d" : "m",
    root.dataset.skin || "",
    root.dataset.sidebar || "",
    pane.classList.contains("is-pushed") ? "p" : "",
    pane.classList.contains("is-closing") ? "c" : "",
    document.body.classList.contains("panel-closing") ? "f" : "",
  ].join("|");
  if (key !== scrolledPaneOverflowKey) {
    scrolledPaneOverflowKey = key;
    const overflowY = getComputedStyle(pane).overflowY;
    scrolledPaneScrolls = overflowY === "auto" || overflowY === "scroll";
  }
  return scrolledPaneScrolls;
}

function updateScrolledClass() {
  if (!scrolledPaneCache || !scrolledPaneCache.isConnected) {
    scrolledPaneCache = $("main-pane");
    scrolledPaneOverflowKey = "";
  }
  const pane = scrolledPaneCache;
  const paneScrolled = Boolean(
    pane && paneScrollsOverflow(pane) && pane.scrollTop > 8
  );
  const scrolled = Boolean(paneScrolled || window.scrollY > 8);
  if (document.body.classList.contains("scrolled") !== scrolled) {
    document.body.classList.toggle("scrolled", scrolled);
  }
  syncGroupMiniHead();
  updateTabsAtTop();
}

let panelClosingTimer = 0;

/** 面板回位期间隐藏顶部渐隐，等卡片/遮罩动效结束再按滚动状态淡入，避免闪一下。 */
function beginPanelClose() {
  document.body.classList.add("panel-closing");
  clearTimeout(panelClosingTimer);
  panelClosingTimer = setTimeout(() => {
    document.body.classList.remove("panel-closing");
    updateScrolledClass();
  }, 520);
}

function scheduleScrolledClass() {
  if (scrolledRaf) return;
  scrolledRaf = requestAnimationFrame(() => {
    scrolledRaf = 0;
    updateScrolledClass();
  });
}

async function switchView(name) {
  // C37/F-L5：离开开发者页时注销服务端令牌（失败忽略，本地照常清空）。
  if (
    name !== "dev" &&
    state.view === "dev" &&
    state.dev.token
  ) {
    const token = state.dev.token;
    state.dev.token = "";
    try {
      await callApi("POST", "dev/logout", { dev_token: token });
    } catch (error) {
      // 令牌可能已过期；本地退出即可。
    }
  }
  // r47：离开全局设置页前若有未保存修改，先确认并丢弃本地编辑缓存。
  if (name !== "settings" && state.view === "settings" && state.globalDirty) {
    const ok = await confirmDiscardGlobalEdits("切换页面");
    if (!ok) return;
  }
  // C24/F-M3：离开群配置页前若有未保存修改，先确认。
  if (
    name !== "groups" &&
    state.view === "groups" &&
    state.groupDirtyPaths instanceof Set &&
    state.groupDirtyPaths.size
  ) {
    const ok = await confirmDiscardGroupEdits("切换页面");
    if (!ok) return;
  }
  state.view = name;
  if (typeof closeFoldPopover === "function") closeFoldPopover(true);
  document.querySelectorAll(".view").forEach((node) => {
    node.classList.toggle("active", node.id === `view-${name}`);
  });
  document.querySelectorAll(".nav-item").forEach((node) => {
    node.classList.toggle("active", node.dataset.view === name);
  });
  if (typeof syncDrawerActiveSelection === "function") {
    syncDrawerActiveSelection();
  }
  if (typeof scheduleScrollMasks === "function") scheduleScrollMasks();
  // C6：活动视图变化后重新解析页签布局缓存。
  invalidateTabsAtTopCache();
  updateScrolledClass();
  uiState.scroll.pushY = 0;
  if (!isDesktopLayout()) closeDrawer();
  // r3.4o：切页不再自动滚动到表单位置，避免设置页 Tab 栏被强制吸顶跳转；
  // 页面保持进入前的滚动位置。
  if (apiInFlight === 0 && uiState.locks.size) {
    Array.from(uiState.locks.keys()).forEach((button) => unlockButton(button));
  }
  recoverUiState("switch-view");
  // r3.3：开发者页每次进入都必须重新输入密钥，离开时立即清掉本地令牌；
  // dev 分支不自动加载任何数据，只把焦点放到密钥输入框。
  resetDevGate();
  // r3.3w：不再自动 focus 密钥输入框——无手势自动 focus 会直接弹系统键盘，
  // 是开发者页触发视口错位/键盘卡死的高频路径。
  if (name === "overview") {
    void loadOverview();
  } else if (name === "groups") {
    void loadGroups();
  } else if (name === "rag") {
    syncRagArchivedButton();
    void loadAutoMemory();
    void loadRagStats(true);
    void loadRagList();
  } else if (name === "blocks") {
    void loadBlocks();
  } else if (name === "settings") {
    void loadGlobal();
  }
}

const MORPH_BASE = "./assets/morph";
const MORPH_PATHS = {};
const BUTTON_MORPH_PATHS = {};
/**
 * C40：有对应单路径 SVG 的按钮图标名。只有这些图标能在加载态做「原图标
 * → refresh」形变；其它按钮（如 menu/theme，用的是 morph 图标）仍和 r34
 * 一样以 refresh 作为形变起点，避免改变原有动画结果。
 */
const BUTTON_ICON_NAMES = new Set([
  "activity", "archive", "arrow-right", "check", "close", "database", "eye",
  "funnel", "inbox", "layers", "left", "message", "refresh", "reset", "right",
  "search", "select", "settings", "shield", "sliders", "sparkles", "theme-dark",
  "theme-light", "theme-system", "trash", "users", "wrench",
]);
/** C40：按需加载中的按钮图标 path 请求（同名请求共享，不再启动即预取全部）。 */
const BUTTON_MORPH_PENDING = new Map();
let menuMorph = null;
let themeMorph = null;
let morphicons = null;
let morphIconsInitStarted = false;

/**
 * r70：morph 图标与 refresh 终态的 path 是静态常量，内联后首屏不再为 5 个
 * morph 图标 + `i-refresh.svg` 发 6 个请求，也省掉启动期的 fetch + DOMParser；
 * 未命中的名字仍走原 fetch 分支，函数签名与失败降级完全不变。
 * 数据逐字节取自 `assets/morph/*.svg` 与 `assets/icons/i-refresh.svg`。
 */
const INLINE_MORPH_PATHS = {
  menu: "M4 5h16M4 12h16M4 19h16",
  close: "M18 6L6 18M6 6l12 12",
  "theme-system":
    "M4 3h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM8 21h8M12 17v4",
  "theme-light":
    "M12 8a4 4 0 1 0 0 8a4 4 0 1 0 0-8ZM12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41",
  "theme-dark": "M12 3a6 6 0 0 0 9 9a9 9 0 1 1-9-9Z",
};
/** r70：refresh 是所有按钮加载态的形变终态，启动即需要（多子路径按空格合并，与 loadIconPath 一致）。 */
const INLINE_ICON_PATHS = {
  refresh:
    "M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8 M21 3v5h-5 " +
    "M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16 M8 16H3v5",
};

/** 从 views/console/assets/morph 的运行时副本读取单路径 SVG，供 Morphicons 形变。 */
async function loadMorphPath(name) {
  // r70：首屏 5 个 morph 图标走内联常量，不再发请求。
  if (INLINE_MORPH_PATHS[name]) return INLINE_MORPH_PATHS[name];
  const response = await fetch(`${MORPH_BASE}/${name}.svg`, { cache: "force-cache" });
  if (!response.ok) throw new Error(`morph ${name} ${response.status}`);
  const text = await response.text();
  const doc = new DOMParser().parseFromString(text, "image/svg+xml");
  const d = doc.querySelector("path")?.getAttribute("d") || "";
  if (!d) throw new Error(`morph ${name} has no path`);
  return d;
}

/** 读取一个图标 SVG 的全部 path 数据（多子路径合并成一个 d）。 */
async function loadIconPath(name) {
  // r70：refresh 终态内联，启动预取不再发请求；其它图标仍按需 fetch。
  if (INLINE_ICON_PATHS[name]) return INLINE_ICON_PATHS[name];
  const response = await fetch(`./assets/icons/i-${name}.svg`, {
    cache: "force-cache",
  });
  if (!response.ok) throw new Error(`icon ${name} ${response.status}`);
  const text = await response.text();
  const doc = new DOMParser().parseFromString(text, "image/svg+xml");
  const d = svgToPathData(doc);
  if (!d) throw new Error(`icon ${name} has no path`);
  return d;
}

/**
 * C40/F-L17：按需加载单个按钮图标的 path。
 *
 * 以前 initMorphIcons 会在启动时 fetch 全部 27 个按钮图标（与 index.html 的
 * <link rel=preload> 重复）。现在只在按钮首次进入加载态、需要做形变动画时
 * 才加载当前按钮的图标 path，首屏不再为用不到的图标发请求；同名请求共享
 * 同一个 Promise，避免重复 fetch。
 */
function ensureButtonMorphPath(name) {
  if (!name) return Promise.resolve("");
  if (BUTTON_MORPH_PATHS[name] !== undefined) {
    return Promise.resolve(BUTTON_MORPH_PATHS[name]);
  }
  if (BUTTON_MORPH_PENDING.has(name)) return BUTTON_MORPH_PENDING.get(name);
  const task = loadIconPath(name)
    .then((d) => {
      BUTTON_MORPH_PATHS[name] = d;
      return d;
    })
    .catch(() => "")
    .finally(() => {
      BUTTON_MORPH_PENDING.delete(name);
    });
  BUTTON_MORPH_PENDING.set(name, task);
  return task;
}

/**
 * 按需加载按钮形变动画所需图标：refresh 必有（形变终态），names 是按钮
 * 当前图标名（形变起点）。加载失败不抛出，调用方回退到 CSS 静态图标。
 */
async function preloadButtonMorphPaths(names) {
  const wanted = ["refresh", ...(Array.isArray(names) ? names : [])];
  const unique = [...new Set(wanted.filter(Boolean))];
  await Promise.all(unique.map((name) => ensureButtonMorphPath(name)));
}

function createMorphIcon(hostId, pathId, d) {
  const host = $(hostId);
  if (!host) return null;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon morph-icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.id = pathId;
  path.setAttribute("d", d);
  svg.appendChild(path);
  host.replaceWith(svg);
  return path;
}

/**
 * C10：Morphicons 的路径加载与动态 import 延后到首帧绘制之后。
 * 加载完成前保留 HTML 中的 CSS 静态图标；initMorphIcons 成功后无视觉变化接管，
 * 失败仍回退静态图标，不阻塞首绘。
 */
function scheduleMorphIconsAfterFirstFrame() {
  const start = () => {
    void initMorphIcons();
  };
  if (typeof window.requestAnimationFrame !== "function") {
    window.setTimeout(start, 0);
    return;
  }
  window.requestAnimationFrame(() => {
    window.requestAnimationFrame(() => window.setTimeout(start, 0));
  });
}

/** 加载外部 morph 路径并恢复菜单/主题形变动效。 */
async function initMorphIcons() {
  // r62：线条风格为零动效设计，跳过 Morphicons 动态 import 与 morph SVG 请求，
  // 菜单/主题使用 CSS 静态图标；切回灵动时由 90-skin.js 再触发一次。
  if (document.documentElement.dataset.skin === "lines") return;
  if (morphIconsInitStarted) return;
  morphIconsInitStarted = true;
  try {
    const names = ["menu", "close", "theme-system", "theme-light", "theme-dark"];
    const values = await Promise.all(names.map((name) => loadMorphPath(name)));
    names.forEach((name, index) => {
      MORPH_PATHS[name] = values[index];
    });
    // C46/r39：拆分后本文件位于 ./js/ 下，动态 import 的相对路径必须按
    // document.baseURI 解析，才能指向 console 根目录的 vendor/。此前用
    // "./vendor/..." 会解析到 ./js/vendor/… 导致 404，Morphicons 整体失效、
    // 图标形变动画全部丢失。
    const morphiconsUrl = new URL("./vendor/morphicons/dom.js", document.baseURI).href;
    const { createMorph } = await import(morphiconsUrl);
    morphicons = { createMorph };
    // r39：形变终态（refresh）在启动时预取一次，避免首次点击按钮时因路径未就绪
    // 出现「图标先隐藏、形变晚到」的空白瞬间；其余按钮起点图标仍按需加载。
    await ensureButtonMorphPath("refresh");
    const menuPath = createMorphIcon("menu-icon", "menu-morph-path", MORPH_PATHS.menu);
    if (menuPath) {
      menuMorph = createMorph(menuPath, MORPH_PATHS.menu);
      menuMorph.set(MORPH_PATHS.menu);
    }
    const themePath = createMorphIcon(
      "theme-icon",
      "theme-morph-path",
      MORPH_PATHS[`theme-${state.themeMode}`] || MORPH_PATHS["theme-system"]
    );
    if (themePath) {
      themeMorph = createMorph(
        themePath,
        MORPH_PATHS[`theme-${state.themeMode}`] || MORPH_PATHS["theme-system"]
      );
      themeMorph.set(
        MORPH_PATHS[`theme-${state.themeMode}`] || MORPH_PATHS["theme-system"]
      );
    }
  } catch (error) {
    // 文件不可达或旧 WebView 不支持动画时，保留 CSS mask 静态图标。
    console.warn("[ActiveReply] Morphicons 外部路径加载失败", error);
  }
}

/** 将汉堡菜单图标在 menu/close 之间切换。 */
function setMenuMorph(open) {
  const next = open ? MORPH_PATHS.close : MORPH_PATHS.menu;
  if (menuMorph && next) {
    try {
      menuMorph.morphTo(next);
      return;
    } catch (error) {
      menuMorph = null;
    }
  }
  const morphPath = document.getElementById("menu-morph-path");
  if (morphPath && next) morphPath.setAttribute("d", next);
  const node = $("menu-icon");
  if (node) {
    node.classList.toggle("icon-menu", !open);
    node.classList.toggle("icon-close", open);
  }
}

/** 卡片锁成 100dvh 时，用内容位移补偿页面滚动，视觉上停在原位。 */
