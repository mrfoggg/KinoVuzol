document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-calendar-refresh]");
  if (button && !button.disabled) {
    document.getElementById(button.getAttribute("aria-controls")).showModal();
  }
});
