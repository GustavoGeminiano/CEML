function foldText(value) {
  return String(value || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .trim();
}

const createForm = document.getElementById("criar-grupo-form");
const pickerFilter = document.getElementById("filtro-sem-grupo");
const pickerList = document.getElementById("lista-pecas-sem-grupo");
const selectedBadge = document.getElementById("grupos-selecionados-qtd");

if (createForm && pickerList) {
  const checkboxes = [...pickerList.querySelectorAll('input[type="checkbox"][name="produto_ids"]')];
  const updateCount = () => {
    const count = checkboxes.filter((cb) => cb.checked).length;
    if (selectedBadge) {
      selectedBadge.textContent = count === 1 ? "1 selecionada" : `${count} selecionada(s)`;
    }
  };
  checkboxes.forEach((cb) => cb.addEventListener("change", updateCount));
  updateCount();

  if (pickerFilter) {
    pickerFilter.addEventListener("input", () => {
      const q = foldText(pickerFilter.value);
      pickerList.querySelectorAll(".group-picker-item").forEach((item) => {
        const hay = foldText(item.dataset.groupFilter || item.textContent);
        item.hidden = Boolean(q) && !hay.includes(q);
      });
    });
  }
}

const renameFilter = document.getElementById("filtro-renomear-avulsas");
const renameList = document.getElementById("lista-renomear-avulsas");

if (renameFilter && renameList) {
  renameFilter.addEventListener("input", () => {
    const q = foldText(renameFilter.value);
    renameList.querySelectorAll(".group-rename-row").forEach((row) => {
      const hay = foldText(row.dataset.renameFilter || row.textContent);
      row.hidden = Boolean(q) && !hay.includes(q);
    });
  });
}
