/* ActiveReply 控制台 · 基础工具（C46/r37 拆分自 app.js） */
"use strict";

/**
 * 主动回复（ActiveReply）控制台前端。
 *
 * 页面通过 AstrBot 插件视图 bridge 与后端通信：
 *   window.AstrBotPluginView.apiGet(endpoint, params)
 *   window.AstrBotPluginView.apiPost(endpoint, body)
 * 后端统一返回 { success: true, data } 或 { success: false, error }。
 *
 * 交互采用“请求更新 state、render 函数重绘 DOM”的单向数据流。表单输入
 * 先写入 state 中的编辑副本，只有点击保存后才提交后端；重新打开页面或
 * 重新加载配置时，以后端返回值覆盖本地副本，避免把尚未保存的改动误当成
 * 已持久化数据。各视图函数只负责当前页面区域，避免一次操作重建无关页面。
 */

/**
 * 提取 SVG 内所有图形（path/circle/ellipse/rect/line/polyline/polygon）的路径数据。
 * 多子路径统一加 M0 0 前缀后以空格合并，供图标形变与按钮加载态使用。
 */
function svgToPathData(doc) {
  const num = (node, attr) => Number(node.getAttribute(attr)) || 0;
  const round = (value) => Math.round(value * 1e3) / 1e3;
  const ellipsePath = (cx, cy, rx, ry) =>
    `M${round(cx - rx)} ${round(cy)}a${round(rx)} ${round(ry)} 0 1 0 ${round(
      rx * 2
    )} 0a${round(rx)} ${round(ry)} 0 1 0 ${round(-rx * 2)} 0z`;
  const out = [];
  doc
    .querySelectorAll("path,circle,ellipse,rect,line,polyline,polygon")
    .forEach((shape) => {
      const tag = shape.tagName.toLowerCase();
      let d = "";
      if (tag === "path") {
        d = shape.getAttribute("d") || "";
      } else if (tag === "circle") {
        const r = num(shape, "r");
        d = ellipsePath(num(shape, "cx"), num(shape, "cy"), r, r);
      } else if (tag === "ellipse") {
        d = ellipsePath(
          num(shape, "cx"),
          num(shape, "cy"),
          num(shape, "rx"),
          num(shape, "ry")
        );
      } else if (tag === "line") {
        d = `M${num(shape, "x1")} ${num(shape, "y1")}L${num(
          shape,
          "x2"
        )} ${num(shape, "y2")}`;
      } else if (tag === "polyline" || tag === "polygon") {
        const points = (shape.getAttribute("points") || "")
          .trim()
          .split(/[\s,]+/)
          .map(Number);
        for (let i = 0; i + 1 < points.length; i += 2) {
          d += (i ? "L" : "M") + points[i] + " " + points[i + 1];
        }
        if (tag === "polygon") d += "z";
      } else if (tag === "rect") {
        const x = num(shape, "x");
        const y = num(shape, "y");
        const width = num(shape, "width");
        const height = num(shape, "height");
        let rx = num(shape, "rx");
        let ry = num(shape, "ry");
        if (!rx && ry) rx = ry;
        if (!ry && rx) ry = rx;
        rx = Math.min(rx, width / 2);
        ry = Math.min(ry, height / 2);
        d =
          rx || ry
            ? `M${x + rx} ${y}h${width - 2 * rx}a${rx} ${ry} 0 0 1 ${rx} ${ry}v${
                height - 2 * ry
              }a${rx} ${ry} 0 0 1 ${-rx} ${ry}h${-(width - 2 * rx)}a${rx} ${
                ry
              } 0 0 1 ${-rx} ${-ry}v${-(height - 2 * ry)}a${rx} ${ry} 0 0 1 ${
                rx
              } ${-ry}z`
            : `M${x} ${y}h${width}v${height}h${-width}z`;
      }
      if (d) out.push("M0 0 " + d);
    });
  return out.join(" ");
}

/**
 * 同一帧内多次 schedule 只执行一次 run；cancel 取消尚未执行的回调。
 * 用于群搜索重绘、滚动遮罩刷新、浮层滚动同步与 resize/tour 合并等 rAF 场景。
 */
function createRafBatcher(run) {
  let rafId = 0;
  return {
    schedule() {
      if (rafId) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = 0;
        run();
      });
    },
    cancel() {
      if (!rafId) return;
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    },
  };
}

const UI_BUILD = 45;
console.info(`[ActiveReply] UI build ${UI_BUILD}`);

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage || null;

