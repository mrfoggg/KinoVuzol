(() => {
  const layout = document.querySelector("[data-client-layout]");
  const toggle = layout?.querySelector("[data-sidebar-toggle]");
  if (!toggle) return;

  const storageKey = "jellytrack.sidebar.collapsed";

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
