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

  const detail = document.querySelector("[data-now-playing-media]");
  const url = new URL(container.dataset.nowPlayingUrl, window.location.href);
  if (detail) url.searchParams.set("media", detail.dataset.nowPlayingMedia);
  let previousMarkup = "";
  let sidebarPlayback;
  let detailPlayback;
  let positionAge = 0;
  let syncedAt = 0;
  let commandPending = false;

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

  function paintPosition(playback) {
    if (!playback) return;

    const counter = playback.querySelector("[data-playback-counter]");
    const bar = playback.querySelector("progress");
    const basePosition = Number(playback.dataset.playbackPosition);
    const elapsed = playback.dataset.playbackPaused === "true"
      ? 0
      : positionAge + (performance.now() - syncedAt) / 1000;
    const position = Math.floor(Math.min(basePosition + elapsed, bar?.max ?? Infinity));
    const hours = Math.floor(position / 3600);
    const minutes = Math.floor(position / 60) % 60;
    const seconds = String(position % 60).padStart(2, "0");

    counter.textContent = hours
      ? `${hours}:${String(minutes).padStart(2, "0")}:${seconds}`
      : `${minutes}:${seconds}`;
    if (bar) bar.value = position;
  }

  async function refresh() {
    if (!document.hidden) {
      try {
        const response = await fetch(url, { redirect: "manual" });
        if (response.ok) {
          const markup = (await response.text()).trim();
          // Маска CSRF меняется между ответами, даже если воспроизведение не изменилось.
          // The CSRF mask changes between responses even when playback is unchanged.
          const comparison = markup.replace(/(<input type="hidden" name="csrfmiddlewaretoken" value=")[^"]+/g, "$1");
          if (comparison !== previousMarkup) {
            container.innerHTML = markup;
            previousMarkup = comparison;
            sidebarPlayback = container.querySelector("[data-playback-position]");
            if (detail) {
              const template = container.querySelector("template[data-playback-detail]");
              const matches = template?.dataset.playbackDetail === detail.dataset.nowPlayingMedia;
              detail.replaceChildren();
              if (matches) detail.append(template.content.cloneNode(true));
              detail.hidden = !matches;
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
    paintPosition(detailPlayback);
  }

  window.setInterval(paintPositions, 1000);
  refresh();
})();
