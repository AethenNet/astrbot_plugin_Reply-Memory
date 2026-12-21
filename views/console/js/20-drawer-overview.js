/* ActiveReply 控制台 · 抽屉与状态概览（C46/r37 拆分自 app.js） */
"use strict";

function setContentScrollOffset(scrollY) {
  const content = document.querySelector(
    "#main-pane > .content, #main-pane .content-viewport > .content"
  );
  if (!content) return;
  const offset = Number(scrollY) || 0;
  // C49：补偿值同时记入 uiState，recoverUiState 据此判断是否需要复位。
  uiState.scroll.contentOffset = offset;
  content.style.transform = offset ? `translateY(${-offset}px)` : "";
}

/** 展开侧边栏并同步遮罩与无障碍状态。 */
function openDrawer() {
  if (typeof closeFoldPopover === "function") closeFoldPopover(true);
  clearTimeout(closeDrawerTimer);
  closeDrawerTimer = 0;
  document.body.classList.remove("drawer-closing");
  const openPane = $("main-pane");
  if (openPane) openPane.classList.remove("is-closing");
  // 键盘未收起时不做程序化滚动 + transform（WebView 视口错位高发组合）。
  if (document.activeElement && document.activeElement !== document.body) {
    document.activeElement.blur?.();
  }
  // 挤压效果:主内容区加 .is-pushed 向右平移并缩小成卡片;保持原来的卡片缩小动画
  if (!uiState.overlays.drawer) {
    uiState.scroll.pushY = window.scrollY || 0;
  }
  if (!isDesktopLayout()) window.scrollTo(0, 0);
  $("main-pane").classList.add("is-pushed");
  if (isDesktopLayout()) {
    // PC 保持窗口滚动位置，body 锁滚动即可，避免先跳顶再补偿造成闪动。
    setContentScrollOffset(0);
  } else {
    // 手机端沿用内容位移补偿。
    setContentScrollOffset(uiState.scroll.pushY);
  }
  updateScrolledClass();
  document.body.classList.add("drawer-open");
  $("drawer").classList.add("open");
  uiState.overlays.drawer = true;
  $("drawer").setAttribute("aria-hidden", "false");
  setDialogInert($("drawer"), false);
  $("scrim").classList.add("show");
  $("menu-btn").setAttribute("aria-expanded", "true");
  $("menu-btn").setAttribute("aria-label", "关闭菜单");
  setMenuMorph(true);
  if (typeof scheduleScrollMasks === "function") scheduleScrollMasks();
}

let closeDrawerTimer = 0;

/** 关闭侧边栏并恢复遮罩与按钮无障碍状态。 */
function closeDrawer() {
  const pane = $("main-pane");
  const drawer = $("drawer");
  const wasOpen = uiState.overlays.drawer;
  // 关闭严格遵循模板顺序：先撤过渡目标（is-pushed → is-closing / drawer-closing），
  // 滚动锁、滚动位置与内容补偿留到 0.5s 动画结束后再收，避免关闭瞬间跳动。
  if (!wasOpen && !(pane && pane.classList.contains("is-pushed"))) {
    if (document.body.classList.contains("drawer-closing")) return;
    document.body.classList.remove("drawer-closing");
    document.body.classList.remove("drawer-open");
    if (drawer) drawer.classList.remove("open");
    if (pane) {
      pane.classList.remove("is-pushed");
      pane.classList.remove("is-closing");
    }
    if ($("scrim")) $("scrim").classList.remove("show");
    setContentScrollOffset(0);
    updateScrolledClass();
    return;
  }
  beginPanelClose();
  // 手势中断等异常路径也要清掉内联位移,否则卡片会停在半开位置
  pane.style.transition = "";
  pane.style.transform = "";
  pane.style.width = "";
  pane.style.borderRadius = "";
  pane.style.boxShadow = "";
  const veil = document.querySelector(".pane-veil");
  if (veil) veil.style.opacity = "";
  if (drawer) {
    drawer.style.transition = "";
    drawer.style.transform = "";
  }
  clearFloatingControlsInline();
  clearTimeout(closeDrawerTimer);
  document.body.classList.remove("drawer-open");
  document.body.classList.add("drawer-closing");
  if (drawer) drawer.classList.remove("open");
  // 关键：关闭时必须移除推挤状态并进入关闭态，否则抽屉已收起但主页仍停在右侧。
  if (pane) {
    pane.classList.add("is-closing");
    pane.classList.remove("is-pushed");
  }
  uiState.overlays.drawer = false;
  if (drawer) {
    drawer.setAttribute("aria-hidden", "true");
    setDialogInert(drawer, true);
  }
  $("scrim").classList.remove("show");
  $("menu-btn").setAttribute("aria-expanded", "false");
  $("menu-btn").setAttribute("aria-label", "打开菜单");
  setMenuMorph(false);
  closeDrawerTimer = window.setTimeout(() => {
    closeDrawerTimer = 0;
    document.body.classList.remove("drawer-closing");
    document.body.classList.remove("drawer-open");
    if (pane) {
      pane.classList.remove("is-closing");
      if (!isDesktopLayout()) pane.scrollTop = 0;
    }
    if (!isDesktopLayout()) window.scrollTo(0, uiState.scroll.pushY);
    setContentScrollOffset(0);
    updateScrolledClass();
  }, 520);
  updateScrolledClass();
}

