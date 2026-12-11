const activeList = document.getElementById("contagem-ativos-lista");
const activeEmpty = document.getElementById("contagem-ativos-vazio");
const inactiveGroup = document.getElementById("produtos-inativos-grupo");
const inactiveList = document.getElementById("produtos-inativos-lista");
const inactiveCount = document.getElementById("produtos-inativos-qtd");
const batchBar = document.getElementById("contagem-lote-barra");
const batchStatus = document.getElementById("contagem-lote-status");
const batchButton = document.getElementById("salvar-todas-contagens");

const rowControllers = [];
const rowById = new Map();
let batchBusy = false;

function insertOrdered(container, row) {
  if (!container) return;
  const index = Number(row.dataset.sortIndex ?? 0);
  const next = [...container.children].find(
    (child) => Number(child.dataset.sortIndex ?? 0) > index
  );
  if (next) {
    container.insertBefore(row, next);
  } else {
    container.appendChild(row);
  }
}

function syncContainers() {
  if (activeEmpty && activeList) {
    activeEmpty.hidden = activeList.children.length > 0;
  }
  if (inactiveGroup && inactiveList) {
    const count = inactiveList.children.length;
    if (inactiveCount) inactiveCount.textContent = String(count);
    inactiveGroup.hidden = count === 0;
    if (count === 0) inactiveGroup.open = false;
  }
}

function formatBatchSummary(saved, conflicts, errors) {
  const parts = [];
  if (saved > 0) parts.push(saved === 1 ? "1 salva" : `${saved} salvas`);
  if (conflicts > 0) parts.push(conflicts === 1 ? "1 com conflito" : `${conflicts} com conflito`);
  if (errors > 0) parts.push(errors === 1 ? "1 com erro" : `${errors} com erro`);
  if (conflicts === 0 && errors === 0) {
    return saved === 1 ? "1 alteração salva." : `${saved} alterações salvas.`;
  }
  return `${parts.join(" · ")}. Confira os avisos abaixo.`;
}

function refreshBatchBar(keepStatusMessage = false) {
  const activeHasItems = Boolean(activeList && activeList.children.length > 0);
  if (batchBar) batchBar.hidden = !activeHasItems;

  const dirtyCount = rowControllers.filter((ctrl) => ctrl.isDirty()).length;
  const anyRowBusy = rowControllers.some((ctrl) => ctrl.isBusy());

  if (batchButton) {
    batchButton.disabled = batchBusy || anyRowBusy || dirtyCount === 0;
    if (batchBusy) {
      batchButton.textContent = "Salvando alterações…";
    } else {
      batchButton.textContent =
        dirtyCount > 0
          ? `Salvar todas as alterações (${dirtyCount})`
          : "Salvar todas as alterações";
    }
  }

  if (!keepStatusMessage && batchStatus && !batchBusy) {
    batchStatus.classList.remove("count-error");
    if (dirtyCount === 0) {
      batchStatus.textContent = "Altere quantas peças quiser e salve tudo de uma vez.";
    } else if (dirtyCount === 1) {
      batchStatus.textContent = "1 alteração pendente.";
    } else {
      batchStatus.textContent = `${dirtyCount} alterações pendentes.`;
    }
  }
}

