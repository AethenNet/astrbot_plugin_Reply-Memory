/* ActiveReply 控制台 · 群配置与全局设置（C46/r37 拆分自 app.js） */
"use strict";

/** 获取群目录；已有缓存时直接重绘，force 用于请求后端强制刷新。 */
async function loadGroups(force = false) {
  if (state.groups.length && !force) {
    renderGroupList();
    return;
  }
  const requestId = (state.groupsSeq || 0) + 1;
  state.groupsSeq = requestId;
  setListBusy($("group-items"), true);
  // 只有首次加载显示骨架；保存后强制刷新沿用现有列表。
  if (!state.groupsLoaded) showGroupsSkeleton();
  try {
    const data = await callApi("GET", "groups", force ? { force: 1 } : {});
    if (requestId !== state.groupsSeq) return;
    state.groups = data.groups || [];
    state.groupsLoaded = true;
    // C3：列表与抽屉列表独立维护，群目录变化时各自按签名缓存重建。
    renderGroupList();
    renderDrawerGroups();
    announceLoad(`已加载 ${state.groups.length} 个群`);
  } catch (error) {
    if (requestId === state.groupsSeq) {
      toastError(error, "加载群列表失败，请重试");
    }
  } finally {
    if (requestId === state.groupsSeq) setListBusy($("group-items"), false);
  }
}

/** 按回复模式决定群级表单的条件字段是否可见。 */
function fieldVisible(field, values) {
  if (field.path === "active_reply.possibility") {
    return values["active_reply.mode"] === "probability";
  }
  if (
    field.path === "active_reply.model_history_messages" ||
    field.path === "active_reply.model_stack_size" ||
    field.path === "active_reply.model_choice_provider_id" ||
    field.path === "active_reply.model_choice_prompt"
  ) {
    return values["active_reply.mode"] === "model_choice";
  }
  if (field.path === "active_reply.trigger_threshold") {
    return values["active_reply.mode"] === "probability";
  }
  return true;
}

/** 生成 embedding provider 下拉；值为 provider ID，留空表示自动取第一个可用。 */
function embeddingProviderOptions(selected) {
  const providers = state.embeddingProviders || [];
  const options = [`<option value="">自动（第一个可用）</option>`];
  providers.forEach((item) => {
    const id = String(item.id || "").trim();
    if (!id) return;
    const label = embeddingLabel(item) || id;
    options.push(
      `<option value="${escapeHtml(id)}" ${
        id === selected ? "selected" : ""
      }>${escapeHtml(label)}</option>`
    );
  });
  // 配置里可能是当前不可用的旧 ID，保留它以免保存时被悄悄改掉。
  if (selected && !providers.some((item) => String(item.id || "").trim() === selected)) {
    options.push(
      `<option value="${escapeHtml(selected)}" selected>${escapeHtml(selected)}</option>`
    );
  }
  return options.join("");
}

/** 生成 provider 下拉选项，同时保留当前配置中已不可用的旧 ID。 */
function providerOptions(selected) {
  const options = [
    `<option value="">跟随会话默认</option>`,
    ...state.providers.map(
      (item) =>
        `<option value="${escapeHtml(item.id)}" ${
          item.id === selected ? "selected" : ""
        }>${escapeHtml(item.label || item.id)}</option>`
    ),
  ];
  if (selected && !state.providers.some((item) => item.id === selected)) {
    options.push(
      `<option value="${escapeHtml(selected)}" selected>${escapeHtml(selected)}</option>`
    );
  }
  return options.join("");
}

/** C24/F-H2：字段控件 id（群/全局表单各一份，避免同路径重复 id）。 */
function fieldControlId(path, scope) {
  const safe = String(path || "").replace(/[^A-Za-z0-9_-]+/g, "-");
  return "f-" + (scope === "global" ? "s-" : "g-") + safe;
}

/** C24：把 schema 字段元数据转换成统一渲染器 spec。 */
function schemaMetaToSpec(meta, path) {
  const type = String((meta && meta.type) || "string");
  let kind = type;
  if (type === "text" || type === "list" || type === "dict") kind = type;
  else if (type === "bool") kind = "bool";
  else if (type === "int" || type === "float") kind = type;
  else kind = "str";
  const slider = (meta && meta.slider) || {};
  return {
    path: path,
    label: String((meta && meta.description) || path),
    hint: String((meta && meta.hint) || ""),
    kind: kind,
    special: String((meta && meta._special) || ""),
    options: Array.isArray(meta && meta.options) ? meta.options : [],
    labels: Array.isArray(meta && meta.labels) ? meta.labels : [],
    min: Number(slider.min != null ? slider.min : 0),
    max: Number(slider.max != null ? slider.max : 100),
    step: Number(slider.step != null ? slider.step : kind === "int" ? 1 : 0.1),
  };
}

