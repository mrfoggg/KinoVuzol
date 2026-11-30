(() => {
  const pageNonce = document.currentScript?.nonce;
  const poll = document.querySelector("[data-import-progress]");
  const container = document.querySelector("[data-import-toasts]");
  const template = document.querySelector("[data-import-toast]");
  let detail = document.querySelector("[data-media-detail-refresh]");
  let previousDetailMarkup;
  let nextDetailCheck = 0;
  let keepPolling = true;
  let detailPending = Boolean(detail);
  let calendarRefreshLabel;
  const seen = new Set();
  const queue = [];
  let showing = false;

  function show(task, key, message, stages = [], persistent = false) {
    if (seen.has(key)) return;
    seen.add(key);
    queue.push({ task, message, stages, persistent });
    showNext();
  }

  function showNext() {
    if (showing || !queue.length) return;
    const { task, message, stages, persistent } = queue.shift();
    const toast = template.content.firstElementChild.cloneNode(true);
    toast.querySelector("[data-import-title]").textContent = task.title;
    toast.querySelector("[data-import-message]").textContent = message;
    toast.querySelector("[data-import-stages]").replaceChildren(...stages.map((stage) => {
      const line = document.createElement("li");
      line.textContent = stageText(stage);
      return line;
    }));
    const close = toast.querySelector("[data-import-close]");
    close.hidden = false;
    container.append(toast);
    if (persistent) {
      close.onclick = () => toast.remove();
      showNext();
      return;
    }
    showing = true;
    const timer = window.setTimeout(dismiss, 2500);
    close.onclick = dismiss;

    function dismiss() {
      window.clearTimeout(timer);
      toast.remove();
      showing = false;
      showNext();
    }
  }

  function stageText({ label, message }) {
    return label ? `${label} · ${message}` : message;
  }

  function showStages(task) {
    for (const stage of task.stages) {
      if (stage.notify) show(task, JSON.stringify([task.id, stage.label, stage.message]), stageText(stage));
    }
  }

  function canUpdateDetail() {
    return !document.hidden
      && !document.querySelector("dialog[open]")
      && !document.querySelector(".select2-container--open")
      && !detail.querySelector("details[open]:not([data-person-biography]), [data-preview-mode]:not([hidden]), [data-credit-dragging]")
      && !(detail.contains(document.activeElement) && document.activeElement.matches("input, select, textarea"));
  }

  async function refreshDetail() {
    if (!detail || !canUpdateDetail()) return;
    if (detailPending && Date.now() < nextDetailCheck) return;

    // Метаданные и эпизоды могут сохраниться до завершения задачи Celery.
    // Metadata and episodes can be saved before the Celery task finishes.
    nextDetailCheck = Date.now() + 6000;
    const response = await fetch(window.location.href, {
      cache: "no-store",
      headers: { "X-Media-Detail-Fragment": "1" },
    });
    if (response.redirected || [403, 404].includes(response.status)) {
      detail = null;
      return;
    }
    if (!response.ok) throw new Error();
    const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
    const updated = parsed.querySelector("[data-media-detail]");
    if (!updated) {
      detail = null;
      return;
    }
    if (!canUpdateDetail()) return;

    const busyLabel = updated.querySelector("[data-refresh-busy-label]");
    if (busyLabel && calendarRefreshLabel) busyLabel.textContent = calendarRefreshLabel;

    // Исключаем CSRF-токены из сравнения: Django маскирует их заново в каждом ответе.
    // Exclude CSRF tokens from comparison: Django masks them anew in each response.
    const csrfInputs = Array.from(updated.querySelectorAll('input[name="csrfmiddlewaretoken"]'),
      (input) => [input, input.value]);
    for (const [input] of csrfInputs) input.value = "";
    // Стили фрагмента должны использовать nonce открытой страницы.
    // Fragment styles must use the nonce of the current page.
    const bannerStyles = updated.querySelectorAll("style[data-banner-style]");
    for (const style of bannerStyles) style.removeAttribute("nonce");
    const markup = updated.outerHTML;
    if (markup !== previousDetailMarkup) {
      for (const [input, value] of csrfInputs) input.value = value;
      if (pageNonce) for (const style of bannerStyles) style.nonce = pageNonce;
      const playback = detail.querySelector("[data-now-playing-media]");
      if (playback) updated.querySelector("[data-now-playing-media]")?.replaceWith(playback);
      const openBiographies = new Set(Array.from(detail.querySelectorAll("[data-person-biography][open]"),
        (biography) => biography.dataset.personBiography));
      for (const biography of updated.querySelectorAll("[data-person-biography]")) {
        biography.open = openBiographies.has(biography.dataset.personBiography);
      }
      const scrollTop = window.scrollY;
      detail.replaceWith(updated);
      detail = updated;
      previousDetailMarkup = markup;
      document.title = updated.dataset.mediaDetailTitle;
      document.dispatchEvent(new Event("media-detail-rendered"));
      window.scrollTo({ top: scrollTop, behavior: "instant" });
    }
    if (!detailPending) detail = null;
  }

  async function refresh() {
    if (keepPolling) {
      try {
        await refreshProgress();
      } catch {
        // При временной сетевой ошибке повторяем проверку.
        // Retry polling after a temporary network error.
      }
    }
    try {
      await refreshDetail();
    } catch {
      // Повторяем загрузку фрагмента, даже если Celery уже закончил работу.
      // Retry loading the fragment even if Celery has already finished.
    }
    if (keepPolling || detail) window.setTimeout(refresh, 3000);
  }

  async function refreshProgress() {
    const response = await fetch(poll.action, {
      method: "POST",
      headers: { "X-Import-Progress": "1" },
      body: new FormData(poll),
    });
    if (response.redirected || response.status === 403) {
      keepPolling = false;
      detail = null;
      return;
    }
    if (!response.ok) throw new Error();
    const data = await response.json();
    const relatedPaths = detail?.dataset.relatedRefreshPaths?.split(" ") ?? [];
    detailPending = [window.location.pathname, ...relatedPaths].some((path) => data.refresh_paths.includes(path));
    calendarRefreshLabel = data.calendar_refresh_labels?.[window.location.pathname];
    for (const refreshButton of document.querySelectorAll("[data-page-refresh]")) {
      refreshButton.disabled = detailPending;
      refreshButton.setAttribute("aria-busy", String(detailPending));
      const busyLabel = refreshButton.querySelector("[data-refresh-busy-label]");
      if (busyLabel && calendarRefreshLabel) busyLabel.textContent = calendarRefreshLabel;
    }
    for (const task of data.queued ?? []) {
      show(task, `${task.id}:queued`, task.message);
    }
    for (const task of data.progress) {
      if (task.message && !task.stages.length) show(task, `${task.id}:queued`, task.message);
      showStages(task);
    }
    for (const task of data.notifications) {
      // Быстрые этапы могут завершиться до первого опроса. Показываем их перед итогом.
      // Fast stages can finish before the first poll. Show them before the final toast.
      showStages(task);
      show(task, `${task.id}:finished`, task.message, task.stages, true);
    }
    keepPolling = data.keep_polling;
  }

  refresh();
})();
