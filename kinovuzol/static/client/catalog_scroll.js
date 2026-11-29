(() => {
  let observer;

  function setup() {
    observer?.disconnect();
    const results = document.querySelector("[data-catalog-results]");
    const items = results?.querySelector("[data-catalog-items]");
    if (!items) return;

    let loading = false;
    const currentObserver = "IntersectionObserver" in window
      ? new IntersectionObserver((entries) => {
          if (entries.some((entry) => entry.isIntersecting)) loadNext();
        }, { rootMargin: "320px" })
      : null;

    observer = currentObserver;

    function observeNext() {
      const next = results.querySelector("[data-catalog-next]");
      if (next) currentObserver?.observe(next);
    }

    async function loadNext() {
      const next = results.querySelector("[data-catalog-next]");
      if (!next || loading) return;

      const status = results.querySelector("[data-catalog-status]");
      const pagination = next.closest("[data-catalog-pagination]");
      loading = true;
      currentObserver?.unobserve(next);
      status.textContent = status.dataset.loading;
      try {
        const response = await fetch(next.href, { headers: { "X-Catalog-Fragment": "1" } });
        if (!response.ok || response.redirected) throw new Error();
        const fragment = new DOMParser().parseFromString(await response.text(), "text/html");
        if (!results.isConnected) return;
        const more = fragment.querySelector("[data-catalog-items]");
        if (!more) throw new Error();

        const previousLetter = Array.from(items.querySelectorAll("[data-catalog-letter]")).at(-1)?.dataset.catalogLetter;
        const nextLetter = more.firstElementChild;
        if (previousLetter && nextLetter?.dataset.catalogLetter === previousLetter) nextLetter.remove();

        items.append(...more.children);
        const nextPagination = fragment.querySelector("[data-catalog-pagination]");
        nextPagination?.querySelector("a:not([data-catalog-next])")?.remove();
        if (nextPagination?.querySelector("[data-catalog-next]")) {
          pagination.replaceWith(nextPagination);
          observeNext();
        } else {
          pagination.remove();
        }
      } catch {
        status.textContent = status.dataset.error;
      } finally {
        loading = false;
      }
    }

    results.addEventListener("click", (event) => {
      const next = event.target.closest("[data-catalog-next]");
      if (!next || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;

      event.preventDefault();
      loadNext();
    });
    observeNext();
  }

  setup();
  document.addEventListener("media-detail-rendered", setup);
})();