/** C24：按统一 spec 生成控件 HTML（带 id / aria 关联，开关为 role=switch）。 */
function renderControlHtml(spec, value, scope, id, hintId, labelId) {
  const described = hintId ? ' aria-describedby="' + hintId + '"' : "";
  const labelled = ' aria-labelledby="' + labelId + '"';
  const dataAttr = scope === "global" ? "data-global-path" : "data-path";
  const typeAttr = scope === "global" ? ' data-global-type="' + spec.kind + '"' : "";
  const base = ' id="' + id + '" ' + dataAttr + '="' + escapeHtml(spec.path) + '"' + typeAttr + labelled + described;
  if (spec.kind === "bool") {
    return (
      '<label class="switch"><input type="checkbox" role="switch"' +
      base + (value ? " checked" : "") + " />" +
      '<span class="slider"></span></label>'
    );
  }
  const special = String(spec.special || "");
  if (special === "select_provider" || special.startsWith("select_provider:")) {
    const kindName = special.split(":")[1] || "";
    const optionsHtml =
      kindName === "embedding" ? embeddingProviderOptions(value || "") : providerOptions(value || "");
    return "<select" + base + ">" + optionsHtml + "</select>";
  }
  if (spec.options && spec.options.length) {
    const opts = spec.options
      .map(function (option, index) {
        return (
          '<option value="' + escapeHtml(option) + '" ' +
          (option === value ? "selected" : "") + ">" +
          escapeHtml(spec.labels[index] || option) +
          "</option>"
        );
      })
      .join("");
    return "<select" + base + ">" + opts + "</select>";
  }
  if (spec.kind === "int" || spec.kind === "float") {
    const min = escapeHtml(spec.min);
    const max = escapeHtml(spec.max);
    const step = escapeHtml(spec.step);
    const shown = escapeHtml(value == null ? spec.min : value);
    const rawValue = Number(value == null ? spec.min : value);
    const lo = Number(spec.min);
    const hi = Number(spec.max);
    const fraction =
      hi > lo && Number.isFinite(rawValue)
        ? Math.min(1, Math.max(0, (rawValue - lo) / (hi - lo)))
        : 0;
    const pct = `${(fraction * 100).toFixed(2)}%`;
    return (
      '<span class="rs-slider" data-size="md" style="--pct: ' + pct + '">' +
      '<input type="range"' + base + ' class="rs-input" data-kind="' + spec.kind + '" min="' + min +
      '" max="' + max + '" step="' + step + '" value="' + shown + '" />' +
      '<span class="rs-track" aria-hidden="true"><span class="rs-fill"></span></span>' +
      '<span class="rs-thumb-pos" aria-hidden="true"><span class="rs-thumb"></span></span>' +
      "</span>" +
      '<span class="range-value" ' +
      (scope === "global" ? 'data-for-global="' : 'data-for="') +
      escapeHtml(spec.path) + '">' + shown + "</span>"
    );
  }
  if (spec.kind === "text") {
    return "<textarea" + base + ">" + escapeHtml(value || "") + "</textarea>";
  }
  if (spec.kind === "list") {
    const items = Array.isArray(value) ? value.join("\n") : "";
    return (
      '<textarea' + base + ' data-kind="list" placeholder="每行一个，或用逗号分隔">' +
      escapeHtml(items) +
      "</textarea>"
    );
  }
  if (spec.kind === "dict") {
    return (
      '<textarea' + base + ' data-kind="dict">' +
      escapeHtml(JSON.stringify(value || {}, null, 2)) +
      "</textarea>"
    );
  }
  return (
    '<input type="text"' + base + ' data-kind="str" value="' +
    escapeHtml(value || "") + '" />'
  );
}

/**
 * C24：统一字段渲染器（群配置与全局设置共用）。
 * label 用 for/id 关联，开关 role=switch，hint 用 aria-describedby，
 * 顺带修掉控件无可访问名称的问题。
 */
function renderField(spec, value, ctx) {
  const options = ctx || {};
  const scope = options.scope === "global" ? "global" : "group";
  const path = String(spec.path || "");
  const id = fieldControlId(path, scope);
  const hintId = spec.hint ? id + "-hint" : "";
  const labelId = id + "-label";
  const rowAttr = scope === "global" ? "data-global-row" : "data-row";
  const cond =
    scope === "global" && options.condition
      ? ' data-cond="' + escapeHtml(JSON.stringify(options.condition)) + '"'
      : "";
  const style = options.hidden ? ' style="display:none"' : "";
  const hint = spec.hint
    ? '<p class="row-hint" id="' + hintId + '">' + escapeHtml(cleanHint(spec.hint)) + "</p>"
    : "";
  return (
    '<div class="row form-row ' + rowLayout(spec.kind) + '" ' + rowAttr + '="' +
    escapeHtml(path) + '"' + cond + style + ">" +
    '<label id="' + labelId + '" for="' + id + '">' +
    escapeHtml(spec.label || path) +
    "</label>" +
    '<div class="control">' +
    renderControlHtml(spec, value, scope, id, hintId, labelId) +
    "</div>" +
    hint +
    "</div>"
  );
}

/** 设置行布局:开关行(右对齐)/ 行内行(下拉、滑块、短文本)/ 堆叠行(多行文本)。 */
function rowLayout(type) {
  if (type === "bool") return "row-switch";
  if (type === "text" || type === "list" || type === "dict") return "row-stack";
  if (type === "int" || type === "float") return "row-range";
  return "row-inline";
}

/** 组合当前群的三组配置表单，并重新绑定控件与 Tab 事件。 */
/** C50/axe：群配置 Tab 的 aria-controls 只在对应面板已渲染时指向有效 id。 */
function syncGroupTabAriaControls() {
  document.querySelectorAll("#group-tabs .tab").forEach((tab) => {
    const panelId = `gpanel-${tab.dataset.tab || ""}`;
    if (document.getElementById(panelId)) {
      tab.setAttribute("aria-controls", panelId);
    } else {
      tab.removeAttribute("aria-controls");
    }
  });
}