/* ------------------------------------------------------------------ */
/* 挤压手势：从屏幕左边缘右滑，把主面板推开露出抽屉                    */
/* ------------------------------------------------------------------ */
const OPEN_RATIO = 0.78; // 抽屉占屏宽比例(与 --drawer-w 保持一致)
const PANE_RADIUS = 22; // 推开后的卡片圆角(与 CSS --pane-radius 一致)
const DRAWER_SCALE = 0.95; // Push Drawer：侧栏 95%→100%，主面板 100%→95%
const OPEN_THRESHOLD = 0.3; // 滑过屏宽 30% 视为完全打开
let dragState = null;

/** 完全打开时主面板应右移的距离。 */
function paneOpenWidth(drawer) {
  const node = drawer || $("drawer");
  return node ? Math.round(node.offsetWidth) : Math.round(window.innerWidth * OPEN_RATIO);
}

/** C5：缓存桌面断点 MediaQueryList，滚动路径不再每帧 matchMedia。 */
let desktopLayoutMql = null;

function isDesktopLayout() {
  if (!desktopLayoutMql) {
    if (typeof window.matchMedia !== "function") return false;
    desktopLayoutMql = window.matchMedia("(min-width: 900px)");
  }
  return Boolean(desktopLayoutMql.matches);
}

/** 抽屉当前是否处于打开状态。 */
function isDrawerOpen() {
  return uiState.overlays.drawer;
}

/** C8：手势开始时缓存推挤所需节点、宽度与桌面判定，移动期间不再读布局/查 DOM。 */
function createPaneDragContext() {
  const pane = $("main-pane");
  const drawer = $("drawer");
  return {
    pane,
    drawer,
    veil: document.querySelector(".pane-veil"),
    controls: document.querySelector(".floating-controls"),
    desktop: isDesktopLayout(),
    openWidth: paneOpenWidth(drawer),
  };
}

/** C8：同一帧内多次 pointermove 只应用最后一次位移，结束前可同步 flush。 */
function createDragFrame() {
  let rafId = 0;
  let pending = null;
  return {
    schedule(run) {
      pending = run;
      if (rafId) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = 0;
        const apply = pending;
        pending = null;
        if (apply) apply();
      });
    },
    flush() {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
      const apply = pending;
      pending = null;
      if (apply) apply();
    },
    cancel() {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
      pending = null;
    },
  };
}

/** 拖拽过程中实时设置主面板位移、圆角与阴影(随距离渐变)。 */
function dragPaneTo(offsetX, ctx) {
  const { pane, drawer, desktop, veil, controls } = ctx;
  if (!pane) return;
  const width = ctx.openWidth || 1;
  const offset = Math.max(0, Math.min(offsetX, width));
  const progress = offset / width;
  pane.style.transition = "none";
  const scale = 1 - (1 - DRAWER_SCALE) * progress;
  if (desktop) {
    // PC：主面板收窄到剩余宽度，只挤压、不把右侧移出视口。
    pane.style.width = `calc(100vw - ${offset}px)`;
    pane.style.transform = `translateX(${offset}px)`;
  } else {
    pane.style.transform = `translateX(${offset}px) translateY(${(2.5 * progress).toFixed(2)}vh) scale(${scale.toFixed(3)})`;
  }
  if (drawer) {
    drawer.style.transition = "none";
    drawer.style.transform = `translateX(${(-(1 - progress) * 100).toFixed(2)}%) scale(${(DRAWER_SCALE + (1 - DRAWER_SCALE) * progress).toFixed(3)})`;
  }
  pane.style.borderRadius =
    progress > 0 ? `${Math.round(PANE_RADIUS * progress)}px` : "";
  pane.style.boxShadow =
    progress > 0
      ? `-12px 0 44px rgba(0, 0, 0, ${(0.12 * progress).toFixed(3)})`
      : "";
  if (veil) {
    veil.style.transition = "none";
    veil.style.opacity = progress.toFixed(3);
  }
  if (controls) {
    controls.style.transition = "none";
    if (desktop) {
      controls.style.left = `${offset + 20}px`;
      controls.style.transform = "none";
    } else {
      controls.style.transform = `translateX(${offset}px) translateY(${(2.5 * progress).toFixed(2)}vh) scale(${scale.toFixed(3)})`;
    }
  }
}

/** 清理浮层按钮的拖拽内联样式；开关动作结束后交还给 body 类。 */
function clearFloatingControlsInline(controls) {
  const node = controls || document.querySelector(".floating-controls");
  if (!node) return;
  node.style.transition = "";
  node.style.transform = "";
}