document.querySelectorAll(".count-stepper").forEach((stepper) => {
  const input = stepper.querySelector("input");
  stepper.querySelectorAll("[data-count-step]").forEach((button) => {
    button.addEventListener("click", () => {
      if (input.disabled || button.disabled) return;
      const step = Number(button.dataset.countStep);
      if (!input.value && step < 0) return;
      const count = /^-?\d+$/.test(input.value) ? Number(input.value) : 0;
      input.value = Math.min(2147483647, Math.max(0, count + step));
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  });
});

document.querySelectorAll("[data-count-row]").forEach((form) => {
  const input = form.elements.quantidade;
  const feedback = form.querySelector(".count-feedback");
  const stepButtons = [...form.querySelectorAll("[data-count-step]")];
  const save = form.querySelector("[data-count-save]");
  const toggleBtn = form.querySelector("[data-count-toggle]");
  const badge = form.querySelector(".count-inactive-badge");
  const pieceName = form.querySelector(".count-piece strong")?.textContent?.trim() || "peça";
  const produtoId = form.dataset.produtoId;

  let pendingPayload = null;
  let busy = false;
  let clickedToggle = false;

  const isInactive = () => form.classList.contains("count-row-inactive");
  const isDirty = () =>
    !isInactive() &&
    (Boolean(pendingPayload) || input.value.trim() !== (form.dataset.savedValue ?? ""));

  const syncDisabled = () => {
    const lockCount = busy || batchBusy || isInactive() || Boolean(pendingPayload);
    input.disabled = lockCount;
    stepButtons.forEach((btn) => { btn.disabled = lockCount; });
    if (save) save.disabled = busy || batchBusy || isInactive();
    if (toggleBtn) toggleBtn.disabled = busy || batchBusy;
  };

  const setBusy = (flag) => {
    busy = flag;
    syncDisabled();
  };

  const applyActiveVisuals = (inactive) => {
    form.classList.toggle("count-row-inactive", inactive);
    if (save) {
      save.hidden = inactive;
      save.disabled = inactive;
    }
    if (badge) badge.hidden = !inactive;
    if (toggleBtn) {
      toggleBtn.value = inactive ? "1" : "0";
      toggleBtn.textContent = inactive ? "Voltar para contagem" : "Retirar da contagem";
      toggleBtn.classList.toggle("count-toggle-btn-retire", !inactive);
      toggleBtn.setAttribute(
        "aria-label",
        inactive ? `Voltar ${pieceName} para contagem` : `Retirar ${pieceName} da contagem`
      );
    }
    insertOrdered(inactive ? inactiveList : activeList, form);
    syncContainers();
  };

  const applySaveResult = (ok, state, statusCode) => {
    pendingPayload = null;
    if (ok || statusCode === 409) {
      form.elements.version.value = state.version;
      form.elements.request_id.value = state.request_id;
      const committed = state.quantity === null || state.quantity === undefined ? "" : String(state.quantity);
      form.dataset.savedValue = committed;
      if (ok) input.value = committed;
    }
    if (statusCode === 409) {
      feedback.textContent = `Saldo mudou para ${state.quantity ?? "N/A"}. Confira antes de salvar novamente.`;
    } else {
      feedback.textContent = ok ? "Contagem salva." : (state.message || "Não foi possível salvar.");
    }
    feedback.classList.toggle("count-error", !ok);
  };

  const applyBatchResult = (item) => {
    pendingPayload = null;
    if (item.status === "ok" || item.status === "conflict") {
      form.elements.version.value = item.version;
      form.elements.request_id.value = item.request_id;
      const committed = item.quantity === null || item.quantity === undefined ? "" : String(item.quantity);
      form.dataset.savedValue = committed;
      if (item.status === "ok") input.value = committed;
    }
    feedback.textContent = item.message || (item.status === "ok" ? "Contagem salva." : "Erro ao salvar.");
    feedback.classList.toggle("count-error", item.status !== "ok");
  };

  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => { clickedToggle = true; });
  }
  if (save) {
    save.addEventListener("click", () => { clickedToggle = false; });
  }

  const handleInputChange = () => {
    if (input.value.trim() === (form.dataset.savedValue ?? "") && !pendingPayload) {
      feedback.textContent = "";
      feedback.classList.remove("count-error");
    } else {
      feedback.textContent = "Alteração pendente.";
      feedback.classList.remove("count-error");
    }
    refreshBatchBar();
  };
  input.addEventListener("input", handleInputChange);
  input.addEventListener("change", handleInputChange);

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submitter = event.submitter || null;
    const isToggle = submitter ? submitter.hasAttribute("data-count-toggle") : clickedToggle;
    clickedToggle = false;

    if (busy || batchBusy) return;

    if (isToggle && toggleBtn) {
      setBusy(true);
      feedback.textContent = "Atualizando…";
      feedback.classList.remove("count-error");
      refreshBatchBar(true);
      try {
        const response = await fetch(toggleBtn.formAction, {
          method: "POST",
          headers: { Accept: "application/json" },
          body: new URLSearchParams({ ativo: toggleBtn.value }),
        });
        const data = await response.json();
        if (!response.ok) {
          feedback.textContent = data.message || "Não foi possível atualizar a peça.";
          feedback.classList.add("count-error");
          return;
        }
        pendingPayload = null;
        form.elements.version.value = data.version;
        form.elements.request_id.value = data.request_id;
        const committed = data.quantity === null || data.quantity === undefined ? "" : String(data.quantity);
        input.value = committed;
        form.dataset.savedValue = committed;
        applyActiveVisuals(!data.ativo);
        feedback.textContent = data.message || "Status atualizado.";
        feedback.classList.remove("count-error");
      } catch {
        feedback.textContent = "Sem confirmação ao atualizar o status da peça.";
        feedback.classList.add("count-error");
      } finally {
        setBusy(false);
        refreshBatchBar();
      }
      return;
    }

    if (isInactive()) return;
    if (!pendingPayload && !/^\d+$/.test(input.value.trim())) {
      feedback.textContent = "Informe uma quantidade inteira a partir de zero.";
      feedback.classList.add("count-error");
      return;
    }
    pendingPayload ??= {
      quantidade: input.value.trim(),
      version: form.elements.version.value,
      request_id: form.elements.request_id.value,
    };
    setBusy(true);
    feedback.textContent = "Salvando…";
    feedback.classList.remove("count-error");
    refreshBatchBar(true);
    try {
      const response = await fetch(form.action, {
        method: "POST",
        body: new URLSearchParams(pendingPayload),
      });
      if (response.status >= 500) throw new Error("Envio sem confirmação");
      const state = await response.json();
      applySaveResult(response.ok, state, response.status);
    } catch {
      feedback.textContent = "Sem confirmação. Clique em Salvar para reenviar a mesma contagem.";
      feedback.classList.add("count-error");
    } finally {
      setBusy(false);
      refreshBatchBar();
    }
  });

  const controller = {
    produtoId,
    form,
    input,
    feedback,
    isInactive,
    isDirty,
    isBusy: () => busy,
    hasPending: () => Boolean(pendingPayload),
    setBusy,
    syncDisabled,
    prepareBatchItem: () => {
      pendingPayload ??= {
        quantidade: input.value.trim(),
        version: form.elements.version.value,
        request_id: form.elements.request_id.value,
      };
      return {
        produto_id: Number(produtoId),
        ...pendingPayload,
      };
    },
    clearPending: () => {
      pendingPayload = null;
    },
    applyBatchResult,
  };
  rowControllers.push(controller);
  if (produtoId) rowById.set(String(produtoId), controller);
});