function renderGroupPanel() {
  const data = state.currentGroup;
  if (!data) return;
  const values = data.values || {};
  const independent = Boolean(data.independent);

  $("group-empty").classList.add("hidden");
  $("group-panel").classList.remove("hidden");
  $("group-name").textContent = data.name || "未命名群";
  $("group-id").textContent = String(data.group_id);
  bindAvatar($("group-avatar"), data.group_id, data.name || "");
  $("group-mini-name").textContent = data.name || "未命名群";
  $("group-mini-id").textContent = String(data.group_id);
  bindAvatar($("group-mini-avatar"), data.group_id, data.name || "");
  $("independent-toggle").checked = independent;
  refreshGroupSaveHint();
  // 按钮保持可点击：未勾选「独立配置」时点击会触发红闪抖动提示

  syncGroupMiniHead();
  const panels = FIELD_GROUPS.map((group) => {
    const fields = (data.fields || []).filter((field) =>
      field.path.startsWith(group.prefix)
    );
    const rows = fields
      .map((field) =>
        renderField(field, values[field.path], {
          scope: "group",
          hidden: !fieldVisible(field, values),
        })
      )
      .join("");
    return `<div class="tab-panel ${
      state.currentTab === group.tab ? "active" : ""
    }" id="gpanel-${escapeHtml(group.tab)}" role="tabpanel" aria-labelledby="gtab-${escapeHtml(
      group.tab
    )}" data-panel="${group.tab}"><h4>${escapeHtml(
      group.title
    )}</h4><div class="form-group section-card group-card">${rows}</div></div>`;
  }).join("");

  const blockPanel = `
    <div class="tab-panel ${state.currentTab === "user_block" ? "active" : ""}" data-panel="user_block">
      <h4>添加屏蔽</h4>
      <div class="group-card block-card">
        <p class="block-intro">只作用于本群，被屏蔽用户的消息会被直接忽略</p>
        <div class="block-form compact">
          <label class="block-field f-user"><span>用户 ID</span>
            <input id="group-block-user" class="input mono" placeholder="QQ 号或字母数字" /></label>
          <label class="block-field f-reason"><span>原因</span>
            <input id="group-block-reason" class="input" placeholder="例如：广告、刷屏" /></label>
          <label class="block-field f-time"><span>时长</span>
            <input id="group-block-duration" class="input mono" value="0" placeholder="0=永久，或 30m" /></label>
          <button id="group-block-add" class="primary block-submit" type="button">添加屏蔽</button>
        </div>
        <p class="block-tip">时长填 0 表示永久，也可以写 30m、2h、1d</p>
      </div>
      <h4>屏蔽记录</h4>
      <div class="group-card block-card">
        <div class="block-toolbar">
          <input id="group-block-search" class="input" placeholder="搜索用户 ID 或原因" aria-label="搜索本群屏蔽记录的用户 ID 或原因" />
          <button id="group-block-toggle" class="ghost small-btn" type="button">展开</button>
        </div>
        <div id="group-block-list" class="block-list collapsed" role="list" aria-label="本群屏蔽记录">
          <p class="muted small pad">加载中…</p>
        </div>
      </div>
    </div>`;

  $("group-form").innerHTML = panels + blockPanel;
  syncGroupTabAriaControls();
  bindFormEvents();
  switchTab(state.currentTab);
  ensureTabVisible("group-tabs");
  const groupAdd = $("group-block-add");
  if (groupAdd) groupAdd.addEventListener("click", () => void onBlockAddGroup());
  const groupSearch = $("group-block-search");
  if (groupSearch) {
    groupSearch.value = state.blockState.group.search;
    groupSearch.addEventListener("input", (event) => {
      state.blockState.group.search = event.target.value;
      if (event.target.value.trim()) state.blockState.group.expanded = true;
      renderGroupBlocks();
    });
  }
  const groupToggle = $("group-block-toggle");
  if (groupToggle) {
    groupToggle.addEventListener("click", () => {
      state.blockState.group.expanded = !state.blockState.group.expanded;
      renderGroupBlocks();
    });
  }
  if (state.currentTab === "user_block") void loadGroupBlocks();
}

/** 在下一帧将当前活动 Tab 滚入其横向滚动容器的可视范围。 */
function ensureTabVisible(containerId) {
  requestAnimationFrame(() => {
    const container = $(containerId);
    const el = document.querySelector(`#${containerId} .tab.active`);
    if (!container || !el) return;
    // r3.3t：只做 Tab 条横向滚动，绝不触发页面纵向滚动（scrollIntoView 会连带滚动页面）。
    const containerRect = container.getBoundingClientRect();
    const tabRect = el.getBoundingClientRect();
    if (tabRect.left < containerRect.left) {
      container.scrollLeft -= containerRect.left - tabRect.left;
    } else if (tabRect.right > containerRect.right) {
      container.scrollLeft += tabRect.right - containerRect.right;
    }
  });
}

/** 平滑滚动横向 Tab，使刚切换的分区落在容器中央。 */
function centerTab(tab) {
  if (!tab) return;
  const container = tab.closest(".tabs");
  if (!container) return;
  const containerRect = container.getBoundingClientRect();
  const tabRect = tab.getBoundingClientRect();
  const target =
    container.scrollLeft +
    (tabRect.left - containerRect.left) -
    (containerRect.width - tabRect.width) / 2;
  try {
    container.scrollTo({
      left: Math.max(0, target),
      behavior: prefersReducedMotion() ? "auto" : "smooth",
    });
  } catch (error) {
    container.scrollLeft = Math.max(0, target);
  }
}

/** C30/F-M5：系统开启「减少动态效果」时跳过 JS 动画。 */
function prefersReducedMotion() {
  // r62：线条风格零动效，恒按「减少动态效果」处理（Tab 切换/平滑滚动/宽度动画全关）。
  if (document.documentElement.dataset.skin === "lines") return true;
  return (
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

/** 通过移除并重加 CSS 类重新播放分区切换过渡动画。 */
function playTabSwitch(el) {
  if (!el) return;
  // C30：减少动效模式下不播放切换动画。
  if (prefersReducedMotion()) return;
  el.classList.remove("tab-switch");
  void el.offsetWidth;
  el.classList.add("tab-switch");
}

/** 更新群级配置 Tab 与对应内容面板的活动状态。 */
function switchTab(name) {
  state.currentTab = name;
  // r3.3t：切换 Tab 不再滚动页面；只切换面板，保持用户当前滚动位置。
  document.querySelectorAll("#group-tabs .tab").forEach((tab) => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.setAttribute("tabindex", active ? "0" : "-1");
  });
  document.querySelectorAll("#group-form .tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.dataset.panel === name);
  });
  if (typeof syncRangeFills === "function") {
    const activePanel = document.querySelector("#group-form .tab-panel.active");
    if (activePanel) syncRangeFills(activePanel);
  }
  if (name === "user_block") void loadGroupBlocks();
}

/** 保存按钮的未保存标记：data-dirty 供 CSS 画角标，title/aria-label 说明状态。 */
function setSaveDirty(buttonId, dirty) {
  const button = $(buttonId);
  if (!button) return;
  if (!button.dataset.baseTitle) {
    button.dataset.baseTitle = button.title || "保存";
    button.dataset.baseAria = button.getAttribute("aria-label") || "保存";
  }
  if ((button.dataset.dirty === "1") === Boolean(dirty)) return;
  if (dirty) {
    button.dataset.dirty = "1";
    button.title = "保存（有未保存的修改）";
    button.setAttribute("aria-label", "保存（有未保存的修改）");
  } else {
    delete button.dataset.dirty;
    button.title = button.dataset.baseTitle;
    button.setAttribute("aria-label", button.dataset.baseAria);
  }
}

