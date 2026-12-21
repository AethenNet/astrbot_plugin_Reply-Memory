/* ActiveReply 控制台 · 折叠卡展开表现层（按 astrbot-plugin-ui-template collapse.js 适配） */
"use strict";

/**
 * 折叠卡展开为模板 `.collapse-popover` 悬浮浮层（灵动 / 线条共用）：
 * - 卡片头只负责定位，fold-body 移到唯一的 #collapse-popover 内；
 * - 内置 .collapse-scroll 滚动包裹、上下淡入淡出遮罩与自定义细滚动条；
 * - 不顶开下方内容；点击外部 / Esc / 滚动关闭，嵌套折叠卡原地展开。
 * - 灵动保留 190ms 关闭与 200ms 切换延迟（动效由 CSS 播放）；线条下关闭/切换
 *   立即完成，外观由 `html[data-skin="lines"]` 静态线条样式负责。
 *
 * 与模板的差异：浮层宿主按打开卡片选择——优先 card.closest("#group-form") 或
 * card.closest("#global-form")，让两处表单委托查询与条件刷新仍能找到正在编辑
 * 的字段；不在任一表单内时退回 body，避免挂到隐藏视图祖先下被 display:none 吞掉。
 */
(function () {
  const SKIN = "lingdong";
  const POPOVER_ID = "collapse-popover";
  const OPEN_CLASS = "is-open";
  const ABOVE_CLASS = "is-above";
  const ACTIVE_CLASS = "is-popover-open";

  let popover = null;
  let active = null;
  let closing = null;
  let closeTimer = 0;
  let switchTimer = 0;
  let scrollbar = null;
  let scrollbarThumb = null;
  let scrollWrap = null;
  const scrollbarHideTimer = { id: 0 };
  let scrollFadeTimer = 0;
  let popoverHeight = 0;
  const popMetrics = createFloatingMetrics();
  let scrollSizeObserver = null;
  const scrollScheduler = createRafBatcher(() => updateScrollFade());

  function isLingdong() {
    return document.documentElement.dataset.skin === SKIN;
  }

  /**
   * 灵动浮层共用工具：折叠浮层（本文件）与记忆详情浮层（95-mem-popover.js）
   * 共用滚动条与定位计算。两处外观参数与时序不同，由调用方通过 options
   * 显式传入，保证各自像素与既有行为不变。
   */
  function createFloatingScrollbar() {
    const bar = document.createElement("div");
    bar.className = "collapse-scrollbar";
    bar.setAttribute("aria-hidden", "true");
    const thumb = document.createElement("span");
    thumb.className = "collapse-scrollbar-thumb";
    bar.appendChild(thumb);
    document.body.appendChild(bar);
    return { bar, thumb };
  }

  /**
   * C7：滚动条同步缓存。滚动过程中只有 scrollTop 每帧变化；弹层几何与
   * scrollHeight/clientHeight 缓存在这里，打开、重新定位或尺寸变化时才失效
   * 重读，避免每个 scroll 事件反复触发布局读取。
   */
  function createFloatingMetrics() {
    return {
      valid: false,
      cacheable: typeof ResizeObserver === "function",
      scrollHeight: 0,
      clientHeight: 0,
      hostTop: 0,
      hostLeft: 0,
      hostWidth: 0,
      hostHeight: 0,
      viewportWidth: 0,
    };
  }

  function invalidateFloatingMetrics(metrics) {
    if (metrics) metrics.valid = false;
  }

  function readFloatingMetrics(opts, metrics) {
    const scrollEl = opts.scrollEl;
    metrics.scrollHeight = scrollEl.scrollHeight;
    metrics.clientHeight = scrollEl.clientHeight;
    metrics.hostTop = parseFloat(opts.host.style.top) || 0;
    metrics.hostLeft = parseFloat(opts.host.style.left) || 0;
    metrics.hostWidth = parseFloat(opts.host.style.width) || opts.host.offsetWidth;
    metrics.hostHeight = opts.hostHeight || opts.host.offsetHeight;
    metrics.viewportWidth = window.innerWidth;
    metrics.valid = true;
    return metrics;
  }

  /** C7：内容/弹层尺寸变化时让调用方失效缓存并补一次同步。 */
  function observeFloatingScrollSize(scrollEl, host, onChange) {
    if (typeof ResizeObserver !== "function") return null;
    const observer = new ResizeObserver(() => onChange());
    observer.observe(scrollEl);
    if (host) observer.observe(host);
    if (scrollEl.firstElementChild) observer.observe(scrollEl.firstElementChild);
    return observer;
  }

  function syncFloatingScrollbar(opts) {
    if (!opts.host || !opts.scrollEl) return;
    const scrollEl = opts.scrollEl;
    let metrics = opts.metrics;
    if (!metrics) {
      metrics = createFloatingMetrics();
      metrics.cacheable = false;
    }
    let view = metrics;
    if (!metrics.valid || metrics.cacheable === false || opts.refresh === true) {
      view = readFloatingMetrics(opts, metrics);
    }
    const scrollHeight = view.scrollHeight;
    const clientHeight = view.clientHeight;
    const max = scrollHeight - clientHeight;
    const top = scrollEl.scrollTop || 0;
    scrollEl.classList.toggle("can-scroll-up", top > 2);
    scrollEl.classList.toggle("can-scroll-down", max > 2 && top < max - 2);
    if (!opts.active || max <= 2) {
      if (opts.clearTimerWhenHidden) clearTimeout(opts.timer.id);
      if (opts.hideBar) opts.hideBar();
      return;
    }
    const refs = opts.ensureBar();
    const bar = refs.bar;
    const thumb = refs.thumb;
    const hostTop = view.hostTop;
    const hostLeft = view.hostLeft;
    const hostWidth = view.hostWidth;
    const hostHeight = view.hostHeight;
    const trackTop = hostTop + 12;
    const trackHeight = Math.max(0, hostHeight - 24);
    const right = view.viewportWidth - (hostLeft + hostWidth) + 4;
    bar.style.top = (opts.roundEdges ? Math.round(trackTop) : trackTop) + "px";
    bar.style.height = trackHeight + "px";
    bar.style.right = (opts.roundEdges ? Math.round(right) : right) + "px";
    bar.classList.add("is-visible");
    clearTimeout(opts.timer.id);
    opts.timer.id = window.setTimeout(() => {
      if (opts.hideBar) opts.hideBar();
    }, 700);
    const thumbHeight = Math.max(
      30,
      Math.round(trackHeight * (clientHeight / scrollHeight))
    );
    const range = Math.max(1, max);
    const offset = Math.round((trackHeight - thumbHeight) * (top / range));
    thumb.style.height = thumbHeight + "px";
    thumb.style.transform = "translateY(" + offset + "px)";
  }

  function placeFloatingPopover(host, anchor, opts) {
    const rect = anchor.getBoundingClientRect();
    const docEl = document.documentElement;
    const viewportW = opts.viewportFallback
      ? window.innerWidth || docEl.clientWidth
      : window.innerWidth;
    const viewportH = opts.viewportFallback
      ? window.innerHeight || docEl.clientHeight
      : window.innerHeight;
    const gap = 8;
    const edge = 10;
    const width = Math.min(rect.width, viewportW - edge * 2);
    const maxLeft = Math.max(edge, viewportW - width - edge);
    const left = Math.min(Math.max(rect.left, edge), maxLeft);
    host.style.width = width + "px";
    host.style.left = left + "px";
    if (opts.revealHost) {
      host.style.visibility = "visible";
      host.style.pointerEvents = "auto";
    }
    host.classList.remove(ABOVE_CLASS);
    let scrollEl = opts.scrollEl;
    if (!scrollEl && opts.ensureScrollEl) scrollEl = opts.ensureScrollEl();
    const hostStyles = window.getComputedStyle(host);
    const hostChrome =
      (parseFloat(hostStyles.borderTopWidth) || 0) +
      (parseFloat(hostStyles.borderBottomWidth) || 0) +
      (parseFloat(hostStyles.paddingTop) || 0) +
      (parseFloat(hostStyles.paddingBottom) || 0);
    // 上限约束整张卡片（含边框/内边距）：折叠 50vh、记忆 70vh，且不超过上下可用空间。
    const cap = Math.max(120, viewportH * opts.maxHeightRatio - hostChrome);
    let initialMax = cap;
    if (opts.capInitialByViewport) {
      initialMax = Math.min(cap, viewportH - edge * 2 - hostChrome);
    } else if (opts.roundMaxHeight) {
      initialMax = Math.round(cap);
    }
    scrollEl.style.maxHeight = initialMax + "px";
    const below = viewportH - rect.bottom - gap - edge;
    const above = rect.top - gap - edge;
    const rawDesired = scrollEl.scrollHeight + 16;
    const desired = opts.capDesired ? Math.min(rawDesired, cap) : rawDesired;
    const placeAbove = desired > below && above > below;
    if (opts.toggleAboveBeforeHeight) {
      host.classList.toggle(ABOVE_CLASS, placeAbove);
    }
    const available = placeAbove ? above : below;
    const room = Math.max(120, available);
    const finalMax = opts.roundMaxHeight
      ? Math.round(Math.min(cap, room - opts.maxHeightPad - hostChrome))
      : Math.min(cap, room - hostChrome);
    scrollEl.style.maxHeight = finalMax + "px";
    const height = host.offsetHeight;
    if (!opts.toggleAboveBeforeHeight) {
      host.classList.toggle(ABOVE_CLASS, placeAbove);
    }
    if (opts.onHeight) opts.onHeight(height);
    let top = placeAbove ? rect.top - gap - height : rect.bottom + gap;
    top = Math.max(edge, Math.min(top, viewportH - height - edge));
    host.style.top = (opts.roundTop ? Math.round(top) : top) + "px";
    if (opts.openHost) host.classList.add(OPEN_CLASS);
    return height;
  }

  /** 浮层挂到打开卡片所在的可见表单；都不在表单内时退回 body。 */
  function resolvePopoverHost(card) {
    if (card && typeof card.closest === "function") {
      const groupForm = card.closest("#group-form");
      if (groupForm) return groupForm;
      const globalForm = card.closest("#global-form");
      if (globalForm) return globalForm;
    }
    return document.body;
  }

  function ensurePopover(card) {
    const host = resolvePopoverHost(card);
    if (!popover || !popover.isConnected) {
      popover = document.getElementById(POPOVER_ID);
    }
    if (!popover) {
      popover = document.createElement("div");
      popover.id = POPOVER_ID;
      popover.className = "collapse-popover";
      popover.setAttribute("role", "dialog");
      popover.setAttribute("aria-modal", "false");
    }
    // 同一节点在灵动/线条间复用；切换打开卡片所属表单时移到目标宿主，
    // 不新增第二个 #collapse-popover。
    if (popover.parentNode !== host) host.appendChild(popover);
    return popover;
  }

  function ensureScrollWrap(host) {
    let wrap = host.querySelector(":scope > .collapse-scroll");
    if (!wrap) {
      wrap = document.createElement("div");
      wrap.className = "collapse-scroll";
      wrap.addEventListener("scroll", scheduleScrollFade, { passive: true });
      host.appendChild(wrap);
    }
    return wrap;
  }

  function restoreBody(state) {
    if (!state || !state.body) return;
    if (state.placeholder && state.placeholder.parentNode) {
      state.placeholder.parentNode.insertBefore(state.body, state.placeholder);
      state.placeholder.remove();
    } else if (state.body.parentNode === scrollWrap) {
      state.body.remove();
    }
  }

  function clearOpenState(state) {
    if (!state) return;
    if (state.summary) {
      state.summary.setAttribute("aria-expanded", "false");
      state.card.classList.remove(ACTIVE_CLASS);
    }
  }

  function finishClosing(state) {
    if (!state) return;
    clearTimeout(scrollFadeTimer);
    scrollFadeTimer = 0;
    clearTimeout(scrollbarHideTimer.id);
    if (scrollbar) scrollbar.classList.remove("is-visible");
    clearTimeout(closeTimer);
    closeTimer = 0;
    const focusInside = state.body && state.body.contains(document.activeElement);
    restoreBody(state);
    if (focusInside && state.summary && state.summary.isConnected) {
      try {
        state.summary.focus({ preventScroll: true });
      } catch (error) {
        state.summary.focus();
      }
    }
    if (closing === state) closing = null;
    if (!active && popover) {
      scrollScheduler.cancel();
      if (scrollSizeObserver) {
        scrollSizeObserver.disconnect();
        scrollSizeObserver = null;
      }
      invalidateFloatingMetrics(popMetrics);
      popover.style.visibility = "hidden";
      popover.style.pointerEvents = "none";
      popover.innerHTML = "";
      scrollWrap = null;
      popoverHeight = 0;
    }
  }

  function close(immediate) {
    if (immediate) {
      clearTimeout(switchTimer);
      switchTimer = 0;
    }
    if (closing && immediate) finishClosing(closing);
    if (!active) return;
    const state = active;
    active = null;
    clearOpenState(state);
    closing = state;
    clearTimeout(scrollFadeTimer);
    scrollFadeTimer = 0;
    if (!popover) return;
    popover.classList.remove(OPEN_CLASS, ABOVE_CLASS, "can-scroll-up", "can-scroll-down");
    clearTimeout(scrollbarHideTimer.id);
    scrollScheduler.cancel();
    if (scrollbar) scrollbar.classList.remove("is-visible");
    if (immediate || !state.body || !isLingdong()) {
      finishClosing(state);
    } else {
      clearTimeout(closeTimer);
      closeTimer = window.setTimeout(() => finishClosing(state), 190);
    }
  }

  function positionPopover(card) {
    const host = ensurePopover(card);
    placeFloatingPopover(host, card, {
      scrollEl: scrollWrap,
      ensureScrollEl: () => scrollWrap || ensureScrollWrap(host),
      viewportFallback: true,
      maxHeightRatio: 0.5,
      capInitialByViewport: true,
      roundMaxHeight: false,
      capDesired: true,
      maxHeightPad: 0,
      roundTop: false,
      toggleAboveBeforeHeight: true,
      revealHost: true,
      openHost: true,
      onHeight: (height) => {
        popoverHeight = height;
      },
    });
    invalidateFloatingMetrics(popMetrics);
  }

  function ensureScrollbar() {
    if (scrollbar && scrollbar.isConnected) return scrollbar;
    const created = createFloatingScrollbar();
    scrollbar = created.bar;
    scrollbarThumb = created.thumb;
    return scrollbar;
  }

  function scheduleScrollFade() {
    scrollScheduler.schedule();
  }

  function updateScrollFade(refresh) {
    if (!popover || !scrollWrap) return;
    syncFloatingScrollbar({
      host: popover,
      scrollEl: scrollWrap,
      metrics: popMetrics,
      refresh: refresh === true,
      timer: scrollbarHideTimer,
      active: Boolean(active),
      clearTimerWhenHidden: true,
      roundEdges: false,
      hostHeight: popoverHeight,
      ensureBar: () => {
        ensureScrollbar();
        return { bar: scrollbar, thumb: scrollbarThumb };
      },
      hideBar: () => {
        if (scrollbar) scrollbar.classList.remove("is-visible");
      },
    });
  }

  function openNow(card, summary) {
    if (!card) return;
    if (card.open) card.open = false;
    if (closing) finishClosing(closing);
    close(true);
    const body = card.querySelector(":scope > .fold-body");
    if (!body) return;
    const placeholder = document.createComment("collapse-body");
    body.parentNode.insertBefore(placeholder, body);
    const host = ensurePopover(card);
    host.innerHTML = "";
    scrollWrap = ensureScrollWrap(host);
    scrollWrap.appendChild(body);
    card.classList.add(ACTIVE_CLASS);
    summary.setAttribute("aria-expanded", "true");
    active = { card, summary, body, placeholder };
    positionPopover(card);
    if (scrollSizeObserver) scrollSizeObserver.disconnect();
    scrollSizeObserver = observeFloatingScrollSize(scrollWrap, popover, () => {
      if (!scrollWrap) return;
      invalidateFloatingMetrics(popMetrics);
      scheduleScrollFade();
    });
    popMetrics.cacheable = Boolean(scrollSizeObserver);
    window.requestAnimationFrame(() => updateScrollFade());
    clearTimeout(scrollFadeTimer);
    scrollFadeTimer = window.setTimeout(() => {
      scrollFadeTimer = 0;
      updateScrollFade(true);
    }, 60);
  }

  function openFoldPopover(card, summary) {
    if (!card) return;
    if (active && active.card === card) {
      close(false);
      return;
    }
    if (active && active.card !== card) {
      clearTimeout(switchTimer);
      switchTimer = 0;
      if (!isLingdong()) {
        // 线条皮肤不做 200ms 切换等待，直接换到新卡片。
        close(true);
        openNow(card, summary);
        return;
      }
      close(false);
      switchTimer = window.setTimeout(() => {
        switchTimer = 0;
        openNow(card, summary);
      }, 200);
      return;
    }
    openNow(card, summary);
  }

  function onSummaryActivate(event) {
    const summary = event.target.closest && event.target.closest("summary.fold-head");
    if (!summary) return;
    const card = summary.closest("details.fold-card");
    if (!card) return;
    if (popover && popover.contains(card)) return;
    event.preventDefault();
    event.stopPropagation();
    openFoldPopover(card, summary);
  }

  function cancelPendingSwitch() {
    clearTimeout(switchTimer);
    switchTimer = 0;
  }

  function onPointerDown(event) {
    if (!active) {
      cancelPendingSwitch();
      return;
    }
    if (popover && popover.contains(event.target)) return;
    if (event.target.closest && event.target.closest("summary.fold-head")) return;
    close(false);
  }

  function onScroll(event) {
    if (!active) {
      cancelPendingSwitch();
      return;
    }
    if (popover && popover.contains(event.target)) return;
    close(false);
  }

  function onResize() {
    cancelPendingSwitch();
    close(true);
  }

  document.addEventListener("click", onSummaryActivate, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      cancelPendingSwitch();
      if (active) close(false);
      return;
    }
    if (event.key !== "Enter" && event.key !== " ") return;
    const summary = event.target.closest && event.target.closest("summary.fold-head");
    if (!summary || (popover && popover.contains(summary))) return;
    onSummaryActivate(event);
  }, true);
  document.addEventListener("pointerdown", onPointerDown, true);
  document.addEventListener("scroll", onScroll, true);
  window.addEventListener("resize", onResize);
  document.addEventListener("toggle", (event) => {
    const card = event.target;
    if (!card || card.tagName !== "DETAILS") return;
    if (!card.classList.contains("fold-card")) return;
    if (popover && popover.contains(card)) return;
    if (card.open) card.open = false;
  }, true);

  // 皮肤切换时关闭仍在展示的折叠浮层（两条皮肤都使用浮层；保留切换即关闭语义）。
  let observedSkin = document.documentElement.dataset.skin || "";
  if (typeof MutationObserver === "function") {
    new MutationObserver(() => {
      const nextSkin = document.documentElement.dataset.skin || "";
      if (nextSkin === observedSkin) return;
      observedSkin = nextSkin;
      if (!active && !closing) return;
      cancelPendingSwitch();
      close(true);
    }).observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-skin"],
    });
  }

  // 业务脚本（切页 / 切 Tab / 重绘 / 切皮肤）调用；保持原有全局接口名。
  window.closeFoldPopover = close;
  window.AreplyPopover = {
    createScrollbar: createFloatingScrollbar,
    syncScrollbar: syncFloatingScrollbar,
    createMetrics: createFloatingMetrics,
    invalidateMetrics: invalidateFloatingMetrics,
    createScheduler: createRafBatcher,
    observeSize: observeFloatingScrollSize,
    place: placeFloatingPopover,
  };
  window.AreplyCollapse = { close: close, position: () => {
    if (active) positionPopover(active.card);
  } };
})();