/**
 * C49：界面自愈状态的单一来源（r36 有界重构）。
 *
 * 这些状态以前散落在 lockedButtons / lockMonitorTimer / keyboardBaselineHeight /
 * keyboardBaselineTimer / pushScrollY / dialogOpener / uiDiagTimer / uiHistory
 * 等全局变量里，覆盖层是否打开还要现查 DOM class 推断。现在统一收敛到 uiState：
 * 正常路径只写这里，DOM class / aria / inert 只是渲染结果；recoverUiState 也
 * 以这里为准做恢复（见该函数）。不新增任何定时器：诊断采样计时器仍只在
 * 界面诊断面板打开时存在，按钮锁仍只在有锁时用 setTimeout 链自查。
 */
const uiState = {
  /** 按钮加载锁：button -> { startedAt, startedAtCount, morphStarted, ... }。 */
  locks: new Map(),
  /** 按钮锁自查的 setTimeout 句柄（C34：无常驻 interval）。 */
  lockMonitor: 0,
  /** 键盘基线：无键盘时的视口高度 + 延后重算计时器。 */
  keyboard: {
    baselineHeight: 0,
    baselineTimer: 0,
  },
  /** 滚动：面板打开前的页面滚动位置 + 内容位移补偿值。 */
  scroll: {
    pushY: 0,
    contentOffset: 0,
  },
  /** 覆盖层开关：抽屉/详情/四个弹窗。DOM class 由各自开关函数同步。 */
  overlays: {
    drawer: false,
    detail: false,
    modal: false,
    filter: false,
    repairModal: false,
    uiDiag: false,
    skinModal: false,
    dialogOpener: null,
  },
  /** 界面诊断面板与采样状态（采样器只在面板打开时运行）。 */
  diagnostics: {
    /** 面板是否打开；只读映射到 overlays.uiDiag，避免两套真相。 */
    get open() {
      return uiState.overlays.uiDiag;
    },
    sampling: false,
    history: [],
    historyTimer: 0,
    renderTimer: 0,
    sampleRaf: 0,
  },
};

/**
 * 键盘检测基线（r3.3w）：iframe 被宿主 adjustResize 时 innerHeight 与
 * visualViewport.height 会同步变小，两者差值恒为 0，不能用差值判断键盘。
 * 这里记录「无键盘时」的视口高度基线，当前高度明显小于基线才认为键盘展开。
 * C49：基线高度与计时器已收敛到 uiState.keyboard。
 */

function currentViewportHeight() {
  const vv = window.visualViewport;
  const inner = Number(window.innerHeight) || 0;
  const visual = vv ? Number(vv.height) || 0 : inner;
  return Math.min(inner, visual);
}

function isInputFocused() {
  const focused = document.activeElement;
  if (!focused) return false;
  const tag = String(focused.tagName || "").toUpperCase();
  return tag === "INPUT" || tag === "TEXTAREA" || Boolean(focused.isContentEditable);
}

/** 软键盘是否处于展开状态。 */
function isKeyboardViewportOpen() {
  const baseline = uiState.keyboard.baselineHeight;
  if (baseline <= 0) return false;
  return currentViewportHeight() < baseline - 60;
}

/** 延后重算键盘基线（键盘收起/旋转后调用；输入框聚焦时不更新）。 */
function scheduleBaselineRefresh() {
  clearTimeout(uiState.keyboard.baselineTimer);
  uiState.keyboard.baselineTimer = window.setTimeout(() => {
    if (isInputFocused()) return;
    const height = currentViewportHeight();
    if (height > 0) uiState.keyboard.baselineHeight = height;
  }, 220);
}

/** 重新计算顶部胶囊占位高度（键盘/旋转改变视口后需要刷新）。 */
function refreshTopbarHeight() {
  const controls = document.querySelector(".floating-controls");
  if (!controls) return;
  // 抽屉/详情打开时 .floating-controls 带 transform，getBoundingClientRect 不可信。
  if (
    document.body.classList.contains("drawer-open") ||
    document.body.classList.contains("detail-open")
  ) {
    return;
  }
  const pane = document.getElementById("main-pane");
  if (pane && pane.classList.contains("is-pushed")) return;
  const rect = controls.getBoundingClientRect();
  if (!rect || rect.height <= 0) return;
  document.documentElement.style.setProperty(
    "--topbar-h",
    `${Math.max(
      Math.round(rect.bottom),
      (controls.offsetHeight || 46) + (parseFloat(getComputedStyle(controls).top) || 10)
    )}px`
  );
}

/**
 * 页面唯一的前端状态源：视图数据、编辑中的配置值与记忆列表筛选条件均保存在此处。
 * 读取接口后先更新 state，再由 render 函数将其映射到 DOM。
 */