/** 群配置的未保存提示行：未保存时优先显示修改项数，否则显示当前配置来源。 */
function refreshGroupSaveHint() {
  const data = state.currentGroup;
  const dirtyCount =
    state.groupDirtyPaths instanceof Set ? state.groupDirtyPaths.size : 0;
  setSaveDirty("save-group", dirtyCount > 0);
  const hint = $("save-hint");
  if (!hint) return;
  let nextText = "";
  if (!data) {
    nextText = "";
  } else if (dirtyCount > 0) {
    nextText = data.independent
      ? `有 ${dirtyCount} 项未保存的修改，点击右上角 ✓ 保存后生效`
      : `有 ${dirtyCount} 项未保存的修改，先打开「独立配置」再保存`;
  } else {
    nextText = data.independent
      ? "当前为本群独立配置，会覆盖全局对应项"
      : "当前跟随全局配置；改完后先打开「独立配置」再保存";
  }
  if (hint.textContent !== nextText) hint.textContent = nextText;
}

/** 全局设置的未保存提示行；传入 message 时显示该提示（保存中/已保存等）。 */
function refreshGlobalSaveHint(message) {
  const dirtyCount =
    state.globalDirtyPaths instanceof Set ? state.globalDirtyPaths.size : 0;
  setSaveDirty("save-global", Boolean(state.globalDirty));
  const hint = $("global-hint");
  if (!hint) return;
  if (typeof message === "string") {
    if (hint.textContent !== message) hint.textContent = message;
    return;
  }
  let nextText = "";
  if (!state.globalDirty) {
    nextText = "";
  } else {
    nextText = dirtyCount
      ? `有 ${dirtyCount} 项未保存的修改，点击右上角 ✓ 保存后生效`
      : "有未保存的修改，点击右上角 ✓ 保存后生效";
  }
  if (hint.textContent !== nextText) hint.textContent = nextText;
}

/** C24/F-M3：标记群表单有未保存的修改。 */
function markGroupDirty(path) {
  if (!(state.groupDirtyPaths instanceof Set)) state.groupDirtyPaths = new Set();
  if (path) state.groupDirtyPaths.add(String(path));
  refreshGroupSaveHint();
}

/** C24/F-M3：切群/切页前确认是否丢弃未保存的群配置修改。 */
async function confirmDiscardGroupEdits(action) {
  if (!(state.groupDirtyPaths instanceof Set) || !state.groupDirtyPaths.size) {
    return true;
  }
  if (!state.currentGroup) {
    state.groupDirtyPaths.clear();
    return true;
  }
  const ok = await askConfirm(
    "当前群有 " +
      state.groupDirtyPaths.size +
      " 项未保存的修改，" +
      (action || "离开") +
      "后将被丢弃。继续？",
    { danger: true, okText: "丢弃修改" }
  );
  if (ok) {
    state.groupDirtyPaths.clear();
    const data = state.currentGroup;
    if (data && data.savedValues) {
      data.values = JSON.parse(JSON.stringify(data.savedValues));
      renderGroupPanel();
    }
    refreshGroupSaveHint();
  }
  return ok;
}

/** 全局设置未保存修改：确认丢弃并清空本地编辑缓存（不带到下次进入）。 */
async function confirmDiscardGlobalEdits(action) {
  if (!state.globalDirty) return true;
  const dirtyPaths =
    state.globalDirtyPaths instanceof Set ? state.globalDirtyPaths : new Set();
  const count = dirtyPaths.size || 1;
  const ok = await askConfirm(
    "全局设置有 " +
      count +
      " 项未保存的修改，" +
      (action || "离开") +
      "后将被丢弃。继续？",
    { danger: true, okText: "丢弃修改" }
  );
  if (ok) {
    state.globalDirty = false;
    state.globalDirtyPaths = new Set();
    state.globalEditVersion = (state.globalEditVersion || 0) + 1;
    refreshGlobalSaveHint("");
  }
  return ok;
}

/** 将群级表单控件的修改同步回 state.currentGroup.values。 */
function bindFormEvents() {
  const form = $("group-form");
  form.querySelectorAll("[data-path]").forEach((input) => {
    const handler = () => {
      const path = input.dataset.path;
      if (!state.currentGroup) return;
      let value;
      if (input.type === "checkbox") {
        value = input.checked;
      } else if (input.type === "range") {
        value = Number(input.value);
        const label = form.querySelector(`.range-value[data-for="${path}"]`);
        if (label && label.textContent !== String(value)) label.textContent = value;
      } else {
        value = input.value;
      }
      state.currentGroup.values[path] = value;
      markGroupDirty(path);
      if (path === "active_reply.mode") {
        refreshConditionalRows();
      }
    };
    input.addEventListener("input", handler);
    input.addEventListener("change", handler);
  });
  // C32：控件生成后显式同步滑块着色，替代全局 MutationObserver。
  syncRangeFills(form);
}

/** 按当前群级配置值重新显示或隐藏与模式相关的字段行。 */
function refreshConditionalRows() {
  const data = state.currentGroup;
  if (!data) return;
  data.fields.forEach((field) => {
    const row = document.querySelector(`[data-row="${field.path}"]`);
    if (row) {
      row.style.display = fieldVisible(field, data.values) ? "" : "none";
    }
  });
}

/** 提示用户先开启群独立配置，不在跟随全局状态下执行写入操作。 */
function shakeIndependent() {
  const wrap = $("independent-toggle");
  if (!wrap) return;
  wrap.classList.remove("shake");
  void wrap.offsetWidth;
  wrap.classList.add("shake");
  setTimeout(() => wrap.classList.remove("shake"), 800);
  toast("当前未开启「独立配置」，请先开启后再保存或恢复", true);
}

/** 加载指定群配置，更新当前群状态并渲染可编辑的群面板。 */
async function openGroup(groupId) {
  // C24/F-M3：切换群前若有未保存修改，先让用户确认。
  if (
    String(groupId) !== String(state.currentGroupId || "") &&
    state.groupDirtyPaths instanceof Set &&
    state.groupDirtyPaths.size
  ) {
    const ok = await confirmDiscardGroupEdits("切换群");
    if (!ok) return;
  }
  // 先记录当前选择并更新目录选中态，再取后端权威配置；编辑值与全局值
  // 都复制成新对象，后续表单输入只改前端编辑副本，不会污染响应缓存。
  state.currentGroupId = String(groupId);
  // C3：只更新列表选中态与抽屉高亮，不重建抽屉群列表。
  renderGroupList();
  if (typeof syncDrawerActiveSelection === "function") {
    syncDrawerActiveSelection();
  }
  try {
    const data = await callApi("GET", `groups/${encodeURIComponent(groupId)}`);
    // 快速切换 A→B 时，A 的慢响应不能覆盖 B 的当前状态。
    if (state.currentGroupId !== String(groupId)) return;
    state.currentGroup = {
      ...data,
      values: { ...(data.values || {}) },
      // 服务端值快照：确认「丢弃修改」时回滚表单，避免把已丢弃的编辑再次保存。
      savedValues: JSON.parse(JSON.stringify(data.values || {})),
      global: { ...(data.global || {}) },
    };
    if (Array.isArray(data.providers) && data.providers.length) {
      state.providers = data.providers;
    }
    if (state.groupDirtyPaths instanceof Set) state.groupDirtyPaths.clear();
    renderGroupPanel();
  } catch (error) {
    if (state.currentGroupId === String(groupId)) {
      toastError(error, "加载群配置失败，请重试");
    }
  }
}