/** 手势结束：清理内联样式,超过阈值则完全打开,否则回弹关闭。 */
function endPaneDrag(commit, ctx) {
  const { pane, drawer, veil, controls } = ctx;
  if (pane) {
    pane.style.transition = "";
    pane.style.transform = "";
    pane.style.width = "";
    pane.style.borderRadius = "";
    pane.style.boxShadow = "";
  }
  if (drawer) {
    drawer.style.transition = "";
    drawer.style.transform = "";
  }
  if (veil) {
    veil.style.transition = "";
    veil.style.opacity = "";
  }
  if (controls) {
    controls.style.left = "";
    clearFloatingControlsInline(controls);
  }
  if (commit) openDrawer();
  else closeDrawer();
}

/** 绑定 Pointer Events 手势(同时覆盖鼠标与触摸)。 */
function bindPushGesture() {
  const pane = $("main-pane");
  const edge = $("pane-edge");
  if (!pane || !edge) return;
  // C25/F-H1：只在横向位移超过阈值后才接管手势；纵向滚动与点击交给浏览器，
  // 否则左缘 14px 会吞掉整列的点击与滚动。
  let drag = null;
  const frame = createDragFrame();
  edge.addEventListener("pointerdown", (event) => {
    if (isDesktopLayout() || isDrawerOpen()) return;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    frame.cancel();
    drag = {
      startX: event.clientX,
      startY: event.clientY,
      axis: "",
      offsetX: 0,
      ctx: createPaneDragContext(),
    };
  });
  edge.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (!drag.axis) {
      if (Math.abs(dx) < 8) return;
      if (Math.abs(dx) <= Math.abs(dy)) {
        drag = null;
        frame.cancel();
        return;
      }
      drag.axis = "x";
      try {
        edge.setPointerCapture(event.pointerId);
      } catch (error) {
        /* 老浏览器不支持指针捕获时忽略 */
      }
    }
    if (drag.axis !== "x") return;
    drag.offsetX = Math.max(0, dx);
    frame.schedule(() => {
      if (drag && drag.axis === "x") dragPaneTo(drag.offsetX, drag.ctx);
    });
    if (dx > 8 && event.cancelable) event.preventDefault();
  });
  edge.addEventListener("pointerup", (event) => {
    if (!drag) return;
    const active = drag.axis === "x";
    const delta = active ? Math.max(0, event.clientX - drag.startX) : 0;
    if (active) frame.flush();
    const ctx = drag.ctx;
    drag = null;
    frame.cancel();
    if (active) endPaneDrag(delta > window.innerWidth * OPEN_THRESHOLD, ctx);
  });
  edge.addEventListener("pointercancel", () => {
    if (!drag) return;
    const active = drag.axis === "x";
    if (active) frame.flush();
    const ctx = drag.ctx;
    drag = null;
    frame.cancel();
    if (active) endPaneDrag(false, ctx);
  });
}

/** 从推开状态左滑收回：在露出的卡片区域拖动，松手按 30% 阈值吸附。 */
function bindCloseGesture() {
  const scrim = $("scrim");
  if (!scrim) return;
  let drag = null;
  const frame = createDragFrame();
  let suppressClick = false;
  let clickTimer = null;

  scrim.addEventListener("pointerdown", (event) => {
    if (isDesktopLayout() || !isDrawerOpen()) return;
    if (uiState.overlays.detail) return; // 详情打开时只接受点击关闭
    if (event.pointerType === "mouse" && event.button !== 0) return;
    frame.cancel();
    drag = {
      startX: event.clientX,
      moved: 0,
      offsetX: 0,
      ctx: createPaneDragContext(),
    };
    try {
      scrim.setPointerCapture(event.pointerId);
    } catch (error) {
      /* 老浏览器不支持指针捕获时忽略 */
    }
  });
  scrim.addEventListener("pointermove", (event) => {
    if (!drag) return;
    const delta = drag.startX - event.clientX;
    if (delta <= 0) return;
    drag.moved = Math.max(drag.moved, delta);
    if (drag.moved > 8) {
      suppressClick = true;
      clearTimeout(clickTimer);
    }
    drag.offsetX = drag.ctx.openWidth - delta;
    frame.schedule(() => {
      if (drag) dragPaneTo(drag.offsetX, drag.ctx);
    });
    if (event.cancelable) event.preventDefault();
  });
  scrim.addEventListener("pointerup", (event) => {
    if (!drag) return;
    const moved = Math.max(drag.moved, drag.startX - event.clientX);
    frame.flush();
    const ctx = drag.ctx;
    drag = null;
    frame.cancel();
    if (moved <= 8) return; // 没移动：当作点击，交给 click 关闭
    endPaneDrag(moved <= window.innerWidth * OPEN_THRESHOLD, ctx);
    // 拖拽后浏览器不一定会补发 click，超时后自动解除抑制
    clearTimeout(clickTimer);
    clickTimer = setTimeout(() => {
      suppressClick = false;
    }, 400);
  });
  scrim.addEventListener("pointercancel", () => {
    if (!drag) return;
    frame.flush();
    const ctx = drag.ctx;
    drag = null;
    frame.cancel();
    endPaneDrag(true, ctx);
  });
  scrim.addEventListener("click", () => {
    if (isDesktopLayout()) return;
    if (suppressClick) {
      suppressClick = false;
      return;
    }
    if (uiState.overlays.detail) {
      closeDetail();
      return;
    }
    closeDrawer();
  });
}

