document.querySelectorAll(".count-stepper").forEach((stepper) => {
  const input = stepper.querySelector("input");
  stepper.querySelectorAll("[data-count-step]").forEach((button) => {
    button.addEventListener("click", () => {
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
  const controls = [...form.querySelectorAll("button, input:not([type=hidden])")];
  const save = form.querySelector("[type=submit]");
  let pending = null;
  let busy = false;

  input.addEventListener("input", () => {
    feedback.textContent = "Alteração pendente.";
    feedback.classList.remove("count-error");
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    if (!pending && !/^\d+$/.test(input.value)) {
      feedback.textContent = "Informe uma quantidade inteira a partir de zero.";
      feedback.classList.add("count-error");
      return;
    }
    pending ??= new URLSearchParams(new FormData(form));
    busy = true;
    controls.forEach((control) => { control.disabled = true; });
    feedback.textContent = "Salvando…";
    feedback.classList.remove("count-error");
    try {
      const response = await fetch(form.action, { method: "POST", body: pending });
      if (response.status >= 500) throw new Error("Envio sem confirmação");
      const state = await response.json();
      pending = null;
      if (response.ok || response.status === 409) {
        form.elements.version.value = state.version;
        form.elements.request_id.value = state.request_id;
        if (response.ok) input.value = state.quantity ?? "";
      }
      if (response.status === 409) {
        feedback.textContent = `Saldo mudou para ${state.quantity ?? "N/A"}. Confira antes de salvar novamente.`;
      } else {
        feedback.textContent = response.ok ? "Contagem salva." : state.message;
      }
      feedback.classList.toggle("count-error", !response.ok);
    } catch {
      feedback.textContent = "Sem confirmação. Clique em Salvar para reenviar a mesma contagem.";
      feedback.classList.add("count-error");
    } finally {
      busy = false;
      controls.forEach((control) => { control.disabled = Boolean(pending) && control !== save; });
    }
  });
});

document.getElementById("peca-selecionada")?.scrollIntoView({ block: "center" });
