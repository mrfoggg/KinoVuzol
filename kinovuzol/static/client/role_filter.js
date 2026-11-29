const select2 = window.jQuery?.fn.select2 ? window.jQuery : null;

const cleanup = [];

function setupRoleFilters() {
  for (const reset of cleanup.splice(0)) reset();
  for (const form of document.querySelectorAll("form[data-role-options]")) {
    const ownerSelect = form.querySelector("[data-role-owner]");
    const roleSelect = form.querySelector("[data-role-select]");
    const options = JSON.parse(document.getElementById(form.dataset.roleOptions).textContent);

    const updateRoles = () => {
      const roles = options[ownerSelect.value]?.roles ?? [];
      // При смене первого поля зависимый выбор сбрасывается.
      roleSelect.replaceChildren(roleSelect.options[0], ...roles.map(([code, label]) => new Option(label, code)));
      roleSelect.value = "";
      roleSelect.disabled = roles.length === 0;
      select2?.(roleSelect).trigger("change.select2");
    };

    if (select2) {
      const controls = select2([ownerSelect, roleSelect]);
      controls.select2({
        width: "100%",
        language: document.documentElement.lang,
      });
      // Select2 отправляет событие через jQuery, поэтому слушаем его там же.
      select2(ownerSelect).on("change", updateRoles);
      cleanup.push(() => {
        select2(ownerSelect).off("change", updateRoles);
        controls.select2("destroy");
      });
    } else {
      ownerSelect.addEventListener("change", updateRoles);
    }
  }
}

setupRoleFilters();
document.addEventListener("media-detail-rendered", setupRoleFilters);
