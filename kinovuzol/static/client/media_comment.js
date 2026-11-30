(() => {
  const invalidDialog = document.querySelector("#media-comment-dialog[data-comment-invalid]");
  invalidDialog?.showModal();

  let previewObserver;
  let resizePreview;

  function observePreview() {
    previewObserver?.disconnect();
    if (resizePreview) window.removeEventListener("resize", resizePreview);
    const text = document.querySelector("[data-media-comment-text]");
    if (!text) return;
    const cover = text.closest(".movie-cover");
    const controls = cover.querySelector("[data-media-list-controls]");
    const commentControls = cover.querySelector("[data-media-comment-controls]");
    const overview = cover.querySelector('[data-cover-text="overview"]');

    resizePreview = () => {
      // Высота зависит от расположения кнопок и переноса строк описания.
      // The available height depends on the control position and how the overview wraps.
      let maxHeight = "";
      if (controls && getComputedStyle(controls.parentElement).float !== "none") {
        const listRow = controls.getBoundingClientRect();
        const commentRow = commentControls.getBoundingClientRect();
        const preview = text.getBoundingClientRect();
        const gap = commentRow.top - preview.bottom;
        const available = listRow.top + (listRow.height - commentRow.height) / 2 - preview.top - gap;
        if (available >= 0) maxHeight = `${Math.floor(available)}px`;
      }
      if (text.style.maxHeight !== maxHeight) text.style.maxHeight = maxHeight;
      if (text.style.height !== maxHeight) text.style.height = maxHeight;
      if (text.clientHeight && text.scrollHeight > text.clientHeight) {
        text.tabIndex = 0;
      } else {
        text.removeAttribute("tabindex");
      }
    };
    previewObserver = new ResizeObserver(resizePreview);
    for (const element of [cover, text, commentControls, controls, controls?.parentElement, overview]) {
      if (element) previewObserver.observe(element);
    }
    window.addEventListener("resize", resizePreview);
    resizePreview();
  }

  observePreview();
  document.addEventListener("media-detail-rendered", observePreview);

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-comment-open], [data-comment-close]");
    if (!button) return;
    const dialog = document.getElementById("media-comment-dialog");
    if (!dialog) return;
    event.preventDefault();
    if (button.hasAttribute("data-comment-close")) {
      dialog.close();
    } else if (!dialog.open) {
      dialog.showModal();
    }
  });
})();