/** 校验本群处于独立模式后提交覆盖值，并刷新列表与面板状态。 */
async function saveGroup() {
  const data = state.currentGroup;
  if (!data) return;
  const independent = $("independent-toggle").checked;
  if (!independent) {
    // 跟随全局的群不保存覆盖项；通过视觉提示告诉用户先切换到独立模式。
    shakeIndependent();
    return;
  }
  const button = $("save-group");
  button.disabled = true;
  try {
    // 仅提交群级值与名称备注，成功后重新取目录和该群配置，确保页面展示
    // 的状态来自已持久化的数据，而不是仅沿用本地表单快照。
    await callApi("POST", `groups/${encodeURIComponent(data.group_id)}/save`, {
      independent: true,
      note: data.name || "",
      values: data.values,
    });
    toast("本群配置已保存");
    if (state.groupDirtyPaths instanceof Set) state.groupDirtyPaths.clear();
    setSaveDirty("save-group", false);
    await loadGroups(true);
    if (state.currentGroupId === String(data.group_id)) {
      await openGroup(data.group_id);
    }
  } catch (error) {
    toastError(error, "保存失败，请重试");
  } finally {
    // 保存结束必须恢复按钮；之前误用了未定义的 toggle，异常导致按钮永久禁用。
    button.disabled = false;
  }
}

/** 将当前群表单重置为 schema 默认值；更改仅在用户保存后写入。 */
async function resetGroup() {
  const data = state.currentGroup;
  if (!data) return;
  if (!$("independent-toggle").checked) {
    shakeIndependent();
    return;
  }
  // 模板规则：恢复默认会覆盖编辑，已有未保存修改时先确认。
  const dirtyCount =
    state.groupDirtyPaths instanceof Set ? state.groupDirtyPaths.size : 0;
  if (dirtyCount > 0) {
    const ok = await askConfirm(
      `用默认值覆盖当前 ${dirtyCount} 项未保存的修改？`,
      { danger: true, okText: "填入默认值" }
    );
    if (!ok) return;
  }
  (data.fields || []).forEach((field) => {
    data.values[field.path] = field.default;
    markGroupDirty(field.path);
  });
  renderGroupPanel();
  toast("已填入默认值，点击「保存」后生效");
}

/** 二次确认后删除群级覆盖配置，使指定群重新跟随全局值。 */
async function followGlobal(groupId) {
  const confirmed = await askConfirm(
    `删除该群的自有配置后，将改为跟随全局配置。继续？`,
    { danger: true, okText: "删除并跟随全局" }
  );
  if (!confirmed) return;
  try {
    await callApi("POST", `groups/${encodeURIComponent(groupId)}/reset`, {});
    toast("已取消独立配置，改为跟随全局");
    await loadGroups(true);
    await openGroup(groupId);
  } catch (error) {
    toastError(error, "操作失败，请重试");
  }
}

/* ------------------------------------------------------------------ */
/* 全局设置（按 _conf_schema.json 渲染）                                */
/* ------------------------------------------------------------------ */
/** 检查 schema 条件对象中的每个键值是否与当前配置区块相符。 */
function conditionOk(meta, scope) {
  if (!meta || !meta.condition) return true;
  return Object.entries(meta.condition).every(
    ([key, expected]) => scope && scope[key] === expected
  );
}

/** 需要从折叠卡片中提出、置顶独立显示的总开关路径（UI45）。 */
const PINNED_MASTER_PATHS = ["memory_rag.memory_control.enable"];

/** 把总开关行从折叠卡片搬出，放到当前 Tab 顶部独立卡片中。 */
function promotePinnedMasters(panel) {
  if (!panel) return;
  PINNED_MASTER_PATHS.forEach((path) => {
    const row = panel.querySelector(
      `.form-row[data-global-row="${path}"]`
    );
    if (!row) return;
    let card = panel.querySelector(
      `.pinned-master-card[data-pinned="${path}"]`
    );
    if (!card) {
      card = document.createElement("div");
      card.className = "form-group section-card group-card pinned-master-card";
      card.dataset.pinned = path;
      const heading = panel.querySelector(":scope > h4");
      if (heading) {
        panel.insertBefore(card, heading.nextSibling);
      } else {
        panel.insertBefore(card, panel.firstChild);
      }
    }
    card.appendChild(row);
  });
  panel.querySelectorAll("details.fold-card").forEach((item) => {
    if (!item.querySelector(".form-row")) item.remove();
  });
}

/** 递归渲染 schema 对象与字段行，并在初始状态隐藏条件字段。 */
/** 与记忆页面板重复的全局配置：只保留面板入口，避免两处改同一个值。 */
const HIDDEN_GLOBAL_PATHS = new Set([
  "memory_rag.memory_generation.auto_extract_enable",
  // 记忆修复设置已移到开发者选项的记忆修复卡片旁。
  "memory_rag.memory_generation.memory_kind_repair_confidence",
  "memory_rag.memory_generation.memory_kind_reverse_repair",
]);

/** 滑块数值原位编辑状态（r3.4s 改用原生数字输入，避免自绘键盘与页面滚动）。 */
let editingRangeValue = false;

