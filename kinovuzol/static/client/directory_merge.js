const mergeForm = document.getElementById("directory-merge");
const mergeDialog = document.getElementById("directory-merge-dialog");
const mergeContent = mergeDialog.querySelector("[data-merge-content]");
const mergeButton = mergeForm.querySelector("button");

const selectedRows = () => Array.from(mergeForm.elements).filter(
  (element) => element.type === "checkbox" && element.name === "_selected_action",
);

function updateMergeVisibility() {
  mergeForm.hidden = selectedRows().filter((checkbox) => checkbox.checked).length < 2;
}

document.addEventListener("change", (event) => {
  if (event.target.form === mergeForm) updateMergeVisibility();
});
window.addEventListener("pageshow", updateMergeVisibility);
updateMergeVisibility();

mergeForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (mergeForm.hidden || mergeButton.disabled || mergeDialog.open) return;

  mergeButton.disabled = true;
  try {
    // Сервер проверяет права и выбранные карточки так же, как при обычной отправке формы.
    const response = await fetch(mergeForm.action, {
      method: "POST",
      body: new FormData(mergeForm),
    });
    if (!response.ok) throw new Error();
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const confirmation = page.getElementById("directory-merge-confirmation");
    if (!confirmation) {
      const feedback = page.getElementById("directory-feedback");
      if (!feedback?.children.length) throw new Error();
      document.getElementById("directory-feedback").replaceChildren(...feedback.childNodes);
      return;
    }
    mergeContent.replaceChildren(confirmation);
    mergeDialog.showModal();
  } catch {
    // Если диалог не загрузился, обычная отправка откроет страницу подтверждения.
    mergeForm.submit();
  } finally {
    mergeButton.disabled = false;
  }
});

mergeDialog.addEventListener("click", (event) => {
  if (event.target.closest("[data-merge-cancel]")) {
    event.preventDefault();
    mergeDialog.close();
  }
});

mergeDialog.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.target !== "_blank") return;

  if (typeof BroadcastChannel === "function" && typeof crypto.getRandomValues === "function") {
    // Новая вкладка сообщает об успехе после сохранения, прежде чем открыть карточку.
    const token = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
    const channel = new BroadcastChannel(token);
    channel.addEventListener("message", (message) => {
      if (message.data !== "merged") return;
      channel.close();
      for (const checkbox of selectedRows()) checkbox.checked = false;
      updateMergeVisibility();
      window.location.reload();
    });
    window.setTimeout(() => channel.close(), 120000);
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = "merge_channel";
    input.value = token;
    form.append(input);
  }
  mergeDialog.close();
});

mergeDialog.addEventListener("close", () => mergeButton.focus());
