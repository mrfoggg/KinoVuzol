document.addEventListener("change", (event) => {
  const field = event.target;
  if (field.matches('[data-watchlist-priority] select[name="priority"], [data-watchlist-priority-filter] input[name="priority"]')) {
    field.form.requestSubmit();
  }
});
