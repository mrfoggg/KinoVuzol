(() => {
  function updateDateField(select) {
    const field = select.closest("[data-viewing-operation-fields]")?.querySelector("[data-viewing-date-field]");
    if (!field) return;

    const input = field.querySelector("input");
    const needsDate = select.value === "complete";
    field.hidden = !needsDate;
    input.disabled = !needsDate;
    input.required = needsDate;
  }

  function initialize() {
    document.querySelectorAll("[data-viewing-operation]").forEach(updateDateField);
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-viewing-reset-toggle], [data-viewing-reset-close]");
    if (!button) return;

    const dialog = document.getElementById(button.getAttribute("commandfor"));
    if (!dialog) return;

    event.preventDefault();
    if (button.hasAttribute("data-viewing-reset-toggle")) dialog.showModal();
    else dialog.close();
  });
  document.addEventListener("change", (event) => {
    if (event.target.matches("[data-viewing-operation]")) updateDateField(event.target);
  });
  document.addEventListener("media-detail-rendered", initialize);
  initialize();
})();
