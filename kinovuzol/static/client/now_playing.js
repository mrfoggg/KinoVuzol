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
  let playbackAt;
  let syncedAt = 0;
  let commandPending = false;
  let seekDrag;
  let seekPending;
  let requestedPosition;
  const trickplayTiles = new Map();
  const paintedFrames = new WeakMap();
  let trickplayFrame;
  let trickplayTimer;
  let liveFrameRequest;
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

  function showPlaybackError(message, form) {
    const localMessage = form.isConnected && form.querySelector("[data-playback-command-error]");
    if (localMessage) {
      localMessage.textContent = message;
      localMessage.hidden = false;
      return;
    }
    notification.hidden = false;
    notificationMessage.textContent = message;
  }

  async function sendPlaybackCommand(form, body, controls) {
    commandPending = controls.disabled = true;
    const localMessage = form.querySelector("[data-playback-command-error]");
    if (localMessage) {
      localMessage.hidden = true;
      localMessage.textContent = "";
    }
    notification.hidden = true;
    notificationMessage.textContent = "";
    try {
      const response = await fetch(form.action, { method: "POST", body, redirect: "error" });
      if (response.ok) return true;
      const data = await response.json();
      showPlaybackError(data.error || form.dataset.error, form);
    } catch {
      showPlaybackError(form.dataset.error, form);
    } finally {
      commandPending = controls.disabled = false;
    }
    return false;
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches("[data-playback-command]") || (!container.contains(form) && !detailPlayback?.contains(form))) return;

    event.preventDefault();
    const button = event.submitter;
    if (commandPending || !button || button.disabled) return;
    const body = new FormData(form);
    body.set("command", button.value);
    sendPlaybackCommand(form, body, form.querySelector("fieldset") || button);
  });

  function formatPlaybackTime(position) {
    const hours = Math.floor(position / 3600);
    const minutes = Math.floor(position / 60) % 60;
    const seconds = String(position % 60).padStart(2, "0");
    return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${seconds}` : `${minutes}:${seconds}`;
  }

  function playbackPosition(playback, maximum) {
    const seek = requestedPosition;
    const now = performance.now();
    const awaitingSeek = seek && now < seek.expiresAt;
    const basePosition = awaitingSeek ? seek.position : Number(playback.dataset.playbackPosition);
    const elapsed = awaitingSeek ? (now - seek.startedAt) / 1000 : positionAge + (now - syncedAt) / 1000;
    if (playback.dataset.playbackPaused === "true") return Math.min(basePosition, maximum);
    return Math.min(basePosition + elapsed, maximum);
  }

  function reconcileRequestedPosition() {
    if (!requestedPosition) return;
    const seek = requestedPosition;
    const form = detailPlayback?.querySelector("[data-playback-command]");
    if (!form || detail !== seek.detail || performance.now() >= seek.expiresAt
        || ["item_id", "profile_id", "session_id", "device_id"].some(field => form.elements[field].value !== seek.body.get(field))) {
      requestedPosition = undefined;
      return;
    }
    if (!playbackAt || playbackAt === seek.previousPlaybackAt) return;

    // Даже свежий вебхук может ещё описывать старую позицию. Ждём отчёт рядом с новой позицией.
    // Even a fresh webhook can still report the old position. Wait for a report near the seek target.
    const paused = detailPlayback.dataset.playbackPaused === "true";
    const maximum = detailPlayback.querySelector("progress")?.max ?? Infinity;
    const reported = Math.min(Number(detailPlayback.dataset.playbackPosition) + (paused ? 0 : positionAge), maximum);
    const elapsed = paused ? 0 : (performance.now() - seek.startedAt) / 1000;
    const expected = Math.min(seek.position + elapsed, maximum);
    const oldExpected = Math.min(seek.oldPosition + elapsed, maximum);
    const distance = Math.abs(reported - expected);
    if (distance <= (paused ? 0 : 2) && distance <= Math.abs(reported - oldExpected)) requestedPosition = undefined;
  }

  function paintPosition(playback) {
    if (!playback) return;

    const counter = playback.querySelector("[data-playback-counter]");
    const bar = playback.querySelector("progress");
    const position = Math.floor(playbackPosition(playback, bar?.max ?? Infinity));
    counter.textContent = formatPlaybackTime(position);
    const slider = playback.querySelector("[data-playback-seek]");
    if (slider && (seekDrag?.slider === slider || seekPending === slider)) return;
    if (bar) bar.value = position;
    if (slider) {
      slider.value = position;
      slider.setAttribute("aria-valuetext", formatPlaybackTime(slider.valueAsNumber));
    }
  }

  document.addEventListener("pointerdown", (event) => {
    const slider = event.target;
    if (!slider.matches("[data-playback-seek]:enabled") || !event.isPrimary || event.button !== 0) return;
    if (commandPending) {
      event.preventDefault();
      return;
    }
    seekDrag = { slider, pointerId: event.pointerId };
  });

  function finishSeekDrag(event) {
    if (!seekDrag || (event.type !== "blur" && event.pointerId !== seekDrag.pointerId)) return;
    seekDrag = undefined;
    clearTrickplayHover();
    if (event.type !== "pointerup") paintPosition(detailPlayback);
  }

  document.addEventListener("pointerup", finishSeekDrag);
  document.addEventListener("pointercancel", finishSeekDrag);
  window.addEventListener("blur", finishSeekDrag);

  document.addEventListener("input", (event) => {
    const slider = event.target;
    if (!slider.matches("[data-playback-seek]")) return;
    const area = slider.closest("[data-progress-hover]");
    const position = slider.valueAsNumber;
    slider.setAttribute("aria-valuetext", formatPlaybackTime(position));
    area.querySelector("progress").value = position;
    if (seekDrag?.slider === slider) {
      const bounds = slider.getBoundingClientRect();
      const fraction = position / Number(slider.max);
      const offset = getComputedStyle(slider).direction === "rtl" ? 1 - fraction : fraction;
      previewDetailAt(area, bounds.left + bounds.width * offset, bounds.top + bounds.height / 2);
    }
  });

  document.addEventListener("change", async (event) => {
    const slider = event.target;
    if (!slider.matches("[data-playback-seek]:enabled") || !detailPlayback?.contains(slider)) return;
    const form = detailPlayback.querySelector("[data-playback-command]");
    if (commandPending) {
      paintPosition(detailPlayback);
      return;
    }
    const body = new FormData(form);
    body.set("command", "seek");
    body.set("position_seconds", slider.value);
    const seek = {
      body, detail, position: slider.valueAsNumber, previousPlaybackAt: playbackAt,
      oldPosition: playbackPosition(detailPlayback, Number(slider.max)),
    };
    seekPending = slider;
    const restoreFocus = document.activeElement === slider;
    const success = await sendPlaybackCommand(form, body, slider);
    seekPending = undefined;
    if (restoreFocus && document.activeElement === document.body) slider.focus({ preventScroll: true });
    if (success && slider.isConnected) {
      // Плеер принимает команду раньше, чем присылает позицию. До подтверждения показываем выбранное время.
      // The player accepts the command before reporting its position. Show the selected time until it catches up.
      const startedAt = performance.now();
      requestedPosition = { ...seek, startedAt, expiresAt: startedAt + 6_000 };
      paintPositions();
      updateLiveFrame();
    } else {
      paintPosition(detailPlayback);
    }
  });

  function preloadTrickplayTile(url) {
    if (!url) return;
    let tile = trickplayTiles.get(url);
    if (tile) {
      trickplayTiles.delete(url);
    } else {
      const image = new Image();
      image.src = url;
      tile = {
        ready: image.decode().then(() => {
          tile.image = image;
          return image;
        }).catch(() => {
          if (trickplayTiles.get(url) === tile) trickplayTiles.delete(url);
        }),
      };
    }
    trickplayTiles.set(url, tile);
    if (trickplayTiles.size > 3) trickplayTiles.delete(trickplayTiles.keys().next().value);
    return tile;
  }

  function trickplayCell(data, image) {
    if (!image) return;
    const { trickplayUrl, trickplayWidth, trickplayHeight, trickplayX, trickplayY } = data;
    const [width, height, x, y] = [trickplayWidth, trickplayHeight, trickplayX, trickplayY].map(Number);
    if (x + width > image.naturalWidth || y + height > image.naturalHeight) return;
    return { image, width, height, x, y, key: [trickplayUrl, width, height, x, y].join(" ") };
  }

  function sizeFrame(canvas, width, height) {
    if (canvas.width === width && canvas.height === height) return;
    canvas.width = width;
    canvas.height = height;
    paintedFrames.delete(canvas);
  }

  function paintFrame(canvas, frame) {
    if (paintedFrames.get(canvas) === frame.key) return;
    sizeFrame(canvas, frame.width, frame.height);
    // Рисуем ячейку прямо из загруженного листа в видимый Canvas без перекодирования JPEG.
    // Draw the cell from the loaded sheet directly onto the visible canvas without re-encoding it.
    const context = canvas.getContext("2d");
    context.drawImage(frame.image, frame.x, frame.y, frame.width, frame.height, 0, 0, frame.width, frame.height);
    paintedFrames.set(canvas, frame.key);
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
    if (frame) paintFrame(preview, frame);
    if (placeholder) sizeFrame(preview, Number(data.trickplayWidth), Number(data.trickplayHeight));
    overlay.hidden = !hover;
    if (hover) paintFrame(overlay, hover);
  }

  function paintDetailFrame() {
    const data = detailPlayback?.dataset;
    const live = detailPlayback?.hasAttribute("data-playback-position") ? trickplayFrame : undefined;
    paintEpisodeFrame(episodeFrame, live, hoverFrame, data);

    const image = detailPlayback?.querySelector("[data-movie-playback-image]");
    if (!image?.isConnected) return;
    const canvas = detailPlayback.querySelector("[data-movie-trickplay-image]");
    const frame = hoverFrame || live;
    const background = image.closest("[data-media-detail]")
      ?.querySelector("[data-cover-background]:not([hidden])");
    const source = background?.getAttribute("src") || image.dataset.fallback;
    const placeholder = !frame && !source && Boolean(data.trickplayUrl);
    canvas.hidden = !frame && !placeholder;
    canvas.style.visibility = placeholder ? "hidden" : "";
    image.hidden = Boolean(frame) || !source;
    if (frame) {
      paintFrame(canvas, frame);
    } else if (placeholder) {
      sizeFrame(canvas, Number(data.trickplayWidth), Number(data.trickplayHeight));
    } else if (source) {
      if (image.getAttribute("src") !== source) image.src = source;
      // Сохраняем размеры при замене фона кадром, чтобы полоса прогресса не смещалась.
      // Keep the size stable when replacing the background so the progress bar does not move.
      image.width = Number(data.trickplayWidth) || 320;
      if (data.trickplayHeight) {
        image.height = Number(data.trickplayHeight);
        image.style.aspectRatio = `${image.width} / ${image.height}`;
        image.style.objectFit = "cover";
      }
    }
  }

  function clearHoverFrame() {
    if (!hoverRequest) return;
    window.clearTimeout(hoverTimer);
    hoverRequest = undefined;
    hoverFrame = undefined;
    paintDetailFrame();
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

    const request = trickplayRequest(data, position * 1000);
    const { key, path, sheet, cellData } = request;
    if (hoverRequest?.key === key) return;
    if (hoverRequest && hoverRequest.path !== path) clearHoverFrame();
    const previous = hoverRequest;
    hoverRequest = request;

    const cached = trickplayTiles.get(sheet);
    if (cached?.image) {
      window.clearTimeout(hoverTimer);
      preloadTrickplayTile(sheet);
      hoverFrame = trickplayCell(cellData, cached.image);
      paintDetailFrame();
      return;
    }
    if (previous?.sheet === sheet) return;

    window.clearTimeout(hoverTimer);
    async function showLoadedCell() {
      const image = await preloadTrickplayTile(sheet).ready;
      if (hoverRequest?.sheet !== sheet) return;
      if (!image) {
        clearHoverFrame();
        return;
      }
      hoverFrame = trickplayCell(hoverRequest.cellData, image);
      paintDetailFrame();
    }
    if (cached) showLoadedCell();
    else hoverTimer = window.setTimeout(showLoadedCell, 60);
  }

  function trickplayRequest(data, positionMs) {
    const columns = Number(data.trickplayColumns);
    const perSheet = columns * Number(data.trickplayRows);
    const frame = Math.min(Math.floor(positionMs / Number(data.trickplayInterval)), Number(data.trickplayCount) - 1);
    const tile = new URL(data.trickplayUrl, window.location.href);
    tile.searchParams.set("index", Math.floor(frame / perSheet));
    const cell = frame % perSheet;
    const key = `${tile.pathname}:${frame}`;
    const sheet = tile.pathname + tile.search;
    const cellData = {
      ...data, trickplayUrl: sheet,
      trickplayX: (cell % columns) * Number(data.trickplayWidth),
      trickplayY: Math.floor(cell / columns) * Number(data.trickplayHeight),
    };
    return { key, path: tile.pathname, sheet, cellData, frame };
  }

  document.addEventListener("pointermove", event => {
    if (seekDrag?.slider.isConnected) return;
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

  async function updateLiveFrame() {
    window.clearTimeout(trickplayTimer);
    const playback = sidebarPlayback;
    const data = playback?.dataset;
    const maximum = playback?.querySelector("progress")?.max ?? Infinity;
    const request = data?.trickplayUrl && trickplayRequest(data, playbackPosition(playback, maximum) * 1000);
    liveFrameRequest = request;
    const image = request && await preloadTrickplayTile(request.sheet).ready;
    if (playback !== sidebarPlayback || liveFrameRequest !== request) return;

    trickplayFrame = image && trickplayCell(request.cellData, image);
    if (playback) {
      const canvas = playback.querySelector("canvas[data-playback-image]");
      const fallback = playback.querySelector("img[data-playback-image]");
      if (trickplayFrame) paintFrame(canvas, trickplayFrame);
      canvas.hidden = !trickplayFrame;
      fallback.hidden = Boolean(trickplayFrame) || !fallback.hasAttribute("src");
      playback.querySelector("[data-playback-image-shade]").hidden = canvas.hidden && fallback.hidden;
    }
    paintDetailFrame();

    if (!request || document.hidden || data.playbackPaused === "true"
        || request.frame + 1 >= Number(data.trickplayCount)) return;
    const nextPositionMs = (request.frame + 1) * Number(data.trickplayInterval);
    if (nextPositionMs > maximum * 1000) return;

    // Загружаем следующий лист заранее, если следующий кадр находится на нём.
    // Preload the next sheet when the upcoming frame is on it.
    const next = trickplayRequest(data, nextPositionMs);
    if (next.sheet !== request.sheet) preloadTrickplayTile(next.sheet);
    trickplayTimer = window.setTimeout(() => {
      if (!document.hidden) updateLiveFrame();
    },
      Math.max(1, Math.ceil(nextPositionMs - playbackPosition(playback, maximum) * 1000)));
  }

  async function updateTrickplay() {
    const button = detailPlayback?.dataset.trickplayUrl
      ? detailPlayback.closest("[data-media-detail]")?.querySelector("[data-episode-playback-frame]")
      : null;
    if (episodeFrame !== button) {
      clearTrickplayHover();
      paintEpisodeFrame(episodeFrame);
      episodeFrame = button;
    }
    if (detailPlayback?.dataset.trickplayUrl && !detailPlayback.hasAttribute("data-playback-position")) {
      preloadTrickplayTile(new URL(detailPlayback.dataset.trickplayUrl, window.location.href).href);
    }
    await updateLiveFrame();
    if (hoverPoint) {
      const { clientX, clientY } = hoverPoint;
      const area = detailPlayback?.querySelector("[data-progress-hover]");
      if (area?.contains(document.elementFromPoint(clientX, clientY))) {
        previewDetailAt(area, clientX, clientY);
      } else {
        clearTrickplayHover();
      }
    }
  }

  async function refresh() {
    let delay = 10_000;
    try {
      if (document.hidden) return;
      // Не заменяем ползунок, пока пользователь тянет его или браузер отправляет новую позицию.
      // Keep the slider mounted while the user drags it or the browser submits the new position.
      if ((seekDrag?.slider || seekPending)?.isConnected) {
        delay = 1_000;
        return;
      }
      const currentDetail = document.querySelector("[data-now-playing-media]");
      if (currentDetail) url.searchParams.set("media", currentDetail.dataset.nowPlayingMedia);
      else url.searchParams.delete("media");
      const response = await fetch(url, { redirect: "manual" });
      if (response.ok) {
        const markup = (await response.text()).trim();
        if ((seekDrag?.slider || seekPending)?.isConnected) {
          delay = 1_000;
          return;
        }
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
            const restoreSeekFocus = detail.contains(document.activeElement)
              && document.activeElement.matches("[data-playback-seek]");
            const queue = detail.querySelector("[data-playback-queue]");
            const queueFocused = queue?.contains(document.activeElement);
            const queueScroll = queue?.querySelector("ol")?.scrollTop;
            detail.replaceChildren();
            if (template) detail.append(template.content.cloneNode(true));
            detail.hidden = !template;
            detailPlayback = detail.firstElementChild;
            const updatedQueue = detailPlayback?.querySelector("[data-playback-queue]");
            if (queue && updatedQueue) {
              updatedQueue.open = queue.open;
              const list = updatedQueue.querySelector("ol");
              if (list && queueScroll) list.scrollTop = queueScroll;
              if (queueFocused) updatedQueue.querySelector("summary").focus({ preventScroll: true });
            }
            if (restoreSeekFocus) {
              detailPlayback?.querySelector("[data-playback-seek]:enabled")?.focus({ preventScroll: true });
            }
            updateViewing();
          }
        }
        const ratingPrompt = container.querySelector("[data-viewing-rating-prompt]");
        if (ratingPrompt) {
          document.dispatchEvent(new CustomEvent("viewing-rating-prompt", { detail: ratingPrompt }));
        }
        positionAge = Number(response.headers.get("X-Playback-Age")) || 0;
        playbackAt = response.headers.get("X-Playback-At");
        syncedAt = performance.now();
        reconcileRequestedPosition();
        paintPositions();
        followPlayback();
        await updateTrickplay();
        // Учащаем опрос только для открытой карточки с текущим воспроизведением.
        // Poll faster only when the open detail page shows the active playback.
        if (!document.hidden && currentDetail === document.querySelector("[data-now-playing-media]")
            && detailPlayback?.hasAttribute("data-playback-position")) {
          delay = 1_000;
        }
      }
    } catch {
      // Повторяем запрос при следующем обновлении.
      // Retry on the next refresh.
    } finally {
      window.setTimeout(refresh, delay);
    }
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
    const reset = document.querySelector('[data-viewing-reset-toggle][commandfor="viewing-reset-dialog"]');
    if (reset) {
      reset.hidden = !viewing.hasAttribute("data-can-reset-viewing");
      reset.disabled = locked;
    }
    const controls = document.querySelector("[data-episode-rewatch-controls]");
    const updatedControls = viewing.content.querySelector("[data-episode-rewatch-controls]");
    const undoDialog = document.querySelector("#rewatch-reset-dialog");
    if (controls && updatedControls && !undoDialog?.open && controls.innerHTML !== updatedControls.innerHTML) {
      controls.replaceWith(updatedControls.cloneNode(true));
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