const state = {
  view: "overview",
  overview: null,
  groups: [],
  groupsLoaded: false,
  groupSearch: "",
  currentGroupId: "",
  currentGroup: null,
  currentTab: "active_reply",
  globalTab: "active_reply",
  // C24/F-M3：群表单未保存修改的路径集合，切群/切页前据此二次确认。
  groupDirtyPaths: new Set(),
  providers: [],
  embeddingProviders: [],
  schema: null,
  globalValues: null,
  autoMemory: null,
  blocks: null,
  groupBlocks: [],
  themeMode: "system",
  systemDark: false,
  blockState: {
    global: { search: "", expanded: false },
    group: { search: "", expanded: false },
  },
  rag: {
    page: 1,
    pageSize: 20,
    total: 0,
    hasMore: false,
    keyword: "",
    scope: "",
    role: "",
    memoryType: "",
    kind: "",
    needsReview: false,
    identity: "",
    // r3.3l：生命周期筛选（即将过期/已过期/低价值将归档/长期未访问）。
    lifecycle: "",
    // r5（PR-08）：可见范围筛选（global/private/cross_group/session）。
    origin: "",
    // r5（PR-07）：低质量记忆筛选（low）。
    quality: "",
    // r5（PR-03）：最近召回轨迹是否已加载过。
    traceLoaded: false,
    // r3.3：改为「只看已归档」开关，请求时传 archived_only=1。
    archivedOnly: false,
    // 批量选择：当前页条目与已选 ID。
    selectMode: false,
    selected: new Set(),
    items: [],
    loadedOnce: false,
    scopes: [],
    // r3.3l：服务端返回的当前生效遗忘规则（用于顶部摘要与时间线）。
    rules: null,
  },
  // r3.3：开发者选项鉴权状态；令牌只保存在内存中，进入/离开页面都会清空。
  dev: { token: "", authed: false },
};

const SECTION_ICONS = {
  active_reply: "message",
  group_context_enhancement: "layers",
  group_reply_enhancement: "sparkles",
  web_search: "search",
  memory_rag: "database",
  runtime: "sliders",
};

/** 按图标名生成引用 SVG sprite 的标记。 */
function icon(name) {
  return `<span class="icon icon-${name}" aria-hidden="true"></span>`;
}

const FIELD_GROUPS = [
  { prefix: "active_reply.", tab: "active_reply", title: "消息主动回复" },
  {
    prefix: "group_context_enhancement.",
    tab: "group_context_enhancement",
    title: "群聊上下文增强",
  },
  {
    prefix: "group_reply_enhancement.",
    tab: "group_reply_enhancement",
    title: "群聊回复增强",
  },
  {
    prefix: "memory_rag.",
    tab: "memory_rag",
    title: "记忆",
  },
];

/** 通过元素 ID 获取控制台节点，减少重复的 DOM 查询写法。 */
const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------------ */
/* 基础工具                                                            */
/* ------------------------------------------------------------------ */
/**
 * 对不可信文本执行 HTML 转义，供模板字符串插入标记前使用。
 * @param {*} value 任意待展示值。
 * @returns {string} 转义后的文本。
 */