/* ------------------------------------------------------------------ */
/* 状态（概览）                                                        */
/* ------------------------------------------------------------------ */
/** 组合 Embedding 模型名和 provider ID，供状态区及提示文字显示。 */
function embeddingLabel(item) {
  const model = String(item.model || "").trim();
  const id = String(item.id || "").trim();
  if (model && id && model !== id) return `${model}（ID: ${id}）`;
  return model || id || "";
}

/** 将 Embedding 可用状态转换为记忆 RAG 状态卡的简短说明。 */
function ragEmbeddingHint(embedding) {
  if (!embedding || !embedding.available) return "未配置 Embedding 提供商";
  const providers = embedding.providers || [];
  if (providers.length > 1) return `Embedding 就绪（${providers.length} 个）`;
  const first = providers[0];
  return `Embedding：${first ? embeddingLabel(first) : "—"}`;
}

/** 在全局配置的 Embedding 控件下列出已发现的 provider 和模型名。 */
function decorateEmbeddingHint() {
  if (!state.embeddingProviders.length) return;
  // 字段实际路径为 memory_rag.memory_control.embedding_provider_id（schema 缩进
  // 过一层），旧选择器里的 memory_rag.embedding_provider_id 永远匹配不到，
  // 提示因此从未显示。这里改用后缀匹配，schema 再次搬迁也不会失效。
  const control = document.querySelector(
    '#global-form [data-global-row$="embedding_provider_id"] .control'
  );
  if (!control || control.querySelector(".embedding-options")) return;
  const text = state.embeddingProviders
    .map((item) => embeddingLabel(item))
    .filter(Boolean)
    .join("、");
  const hint = document.createElement("span");
  hint.className = "field-hint embedding-options";
  hint.textContent = `当前可用：${text}（留空自动选择第一个可用）`;
  control.appendChild(hint);
}

/** 生成一张统一样式的状态卡 HTML，调用方传入已确定的展示内容。 */
function statusCard(label, value, hint, tone = "") {
  // 参考图 B:左指标名 15px + 次级说明,右数值 17px/600 + 可选彩色小徽标(tone: on / off)
  return `
    <div class="row status-row">
      <div class="row-main">
        <span class="row-label">${escapeHtml(label)}</span>
        ${hint ? `<span class="row-sub">${escapeHtml(hint)}</span>` : ""}
      </div>
      <div class="row-value ${tone}">${tone ? `<i class="badge ${tone}"></i>` : ""}${value}</div>
    </div>`;
}

/** 渲染状态页「本轮记忆」读数：召回耗时、注入条数、降级原因与后台抽取。 */
function renderMemoryMetrics(metrics) {
  const container = $("overview-metrics");
  if (!container) return;
  // 数据来自 /overview 的 data.metrics（不是 data.stats）；缺字段一律按 0/空对象降级。
  const data = metrics && typeof metrics === "object" ? metrics : {};
  const autoExtract =
    data.auto_extract && typeof data.auto_extract === "object"
      ? data.auto_extract
      : {};
  const number = (value) => {
    const parsed = Number(value || 0);
    return Number.isFinite(parsed) ? parsed : 0;
  };
  const recallMs = number(data.recall_ms);
  const memoryHits = number(data.memory_hits);
  const deadlineHits = number(data.recall_deadline_hit);
  const embeddingTimeouts = number(data.embedding_timeout);
  const pendingMessages = number(autoExtract.pending_messages);
  // 分阶段耗时与并行丢弃：page_api 白名单后才会出现，缺失时按 0 处理且不占位。
  const embeddingWasted = number(data.embedding_wasted);
  const lexicalMs = number(data.lexical_ms);
  const embeddingMs = number(data.embedding_ms);
  const vectorMs = number(data.vector_ms);
  const lexicalTimeouts = number(data.lexical_timeout);
  // r5（PR-02/PR-03）：召回轨迹写入次数（进程内环形缓冲）。
  const traceRecorded = number(data.trace_recorded);

  const reasons = [];
  if (deadlineHits > 0) reasons.push(`召回超时 ${formatNumber(deadlineHits)} 次`);
  if (embeddingTimeouts > 0) {
    reasons.push(`Embedding 超时 ${formatNumber(embeddingTimeouts)} 次`);
  }
  if (lexicalTimeouts > 0) {
    reasons.push(`词法超时 ${formatNumber(lexicalTimeouts)} 次`);
  }
  const recallHints = [`本轮注入 ${formatNumber(memoryHits)} 条记忆`];
  if (lexicalMs > 0) recallHints.push(`词法 ${formatNumber(lexicalMs)}ms`);
  if (embeddingMs > 0) recallHints.push(`向量化 ${formatNumber(embeddingMs)}ms`);
  if (vectorMs > 0) recallHints.push(`语义 ${formatNumber(vectorMs)}ms`);
  const degraded = Boolean(data.degraded);
  const hasMetrics = Object.keys(data).length > 0 && Boolean(data.origin);
  let statusBadge = '<span class="tag on">正常</span>';
  if (!hasMetrics) statusBadge = '<span class="tag off">—</span>';
  else if (degraded) statusBadge = '<span class="tag warn">降级</span>';
  const statusHints = [];
  if (degraded) statusHints.push(reasons.length ? reasons.join(" · ") : "本轮发生降级");
  if (embeddingWasted > 0) {
    statusHints.push(`并行丢弃 ${formatNumber(embeddingWasted)} 次`);
  }
  let statusHint = statusHints.length ? statusHints.join(" · ") : "本轮未触发降级";
  if (!hasMetrics) statusHint = "暂无本轮召回数据";

  container.innerHTML = [
    statusCard("记忆召回", `${formatNumber(recallMs)} ms`, recallHints.join(" · ")),
    statusCard("召回状态", statusBadge, statusHint),
    statusCard(
      "后台抽取",
      `${formatNumber(pendingMessages)} 条待抽取`,
      `最近抽取：${formatClockTime(autoExtract.last_at)}`
    ),
    statusCard(
      "召回追踪",
      hasMetrics ? `${formatNumber(traceRecorded)} 条` : "—",
      traceRecorded > 0 ? "进程内环形缓冲，可在记忆页查看" : "暂无召回轨迹"
    ),
  ].join("");
}

