(() => {
  const layout = document.querySelector("[data-client-layout]");
  const toggle = layout?.querySelector("[data-sidebar-toggle]");
  if (!toggle) return;

  const storageKey = "jellytrack.sidebar.collapsed";
  for (const popoverToggle of layout.querySelectorAll("[data-sidebar-popover-toggle]")) {
    const popover = popoverToggle.popoverTargetElement;
    if (!popover) continue;
    function placePopover() {
      if (!popover.matches(":popover-open")) return;
      const button = popoverToggle.getBoundingClientRect();
      const gap = 8;
      const desktop = matchMedia("(min-width: 48rem)").matches;
      const viewport = document.documentElement;
      const left = desktop ? button.right + gap : button.left;
      const top = desktop ? button.top : button.bottom + gap;
      popover.style.left = `${Math.max(gap, Math.min(left, viewport.clientWidth - popover.offsetWidth - gap))}px`;
      popover.style.top = `${Math.max(gap, Math.min(top, viewport.clientHeight - popover.offsetHeight - gap))}px`;
    }

    popover.addEventListener("toggle", placePopover);
    window.addEventListener("resize", placePopover);
    window.addEventListener("scroll", placePopover, { capture: true, passive: true });

    if (popoverToggle.hasAttribute("data-sidebar-popover-hover")) {
      let hoverOpened = false;
      let closeTimer;

      popoverToggle.addEventListener("pointerenter", (event) => {
        window.clearTimeout(closeTimer);
        if (event.pointerType !== "mouse" || popover.matches(":popover-open")) return;
        hoverOpened = true;
        popover.showPopover({ source: popoverToggle });
        placePopover();
      });
      popover.addEventListener("pointerenter", () => window.clearTimeout(closeTimer));
      for (const element of [popoverToggle, popover]) {
        element.addEventListener("pointerleave", () => {
          if (!hoverOpened) return;
          window.clearTimeout(closeTimer);
          // Даём указателю пересечь зазор между кнопкой и меню.
          // Give the pointer time to cross the gap between the button and the menu.
          closeTimer = window.setTimeout(() => {
            if (!popover.contains(document.activeElement) && popover.matches(":popover-open")) popover.hidePopover();
          }, 250);
        });
      }
      popover.addEventListener("toggle", () => {
        if (!popover.matches(":popover-open")) {
          hoverOpened = false;
          window.clearTimeout(closeTimer);
        }
      });
    }
  }

  function setCollapsed(collapsed) {
    layout.toggleAttribute("data-nav-collapsed", collapsed);
    toggle.setAttribute("aria-expanded", String(!collapsed));
    const label = collapsed ? toggle.dataset.expandLabel : toggle.dataset.collapseLabel;
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
  }

  try {
    setCollapsed(localStorage.getItem(storageKey) === "true");
  } catch {
    setCollapsed(false);
  }

  toggle.addEventListener("click", () => {
    const collapsed = !layout.hasAttribute("data-nav-collapsed");
    setCollapsed(collapsed);
    try {
      localStorage.setItem(storageKey, String(collapsed));
    } catch {
      // Панель сворачивается и при запрете на запись в хранилище браузера.
      // The sidebar still collapses when browser storage is unavailable.
    }
  });
  toggle.hidden = false;
})();