const HTML_ESCAPE_RE = /[&<>"']/g;
const HTML_ESCAPE_MAP = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

function escapeHtml(value) {
  return String(value ?? "").replace(
    HTML_ESCAPE_RE,
    (char) => HTML_ESCAPE_MAP[char]
  );
}

let toastTimer = null;

/**
 * 页面运行在受限 iframe 中，window.confirm 可能被禁用，
 * 因此用页面内的弹窗代替。
 */
/* C26/F-H3：弹窗焦点管理（role=dialog / 焦点进出 / Esc / Tab 循环）。 */
/* C49：弹窗开关状态统一记录到 uiState.overlays；DOM class 只是渲染结果。 */
const DIALOG_OVERLAY_KEYS = {
  "repair-settings-modal": "repairModal",
  "filter-modal": "filter",
  "ui-diag": "uiDiag",
  modal: "modal",
  "skin-modal": "skinModal",
};
/** 弹窗 id 的 DOM 顺序（activeDialog 取最后打开的弹窗，与原 querySelectorAll 一致）。 */
const DIALOG_IDS = Object.keys(DIALOG_OVERLAY_KEYS);

/** 设置/移除 inert，阻止关闭态弹窗被 Tab 聚焦。 */
function setDialogInert(el, inert) {
  if (!el) return;
  if (inert) el.setAttribute("inert", "");
  else el.removeAttribute("inert");
}

/** 当前最上层打开的弹窗（后打开者优先；顺序与 DOM 一致）。 */
function activeDialog() {
  for (let index = DIALOG_IDS.length - 1; index >= 0; index -= 1) {
    const id = DIALOG_IDS[index];
    if (!uiState.overlays[DIALOG_OVERLAY_KEYS[id]]) continue;
    const el = $(id);
    if (el) return el;
  }
  return null;
}

/** 弹窗内可聚焦元素（过滤隐藏/禁用）。 */
function dialogFocusables(root) {
  return Array.from(
    root.querySelectorAll(
      'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'
    )
  ).filter((el) => !el.disabled && el.offsetParent !== null);
}

/** 打开弹窗：记录 opener、移除 inert、把焦点放到第一个可聚焦元素。 */
function openDialog(el, opener) {
  if (!el) return;
  if (typeof closeMemPop === "function") closeMemPop(true);
  uiState.overlays.dialogOpener = opener || document.activeElement;
  const overlayKey = DIALOG_OVERLAY_KEYS[el.id];
  if (overlayKey) uiState.overlays[overlayKey] = true;
  el.classList.add("open");
  el.setAttribute("aria-hidden", "false");
  setDialogInert(el, false);
  const first = dialogFocusables(el)[0] || el;
  try {
    first.focus({ preventScroll: true });
  } catch (error) {
    first.focus?.();
  }
}

/** 关闭弹窗：恢复 aria-hidden/inert，并把焦点还给 opener。 */
function closeDialog(el) {
  if (!el) return;
  el.classList.remove("open");
  const overlayKey = DIALOG_OVERLAY_KEYS[el.id];
  if (overlayKey) uiState.overlays[overlayKey] = false;
  el.setAttribute("aria-hidden", "true");
  setDialogInert(el, true);
  const opener = uiState.overlays.dialogOpener;
  uiState.overlays.dialogOpener = null;
  if (opener && typeof opener.focus === "function") {
    try {
      opener.focus({ preventScroll: true });
    } catch (error) {
      opener.focus();
    }
  }
}

/** 弹窗内的 Tab 焦点循环（最上层弹窗优先消费）。 */
function trapDialogTab(event) {
  const dialog = activeDialog();
  if (!dialog || event.key !== "Tab") return;
  const items = dialogFocusables(dialog);
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
}

/** C36/F-L4：Esc 只关最上层弹窗，其余层由 stopPropagation 阻断。 */
document.addEventListener(
  "keydown",
  (event) => {
    if (event.key !== "Escape") {
      trapDialogTab(event);
      return;
    }
    const dialog = activeDialog();
    if (!dialog) return;
    event.preventDefault();
    event.stopPropagation();
    if (dialog.id === "modal") {
      $("modal-cancel")?.click();
    } else if (dialog.id === "filter-modal") {
      closeFilterModal();
    } else if (dialog.id === "repair-settings-modal") {
      closeRepairSettings();
    } else if (dialog.id === "ui-diag") {
      hideUiDiagnostics();
    } else if (dialog.id === "skin-modal") {
      window.AreplySkin?.closeModal?.();
    } else {
      closeDialog(dialog);
    }
  },
  true
);

function askConfirm(message, options = {}) {
  return new Promise((resolve) => {
    $("modal-text").textContent = message;
    const modal = $("modal");
    const okBtn = $("modal-ok");
    const cancelBtn = $("modal-cancel");
    // 按钮写动词：调用方传 okText（删除 / 归档 / 丢弃修改…），缺省用「继续」而不是「确定」。
    const okLabel = $("modal-ok-label");
    if (okLabel) okLabel.textContent = options.okText || "继续";
    okBtn.classList.toggle("danger", Boolean(options.danger));
    const onBackdrop = (event) => {
      if (event.target === modal) finish(false);
    };
    const finish = (value) => {
      closeDialog(modal);
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      modal.removeEventListener("click", onBackdrop);
      // 确认按钮不是提交按钮：点完立即解除加载锁，避免挡住下一次确认弹窗。
      unlockButton(okBtn);
      resolve(value);
    };
    const onOk = () => finish(true);
    const onCancel = () => finish(false);
    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
    // C26/F-H3：点击遮罩等同取消（Esc 由全局弹窗处理器统一关闭）。
    modal.addEventListener("click", onBackdrop);
    openDialog(modal);
  });
}

/** 显示短暂的成功或错误提示，并重置之前启动的隐藏计时器。 */
function toast(message, isError = false) {
  const node = $("toast");
  node.textContent = message;
  node.classList.toggle("error", Boolean(isError));
  node.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => node.classList.remove("show"), 2400);
}