/** 点击滑动控件旁的数值：原位切换成原生数字输入框编辑。 */
function startRangeValueEdit(span) {
  if (!span || editingRangeValue) return;
  const isGlobal = span.hasAttribute("data-for-global");
  const path = isGlobal
    ? span.getAttribute("data-for-global")
    : span.getAttribute("data-for");
  if (!path) return;
  const selector = isGlobal
    ? '#global-form input[type="range"][data-global-path]'
    : '#group-form input[type="range"][data-path]';
  const slider = Array.from(document.querySelectorAll(selector)).find((item) =>
    isGlobal ? item.dataset.globalPath === path : item.dataset.path === path
  );
  if (!slider) return;
  const min = Number(slider.min);
  const max = Number(slider.max);
  const kind = slider.dataset.kind || slider.dataset.globalType || "float";
  const original = span.textContent;
  const input = document.createElement("input");
  input.type = "number";
  input.className = "range-value-input";
  input.min = String(min);
  input.max = String(max);
  // 不按滑杆 step 取整，允许任意数值（最多 3 位小数）。
  input.step = "any";
  input.inputMode = "decimal";
  input.value = String(slider.value);
  editingRangeValue = true;
  span.classList.add("editing");
  span.textContent = "";
  span.appendChild(input);
  // r3.4s：只唤起键盘，不滚动页面。
  const editScrollY = Math.max(0, Number(window.scrollY) || 0);
  try {
    input.focus({ preventScroll: true });
  } catch (error) {
    input.focus();
  }
  input.select();
  requestAnimationFrame(() => {
    if (Math.abs(window.scrollY - editScrollY) > 1) {
      window.scrollTo(0, editScrollY);
    }
  });
  let done = false;
  const finish = (commit) => {
    if (done) return;
    done = true;
    editingRangeValue = false;
    span.classList.remove("editing");
    if (!commit) {
      span.textContent = original;
      return;
    }
    let value = Number(input.value);
    if (!Number.isFinite(value)) {
      span.textContent = original;
      return;
    }
    value = Math.min(max, Math.max(min, value));
    value = Math.round(value * 1000) / 1000;
    const display = String(value);
    const stepAttr = slider.getAttribute("step");
    slider.dataset.exactValue = display;
    slider.step = "any";
    slider.value = display;
    span.textContent = display;
    slider.dataset.programmaticEdit = "1";
    slider.dispatchEvent(new Event("input", { bubbles: true }));
    slider.dispatchEvent(new Event("change", { bubbles: true }));
    delete slider.dataset.programmaticEdit;
    if (stepAttr !== null) slider.setAttribute("step", stepAttr);
    else slider.removeAttribute("step");
    attachRangeExactListener(slider, path, isGlobal);
    // 显示层按类型规范化：int 显示整数，float 最多 3 位小数。
    span.textContent = kind === "int" ? String(Math.round(value)) : display;
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      finish(true);
    } else if (event.key === "Escape") {
      // C36/F-L4：只关闭数值编辑器，不连带关闭弹窗/抽屉。
      event.preventDefault();
      event.stopPropagation();
      finish(false);
    }
  });
  input.addEventListener("blur", () => finish(true));
}

/** 为滑块安装「拖拽时清理手输精确值 + 规范化显示」的监听（只装一次）。 */
function attachRangeExactListener(slider, path, isGlobal) {
  if (slider.dataset.exactListener === "1") return;
  slider.dataset.exactListener = "1";
  slider.addEventListener("input", () => {
    if (slider.dataset.programmaticEdit === "1") return;
    delete slider.dataset.exactValue;
    const numeric = Number(slider.value);
    if (!Number.isFinite(numeric)) return;
    const lo = Number(slider.min);
    const hi = Number(slider.max);
    let normalized = Math.min(hi, Math.max(lo, numeric));
    const kind = slider.dataset.kind || slider.dataset.globalType || "float";
    normalized =
      kind === "int"
        ? Math.round(normalized)
        : Math.round(normalized * 1000) / 1000;
    const label = isGlobal
      ? document.querySelector(`.range-value[data-for-global="${path}"]`)
      : document.querySelector(`.range-value[data-for="${path}"]`);
    if (label && label.textContent !== String(normalized)) {
      label.textContent = String(normalized);
    }
  });
}

/** 渲染全局表单时的 schema 区块。 */
function renderSchemaBlock(schema, scopeValues, prefix, inFold) {
  // 参考图 B:连续的叶子字段合成一张分组卡(.group-card);嵌套 object 的标题放在卡外上方并降一级
  let html = "";
  let rows = "";
  const flush = () => {
    if (!rows) return;
    // 折叠卡内部不再套一层 Field Container / 子卡片：字段行直接排在 .fold-body 里。
    html += inFold
      ? rows
      : `<div class="form-group section-card group-card">${rows}</div>`;
    rows = "";
  };
  for (const [key, meta] of Object.entries(schema)) {
    if (!meta || typeof meta !== "object") continue;
    // r30：只在控制台隐藏显式标记 console_invisible 的键（旧扁平兼容键、
    // 开发者提示词、TTL 强化、recall_slots 等）。
    // 注意不能用 invisible：老 schema 用它把原生配置页简化成两项，
    // 控制台仍需渲染这些区块（否则记忆生成/注入/评估与总开关会消失）。
    if (meta.console_invisible === true) continue;
    const path = prefix ? `${prefix}.${key}` : key;
    if (HIDDEN_GLOBAL_PATHS.has(path)) continue;
    if (meta.type === "object" && meta.items) {
      const child =
        scopeValues[key] && typeof scopeValues[key] === "object"
          ? scopeValues[key]
          : {};
      flush();
      // UI43：按标题改成折叠卡片，默认收起，减少首屏控件干扰。
      const foldHint = meta.hint
        ? `<span class="fold-hint">${escapeHtml(cleanHint(meta.hint))}</span>`
        : "";
      html += `<details class="fold-card" data-fold="${escapeHtml(
        path
      )}"><summary class="fold-head"><span class="fold-title">${escapeHtml(
        meta.description || key
      )}</span>${foldHint}</summary><div class="fold-body">${renderSchemaBlock(
        meta.items,
        child,
        path,
        true
      )}</div></details>`;
      continue;
    }
    // 条件字段也要渲染出来，只是默认隐藏：这样用户切换下拉时能立刻显示/隐藏
    const condition = meta.condition;
    const hasCondition =
      condition && typeof condition === "object" && Object.keys(condition).length > 0;
    const visible = !hasCondition || conditionOk(meta, scopeValues);
    rows += renderField(schemaMetaToSpec(meta, path), scopeValues[key], {
      scope: "global",
      hidden: !visible,
      condition: hasCondition ? condition : null,
    });
  }
  flush();
  return html;
}