/** 获取插件概览数据并刷新状态页与侧边栏群列表。 */
async function loadOverview(force = false) {
  const requestId = (state.overviewSeq || 0) + 1;
  state.overviewSeq = requestId;
  try {
    const data = await callApi("GET", "overview", force ? { force: 1 } : {});
    if (requestId !== state.overviewSeq) return;
    state.overview = data;
    state.groups = data.groups || [];
    state.providers = data.providers || [];
    state.embeddingProviders =
      (data.embedding && data.embedding.providers) || [];
    renderOverview(data);
    renderDrawerGroups();
  } catch (error) {
    if (requestId === state.overviewSeq) {
      toastError(error, "加载状态失败，请重试");
    }
  }
}

/**
 * r41：渲染头图「今日运行概览」——健康状态、今日主动回复、记忆命中、
 * 活跃群、待处理项与近 7 天新增记忆趋势。
 *
 * 数据来自 /overview 的 today / stats / metrics / switches / embedding；
 * 缺失字段按 0 渲染，旧后端也能正常显示（不抛错）。
 */
function renderHeroOps(data) {
  const setText = (id, text) => {
    const node = $(id);
    if (node) node.textContent = text;
  };
  const stats = data.stats || {};
  const metrics = data.metrics || {};
  const switches = data.switches || {};
  const embedding = data.embedding || {};
  const today = data.today || {};
  const replies = today.replies || {};
  const recall = today.recall || {};
  const groups = Array.isArray(data.groups) ? data.groups : [];
  const totalMemories = Number(stats.total_memories) || 0;
  const failed = Number(replies.failed) || 0;
  // r42：全局主动回复开关不算「待处理」；未复核的记忆需要展示。
  const issues = [];
  if (switches.memory_rag) {
    if (!embedding.configured) {
      issues.push({ label: "记忆已开但未配置 Embedding", target: "settings" });
    } else if (!embedding.available) {
      issues.push({ label: "没有可用的 Embedding 提供方", target: "settings" });
    }
  }
  const needsReview = Number(stats.needs_review) || 0;
  if (needsReview > 0) {
    issues.push({ label: `${formatNumber(needsReview)} 条记忆未复核`, target: "rag" });
  }
  if (metrics.degraded) {
    issues.push({ label: "上一轮召回降级", target: "rag" });
  }
  if (failed > 0) {
    issues.push({ label: `今日 ${failed} 次发送失败`, target: "rag" });
  }
  const healthy = issues.length === 0;
  const health = $("hero-health");
  if (health) health.dataset.state = healthy ? "ok" : "warn";
  setText("hero-health-label", healthy ? "运行正常" : `${issues.length} 项待处理`);
  if (healthy) {
    setText(
      "hero-health-detail",
      `累计记忆 ${formatNumber(totalMemories)} 条 · 已知群 ${formatNumber(groups.length)} 个`
    );
  } else {
    const extra = issues.length > 1 ? ` · 另 ${issues.length - 1} 项` : "";
    setText("hero-health-detail", `${issues[0].label}${extra}`);
  }

  setText("hero-replies", formatNumber(replies.sent || 0));
  setText(
    "hero-replies-sub",
    Number(replies.triggers) > 0
      ? `触发 ${formatNumber(replies.triggers)} · 失败 ${failed}`
      : "今日尚未触发"
  );
  setText("hero-recall-hits", formatNumber(recall.hits || 0));
  setText(
    "hero-recall-sub",
    Number(recall.rounds) > 0
      ? `召回 ${formatNumber(recall.rounds)} 次 · 注入 ${formatNumber(recall.injected || 0)} 条`
      : "今日尚未召回"
  );
  setText("hero-active-groups", formatNumber(today.active_groups || 0));
  setText("hero-groups-sub", `共 ${formatNumber(today.groups_total ?? groups.length)} 个已知群`);
  setText("hero-issues", formatNumber(issues.length));
  setText(
    "hero-issues-sub",
    healthy ? "暂无待处理项" : `${issues[0].label}${issues.length > 1 ? ` 等 ${issues.length} 项` : ""}`
  );

  const issuesTile = $("hero-issues-tile");
  if (issuesTile) {
    issuesTile.onclick = () => {
      if (healthy) {
        if (typeof toast === "function") toast("当前没有待处理项");
        return;
      }
      switchView(issues[0].target || "settings");
    };
  }

  const trend = $("hero-trend");
  const barsEl = $("hero-trend-bars");
  const rawDaily = Array.isArray(today.daily_new) && today.daily_new.length
    ? today.daily_new
    : Array.isArray(stats.daily_new)
      ? stats.daily_new
      : [];
  const values = rawDaily.slice(-7).map((value) => Math.max(0, Number(value) || 0));
  while (values.length < 7) values.unshift(0);
  const maxValue = Math.max(1, ...values);
  const startText = today.daily_new_start || stats.daily_new_start || "";
  const startDate = startText ? new Date(`${startText}T00:00:00`) : null;
  if (barsEl) {
    barsEl.innerHTML = values
      .map((value, index) => {
        // 柱高按 44px 上限换算成像素，柱顶上方显示当天记忆数。
        const height = value > 0 ? Math.max(6, Math.round((value / maxValue) * 44)) : 4;
        let label = `第 ${index + 1} 天`;
        if (startDate && !Number.isNaN(startDate.getTime())) {
          const date = new Date(startDate);
          date.setDate(date.getDate() + index);
          label = `${date.getMonth() + 1}/${date.getDate()}`;
        }
        const classes = ["hero-trend-bar"];
        if (!value) classes.push("is-empty");
        if (index === values.length - 1) classes.push("is-today");
        const title = `${label}：新增 ${value} 条记忆`;
        return `<span class="${classes.join(" ")}" title="${escapeHtml(title)}"><b>${formatNumber(value)}</b><i style="height:${height}px"></i></span>`;
      })
      .join("");
    barsEl.setAttribute(
      "aria-label",
      `近 7 天每日新增记忆：${values.join("，")}`
    );
  }
  if (trend) trend.classList.toggle("hidden", false);
  setText(
    "hero-trend-total",
    `共 ${formatNumber(values.reduce((sum, value) => sum + value, 0))} 条`
  );
}

