(() => {
  let request;
  let drag;
  let suppressClickFor;

  document.addEventListener("pointerdown", (event) => {
    if (event.pointerType !== "mouse" || event.button !== 0 || drag) return;

    suppressClickFor = undefined;
    const rail = event.target.closest("[data-episode-gallery-rail], [data-season-navigation-rail]");
    if (!rail || rail.scrollWidth <= rail.clientWidth) return;
    drag = { rail, pointerId: event.pointerId, x: event.clientX, left: rail.scrollLeft, started: false };
  });

  document.addEventListener("pointermove", (event) => {
    if (drag?.pointerId !== event.pointerId) return;
    const { rail } = drag;
    if (!rail.isConnected) {
      drag = undefined;
      return;
    }

    const distance = event.clientX - drag.x;
    if (!drag.started) {
      // Небольшой порог позволяет отличить обычный клик от перетаскивания.
      // A small threshold distinguishes ordinary clicks from dragging.
      if (Math.abs(distance) < 6) return;
      rail.setPointerCapture(event.pointerId);
      rail.setAttribute("data-rail-dragging", "");
      drag.started = true;
      suppressClickFor = rail;
    }
    rail.scrollLeft = drag.left - distance;
  });

  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    document.addEventListener(type, (event) => {
      if (drag?.pointerId !== event.pointerId) return;
      drag.rail.removeAttribute("data-rail-dragging");
      drag = undefined;
    });
  }

  document.addEventListener("click", (event) => {
    if (!event.detail || !suppressClickFor?.contains(event.target)) return;
    suppressClickFor = undefined;
    event.preventDefault();
    event.stopPropagation();
  }, true);

  async function loadGallery() {
    const placeholder = document.querySelector("[data-episode-gallery-load]");
    if (!placeholder) return;
    const gallerySection = placeholder.closest("[data-episode-gallery]");
    const form = placeholder.closest("form");

    // Фрагмент страницы может обновиться, пока запрос к TMDB ещё выполняется.
    // The page fragment can refresh while the TMDB request is in progress.
    const body = new URLSearchParams({
      action: "load_episode_gallery",
      csrfmiddlewaretoken: form.elements.namedItem("csrfmiddlewaretoken").value,
    });
    request ??= fetch(form.getAttribute("action"), { method: "POST", body })
      .then(async (response) => {
        if (!response.ok || response.redirected) return null;
        const template = document.createElement("template");
        template.innerHTML = await response.text();
        return template.content.querySelector("[data-episode-gallery]");
      })
      .catch(() => null);

    const gallery = await request;
    if (!placeholder.isConnected) return;
    if (gallery) gallerySection.replaceWith(gallery.cloneNode(true));
    else if (gallerySection.querySelector("[data-episode-gallery-rail]")) placeholder.remove();
    else gallerySection.remove();
  }

  document.addEventListener("error", (event) => {
    if (event.target instanceof HTMLImageElement && event.target.closest("[data-episode-gallery-rail]")) {
      event.target.hidden = true;
    }
  }, true);

  loadGallery();
  document.addEventListener("media-detail-rendered", loadGallery);
})();