/** r70/C4：条件行解析结果缓存（行元素 -> { condition, scopePath, deps }）。
 *  行被 innerHTML 重绘后对应条目由 WeakMap 自动回收，不会串用到新行。 */
const globalConditionCache = new WeakMap();

/** C4：只读取单个全局控件的当前值，不重建整份全局配置对象。 */
function globalConditionControlValue(input) {
  const type = input.dataset.globalType;
  if (type === "bool") return input.checked;
  if (type === "int" || type === "float") {
    return input.dataset.exactValue !== undefined
      ? Number(input.dataset.exactValue)
      : Number(input.value);
  }
  if (type === "list") {
    return input.value
      .split(/[\n,，]/)
      .map((item) => item.trim())
      .filter(Boolean);
  }
  if (type === "dict") {
    try {
      return JSON.parse(input.value || "{}");
    } catch (error) {
      return {};
    }
  }
  return input.value;
}

/** C4：只刷新受 changedPath 影响的条件行；显示状态未变化时不写 style。 */
function refreshGlobalConditions(changedPath) {
  const changedInput = changedPath
    ? document.querySelector(
        '#global-form [data-global-path="' + CSS.escape(changedPath) + '"]'
      )
    : null;
  const changedValue = changedInput
    ? globalConditionControlValue(changedInput)
    : undefined;
  document.querySelectorAll("#global-form [data-cond]").forEach((row) => {
    // r70：JSON.parse、scopePath 与依赖路径只在行首次参与刷新时计算，之后复用缓存。
    let cached = globalConditionCache.get(row);
    if (!cached) {
      let condition = {};
      try {
        condition = JSON.parse(row.dataset.cond || "{}");
      } catch (error) {
        condition = {};
      }
      const path = row.dataset.globalRow || "";
      const scopePath = path.split(".").slice(0, -1).join(".");
      cached = {
        condition,
        scopePath,
        deps: Object.keys(condition).map((key) =>
          scopePath ? `${scopePath}.${key}` : key
        ),
      };
      globalConditionCache.set(row, cached);
    }
    if (changedPath && !cached.deps.includes(changedPath)) return;
    const ok = Object.entries(cached.condition).every(([key, expected]) => {
      const depPath = cached.scopePath ? `${cached.scopePath}.${key}` : key;
      let value;
      if (changedPath && depPath === changedPath && changedInput) {
        value = changedValue;
      } else {
        const control = document.querySelector(
          '#global-form [data-global-path="' + CSS.escape(depPath) + '"]'
        );
        value = control ? globalConditionControlValue(control) : undefined;
      }
      return value === expected;
    });
    const next = ok ? "" : "none";
    if (row.style.display !== next) row.style.display = next;
  });
}

/** r70：绑定全局表单输入监听，更新滑块标签并及时刷新条件字段。
 *
 * 以前给 129 个字段逐个挂 3–5 个监听器（约 350–450 个）；现在只在 #global-form
 * 上挂 input/change 两个容器级委托，字段重绘后无需重新绑定。change 触发的条件
 * 刷新交给 80-bind-init.js 的 document 捕获兜底（原本就存在）。C4：条件刷新
 * 统一由 change 触发一次，并按变更路径只刷新受影响行、无变化不写 display。
 */
function bindGlobalInputs() {
  const form = $("global-form");
  if (!form) return;
  if (form.dataset.globalDelegate !== "1") {
    form.dataset.globalDelegate = "1";
    form.addEventListener("input", handleGlobalFieldInput);
    form.addEventListener("change", handleGlobalFieldChange);
  }
  syncMemoryMaster();
  // C32：控件生成后显式同步滑块着色，替代全局 MutationObserver。
  syncRangeFills(form);
}

/** r70：从全局表单事件里取出带 data-global-path 的控件。 */
function globalFieldTarget(event) {
  const target = event.target;
  if (!target || typeof target.closest !== "function") return null;
  const input = target.closest("[data-global-path]");
  if (!input) return null;
  const form = $("global-form");
  return form && form.contains(input) ? input : null;
}

/** r70：标记全局表单有未保存修改（原逐控件 markDirty 的逻辑，语义不变）。 */
function markGlobalFieldDirty(input) {
  state.globalDirty = true;
  state.globalEditVersion = (state.globalEditVersion || 0) + 1;
  if (!(state.globalDirtyPaths instanceof Set)) {
    state.globalDirtyPaths = new Set();
  }
  if (input.dataset.globalPath) {
    state.globalDirtyPaths.add(input.dataset.globalPath);
  }
  refreshGlobalSaveHint();
}

/** r70：input 事件：range 数值框实时同步并标记未保存（条件刷新交给 change）。 */
function handleGlobalFieldInput(event) {
  const input = globalFieldTarget(event);
  if (!input) return;
  if (input.type === "range") {
    const row = input.closest(".form-row");
    const label = row ? row.querySelector(".range-value") : null;
    if (label && label.textContent !== input.value) label.textContent = input.value;
  }
  markGlobalFieldDirty(input);
}

/** r70：change 事件：标记未保存并联动记忆总开关；条件刷新由 document 捕获兜底。 */
function handleGlobalFieldChange(event) {
  const input = globalFieldTarget(event);
  if (!input) return;
  markGlobalFieldDirty(input);
  const path = input.dataset.globalPath || "";
  if (path.endsWith("memory_control.enable") || path === "memory_rag.enable") {
    syncMemoryMaster();
  }
}

/** 记忆总开关：关闭时禁用记忆 RAG 下的其他控件。 */
function syncMemoryMaster() {
  const master =
    document.querySelector(
      '#global-form [data-global-path="memory_rag.memory_control.enable"]'
    ) ||
    document.querySelector('#global-form [data-global-path="memory_rag.enable"]');
  if (!master) return;
  const disabled = !master.checked;
  document
    .querySelectorAll('#global-form [data-global-path^="memory_rag."]')
    .forEach((input) => {
      if (input === master) return;
      input.disabled = disabled;
      const row = input.closest(".form-row");
      if (row) row.classList.toggle("disabled-row", disabled);
    });
}

/** 从加载的 schema 中提取可作为一级 Tab 的对象配置区块。 */
function globalSections() {
  return Object.entries(state.schema || {}).filter(
    ([, meta]) => meta && meta.type === "object" && meta.items
  );
}

