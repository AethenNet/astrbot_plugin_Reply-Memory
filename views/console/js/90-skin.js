/* ActiveReply 控制台 · 界面风格（灵动 / 线条）表现层 */
"use strict";

/**
 * r62/r63：双界面风格切换与「线条」风格表现层辅助。
 *
 * - 灵动（默认）：现有 r61 / UI95 推挤抽屉架构，Morphicons 图标形变，完整动效。
 * - 线条：内联下划线页签、桌面常驻侧栏、移动底部 5 Tab 的零动效设计；样式层
 *   在 styles-lines.css，由 <html data-skin="lines"> 与 media 门控启用。
 *
 * r63：调色板按钮改为打开「界面风格」弹窗（选择 + 说明 + 保存）；线条桌面端
 * 汉堡按钮改为收起/展开常驻侧栏。
 *
 * 本脚本只读 DOM / 加 class / 监听事件，不读写业务 state、不拦截接口、不改文案；
 * 风格偏好保存在 localStorage（areply.skin；r71 起默认 lines）。
 */
(function () {
  const SKIN_KEY = "areply.skin";
  const SIDEBAR_KEY = "areply.sidebar";
  const SKIN_LABELS = { lingdong: "灵动", lines: "线条" };
  const VIEW_TITLES = {
    overview: "状态",
    rag: "记忆",
    blocks: "屏蔽",
    groups: "群组",
    settings: "设置",
    dev: "开发者",
  };

  const drawer = document.getElementById("drawer");
  const title = document.getElementById("ar-view-title");
  const skinButton = document.getElementById("skin-btn");
  const skinModal = document.getElementById("skin-modal");
  const skinSave = document.getElementById("skin-modal-save");
  const skinOptions = Array.from(
    document.querySelectorAll(".skin-option[data-skin-choice]")
  );
  const desktop = window.matchMedia("(min-width: 900px)");
  const panelRadiusButtons = Array.from(
    document.querySelectorAll("#save-group, #reset-group, #save-global, #reset-global")
  );
  let morphRequested = false;
  let pendingSkin = null;
  let skinSwitching = false;
  /* r70：切换风格的异步序号，避免「等线条 CSS」期间用户又切走时被旧回调覆盖。 */
  let skinApplySeq = 0;

  /* ------------------------------------------------------------------ */
  /* r70：线条样式层按需加载                                             */
  /*                                                                    */
  /* index.html 的 <head> 内联脚本只在 boot 为 lines 时同步创建         */
  /* <link id="skin-lines-css">；灵动首开不再下载这份设计层。这里负责   */
  /* 「打开风格弹窗时预取」与「切换时确保加载完成」。                   */
  /* ------------------------------------------------------------------ */
  const LINES_CSS_META = 'meta[name="areply-lines-css"]';
  const LINES_CSS_FALLBACK = "./styles-lines.css";
  const linesCssWaits = new WeakMap();

  function linesCssHref() {
    const meta = document.querySelector(LINES_CSS_META);
    const href = meta ? String(meta.getAttribute("content") || "").trim() : "";
    return href || LINES_CSS_FALLBACK;
  }

  /** 等待 link 触发 load/error；缓存到 WeakMap，重复调用共享同一个 Promise。 */
  function waitLinesCss(link) {
    let promise = linesCssWaits.get(link);
    if (promise) return promise;
    promise = new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        resolve(link);
      };
      link.addEventListener("load", done, { once: true });
      link.addEventListener("error", done, { once: true });
      if (link.sheet) {
        done();
        return;
      }
      // r70：极端情况下 load/error 事件丢失也不无限等待（按无样式继续，不卡死）。
      window.setTimeout(done, 3000);
    });
    linesCssWaits.set(link, promise);
    return promise;
  }

  /**
   * r70：确保线条样式层已存在并尽量加载完成。
   * prefetch=true 时新建的 link 用 media="not all"（会下载、不参与渲染），
   * 供「打开风格弹窗」时预取；切换时由 applySkinTarget 把 media 改回 "all"。
   */
  function ensureLinesCss(options) {
    const opts = options || {};
    let link = document.getElementById("skin-lines-css");
    if (!link) {
      link = document.createElement("link");
      link.id = "skin-lines-css";
      link.rel = "stylesheet";
      link.href = linesCssHref();
      if (opts.prefetch) link.media = "not all";
      document.head.appendChild(link);
    }
    return waitLinesCss(link);
  }

  /** 当前风格：r71 起默认线条，只有显式保存/指定 lingdong 才用灵动。 */
  function currentSkin() {
    return document.documentElement.dataset.skin === "lingdong" ? "lingdong" : "lines";
  }

  function isLines() {
    return currentSkin() === "lines";
  }

  function activeViewName() {
    const active = document.querySelector(".view.active");
    return active ? active.id.replace(/^view-/, "") : "overview";
  }

  /** 「线条」风格顶栏当前页标题（装饰性，仅桌面显示）。 */
  function syncTitle() {
    if (title) title.textContent = VIEW_TITLES[activeViewName()] || "";
  }

  /** 同步导航 aria-current；灵动风格不写这项补充属性。 */
  function syncCurrent(name) {
    document.querySelectorAll(".nav-item[data-view]").forEach((node) => {
      if (isLines() && node.dataset.view === name) {
        node.setAttribute("aria-current", "page");
      } else {
        node.removeAttribute("aria-current");
      }
    });
    document.querySelectorAll(".bt-tab[data-target]").forEach((node) => {
      const on = isLines() && node.dataset.target === name;
      node.classList.toggle("active", on);
      if (on) node.setAttribute("aria-current", "page");
      else node.removeAttribute("aria-current");
    });
  }

  /**
   * 「线条」桌面端 #drawer 是常驻侧栏，不能被 inert/aria-hidden 隐藏；
   * 移动端收起时仍保持 aria-hidden=true。只在值确实不同时写入，避免观察器自触发。
   */
  function syncDrawerA11y() {
    if (!drawer || !isLines()) return;
    if (desktop.matches) {
      if (drawer.hasAttribute("inert")) drawer.removeAttribute("inert");
      if (drawer.getAttribute("aria-hidden") !== "false") {
        drawer.setAttribute("aria-hidden", "false");
      }
    } else if (
      !drawer.classList.contains("open") &&
      drawer.getAttribute("aria-hidden") !== "true"
    ) {
      drawer.setAttribute("aria-hidden", "true");
    }
  }

  /** 线条风格把保存/重置圆形图标按钮压成 2px 直角（仅表现，走内联样式）。 */
  function applyPanelRadii() {
    panelRadiusButtons.forEach((button) => {
      button.style.borderRadius = isLines() ? "2px" : "";
    });
  }

  /* ------------------------------------------------------------------ */
  /* 插件侧界面偏好：AstrBot iframe 不保证 localStorage 可用，            */
  /* 保存时同步写入插件数据目录，刷新/换浏览器后仍能恢复。                */
  /* ------------------------------------------------------------------ */
  function applyServerPrefs(prefs) {
    if (!prefs || typeof prefs !== "object") return;
    if (prefs.skin === "lines" || prefs.skin === "lingdong") {
      if (prefs.skin !== currentSkin()) {
        setSkin(prefs.skin, { persist: false, notify: false });
      }
    }
    if (prefs.sidebar === "collapsed" || prefs.sidebar === "expanded") {
      setSidebarCollapsed(prefs.sidebar === "collapsed", false);
    }
    if (prefs.theme === "system" || prefs.theme === "light" || prefs.theme === "dark") {
      if (typeof applyThemeMode === "function" && typeof state !== "undefined") {
        applyThemeMode(prefs.theme, false);
      }
    }
  }

  async function loadServerPrefs() {
    if (typeof callApi !== "function" || typeof bridge === "undefined" || !bridge) {
      return;
    }
    // C9：skin-boot 已在首绘前注入合法服务端偏好时跳过冗余 GET；
    // boot 为空/非法（旧后端或读取失败）时仍回退请求，保留本地/服务端回退。
    const bootPrefs = window.__AREPLY_UI_PREFS__;
    if (
      bootPrefs &&
      typeof bootPrefs === "object" &&
      (bootPrefs.skin === "lines" || bootPrefs.skin === "lingdong") &&
      (bootPrefs.sidebar === undefined ||
        bootPrefs.sidebar === "collapsed" ||
        bootPrefs.sidebar === "expanded") &&
      (bootPrefs.theme === undefined ||
        bootPrefs.theme === "system" ||
        bootPrefs.theme === "light" ||
        bootPrefs.theme === "dark")
    ) {
      return;
    }
    try {
      const prefs = await callApi("GET", "ui/prefs");
      applyServerPrefs(prefs);
    } catch (error) {
      // 旧版后端没有该接口时保持本地偏好，不打断控制台。
      console.warn("[ActiveReply] 读取界面偏好失败", error);
    }
  }

  /** 当前主题模式（规范值）；保存服务端偏好时一并提交。 */
  function currentThemeMode() {
    const mode = document.documentElement.dataset.themeMode;
    if (mode === "system" || mode === "light" || mode === "dark") return mode;
    if (
      typeof state !== "undefined" &&
      (state.themeMode === "system" ||
        state.themeMode === "light" ||
        state.themeMode === "dark")
    ) {
      return state.themeMode;
    }
    return "system";
  }

  async function saveServerPrefs() {
    if (typeof callApi !== "function" || typeof bridge === "undefined" || !bridge) {
      return false;
    }
    try {
      await callApi("POST", "ui/prefs/save", {
        skin: currentSkin(),
        sidebar: sidebarCollapsed() ? "collapsed" : "expanded",
        theme: currentThemeMode(),
      });
      return true;
    } catch (error) {
      console.warn("[ActiveReply] 保存界面偏好失败", error);
      return false;
    }
  }

  /** 刷新调色板按钮的提示与无障碍文案。 */
  function syncSkinButton() {
    if (!skinButton) return;
    const label = SKIN_LABELS[currentSkin()];
    skinButton.title = `界面风格设置：${label}`;
    skinButton.setAttribute("aria-label", `打开界面风格设置，当前${label}`);
    skinButton.dataset.skin = currentSkin();
  }

  /* ------------------------------------------------------------------ */
  /* 桌面侧栏：汉堡按钮 = 收起 / 展开常驻侧栏                             */
  /* ------------------------------------------------------------------ */
  function sidebarCollapsed() {
    return document.documentElement.dataset.sidebar === "collapsed";
  }

  function isDrawerOpenNow() {
    return typeof uiState !== "undefined" && Boolean(uiState.overlays.drawer);
  }

  /** 侧栏状态只影响大屏线条；移动端仍是覆盖抽屉，文案交由基础绑定维护。 */
  function syncMenuA11y() {
    const menu = document.getElementById("menu-btn");
    if (!menu) return;
    if (isLines() && desktop.matches) {
      const collapsed = sidebarCollapsed();
      const label = collapsed ? "展开侧边栏" : "收起侧边栏";
      menu.title = label;
      menu.setAttribute("aria-label", label);
      menu.setAttribute("aria-expanded", String(!collapsed));
      return;
    }
    const open = isDrawerOpenNow();
    menu.title = "";
    menu.setAttribute("aria-label", open ? "关闭菜单" : "打开菜单");
    menu.setAttribute("aria-expanded", String(open));
  }

  function setSidebarCollapsed(collapsed, persist = true) {
    document.documentElement.dataset.sidebar = collapsed
      ? "collapsed"
      : "expanded";
    if (persist) {
      try {
        localStorage.setItem(SIDEBAR_KEY, collapsed ? "collapsed" : "expanded");
      } catch (error) {
        console.warn("[ActiveReply] 保存侧栏偏好失败", error);
      }
    }
    syncMenuA11y();
    if (!collapsed) syncDrawerA11y();
    if (persist) void saveServerPrefs();
  }

  /** 线条桌面端汉堡按钮入口：收起 / 展开侧栏。 */
  function toggleSidebar() {
    if (!isLines() || !desktop.matches) return;
    setSidebarCollapsed(!sidebarCollapsed());
  }

  /* ------------------------------------------------------------------ */
  /* 界面风格弹窗                                                        */
  /* ------------------------------------------------------------------ */
  function findSkinOption(choice) {
    return skinOptions.find((node) => node.dataset.skinChoice === choice) || null;
  }

  function syncSkinModal() {
    const saved = currentSkin();
    const target = pendingSkin || saved;
    skinOptions.forEach((node) => {
      const selected = node.dataset.skinChoice === target;
      node.classList.toggle("is-selected", selected);
      node.setAttribute("aria-checked", String(selected));
      node.tabIndex = selected ? 0 : -1;
      const state = node.querySelector(".skin-option-state");
      if (state) state.hidden = node.dataset.skinChoice !== saved;
    });
    if (skinSave) {
      skinSave.disabled = target === saved;
      if (skinSwitching) {
        skinSave.disabled = true;
        skinSave.setAttribute("aria-busy", "true");
      } else {
        skinSave.removeAttribute("aria-busy");
      }
    }
  }

  function focusSkinChoice(choice) {
    const target = findSkinOption(choice);
    if (!target) return;
    try {
      target.focus({ preventScroll: true });
    } catch (error) {
      target.focus();
    }
  }

  function chooseSkin(choice, moveFocus = false) {
    if (skinSwitching) return;
    if (choice !== "lingdong" && choice !== "lines") return;
    pendingSkin = choice;
    syncSkinModal();
    if (moveFocus) focusSkinChoice(choice);
  }

  function openSkinModal(opener) {
    if (!skinModal) return;
    pendingSkin = currentSkin();
    syncSkinModal();
    // r70：打开弹窗即预取线条样式层；点保存时通常已就绪，切换无需等待。
    void ensureLinesCss({ prefetch: true });
    openDialog(skinModal, opener || skinButton || document.activeElement);
    window.requestAnimationFrame(() => {
      focusSkinChoice(pendingSkin || currentSkin());
    });
  }

  function closeSkinModal() {
    if (!skinModal || !skinModal.classList.contains("open")) return;
    closeDialog(skinModal);
    pendingSkin = null;
    syncSkinModal();
  }

  async function saveSkinModal() {
    if (skinSwitching) return;
    const saved = currentSkin();
    const target = pendingSkin || saved;
    if (target === saved) {
      closeSkinModal();
      return;
    }
    skinSwitching = true;
    if (skinSave) {
      skinSave.disabled = true;
      skinSave.setAttribute("aria-busy", "true");
    }
    try {
      // r70：等真实切换完成后再持久化，避免把旧风格写回服务端。
      const applied = await switchSkin(target, { notify: false });
      if (applied !== target) {
        // 样式加载等待期间若被再次切换，保留当前风格，不关闭弹窗、不持久化。
        if (typeof toast === "function") {
          toast("界面风格切换失败：样式加载失败，已保留当前风格", true);
        }
        return;
      }
      closeSkinModal();
      // 切换风格时若抽屉被收起，焦点回到仍可见的菜单按钮。
      if (skinButton && skinButton.offsetParent === null) {
        document.getElementById("menu-btn")?.focus({ preventScroll: true });
      }
      const persisted = await saveServerPrefs();
      if (typeof toast === "function") {
        if (persisted) {
          toast(`已保存界面风格：${SKIN_LABELS[target]}`);
        } else {
          toast(`已切换为${SKIN_LABELS[target]}，但未能保存到插件`, true);
        }
      }
    } finally {
      skinSwitching = false;
      if (skinSave) {
        skinSave.removeAttribute("aria-busy");
        const savedNow = currentSkin();
        const targetNow = pendingSkin || savedNow;
        skinSave.disabled = targetNow === savedNow;
      }
    }
  }

  /* ------------------------------------------------------------------ */
  /* 线条表现层观察器 / 转发事件                                          */
  /* ------------------------------------------------------------------ */
  function onViewMutated() {
    if (!isLines()) return;
    syncTitle();
    syncCurrent(activeViewName());
  }

  /** 绑定只与「线条」相关的观察器与转发事件（只绑定一次，回调内按当前风格判断）。 */
  function installDesignHooks() {
    if (drawer) {
      new MutationObserver(() => syncDrawerA11y()).observe(drawer, {
        attributes: true,
        attributeFilter: ["aria-hidden", "inert", "class"],
      });
    }
    if (desktop.addEventListener) {
      desktop.addEventListener("change", () => {
        syncDrawerA11y();
        syncMenuA11y();
      });
    } else if (desktop.addListener) {
      desktop.addListener(() => {
        syncDrawerA11y();
        syncMenuA11y();
      });
    }
    window.addEventListener(
      "resize",
      () =>
        requestAnimationFrame(() => {
          syncDrawerA11y();
          syncMenuA11y();
        }),
      { passive: true }
    );
    const views = document.querySelectorAll(".view");
    if (views.length) {
      // C10：多个视图共用同一个观察器；切页批量切换 class 时只触发一次同步。
      const viewObserver = new MutationObserver(onViewMutated);
      views.forEach((view) => {
        viewObserver.observe(view, {
          attributes: true,
          attributeFilter: ["class"],
        });
      });
    }
    // 移动端底部 Tab：转发到抽屉里同视图的 .nav-item（复用既有 switchView 绑定）。
    document.querySelectorAll(".bt-tab[data-target]").forEach((button) => {
      button.addEventListener("click", () => {
        const target = button.dataset.target;
        const proxy = document.querySelector(
          `#drawer .nav-item[data-view="${target}"]`
        );
        if (proxy) proxy.click();
        else if (typeof switchView === "function") switchView(target);
      });
    });
    const closeButton = document.getElementById("drawer-close");
    if (closeButton) {
      closeButton.addEventListener("click", () => {
        if (typeof closeDrawer === "function") closeDrawer();
      });
    }
  }

  /** 应用当前风格需要的表现层补丁（切换与启动共用）。 */
  function applySkinHooks() {
    const lines = isLines();
    if (lines) {
      syncTitle();
      syncCurrent(activeViewName());
      syncDrawerA11y();
    } else {
      syncCurrent(activeViewName());
    }
    applyPanelRadii();
    syncSkinButton();
    syncMenuA11y();
  }

  /** 灵动风格需要 Morphicons；线条加载时被跳过，切回时补一次初始化。 */
  function ensureMorphIcons() {
    if (morphRequested) return;
    morphRequested = true;
    if (typeof initMorphIcons !== "function") return;
    Promise.resolve(initMorphIcons())
      .then(() => {
        if (typeof applyThemeMode === "function" && typeof state !== "undefined") {
          applyThemeMode(state.themeMode);
        }
        if (typeof setMenuMorph === "function" && typeof uiState !== "undefined") {
          setMenuMorph(Boolean(uiState.overlays.drawer));
        }
      })
      .catch(() => {});
  }

  /** 恢复灵动风格的抽屉关闭态（线条桌面侧栏解除过 inert/aria-hidden）。 */
  function restoreClosedDrawer() {
    if (!drawer) return;
    if (isDrawerOpenNow()) return;
    drawer.classList.remove("open");
    drawer.setAttribute("aria-hidden", "true");
    if (typeof setDialogInert === "function") setDialogInert(drawer, true);
  }

  /**
   * 切换界面风格（供弹窗保存与外部调用）。
   *
   * r70：线条样式层改为按需加载后，切换可能先等样式表就绪；setSkin 仍同步
   * 返回目标风格（保持既有调用方与 window.AreplySkin 的签名），实际应用走
   * switchSkin。
   *
   * @param {"lingdong"|"lines"} next
   * @param {{persist?: boolean, notify?: boolean, force?: boolean}} options
   * @returns {"lingdong"|"lines"} 实际生效的风格
   */
  function setSkin(next, options) {
    const opts = options || {};
    const target = next === "lingdong" ? "lingdong" : "lines";
    if (target === currentSkin() && !opts.force) {
      syncSkinButton();
      return target;
    }
    void switchSkin(target, opts);
    return target;
  }

  /** r70：真正应用风格；目标皮肤样式未就绪时先等它，避免半成品闪一帧。 */
  async function switchSkin(target, options) {
    const opts = options || {};
    // 4-CSS 按需加载模型（按需加载 styles-lines，media 门控）。
    // 收起打开中的抽屉，避免两套布局的覆盖层状态混用。
    if (isDrawerOpenNow()) {
      try {
        closeDrawer();
      } catch (error) {
        console.warn("[ActiveReply] 切换风格时关闭抽屉失败", error);
      }
    }
    const seq = ++skinApplySeq;
    if (target === "lines") {
      const linesLink = document.getElementById("skin-lines-css");
      if (!linesLink || !linesLink.sheet) await ensureLinesCss();
      // 等待期间风格又被切换：放弃这次旧的应用。
      if (seq !== skinApplySeq) return target;
    }
    applySkinTarget(target, opts);
    return target;
  }

  /** r70：把目标风格的 DOM/样式/持久化改动落到页面（同步，不涉及加载）。 */
  function applySkinTarget(target, opts) {
    if (target !== "lingdong" && typeof closeFoldPopover === "function") {
      closeFoldPopover(true);
    }
    document.documentElement.dataset.skin = target;
    // C6：皮肤切换会改变顶栏/页签布局与 class，失效灵动页签缓存。
    if (typeof invalidateTabsAtTopCache === "function") {
      invalidateTabsAtTopCache();
    }
    if (!document.documentElement.dataset.sidebar) {
      document.documentElement.dataset.sidebar = "expanded";
    }
    const linesLink = document.getElementById("skin-lines-css");
    if (linesLink) linesLink.media = target === "lines" ? "all" : "not all";
    if (opts.persist !== false) {
      try {
        localStorage.setItem(SKIN_KEY, target);
      } catch (error) {
        console.warn("[ActiveReply] 保存界面风格失败", error);
      }
    }
    if (target === "lines") {
      // 灵动桌面端可能把页签搬进顶栏，切到线条前先还原。
      if (typeof restoreAllTabsHeads === "function") restoreAllTabsHeads();
      document.body.classList.remove("tabs-at-top");
      document.body.style.removeProperty("--tabs-fade-h");
      applySkinHooks();
    } else {
      restoreClosedDrawer();
      applySkinHooks();
      if (typeof applyTabsAtTop === "function") requestAnimationFrame(applyTabsAtTop);
      ensureMorphIcons();
    }
    if (typeof invalidateRangeMeasurements === "function") {
      invalidateRangeMeasurements();
    }
    if (opts.notify !== false && typeof toast === "function") {
      toast(`界面风格：${SKIN_LABELS[target]}`);
    }
    return target;
  }

  /* ------------------------------------------------------------------ */
  /* 事件绑定与启动                                                      */
  /* ------------------------------------------------------------------ */
  function bindSkinEvents() {
    if (skinButton) {
      skinButton.addEventListener("click", () => openSkinModal(skinButton));
    }
    if (skinModal) {
      skinModal.addEventListener("click", (event) => {
        if (event.target === skinModal) closeSkinModal();
      });
      document
        .getElementById("skin-modal-close")
        ?.addEventListener("click", closeSkinModal);
      document
        .getElementById("skin-modal-cancel")
        ?.addEventListener("click", closeSkinModal);
      skinSave?.addEventListener("click", saveSkinModal);
    }
    skinOptions.forEach((node, index) => {
      node.addEventListener("click", () => chooseSkin(node.dataset.skinChoice));
      node.addEventListener("keydown", (event) => {
        const keys = ["ArrowDown", "ArrowRight", "ArrowUp", "ArrowLeft", "Home", "End"];
        if (!keys.includes(event.key)) return;
        event.preventDefault();
        let nextIndex = index;
        if (event.key === "ArrowDown" || event.key === "ArrowRight") {
          nextIndex = (index + 1) % skinOptions.length;
        } else if (event.key === "ArrowUp" || event.key === "ArrowLeft") {
          nextIndex = (index - 1 + skinOptions.length) % skinOptions.length;
        } else if (event.key === "Home") {
          nextIndex = 0;
        } else if (event.key === "End") {
          nextIndex = skinOptions.length - 1;
        }
        chooseSkin(skinOptions[nextIndex].dataset.skinChoice, true);
      });
    });
  }

  function exposeApi() {
    window.AreplySkin = {
      current: currentSkin,
      set: setSkin,
      labels: SKIN_LABELS,
      key: SKIN_KEY,
      openModal: openSkinModal,
      closeModal: closeSkinModal,
      toggleSidebar,
      isSidebarCollapsed: sidebarCollapsed,
      savePrefs: saveServerPrefs,
    };
  }

  bindSkinEvents();
  installDesignHooks();
  if (!document.documentElement.dataset.sidebar) {
    document.documentElement.dataset.sidebar = "expanded";
  }
  syncSkinModal();
  applySkinHooks();
  exposeApi();
  void loadServerPrefs();
})();
