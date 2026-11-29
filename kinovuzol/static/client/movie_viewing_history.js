(() => {
  function setup() {
    for (const toggle of document.querySelectorAll("[data-viewing-history-toggle], [data-media-lists-toggle], [data-torrent-links-toggle]")) {
      const dialog = document.getElementById(toggle.getAttribute("aria-controls"));
      if (!dialog) continue;

      toggle.addEventListener("click", () => dialog.showModal());
      dialog.addEventListener("click", (event) => {
        if (event.target !== dialog) return;

        const { left, right, top, bottom } = dialog.getBoundingClientRect();
        if (event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom) {
          dialog.close();
        }
      });
      dialog.addEventListener("close", () => {
        if (dialog.id === "torrent-links" && window.location.hash === "#torrent-links") {
          window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
        }
        toggle.focus({ preventScroll: true });
      });
      if (dialog.id === "torrent-links" && (dialog.hasAttribute("data-form-errors") || window.location.hash === "#torrent-links")) {
        dialog.showModal();
      }
    }
  }

  setup();
  document.addEventListener("media-detail-rendered", setup);
})();