/** 切换全局设置的活动 Tab 和相应配置面板。 */
function switchGlobalTab(key) {
  if (typeof closeFoldPopover === "function") closeFoldPopover(true);
  state.globalTab = key;
  // r3.3t：切换 Tab 不再滚动页面；只切换面板，保持用户当前滚动位置。
  document.querySelectorAll("#global-tabs .tab").forEach((tab) => {
    const active = tab.dataset.gtab === key;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.setAttribute("tabindex", active ? "0" : "-1");
  });
  document.querySelectorAll("#global-form .tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.dataset.gpanel === key);
  });
  if (typeof syncRangeFills === "function") {
    const activePanel = document.querySelector("#global-form .tab-panel.active");
    if (activePanel) syncRangeFills(activePanel);
  }
}

/** 依据 schema 渲染全局配置 Tab 和递归字段表单。 */
function renderGlobalForm() {
  if (typeof closeFoldPopover === "function") closeFoldPopover(true);
  const sections = globalSections();
  if (!sections.length) {
    $("global-tabs").innerHTML = "";
    $("global-form").innerHTML =
      '<p class="muted small pad">没有可用的配置 schema</p>';
    return;
  }

  $("global-tabs").innerHTML = sections
    .map(
      ([key, meta], index) => `
      <button class="tab ${index === 0 ? "active" : ""}" id="stab-${escapeHtml(
        key
      )}" data-gtab="${escapeHtml(key)}" role="tab" aria-controls="spanel-${escapeHtml(
        key
      )}" aria-selected="${index === 0 ? "true" : "false"}" tabindex="${index === 0 ? "0" : "-1"}">${icon(SECTION_ICONS[key] || "sliders")}${escapeHtml(meta.description || key)}</button>`
    )
    .join("");

  $("global-form").innerHTML = sections
    .map(([key, meta], index) => {
      const scope =
        state.globalValues[key] && typeof state.globalValues[key] === "object"
          ? state.globalValues[key]
          : {};
      const body = renderSchemaBlock(meta.items, scope, key);
      return `<div class="tab-panel ${
        index === 0 ? "active" : ""
      }" id="spanel-${escapeHtml(key)}" role="tabpanel" aria-labelledby="stab-${escapeHtml(
        key
      )}" data-gpanel="${escapeHtml(key)}"><h4>${escapeHtml(
        meta.description || key
      )}</h4>${body}</div>`;
    })
    .join("");

  document
    .querySelectorAll("#global-form .tab-panel")
    .forEach(promotePinnedMasters);
  bindGlobalInputs();
  const activeKey = sections.some(([key]) => key === state.globalTab)
    ? state.globalTab
    : sections[0][0];
  switchGlobalTab(activeKey);
  ensureTabVisible("global-tabs");
  // 表单重绘会丢掉动态提示，重绘后重新补上 Embedding 可用列表。
  decorateEmbeddingHint();
}

/** 递归提取 schema 默认值并复制数组/对象，避免共享引用被表单修改。 */
function schemaDefaults(schema) {
  const defaults = {};
  for (const [key, meta] of Object.entries(schema || {})) {
    if (!meta || typeof meta !== "object") continue;
    if (meta.type === "object" && meta.items) {
      defaults[key] = schemaDefaults(meta.items);
      continue;
    }
    const value = meta.default;
    defaults[key] =
      value && typeof value === "object" ? JSON.parse(JSON.stringify(value)) : value;
  }
  return defaults;
}

/** 从后端载入 schema、全局配置和 provider 选项后刷新设置表单。 */
async function loadGlobal() {
  const requestId = (state.globalLoadSeq || 0) + 1;
  state.globalLoadSeq = requestId;
  try {
    const data = await callApi("GET", "config");
    if (requestId !== state.globalLoadSeq) return;
    const serverValues = data.values || {};
    if (state.globalDirty) {
      // 保留用户编辑过的字段；其余字段仍接受最新服务端值。
      const dirtyPaths =
        state.globalDirtyPaths instanceof Set ? state.globalDirtyPaths : new Set();
      if (!dirtyPaths.size) return;
      const edited = collectGlobalValues();
      for (const path of dirtyPaths) {
        setPath(serverValues, path, getPath(edited, path));
      }
    }
    state.schema = data.schema || {};
    state.globalValues = serverValues;
    state.providers = data.providers || state.providers;
    state.embeddingProviders =
      data.embedding_providers || state.embeddingProviders;
    if (!state.globalDirty) {
      state.globalEditVersion = state.globalEditVersion || 0;
      state.globalDirtyPaths = new Set();
    }
    renderGlobalForm();
    if (state.globalDirty) {
      refreshGlobalSaveHint();
    } else {
      $("global-hint").textContent = "";
      setSaveDirty("save-global", false);
    }
  } catch (error) {
    if (requestId !== state.globalLoadSeq || state.globalDirty) return;
    $("global-tabs").innerHTML = "";
    $("global-form").innerHTML = `<p class="muted small pad">加载失败：${escapeHtml(
      error.message || "未知错误"
    )}，请刷新重试</p>`;
  }
}

/** 将编辑中的全局值重置为 schema 默认值，不在此处立即保存。 */
async function resetGlobalDefaults() {
  if (!state.schema || !Object.keys(state.schema).length) {
    toast("配置尚未加载完成，请稍候", true);
    return;
  }
  // 模板规则：恢复默认会覆盖编辑，已有未保存修改时先确认。
  if (state.globalDirty) {
    const dirtyCount =
      state.globalDirtyPaths instanceof Set ? state.globalDirtyPaths.size : 0;
    const ok = await askConfirm(
      dirtyCount
        ? `用默认值覆盖当前 ${dirtyCount} 项未保存的修改？`
        : "用默认值覆盖当前未保存的修改？",
      { danger: true, okText: "填入默认值" }
    );
    if (!ok) return;
  }
  state.globalValues = schemaDefaults(state.schema);
  state.globalDirty = true;
  state.globalDirtyPaths = new Set();
  state.globalEditVersion = (state.globalEditVersion || 0) + 1;
  renderGlobalForm();
  setSaveDirty("save-global", true);
  $("global-hint").textContent = "已填入默认值，点击「保存」后生效";
  toast("已填入默认值，点击「保存」后生效");
}

/** 从 DOM 控件重建完整嵌套配置对象，供服务端 schema 校验。 */