/** 根据概览响应渲染状态卡、本轮记忆读数与最近活跃群。 */
function renderOverview(data) {
  const s = data.switches || {};
  const stats = data.stats || {};
  // 时区展示已移除
  $("drawer-version").textContent = `v${data.version || "-"} · UI${UI_BUILD}`;

  // UI40/r41：概览头图读数 + 今日运行概览
  const setText = (id, text) => {
    const node = $(id);
    if (node) node.textContent = text;
  };
  setText("hero-version", `v${data.version || "-"}`);
  renderHeroOps(data);

  const modeLabel = s.mode === "model_choice" ? "模型判定" : "概率";
  const onOff = (flag) => (flag ? "on" : "off");
  $("status-grid").innerHTML = [
    statusCard(
      "主动回复",
      s.active_reply ? "已开启" : "已关闭",
      s.active_reply ? `当前方式：${modeLabel}` : "可在群配置中单独开启",
      onOff(s.active_reply)
    ),
    statusCard(
      "群聊上下文增强",
      s.context ? "已开启" : "已关闭",
      s.react_pattern ? "React Pattern 已开启" : "React Pattern 未开启",
      onOff(s.context)
    ),
    statusCard(
      "智能回复",
      s.smart_reply ? "生效中" : "未生效",
      s.react_pattern ? "@ 与引用解析" : "需要 React Pattern",
      onOff(s.smart_reply)
    ),
    statusCard(
      "记忆条目",
      formatNumber(stats.total_memories),
      `${(data.groups || []).length} 个已知群`
    ),
    statusCard(
      "记忆",
      s.memory_rag ? "已开启" : "已关闭",
      ragEmbeddingHint(data.embedding),
      onOff(s.memory_rag)
    ),
    statusCard(
      "联网搜索",
      s.web_search ? "已开启" : "已关闭",
      s.web_search ? "模型可调用 grok_web_search" : "需要时可在全局设置中启用",
      onOff(s.web_search)
    ),
  ].join("");

  // 本轮记忆读数:数据来源是 /overview 的 data.metrics,不是 data.stats。
  renderMemoryMetrics(data.metrics);

  // 最近活跃群:横向条(头像 40 + 群名 13);无数据时显示空状态并复用「前往群配置」
  const groups = (data.groups || []).filter((item) => item.messaged);
  $("overview-groups").parentElement.classList.toggle("hidden", !groups.length);
  $("overview-groups-empty").classList.toggle("hidden", groups.length > 0);
  $("overview-groups-go").onclick = () => {
    state.currentGroupId = "";
    switchView("groups");
  };
  $("overview-groups").innerHTML = groups
    .map((item) => {
      const label = item.name || item.group_id;
      return `
        <button class="group-pill" data-gid="${escapeHtml(item.group_id)}" title="${escapeHtml(label)}">
          <img class="mini-avatar" data-avatar="${escapeHtml(item.group_id)}"
               data-name="${escapeHtml(label)}" alt="" ${avatarImageAttrs(item.group_id, label)} />
          <span>${escapeHtml(label)}</span>
        </button>`;
    })
    .join("");
}

