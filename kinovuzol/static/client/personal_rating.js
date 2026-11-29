(() => {
  const dialog = document.getElementById("personal-rating-dialog");
  if (!dialog) return;

  const form = dialog.querySelector("[data-personal-rating-form]");
  const title = dialog.querySelector("#personal-rating-title");
  const context = dialog.querySelector("[data-personal-rating-context]");
  const sectionTemplate = dialog.querySelector("[data-personal-rating-section]");
  const sections = dialog.querySelector("[data-personal-rating-sections]");
  const error = form.querySelector("[data-personal-rating-error]");
  const save = form.querySelector('button[type="submit"]');
  const close = form.querySelector("[data-personal-rating-close]");
  const manualTitle = title.textContent;
  const cancelLabel = close.textContent;
  let opener;
  let promptId;
  let handledPrompt;

  function ratingSection({ name, label, value, maximum, step }) {
    const section = sectionTemplate.content.firstElementChild.cloneNode(true);
    const input = section.querySelector('input[type="number"]');
    const stars = section.querySelector("[data-personal-rating-stars]");
    const emptyStars = section.querySelector("[data-personal-stars-empty]");
    const filledStars = section.querySelector("[data-personal-stars-fill]");
    const legend = section.querySelector("[data-personal-rating-label]");
    legend.textContent = label;
    legend.hidden = !label;

    function paintStars() {
      Array.from(filledStars.children).forEach((star, index) => {
        const fill = Math.max(0, Math.min(1, stars.valueAsNumber - index));
        star.style.setProperty("--rating-fill", `${fill * 100}%`);
      });
    }

    function syncStars() {
      stars.valueAsNumber = Number(input.value);
      paintStars();
    }

    function setRatingFromPointer(event) {
      const bounds = stars.getBoundingClientRect();
      const fraction = Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width));
      const steps = fraction * Number(maximum) / Number(step);
      const rating = (step === "1" ? Math.ceil(steps) : Math.round(steps)) * Number(step);
      stars.value = rating.toFixed(step === "1" ? 0 : 1);
      stars.dispatchEvent(new Event("input"));
    }

    input.name = name;
    input.max = stars.max = maximum;
    input.step = stars.step = step;
    input.value = value;
    input.defaultValue = value;
    emptyStars.replaceChildren(...Array.from({ length: Number(maximum) }, () => {
      const star = document.createElement("span");
      star.textContent = "★";
      return star;
    }));
    filledStars.replaceChildren(...Array.from(emptyStars.children, (star) => {
      const cell = document.createElement("span");
      cell.append(star.cloneNode(true));
      return cell;
    }));
    syncStars();

    input.addEventListener("input", syncStars);
    stars.addEventListener("input", () => {
      input.value = stars.value;
      paintStars();
    });
    stars.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      stars.focus();
      stars.setPointerCapture(event.pointerId);
      setRatingFromPointer(event);
    });
    stars.addEventListener("pointermove", (event) => {
      if (stars.hasPointerCapture(event.pointerId)) setRatingFromPointer(event);
    });
    return section;
  }

  function openRating(action, rows, mediaTitle = "") {
    form.action = action;
    title.textContent = promptId ? title.dataset.promptTitle : manualTitle;
    close.textContent = promptId ? close.dataset.skipLabel : cancelLabel;
    context.hidden = !mediaTitle;
    context.textContent = mediaTitle;
    sections.replaceChildren(...rows.map(ratingSection));
    error.hidden = true;
    dialog.showModal();
    const initialFocus = promptId ? title : sections.querySelector('input[type="number"]');
    initialFocus.focus();
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-personal-rating-url]");
    if (!button || dialog.open) return;

    opener = button;
    promptId = null;
    openRating(button.dataset.personalRatingUrl, [{
      name: "rating", label: "", value: button.dataset.personalRatingValue,
      maximum: button.dataset.personalRatingMaximum, step: button.dataset.personalRatingStep,
    }]);
  });

  document.addEventListener("viewing-rating-prompt", (event) => {
    const template = event.detail;
    const id = template.dataset.viewingRatingPrompt;
    if (document.querySelector("dialog[open]") || handledPrompt === id) return;

    opener = document.activeElement;
    promptId = id;
    openRating(template.dataset.ratingAction, Array.from(template.content.children, (row) => ({
      name: `rating-${row.dataset.ratingId}`, label: row.textContent, value: row.dataset.ratingValue,
      maximum: row.dataset.ratingMaximum, step: row.dataset.ratingStep,
    })), template.dataset.ratingTitle);
  });

  async function submitRating(skip = false) {
    if (save.disabled) return;

    const body = new FormData(form);
    if (promptId) {
      for (const input of sections.querySelectorAll('input[type="number"]')) {
        if (skip || input.value === input.defaultValue) body.delete(input.name);
      }
      if (skip) body.set("operation", "skip");
    }
    error.hidden = true;
    save.disabled = close.disabled = true;
    try {
      const response = await fetch(form.action, { method: "POST", body, redirect: "error" });
      if (response.ok) {
        handledPrompt = promptId;
        if (skip) dialog.close();
        else window.location.reload();
        return;
      }
      const data = await response.json();
      error.textContent = data.error || form.dataset.error;
    } catch {
      error.textContent = form.dataset.error;
    } finally {
      save.disabled = close.disabled = false;
    }
    error.hidden = false;
  }

  close.addEventListener("click", () => promptId ? submitRating(true) : dialog.close());
  dialog.addEventListener("close", () => opener?.focus({ preventScroll: true }));
  dialog.addEventListener("cancel", (event) => {
    if (save.disabled || promptId) event.preventDefault();
    if (promptId) submitRating(true);
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submitRating();
  });
})();
