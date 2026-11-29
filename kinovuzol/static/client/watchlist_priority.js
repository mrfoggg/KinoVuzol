document.addEventListener("change", (event) => {
  const select = event.target;
  if (select.matches('[data-watchlist-priority] select[name="priority"]')) {
    select.form.requestSubmit();
  }
});