/* ------------------------------------------------------------------ */
/* 群配置                                                              */
/* ------------------------------------------------------------------ */
/** 返回群列表中优先展示的群名，没有可用名称时退回“未命名群”。 */
function groupDisplayName(item) {
  return item && item.name ? item.name : "未命名群";
}

/**
 * 绑定群头像：优先加载 QQ 群头像，失败或群号不合法时用本地 SVG 占位图。
 *
 * 头像加载失败只影响当前图片，不能中断整页渲染（此前 emoji 群名会触发
 * `URI malformed`，导致群列表加载报错）。
 */
function bindAvatar(img, groupId, name) {
  if (!img) return;
  let fallback = SAFE_AVATAR_FALLBACK;
  try {
    fallback = fallbackAvatar(name || groupId);
  } catch (error) {
    fallback = SAFE_AVATAR_FALLBACK;
  }
  const setFallback = () => {
    img.onerror = null;
    img.src = fallback;
  };
  try {
    img.onerror = setFallback;
    // 不把控制台页面地址作为 Referer 发给头像 CDN。
    img.referrerPolicy = "no-referrer";
    img.loading = "lazy";
    const remote = avatarUrl(groupId);
    img.src = remote || fallback;
  } catch (error) {
    setFallback();
  }
}

/** C3：头像 <img> 属性；失败回退统一由 handleAvatarError 捕获阶段委托处理。 */
function avatarImageAttrs(groupId, name) {
  let fallback = SAFE_AVATAR_FALLBACK;
  try {
    fallback = fallbackAvatar(name || groupId);
  } catch (error) {
    fallback = SAFE_AVATAR_FALLBACK;
  }
  const src = avatarUrl(groupId) || fallback;
  return `src="${escapeHtml(src)}" loading="lazy" referrerpolicy="no-referrer"`;
}

/** C3：头像加载失败的捕获阶段委托（error 不冒泡）；占位图再次失败不循环。 */
function handleAvatarError(event) {
  const img = event.target;
  if (
    !img ||
    img.tagName !== "IMG" ||
    !img.dataset ||
    img.dataset.avatar === undefined ||
    img.dataset.avatarFailed === "1"
  ) {
    return;
  }
  img.dataset.avatarFailed = "1";
  let fallback = SAFE_AVATAR_FALLBACK;
  try {
    fallback = fallbackAvatar(img.dataset.name || img.dataset.avatar || "");
  } catch (error) {
    fallback = SAFE_AVATAR_FALLBACK;
  }
  img.src = fallback;
}

/** C3：群列表 / 抽屉群列表 / 概览活跃群容器事件委托（重绘后无需重新绑定）。 */
function bindGroupDelegation() {
  const groupItems = $("group-items");
  if (groupItems && groupItems.dataset.groupDelegate !== "1") {
    groupItems.dataset.groupDelegate = "1";
    groupItems.addEventListener("click", (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== "function") return;
      const emptyAction = target.closest("#group-empty-action");
      if (emptyAction) {
        if (state.groupSearch.trim()) {
          state.groupSearch = "";
          $("group-search").value = "";
          renderGroupList();
        } else {
          void loadGroups(true);
        }
        return;
      }
      const item = target.closest(".group-item");
      if (item && item.dataset.gid) void openGroup(item.dataset.gid);
    });
  }
  const drawerGroups = $("drawer-groups");
  if (drawerGroups && drawerGroups.dataset.groupDelegate !== "1") {
    drawerGroups.dataset.groupDelegate = "1";
    drawerGroups.addEventListener("click", (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== "function") return;
      const item = target.closest(".drawer-group");
      if (!item || !item.dataset.gid) return;
      switchView("groups");
      void openGroup(item.dataset.gid);
    });
  }
  const overviewGroups = $("overview-groups");
  if (overviewGroups && overviewGroups.dataset.groupDelegate !== "1") {
    overviewGroups.dataset.groupDelegate = "1";
    overviewGroups.addEventListener("click", (event) => {
      const target = event.target;
      if (!target || typeof target.closest !== "function") return;
      const pill = target.closest(".group-pill");
      if (!pill || !pill.dataset.gid) return;
      switchView("groups");
      void openGroup(pill.dataset.gid);
    });
  }
  if (document.documentElement.dataset.avatarDelegate !== "1") {
    document.documentElement.dataset.avatarDelegate = "1";
    document.addEventListener("error", handleAvatarError, true);
  }
}

/** C3：群列表 / 抽屉列表渲染签名，命中时跳过整块 DOM 重建。 */
let groupListSignature = "";
let drawerGroupsSignature = "";