/** 列表请求期间置 aria-busy，供读屏器判断内容是否在更新。 */
function setListBusy(container, busy) {
  if (container) container.setAttribute("aria-busy", busy ? "true" : "false");
}

/** 播报列表加载结果（视觉用户看骨架与列表即可，读屏用户靠这里）。 */
function announceLoad(message) {
  const status = $("load-status");
  if (!status) return;
  // 相同文本不会再次播报：先清空，下一帧再写入，保证每次加载都有反馈。
  status.textContent = "";
  window.setTimeout(() => {
    status.textContent = message;
  }, 30);
}

/** 统一错误提示：优先展示后端原因；缺少下一步时补「，请重试」。 */
function toastError(error, fallback) {
  let message =
    error && typeof error === "object" && error.message
      ? String(error.message).trim()
      : typeof error === "string"
        ? error.trim()
        : "";
  if (!message) {
    toast(fallback, true);
    return;
  }
  if (!/请|重试|稍后|刷新|检查|确认/.test(message)) {
    message = message.replace(/[。！!]+$/, "") + "，请重试";
  }
  toast(message, true);
}

/** 复制文本；Clipboard API 在 iframe/WebView 中可能被拒绝，回退到 execCommand。 */
async function copyTextToClipboard(text) {
  const value = String(text ?? "");
  let clipboardError = null;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(value);
      return;
    } catch (error) {
      clipboardError = error;
    }
  }
  const textarea = document.createElement("textarea");
  textarea.value = value;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";
  document.body.appendChild(textarea);
  try {
    textarea.focus();
    textarea.select();
    textarea.setSelectionRange(0, value.length);
    if (!document.execCommand("copy")) {
      throw clipboardError || new Error("execCommand copy failed");
    }
  } finally {
    textarea.remove();
  }
}

/** 进行中的接口请求数；按钮加载锁据此判断“请求是否真的结束”（F42）。 */
let apiInFlight = 0;
/** 已发起的接口请求总数，用于判断点击后是否真的发出了请求。 */
let apiStartedCount = 0;

/**
 * 经 AstrBot 插件视图 bridge 调用接口，并统一处理 success/error 包装。
 * @throws {Error} 页面未在 AstrBot 内打开，或接口返回失败时抛出。
 */
async function callApi(method, endpoint, payload) {
  // bridge 不存在通常表示用户绕过 AstrBot 单独打开静态页面；此时明确失败，
  // 不伪造空响应，避免渲染成“请求成功但没有数据”的状态。
  if (!bridge) {
    throw new Error("请在 AstrBot 面板中打开该页面");
  }
  apiInFlight += 1;
  apiStartedCount += 1;
  try {
    const response =
      method === "GET"
        ? await bridge.apiGet(endpoint, payload || {})
        : await bridge.apiPost(endpoint, payload || {});
    if (response && response.success === false) {
      throw new Error(response.error || "请求失败");
    }
    if (response && response.data !== undefined) {
      return response.data;
    }
    return response;
  } finally {
    apiInFlight = Math.max(0, apiInFlight - 1);
    // 请求结束（成功或失败）后立即尝试解锁；未满最短展示时长的按钮由
    // 轮询计时器在到点后释放。
    releaseFinishedButtonLocks();
  }
}

/** 将计数格式化为当前语言环境的千位分隔数字。 */
function formatNumber(value) {
  return Number(value || 0).toLocaleString("zh-CN");
}

/** 把秒级时间戳格式化为时刻文本；缺失或非法值返回 "-"（今天只显示 HH:MM）。 */
function formatClockTime(seconds) {
  const value = Number(seconds || 0);
  if (!Number.isFinite(value) || value <= 0) return "-";
  const date = new Date(value * 1000);
  if (Number.isNaN(date.getTime())) return "-";
  const pad = (part) => String(part).padStart(2, "0");
  const clock = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  const now = new Date();
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();
  return sameDay ? clock : `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${clock}`;
}

/** 清除配置提示末尾多余的中文/英文句号，统一表单文案样式。 */
function cleanHint(text) {
  return String(text || "").trim().replace(/[。.]+$/, "");
}

/** 按点分隔路径读取 schema 对应的嵌套配置值。 */
function getPath(obj, path) {
  let current = obj;
  for (const key of String(path).split(".")) {
    if (!current || typeof current !== "object") return undefined;
    current = current[key];
  }
  return current;
}

/** 按点分隔路径创建缺失的对象节点并写入表单字段值。 */
