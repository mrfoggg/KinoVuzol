(() => {
  function setup() {
    for (const toggle of document.querySelectorAll("[data-image-gallery-toggle]")) {
      const gallery = document.getElementById(toggle.getAttribute("aria-controls"));
      if (!gallery) continue;

      toggle.addEventListener("click", () => gallery.showModal());
      gallery.addEventListener("click", (event) => {
        if (event.target !== gallery) return;

        const { left, right, top, bottom } = gallery.getBoundingClientRect();
        if (event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom) {
          gallery.close();
        }
      });
      gallery.addEventListener("close", () => toggle.focus({ preventScroll: true }));
    }
  }

  setup();
  document.addEventListener("media-detail-rendered", setup);
})();