function groupSignaturePart(item) {
  return [
    String(item.group_id),
    String(item.name || ""),
    item.active_reply ? "1" : "0",
  ].join("\u001f");
}

/** 渲染抽屉内的快捷群列表（签名缓存；点击与头像回退由容器/全局委托处理）。 */
function renderDrawerGroups() {
  const container = $("drawer-groups");
  if (!container) return;
  const groups = state.groups.slice(0, 40);
  const signature = [String(state.groups.length)]
    .concat(groups.map(groupSignaturePart))
    .join("\u001e");
  if (signature === drawerGroupsSignature) return;
  drawerGroupsSignature = signature;
  $("drawer-group-count").textContent = String(state.groups.length);
  if (!groups.length) {
    container.innerHTML =
      '<p class="muted small pad">暂无群，收到群消息后会自动出现</p>';
    if (typeof syncDrawerActiveSelection === "function") syncDrawerActiveSelection();
    return;
  }
  container.innerHTML = groups
    .map(
      (item) => `
      <button class="drawer-group" data-gid="${escapeHtml(item.group_id)}" aria-label="${escapeHtml(
        groupDisplayName(item)
      )} ${escapeHtml(item.group_id)}，主动回复${
        item.active_reply ? "已开启" : "已关闭"
      }">
        <img class="mini-avatar" data-avatar="${escapeHtml(item.group_id)}"
             data-name="${escapeHtml(groupDisplayName(item))}" alt="" ${avatarImageAttrs(item.group_id, groupDisplayName(item))} />
        <span class="drawer-group-name">${escapeHtml(groupDisplayName(item))}</span>
        <span class="dot ${item.active_reply ? "on" : ""}" title="主动回复${
          item.active_reply ? "已开启" : "已关闭"
        }"></span>
      </button>`
    )
    .join("");
  if (typeof syncDrawerActiveSelection === "function") syncDrawerActiveSelection();
}

/**
 * 抽屉内同一时间只保留一个选中高亮：在群视图选中了具体群时高亮群条目并让
 * 导航「群组」让位；其他视图只高亮对应导航项，群条目不高亮。
 */
function syncDrawerActiveSelection() {
  const selectedGroup =
    state.view === "groups" ? String(state.currentGroupId || "") : "";
  document.querySelectorAll("#drawer .nav-item").forEach((node) => {
    const active =
      node.dataset.view === state.view &&
      !(node.dataset.view === "groups" && selectedGroup);
    node.classList.toggle("active", active);
  });
  document.querySelectorAll("#drawer .drawer-group").forEach((node) => {
    const active =
      Boolean(selectedGroup) && String(node.dataset.gid || "") === selectedGroup;
    node.classList.toggle("active", active);
  });
}

/** 按搜索词过滤群列表并渲染条目（签名缓存；点击由容器委托处理）。 */
function renderGroupList() {
  const keyword = state.groupSearch.trim().toLowerCase();
  const groups = state.groups.filter((item) => {
    if (!keyword) return true;
    return (
      String(item.group_id).includes(keyword) ||
      String(item.name || "").toLowerCase().includes(keyword)
    );
  });

  const container = $("group-items");
  if (!container) return;
  const signature = [keyword, String(state.currentGroupId || "")]
    .concat(state.groups.map(groupSignaturePart))
    .join("\u001e");
  if (signature === groupListSignature) return;
  groupListSignature = signature;
  if (!groups.length) {
    // 空列表:居中空状态(参考图 A),按钮复用现有「清除搜索 / 刷新」逻辑,不新增接口
    container.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">${icon("users")}</div>
        <h3>${keyword ? "没有匹配的群" : "暂无群"}</h3>
        <p class="muted">${
          keyword
            ? "换个关键词试试，或直接在右侧输入群号打开"
            : "收到群消息后会自动出现，也可以在右侧输入群号"
        }</p>
        <button type="button" class="primary pill-btn" id="group-empty-action">${
          keyword ? "清除搜索" : "刷新列表"
        }</button>
      </div>`;
    return;
  }

  container.innerHTML = groups
    .map(
      (item) => `
      <button class="group-item ${
        item.group_id === state.currentGroupId ? "active" : ""
      }" data-gid="${escapeHtml(item.group_id)}" aria-label="${escapeHtml(
        groupDisplayName(item)
      )} ${escapeHtml(item.group_id)}，主动回复${
        item.active_reply ? "已开启" : "已关闭"
      }">
        <img class="mini-avatar" data-avatar="${escapeHtml(item.group_id)}"
             data-name="${escapeHtml(groupDisplayName(item))}" alt="" ${avatarImageAttrs(item.group_id, groupDisplayName(item))} />
        <span class="group-item-text">
          <span class="gname">${escapeHtml(groupDisplayName(item))}</span>
          <span class="gid">${escapeHtml(item.group_id)}</span>
        </span>
        <span class="dot ${item.active_reply ? "on" : ""}" title="主动回复${
          item.active_reply ? "已开启" : "已关闭"
        }"></span>
        ${icon("right").replace('<span class="icon icon-right"', '<span class="icon chevron icon-right"')}
      </button>`
    )
    .join("");
}
