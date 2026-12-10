(() => {
  const form = document.getElementById("catalog-form");
  const groups = document.getElementById("catalog-groups");
  const template = document.getElementById("catalog-group-template");
  const opening = document.getElementById("catalog-opening");
  const selections = [...form.querySelectorAll("[data-catalog-assignment]")];
  const submitted = JSON.parse(document.getElementById("catalog-submitted").textContent);
  let nextGroup = 0;

  function updateOptions() {
    for (const select of selections) {
      const previous = select.value;
      select.options.length = 2;
      for (const group of groups.children) {
        select.add(new Option(group.querySelector("legend").textContent, group.dataset.groupId));
      }
      select.value = [...select.options].some(option => option.value === previous) ? previous : "";
    }
  }

  function addGroup(saved = {}) {
    const group = template.content.firstElementChild.cloneNode(true);
    const number = ++nextGroup;
    group.dataset.groupId = String(number);
    const product = group.querySelector("[data-group-product]");
    const code = group.querySelector("[data-group-code]");
    const name = group.querySelector("[data-group-name]");
    const quantity = group.querySelector("[data-group-quantity]");
    product.value = saved.product_id ?? "";
    code.value = saved.code ?? "";
    name.value = saved.name ?? "";
    if (quantity) quantity.value = saved.home_quantity ?? "";

    function updateGroup() {
      const existing = Boolean(product.value);
      group.querySelector("[data-new-product]").hidden = existing;
      code.disabled = name.disabled = existing;
      code.required = name.required = !existing;
      if (quantity) {
        const kit = product.selectedOptions[0]?.dataset.kit === "yes";
        group.querySelector("[data-quantity-field]").hidden = kit;
        quantity.disabled = kit;
        quantity.required = !kit;
      }
      const label = existing ? product.selectedOptions[0].textContent.trim() : name.value.trim() || code.value.trim();
      group.querySelector("legend").textContent = label ? `Grupo ${number} · ${label}` : `Grupo ${number}`;
      updateOptions();
    }

    product.addEventListener("change", updateGroup);
    code.addEventListener("change", updateGroup);
    name.addEventListener("change", updateGroup);
    group.querySelector("[data-remove-group]").addEventListener("click", () => {
      group.remove();
      updateOptions();
    });
    groups.append(group);
    updateGroup();
    return group;
  }

  if (submitted) {
    const restored = submitted.groups.map(addGroup);
    for (const select of selections) {
      const target = submitted.assignments[select.dataset.catalogAssignment];
      if (target === null) select.value = "exclude";
      if (restored[target]) select.value = restored[target].dataset.groupId;
    }
    if (opening) opening.value = submitted.opening_at;
  }

  document.getElementById("catalog-add-group").addEventListener("click", () => {
    addGroup().querySelector("[data-group-product]").focus();
  });

  const filter = document.getElementById("catalog-filter");
  const tableRows = form.querySelectorAll("[data-catalog-row]");
  filter.addEventListener("input", () => {
    const term = filter.value.trim().toLocaleLowerCase("pt-BR");
    for (const row of tableRows) {
      const details = row.cells[0].textContent + row.cells[1].textContent;
      row.hidden = !details.toLocaleLowerCase("pt-BR").includes(term);
    }
  });

  form.addEventListener("submit", event => {
    if (event.submitter?.id === "catalog-refresh-links") {
      form.elements.selecao.value = JSON.stringify({groups: [], assignments: {}, refresh_aliases: true});
      return;
    }
    const assignments = {};
    const groupList = [...groups.children];
    for (const select of selections) {
      if (select.value === "exclude") {
        assignments[select.dataset.catalogAssignment] = null;
      } else if (select.value) {
        assignments[select.dataset.catalogAssignment] = groupList.findIndex(
          group => group.dataset.groupId === select.value
        );
      }
    }
    const error = document.getElementById("catalog-form-error");
    if (Object.keys(assignments).length === 0) {
      error.textContent = "Selecione pelo menos um anúncio ou variação.";
      error.hidden = false;
      event.preventDefault();
      return;
    }
    const usedGroups = new Set(Object.values(assignments));
    if (groupList.some((_, index) => !usedGroups.has(index))) {
      error.textContent = "Associe ao menos um anúncio ou variação a cada grupo.";
      error.hidden = false;
      event.preventDefault();
      return;
    }
    error.hidden = true;
    form.elements.selecao.value = JSON.stringify({
      assignments,
      opening_at: opening?.value ?? "",
      groups: groupList.map(group => {
        const product = group.querySelector("[data-group-product]");
        const quantity = group.querySelector("[data-group-quantity]");
        return {
          code: group.querySelector("[data-group-code]").value,
          name: group.querySelector("[data-group-name]").value,
          product_id: product.value ? Number(product.value) : null,
          home_quantity: quantity && !quantity.disabled && quantity.value ? Number(quantity.value) : null,
        };
      }),
    });
  });
})();
