(() => {
  const dialog = document.getElementById("personal-rating-dialog");
  if (!dialog) return;

  const form = dialog.querySelector("[data-personal-rating-form]");
  const input = form.elements.rating;
  const stars = dialog.querySelector("#personal-rating-stars");
  const emptyStars = dialog.querySelector("[data-personal-stars-empty]");
  const filledStars = dialog.querySelector("[data-personal-stars-fill]");
  const error = form.querySelector("[data-personal-rating-error]");
  const save = form.querySelector('button[type="submit"]');
  let opener;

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
    const step = Number(stars.step);
    const steps = fraction * Number(stars.max) / step;
    const value = (step === 1 ? Math.ceil(steps) : Math.round(steps)) * step;
    stars.value = value.toFixed(step === 1 ? 0 : 1);
    stars.dispatchEvent(new Event("input"));
  }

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

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-personal-rating-url]");
    if (!button) return;

    opener = button;
    form.action = button.dataset.personalRatingUrl;
    input.max = stars.max = button.dataset.personalRatingMaximum;
    input.step = stars.step = button.dataset.personalRatingStep;
    input.value = button.dataset.personalRatingValue;
    emptyStars.replaceChildren(...Array.from({ length: Number(stars.max) }, () => {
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
