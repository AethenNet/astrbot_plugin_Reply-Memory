/* ActiveReply 控制台 · 独立配置状态切换按钮适配（来自 astrbot-plugin-ui-template） */
/* 「独立配置」切换按钮。对外仍提供 .checked 和 change 事件，控制台业务逻辑保持不变。 */
(function () {
  "use strict";
  var button = document.getElementById("independent-toggle");
  if (!button) return;
  var root = document.documentElement;
  var value = false, shown = false, clickedAt = 0, timer = 0, morph = null;
  var paths = {};

  function iconPath(name) {
    if (!paths[name]) {
      paths[name] = fetch("./assets/icons/i-" + name + ".svg").then(function (r) { return r.text(); }).then(function (text) {
        var doc = new DOMParser().parseFromString(text, "image/svg+xml");
        return svgToPathData(doc);
      });
    }
    return paths[name];
  }
  function setIcon(name) {
    var span = document.createElement("span");
    span.className = "icon stateful-icon icon-" + name;
    span.setAttribute("aria-hidden", "true");
    button.querySelector(".stateful-icon").replaceWith(span);
  }
  function morphIcon(from, to) {
    Promise.all([import(new URL("./vendor/morphicons/dom.js", document.baseURI).href), iconPath(from), iconPath(to)]).then(function (r) {
      if (button.dataset.icon !== to) return;
      var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("class", "icon morph-icon stateful-icon");
      svg.setAttribute("viewBox", "0 0 24 24");
      svg.setAttribute("aria-hidden", "true");
      var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", r[1]);
      svg.appendChild(path);
      button.querySelector(".stateful-icon").replaceWith(svg);
      if (morph) { try { morph.destroy(); } catch (e) {} }
      morph = r[0].createMorph(path, r[1]);
      morph.morphTo(r[2]);
    }).catch(function () { setIcon(to); });
  }
  function render() {
    if (value === shown) return;
    shown = value;
    var from = button.dataset.icon, to = value ? "unlink" : "link";
    var animate = Date.now() - clickedAt < 20000 && root.dataset.skin !== "lines" &&
      !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    clickedAt = 0;
    button.dataset.state = value ? "on" : "off";
    button.dataset.icon = to;
    button.setAttribute("aria-label", value ? "已独立，点击跟随全局" : "开启独立配置");
    button.title = value ? "当前是独立配置，点击可恢复跟随全局" : "为这个群单独覆盖插件全局配置";
    if (animate) morphIcon(from, to); else setIcon(to);
    clearTimeout(timer);
    button.classList.toggle("is-expanded", animate);
    if (animate) timer = setTimeout(function () { button.classList.remove("is-expanded"); }, 1800);
  }
  Object.defineProperty(button, "checked", {
    get: function () { return value; },
    set: function (next) {
      value = !!next;
      button.setAttribute("aria-pressed", value ? "true" : "false");
      /* 等业务代码处理完（例如取消关闭、弹确认框）再画，避免闪一下。 */
      queueMicrotask(render);
    }
  });
  button.addEventListener("click", function () {
    clickedAt = Date.now();
    button.checked = !value;
    button.dispatchEvent(new Event("change", { bubbles: true }));
  });
})();
