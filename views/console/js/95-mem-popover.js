/* ActiveReply 控制台 · 记忆详情浮层（UI45；灵动 / 线条共用） */
(function () {
  "use strict";

  let pop = null;
  let popRow = null;
  let sc = null;
  let bar = null;
  let thumb = null;
  const hideTimer = { id: 0 };
  const scrollMetrics = window.AreplyPopover.createMetrics();
  const syncScheduler = window.AreplyPopover.createScheduler(() => sync());
  let sizeObserver = null;

  function isLingdong() {
    return document.documentElement.dataset.skin === "lingdong";
  }

  function sync(refresh) {
    if (!pop || !sc) return;
    window.AreplyPopover.syncScrollbar({
      host: pop,
      scrollEl: sc,
      metrics: scrollMetrics,
      refresh: refresh === true,
      timer: hideTimer,
      active: true,
      clearTimerWhenHidden: false,
      roundEdges: true,
      hostHeight: 0,
      ensureBar: () => {
        if (!bar) {
          const created = window.AreplyPopover.createScrollbar();
          bar = created.bar;
          thumb = created.thumb;
        }
        return { bar, thumb };
      },
      hideBar: () => {
        if (bar) bar.classList.remove("is-visible");
      },
    });
  }

  function place(p, row) {
    window.AreplyPopover.place(p, row, {
      scrollEl: sc,
      viewportFallback: false,
      maxHeightRatio: 0.7,
      capInitialByViewport: false,
      roundMaxHeight: true,
      capDesired: false,
      maxHeightPad: 16,
      roundTop: true,
      toggleAboveBeforeHeight: false,
      revealHost: false,
      openHost: false,
    });
  }

  window.closeMemPop = function (now) {
    if (!pop) return;
    const p = pop;
    const r = popRow;
    const b = bar;
    const hadFocus = p.contains(document.activeElement);
    pop = null;
    popRow = null;
    sc = null;
    bar = null;
    thumb = null;
    clearTimeout(hideTimer.id);
    syncScheduler.cancel();
    if (sizeObserver) {
      sizeObserver.disconnect();
      sizeObserver = null;
    }
    window.AreplyPopover.invalidateMetrics(scrollMetrics);
    if (r) {
      r.classList.remove("mem-open");
      const t = r.querySelector(".mem-toggle");
      if (t) {
        t.classList.remove("open");
        t.setAttribute("aria-expanded", "false");
      }
    }
    b && b.remove();
    p.classList.remove("is-open", "can-scroll-up", "can-scroll-down");
    // 线条皮肤不做 200ms 灵动退场延迟，关闭时立即移除并保留焦点恢复。
    if (now || !isLingdong()) p.remove();
    else setTimeout(() => p.remove(), 200);
    if (hadFocus && r && r.isConnected) {
      const t = r.querySelector(".mem-toggle");
      if (t) {
        try {
          t.focus({ preventScroll: true });
        } catch (error) {
          t.focus?.();
        }
      }
    }
  };

  window.openMemPop = function (row, id) {
    if (popRow === row) {
      closeMemPop();
      return;
    }
    closeMemPop(true);
    const html = ragDetailHtml.get(String(id));
    if (!html) return;
    const p = document.createElement("div");
    p.className = "collapse-popover mem-popover";
    p.setAttribute("role", "dialog");
    p.setAttribute("aria-modal", "false");
    p.setAttribute("aria-label", "记忆详情 #" + id);
    p.tabIndex = -1;
    p.innerHTML =
      '<div class="collapse-scroll"><div class="mem-detail-body mem-pop-body">' +
      html +
      "</div></div>";
    p.addEventListener("click", (event) => {
      const target =
        event.target && event.target.closest
          ? event.target.closest(
              "[data-detail], [data-source], [data-delete], [data-archive], [data-unarchive], [data-purge]"
            )
          : null;
      if (!target) return;
      if (target.dataset.detail !== undefined) {
        closeMemPop(true);
        showMemory(target.dataset.detail);
      } else if (target.dataset.source !== undefined) {
        closeMemPop(true);
        showSource(target.dataset.source);
      } else if (target.dataset.delete !== undefined) {
        deleteMemory(target.dataset.delete);
      } else if (target.dataset.archive !== undefined) {
        archiveMemory(target.dataset.archive);
      } else if (target.dataset.unarchive !== undefined) {
        unarchiveMemory(target.dataset.unarchive);
      } else if (target.dataset.purge !== undefined) {
        purgeMemory(target.dataset.purge);
      }
    });
    document.body.appendChild(p);
    pop = p;
    popRow = row;
    sc = p.firstElementChild;
    sc.addEventListener("scroll", syncScheduler.schedule, { passive: true });
    row.classList.add("mem-open");
    const toggle = row.querySelector(".mem-toggle");
    if (toggle) {
      toggle.classList.add("open");
      toggle.setAttribute("aria-expanded", "true");
    }
    place(p, row);
    window.AreplyPopover.invalidateMetrics(scrollMetrics);
    if (sizeObserver) sizeObserver.disconnect();
    sizeObserver = window.AreplyPopover.observeSize(sc, p, () => {
      if (!pop || !sc) return;
      window.AreplyPopover.invalidateMetrics(scrollMetrics);
      syncScheduler.schedule();
    });
    scrollMetrics.cacheable = Boolean(sizeObserver);
    void p.offsetWidth;
    p.classList.add("is-open");
    requestAnimationFrame(() => sync());
    setTimeout(() => sync(true), 240);
    try {
      p.focus({ preventScroll: true });
    } catch (error) {
      p.focus?.();
    }
  };

  document.addEventListener(
    "pointerdown",
    (event) => {
      if (!pop) return;
      if (pop.contains(event.target) || (popRow && popRow.contains(event.target))) {
        return;
      }
      closeMemPop();
    },
    true
  );
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeMemPop();
  });
  window.addEventListener("resize", () => closeMemPop(true));
  document.addEventListener(
    "scroll",
    (event) => {
      if (!pop || pop.contains(event.target)) return;
      // 引导步骤会自动 scrollIntoView 目标，期间保留浮层供下一步定位。
      const tour = document.getElementById("tour-root");
      if (tour && !tour.hidden) return;
      closeMemPop();
    },
    true
  );
  document.addEventListener(
    "click",
    (event) => {
      if (!pop) return;
      const nav =
        event.target && event.target.closest
          ? event.target.closest(
              ".nav-item,.bt-tab,#drawer-settings,#drawer-manage-groups"
            )
          : null;
      if (nav) closeMemPop(true);
    },
    true
  );
})();
