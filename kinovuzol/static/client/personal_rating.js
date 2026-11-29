(() => {
  const dialog = document.getElementById("personal-rating-dialog");
  if (!dialog) return;

  const form = dialog.querySelector("[data-personal-rating-form]");
  const input = form.elements.rating;
  const error = form.querySelector("[data-personal-rating-error]");
  const save = form.querySelector('button[type="submit"]');
  let opener;

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-personal-rating-url]");
    if (!button) return;

    opener = button;
    form.action = button.dataset.personalRatingUrl;
    input.max = button.dataset.personalRatingMaximum;
    input.value = button.dataset.personalRatingValue;
    error.hidden = true;
    dialog.showModal();
  });

  form.querySelector("[data-personal-rating-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => opener?.focus({ preventScroll: true }));
  dialog.addEventListener("cancel", (event) => {
    if (save.disabled) event.preventDefault();
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;

    const close = form.querySelector("[data-personal-rating-close]");
    error.hidden = true;
    save.disabled = close.disabled = true;
    try {
      const response = await fetch(form.action, { method: "POST", body: new FormData(form), redirect: "error" });
      if (response.ok) {
        window.location.reload();
        return;
      }
      const data = await response.json();
      error.textContent = data.error || form.dataset.error;
    } catch {
      error.textContent = form.dataset.error;
    }
    error.hidden = false;
    save.disabled = close.disabled = false;
  });
})();
