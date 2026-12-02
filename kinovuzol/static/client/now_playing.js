(() => {
  function setupViewingDialog() {
    const viewingDialog = document.querySelector("[data-viewing-dialog]");
    if (!viewingDialog || viewingDialog.dataset.initialized) return;

    viewingDialog.dataset.initialized = "true";
    let opener;
    for (const toggle of document.querySelectorAll("[data-viewing-dialog-toggle]")) {
      toggle.addEventListener("click", () => {
        opener = toggle;
        viewingDialog.showModal();
      });
    }
    viewingDialog.querySelector("[data-viewing-dialog-close]").addEventListener("click", () => viewingDialog.close());
    viewingDialog.addEventListener("close", () => opener?.focus({ preventScroll: true }));
  }

  setupViewingDialog();
  document.addEventListener("media-detail-rendered", setupViewingDialog);

  const container = document.querySelector("[data-now-playing-url]");
  if (!container) return;

  let detail;
  const url = new URL(container.dataset.nowPlayingUrl, window.location.href);
  let previousMarkup = "";
  let sidebarPlayback;
  let detailPlayback;
  let positionAge = 0;
  let syncedAt = 0;
  let commandPending = false;
  const trickplayTiles = new Map();
  let trickplayFrame;
  let episodeFrame;
  let hoverPoint;
  let hoverRequest;
  let hoverFrame;
  let hoverTimer;

  const followKey = "jellytrack.followPlayback";
  const lastPlaybackKey = "jellytrack.lastFollowedPlayback";

  function followPlayback() {
    const checkbox = container.querySelector("[data-follow-playback]");
    if (!checkbox) {
      window.sessionStorage.removeItem(lastPlaybackKey);
      return;
    }
    checkbox.checked = window.localStorage.getItem(followKey) === "1";
    if (
      !checkbox.checked || document.hidden || sidebarPlayback.dataset.playbackPaused === "true"
      || document.querySelector("dialog[open], [data-preview-mode]:not([hidden])")
    ) return;

    const destination = new URL(container.querySelector("[data-playback-link]").href);
    if (destination.origin !== window.location.origin) return;
    if (window.sessionStorage.getItem(lastPlaybackKey) === destination.pathname) return;

    // Запоминаем переход на вкладку, чтобы дальше можно было свободно переходить по каталогу.
    // Remember the navigation per tab so the user can keep browsing the catalog afterward.
    window.sessionStorage.setItem(lastPlaybackKey, destination.pathname);
    if (destination.pathname !== window.location.pathname) window.location.assign(destination.href);
  }

  container.addEventListener("change", (event) => {
    const checkbox = event.target;
    if (!checkbox.matches("[data-follow-playback]")) return;
    try {
      window.localStorage.setItem(followKey, checkbox.checked ? "1" : "0");
      window.sessionStorage.removeItem(lastPlaybackKey);
      followPlayback();
    } catch {
      checkbox.checked = false;
    }
  });

  const notification = document.querySelector("[data-playback-notification]");
  const notificationMessage = notification.querySelector("[data-playback-notification-message]");
  notification.querySelector("[data-playback-notification-close]").addEventListener("click", () => {
    notification.hidden = true;
  });

  function showPlaybackError(message) {
    notification.hidden = false;
    notificationMessage.textContent = message;
  }

  container.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches("[data-playback-command]")) return;

    event.preventDefault();
    if (commandPending || !event.submitter) return;
    const button = event.submitter;
    const body = new FormData(form);
    body.set("command", button.value);
    commandPending = button.disabled = true;
    notification.hidden = true;
    notificationMessage.textContent = "";
    try {
      const response = await fetch(form.action, { method: "POST", body, redirect: "error" });
      if (!response.ok) {
        const data = await response.json();
        showPlaybackError(data.error || form.dataset.error);
      }
    } catch {
      showPlaybackError(form.dataset.error);
    } finally {
      commandPending = button.disabled = false;
    }
  });

  function formatPlaybackTime(position) {
    const hours = Math.floor(position / 3600);
    const minutes = Math.floor(position / 60) % 60;
    const seconds = String(position % 60).padStart(2, "0");
    return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${seconds}` : `${minutes}:${seconds}`;
  }

  function paintPosition(playback) {
    if (!playback) return;

    const counter = playback.querySelector("[data-playback-counter]");
    const bar = playback.querySelector("progress");
    const basePosition = Number(playback.dataset.playbackPosition);
    const elapsed = playback.dataset.playbackPaused === "true"
      ? 0
      : positionAge + (performance.now() - syncedAt) / 1000;
    const position = Math.floor(Math.min(basePosition + elapsed, bar?.max ?? Infinity));
    counter.textContent = formatPlaybackTime(position);
    if (bar) bar.value = position;
  }

  async function loadTrickplayFrame(data, reuseCurrent = true) {
    if (!data?.trickplayUrl) return;
    const { trickplayUrl, trickplayWidth, trickplayHeight, trickplayX, trickplayY } = data;
    const key = [trickplayUrl, trickplayWidth, trickplayHeight, trickplayX, trickplayY].join(" ");
    if (reuseCurrent && trickplayFrame?.key === key) return trickplayFrame;

    try {
      // Один лист содержит много кадров и используется повторно при обновлении позиции.
      // One sheet contains multiple frames and is reused as the playback position changes.
      let tile = trickplayTiles.get(trickplayUrl);
      if (!tile) {
        const image = new Image();
        image.src = trickplayUrl;
        tile = image.decode().then(() => image);
        trickplayTiles.set(trickplayUrl, tile);
        if (trickplayTiles.size > 3) trickplayTiles.delete(trickplayTiles.keys().next().value);
      }
      const [width, height, x, y] = [trickplayWidth, trickplayHeight, trickplayX, trickplayY].map(Number);
      const image = await tile;
      if (x + width > image.naturalWidth || y + height > image.naturalHeight) return;
      const canvas = document.createElement("canvas");
      canvas.width = width;
      canvas.height = height;
      canvas.getContext("2d").drawImage(image, x, y, width, height, 0, 0, width, height);
      const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg"));
      if (blob) return { key, url: URL.createObjectURL(blob), width, height };
    } catch {
      trickplayTiles.delete(trickplayUrl);
      // При ошибке оставляем обычную миниатюру и повторяем загрузку при следующем опросе.
      // Keep the regular thumbnail on failure and retry on the next poll.
    }
  }

  function paintEpisodeFrame(button, frame, hover, data) {
    if (!button?.isConnected) return;
    const fallback = button.querySelector("img");
    const preview = button.querySelector("[data-episode-trickplay-image]");
    const overlay = button.querySelector("[data-episode-trickplay-hover]");
    const placeholder = !frame && !fallback.hasAttribute("src") && Boolean(data?.trickplayUrl);
    fallback.hidden = Boolean(frame);
    preview.hidden = !frame && !placeholder;
    preview.style.visibility = placeholder ? "hidden" : "";
    button.hidden = preview.hidden && !fallback.hasAttribute("src");
    button.disabled = placeholder && !hover;
    if (!preview.hidden) {
      preview.width = frame?.width ?? Number(data.trickplayWidth);
      preview.height = frame?.height ?? Number(data.trickplayHeight);
      preview.style.aspectRatio = `${preview.width} / ${preview.height}`;
    }
    if (frame) {
      if (preview.getAttribute("src") !== frame.url) preview.src = frame.url;
    } else {
      preview.removeAttribute("src");
    }
    overlay.hidden = !hover;
    if (hover && overlay.getAttribute("src") !== hover.url) overlay.src = hover.url;
    if (!hover) overlay.removeAttribute("src");
    if (hover || frame) button.dataset.imageSrc = (hover || frame).url;
    else delete button.dataset.imageSrc;
  }

  function paintDetailFrame() {
    const data = detailPlayback?.dataset;
    const live = detailPlayback?.hasAttribute("data-playback-position") ? trickplayFrame : undefined;
    paintEpisodeFrame(episodeFrame, live, hoverFrame, data);

    const image = detailPlayback?.querySelector("[data-movie-playback-image]");
    if (!image?.isConnected) return;
    const background = image.closest("[data-media-detail]")
      ?.querySelector("[data-cover-background]:not([hidden])");
    const frame = hoverFrame || live;
    const source = frame?.url || background?.getAttribute("src") || image.dataset.fallback;
    if (source && image.getAttribute("src") !== source) image.src = source;
    if (!source) image.removeAttribute("src");
    // Размер миниатюры сохраняется, чтобы полоса прогресса не смещалась под указателем.
    // Keep the thumbnail size stable so the progress bar stays under the pointer.
    image.width = Number(data.trickplayWidth) || 320;
    if (data.trickplayHeight) {
      image.height = Number(data.trickplayHeight);
      image.style.aspectRatio = `${image.width} / ${image.height}`;
      image.style.objectFit = "cover";
    }
    image.hidden = !source && !data.trickplayUrl;
    image.style.visibility = source ? "" : "hidden";
  }

  function clearHoverFrame() {
    if (!hoverRequest) return;
    window.clearTimeout(hoverTimer);
    hoverRequest = undefined;
    const previous = hoverFrame;
    hoverFrame = undefined;
    paintDetailFrame();
    if (previous) URL.revokeObjectURL(previous.url);
  }

  function clearTrickplayHover() {
    if (hoverPoint) hoverPoint.area.querySelector("[data-progress-hover-time]").hidden = true;
    hoverPoint = undefined;
    clearHoverFrame();
  }

  function previewDetailAt(area, clientX, clientY) {
    const data = detailPlayback?.dataset;
    const bar = area.querySelector("progress");
    const bounds = bar.getBoundingClientRect();
    if (!bounds.width) return;

    const fraction = Math.max(0, Math.min(1, (clientX - bounds.left) / bounds.width));
    const offset = getComputedStyle(bar).direction === "rtl" ? 1 - fraction : fraction;
    const position = offset * bar.max;
    hoverPoint = { area, clientX, clientY };
    const tooltip = area.querySelector("[data-progress-hover-time]");
    tooltip.textContent = formatPlaybackTime(Math.floor(position));
    tooltip.hidden = false;
    const margin = Math.min(tooltip.offsetWidth / 2, bounds.width / 2);
    tooltip.style.left = `${Math.max(margin, Math.min(bounds.width - margin, fraction * bounds.width))}px`;
    if (!data?.trickplayUrl) {
      clearHoverFrame();
      return;
    }

    const columns = Number(data.trickplayColumns);
    const perSheet = columns * Number(data.trickplayRows);
    const frame = Math.min(Math.floor(position * 1000 / Number(data.trickplayInterval)), Number(data.trickplayCount) - 1);
    const tile = new URL(data.trickplayUrl, window.location.href);
    tile.searchParams.set("index", Math.floor(frame / perSheet));
    const cell = frame % perSheet;
    const key = `${tile.pathname}:${frame}`;
    if (hoverRequest?.key === key) return;
    if (hoverRequest && hoverRequest.path !== tile.pathname) clearHoverFrame();
    const request = { key, path: tile.pathname };
    hoverRequest = request;
    window.clearTimeout(hoverTimer);
    hoverTimer = window.setTimeout(async () => {
      const preview = await loadTrickplayFrame({
        ...data, trickplayUrl: tile.pathname + tile.search,
        trickplayX: (cell % columns) * Number(data.trickplayWidth),
        trickplayY: Math.floor(cell / columns) * Number(data.trickplayHeight),
      }, false);
      if (hoverRequest !== request) {
        if (preview) URL.revokeObjectURL(preview.url);
        return;
      }
      const previous = hoverFrame;
      hoverFrame = preview;
      paintDetailFrame();
      if (previous) URL.revokeObjectURL(previous.url);
    }, 60);
  }

  document.addEventListener("pointermove", event => {
    const area = detailPlayback?.querySelector("[data-progress-hover]");
    if (area?.contains(event.target) && event.pointerType !== "touch") {
      previewDetailAt(area, event.clientX, event.clientY);
    } else {
      clearTrickplayHover();
    }
  });

  document.addEventListener("pointerout", event => {
    const area = hoverPoint?.area;
    const staysInside = event.relatedTarget instanceof Node && area?.contains(event.relatedTarget);
    if (area?.isConnected && area.contains(event.target) && !staysInside) clearTrickplayHover();
  });
  document.addEventListener("pointercancel", clearTrickplayHover);
  window.addEventListener("blur", clearTrickplayHover);

  async function updateTrickplay() {
    const button = detailPlayback?.dataset.trickplayUrl
      ? detailPlayback.closest("[data-media-detail]")?.querySelector("[data-episode-playback-frame]")
      : null;
    if (episodeFrame !== button) {
      clearTrickplayHover();
      paintEpisodeFrame(episodeFrame);
      episodeFrame = button;
    }
    const frame = await loadTrickplayFrame(sidebarPlayback?.dataset);
    const previous = trickplayFrame;
    trickplayFrame = frame;
    if (frame) {
      const image = sidebarPlayback.querySelector("[data-playback-image]");
      image.src = frame.url;
      image.hidden = false;
      sidebarPlayback.querySelector("[data-playback-image-shade]").hidden = false;
    }
    if (hoverPoint) {
      const { clientX, clientY } = hoverPoint;
      const area = detailPlayback?.querySelector("[data-progress-hover]");
      if (area?.contains(document.elementFromPoint(clientX, clientY))) {
        previewDetailAt(area, clientX, clientY);
      } else {
        clearTrickplayHover();
      }
    }
    paintDetailFrame();
    if (previous && previous !== frame) URL.revokeObjectURL(previous.url);
  }

  async function refresh() {
    if (!document.hidden) {
      try {
        const currentDetail = document.querySelector("[data-now-playing-media]");
        if (currentDetail) url.searchParams.set("media", currentDetail.dataset.nowPlayingMedia);
        else url.searchParams.delete("media");
        const response = await fetch(url, { redirect: "manual" });
        if (response.ok) {
          const markup = (await response.text()).trim();
          // Маска CSRF меняется между ответами, даже если воспроизведение не изменилось.
          // The CSRF mask changes between responses even when playback is unchanged.
          const comparison = markup.replace(/(<input type="hidden" name="csrfmiddlewaretoken" value=")[^"]+/g, "$1");
          if (comparison !== previousMarkup || detail !== currentDetail) {
            detail = currentDetail;
            container.innerHTML = markup;
            previousMarkup = comparison;
            sidebarPlayback = container.querySelector("[data-playback-position]");
            detailPlayback = undefined;
            if (detail) {
              const template = Array.from(container.querySelectorAll("template[data-playback-detail]"))
                .find(node => node.dataset.playbackDetail === detail.dataset.nowPlayingMedia);
              detail.replaceChildren();
              if (template) detail.append(template.content.cloneNode(true));
              detail.hidden = !template;
              detailPlayback = detail.firstElementChild;
              updateViewing();
            }
          }
          const ratingPrompt = container.querySelector("[data-viewing-rating-prompt]");
          if (ratingPrompt) {
            document.dispatchEvent(new CustomEvent("viewing-rating-prompt", { detail: ratingPrompt }));
          }
          positionAge = Number(response.headers.get("X-Playback-Age")) || 0;
          syncedAt = performance.now();
          paintPositions();
          followPlayback();
          await updateTrickplay();
        }
      } catch {
        // Повторяем запрос при следующем обновлении.
        // Retry on the next refresh.
      }
    }
    window.setTimeout(refresh, 10_000);
  }

  function updateViewing() {
    const viewing = container.querySelector("template[data-playback-viewing]");
    if (!viewing) return;

    for (const field of ["status", "rewatch", "count", "date"]) {
      const selector = `[data-viewing-${field}]`;
      const target = document.querySelector(selector);
      if (target) target.textContent = viewing.content.querySelector(selector).textContent;
    }
    const dateRow = document.querySelector("[data-viewing-date-row]");
    if (dateRow) dateRow.hidden = !viewing.content.querySelector("[data-viewing-date]").textContent.trim();
    const rewatch = viewing.hasAttribute("data-rewatch-controls");
    const rewatchRow = document.querySelector("[data-rewatch-row]");
    const editPrimary = document.querySelector("[data-edit-primary]");
    const title = document.querySelector("#viewing-status-title");
    if (rewatchRow) rewatchRow.hidden = !rewatch;
    if (editPrimary) editPrimary.hidden = rewatch;
    if (title) title.textContent = rewatch ? title.dataset.rewatchDialogLabel : title.dataset.viewingDialogLabel;
    const locked = viewing.dataset.viewingLocked === "true";
    const reset = document.querySelector("[data-viewing-reset-toggle]");
    if (reset) {
      reset.hidden = !viewing.hasAttribute("data-can-reset-viewing");
      reset.disabled = locked;
    }
    const actions = document.querySelector("[data-viewing-actions]");
    if (actions) {
      actions.disabled = locked;
      const select = actions.querySelector('select[name="viewing_operation"]');
      const options = viewing.content.querySelector("[data-viewing-options]");
      if (select && options && select.innerHTML.trim() !== options.innerHTML.trim()) {
        const previousValue = select.value;
        select.replaceChildren(...Array.from(options.childNodes, node => node.cloneNode(true)));
        if (Array.from(select.options).some(option => option.value === previousValue && !option.disabled)) {
          select.value = previousValue;
        }
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
    }
    const lockNote = document.querySelector("[data-viewing-lock-note]");
    if (lockNote) lockNote.hidden = !locked;
  }

  function paintPositions() {
    paintPosition(sidebarPlayback);
    if (detailPlayback?.hasAttribute("data-playback-position")) paintPosition(detailPlayback);
  }

  window.setInterval(paintPositions, 1000);
  refresh();
})();