if (batchButton && batchBar) {
  batchButton.addEventListener("click", async () => {
    if (batchBusy || rowControllers.some((ctrl) => ctrl.isBusy())) return;
    const dirtyRows = rowControllers.filter((ctrl) => ctrl.isDirty());
    if (dirtyRows.length === 0) {
      refreshBatchBar();
      return;
    }

    const validRows = [];
    const invalidRows = [];
    for (const ctrl of dirtyRows) {
      const trimmed = ctrl.input.value.trim();
      if (/^\d+$/.test(trimmed) || ctrl.hasPending()) {
        validRows.push(ctrl);
      } else {
        invalidRows.push(ctrl);
      }
    }
    for (const ctrl of invalidRows) {
      ctrl.feedback.textContent = "Informe uma quantidade inteira a partir de zero.";
      ctrl.feedback.classList.add("count-error");
    }

    if (validRows.length === 0) {
      if (batchStatus) {
        batchStatus.textContent = "Corrija a quantidade destacada antes de salvar.";
        batchStatus.classList.add("count-error");
      }
      invalidRows[0]?.form.scrollIntoView({ block: "center" });
      return;
    }

    batchBusy = true;
    rowControllers.forEach((ctrl) => { ctrl.syncDisabled(); });
    const payloadItems = validRows.map((ctrl) => {
      ctrl.setBusy(true);
      ctrl.feedback.textContent = "Salvando…";
      ctrl.feedback.classList.remove("count-error");
      return ctrl.prepareBatchItem();
    });
    if (batchStatus) {
      batchStatus.classList.remove("count-error");
      batchStatus.textContent =
        validRows.length === 1
          ? "Salvando 1 alteração…"
          : `Salvando ${validRows.length} alterações…`;
    }
    refreshBatchBar(true);

    let keepSummary = false;
    try {
      const response = await fetch(batchBar.dataset.batchUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
        },
        body: JSON.stringify({ itens: payloadItems }),
      });
      if (response.status >= 500) throw new Error("Envio sem confirmação");
      const data = await response.json();
      if (!response.ok) {
        validRows.forEach((ctrl) => {
          ctrl.clearPending();
          ctrl.feedback.textContent = data.message || "Não foi possível salvar as alterações.";
          ctrl.feedback.classList.add("count-error");
        });
        if (batchStatus) {
          batchStatus.textContent = data.message || "Não foi possível salvar as alterações.";
          batchStatus.classList.add("count-error");
        }
        keepSummary = true;
        return;
      }

      const attentionRows = [...invalidRows];
      for (const item of data.results || []) {
        const ctrl = rowById.get(String(item.produto_id));
        if (!ctrl) continue;
        ctrl.applyBatchResult(item);
        if (item.status !== "ok") attentionRows.push(ctrl);
      }

      const totalErrors = Number(data.error_count || 0) + invalidRows.length;
      const summary = formatBatchSummary(
        Number(data.saved_count || 0),
        Number(data.conflict_count || 0),
        totalErrors
      );
      if (batchStatus) {
        batchStatus.textContent = summary;
        batchStatus.classList.toggle("count-error", Number(data.conflict_count || 0) > 0 || totalErrors > 0);
      }
      keepSummary = true;
      attentionRows[0]?.form.scrollIntoView({ block: "center" });
    } catch {
      validRows.forEach((ctrl) => {
        ctrl.feedback.textContent = "Sem confirmação. Clique em Salvar para reenviar.";
        ctrl.feedback.classList.add("count-error");
      });
      if (batchStatus) {
        batchStatus.textContent = "Sem confirmação ao enviar em lote. Clique novamente para reenviar com segurança.";
        batchStatus.classList.add("count-error");
      }
      keepSummary = true;
    } finally {
      batchBusy = false;
      validRows.forEach((ctrl) => { ctrl.setBusy(false); });
      rowControllers.forEach((ctrl) => { ctrl.syncDisabled(); });
      refreshBatchBar(keepSummary);
    }
  });
}

syncContainers();
refreshBatchBar();
window.addEventListener("pageshow", () => {
  rowControllers.forEach((ctrl) => { ctrl.syncDisabled(); });
  refreshBatchBar();
});
document.getElementById("peca-selecionada")?.scrollIntoView({ block: "center" });
