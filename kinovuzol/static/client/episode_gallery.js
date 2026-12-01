(() => {
  let request;

  async function loadGallery() {
    const placeholder = document.querySelector("[data-episode-gallery-load]");
    if (!placeholder) return;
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
    if (gallery) placeholder.replaceWith(gallery.cloneNode(true));
    else placeholder.remove();
  }

  document.addEventListener("error", (event) => {
    if (event.target instanceof HTMLImageElement && event.target.closest("[data-episode-gallery]")) {
      event.target.hidden = true;
    }
  }, true);

  loadGallery();
  document.addEventListener("media-detail-rendered", loadGallery);
})();
