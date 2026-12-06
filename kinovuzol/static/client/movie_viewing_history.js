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
        if (["torrent-links", "movie-viewing-history"].includes(dialog.id) && window.location.hash === `#${dialog.id}`) {
          window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
        }
        toggle.focus({ preventScroll: true });
      });
      if ((dialog.id === "torrent-links" && (dialog.hasAttribute("data-form-errors") || window.location.hash === "#torrent-links"))
          || (dialog.id === "movie-viewing-history" && window.location.hash === "#movie-viewing-history")) {
        dialog.showModal();
      }
    }
  }

  document.addEventListener("click", (event) => {
    const dialog = document.getElementById("viewing-history-delete");
    if (!dialog) return;
    const trigger = event.target.closest("[data-delete-history-entry], [data-delete-history-outside]");
    if (trigger) {
      event.preventDefault();
      const submit = dialog.querySelector("[data-confirm-history-delete]");
      const title = dialog.querySelector("#viewing-history-delete-title");
      const note = dialog.querySelector("#viewing-history-delete-note");
      const mode = trigger.dataset.deleteHistoryMode ?? (trigger.hasAttribute("data-delete-history-outside") ? "outside"
        : trigger.hasAttribute("data-delete-history-group") ? "group" : "single");
      title.textContent = title.dataset[mode];
      note.textContent = note.dataset[mode];
      submit.textContent = title.textContent;
      submit.name = {
        unlink: "unlink_viewing",
        unlinkGroup: "unlink_viewing_group",
        session: "delete_viewing_session",
        seriesOutside: "delete_series_outside",
        outside: "delete_outside_session_viewings",
        group: "delete_episode_viewing_group",
        single: "delete_episode_viewing",
      }[mode];
      submit.value = trigger.dataset.deleteHistoryEntry ?? trigger.dataset.deleteHistoryOutside;
      submit.disabled = false;
      dialog.addEventListener("close", () => {
        submit.disabled = true;
        trigger.focus();
      }, { once: true });
      dialog.showModal();
    } else if (event.target.closest("[data-cancel-history-delete]")) {
      dialog.close();
    }
  });

  setup();
  document.addEventListener("media-detail-rendered", setup);
})();
