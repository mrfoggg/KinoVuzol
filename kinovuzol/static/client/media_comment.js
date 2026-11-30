(() => {
  const invalidDialog = document.querySelector("#media-comment-dialog[data-comment-invalid]");
  invalidDialog?.showModal();

  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-comment-open], [data-comment-close]");
    if (!button) return;
    const dialog = document.getElementById("media-comment-dialog");
    if (!dialog) return;
    event.preventDefault();
    if (button.hasAttribute("data-comment-close")) {
      dialog.close();
    } else if (!dialog.open) {
      dialog.showModal();
    }
  });
})();
