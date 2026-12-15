/* Native disclosures: keyboard accessible, offline, and safe around form validation. */
(function () {
  function reveal(element) {
    for (let node = element; node; node = node.parentElement) {
      if (node.tagName === 'DETAILS') node.open = true;
    }
  }
  function revealHash() {
    if (!location.hash) return;
    let id;
    try { id = decodeURIComponent(location.hash.slice(1)); } catch (_) { return; }
    const target = document.getElementById(id);
    if (target) { reveal(target); target.scrollIntoView({ block: 'start' }); }
  }
  function setup(root) {
    root.querySelectorAll('details[data-disclosure]').forEach(function (panel) {
      if (panel.dataset.ready) return;
      panel.dataset.ready = 'true';
      const key = 'ceml:disclosure:' + location.pathname + ':' + panel.id;
      try {
        const saved = sessionStorage.getItem(key);
        if (saved !== null && !panel.closest('.nav-drawer') && panel.dataset.forceOpen !== 'true') panel.open = saved === 'true';
      } catch (_) { /* Storage may be disabled; native disclosure still works. */ }
      panel.addEventListener('toggle', function () {
        try { sessionStorage.setItem(key, String(panel.open)); } catch (_) {}
      });
    });
    root.querySelectorAll('details .alert-error, details [aria-invalid="true"]').forEach(reveal);
  }
  setup(document);
  revealHash();
  window.addEventListener('hashchange', revealHash);
  document.addEventListener('invalid', function (event) { reveal(event.target); }, true);
  document.addEventListener('htmx:afterSwap', function () { setup(document); });
  document.addEventListener('change', function (event) {
    const input = event.target;
    if (input.type !== 'file') return;
    const panel = input.closest('.report-slot');
    const state = panel && panel.querySelector('[data-file-state]');
    if (!state) return;
    if (!state.dataset.original) state.dataset.original = state.textContent;
    state.textContent = input.files.length ? 'Selecionado: ' + input.files[0].name : state.dataset.original;
    panel.classList.toggle('has-selection', Boolean(input.files.length));
  });
  document.addEventListener('toggle', function (event) {
    const target = event.target;
    if (!(target instanceof HTMLDetailsElement)) return;
    if (!target.classList.contains('return-arrival-split') || !target.open) return;
    document.querySelectorAll('details.return-arrival-split[open]').forEach(function (other) {
      if (other !== target) other.open = false;
    });
  }, true);
  document.addEventListener('click', function (event) {
    const openSplits = document.querySelectorAll('details.return-arrival-split[open]');
    if (!openSplits.length) return;
    openSplits.forEach(function (panel) {
      if (!panel.contains(event.target)) panel.open = false;
    });
  });
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') return;
    document.querySelectorAll('details.return-arrival-split[open]').forEach(function (panel) {
      panel.open = false;
      const trigger = panel.querySelector('.return-arrival-trigger');
      if (trigger) trigger.focus();
    });
  });
  let closedForPrint = [];
  window.addEventListener('beforeprint', function () {
    closedForPrint = Array.from(document.querySelectorAll('main details:not([open]):not(.return-arrival-split)'));
    closedForPrint.forEach(function (panel) { panel.open = true; });
  });
  window.addEventListener('afterprint', function () {
    closedForPrint.forEach(function (panel) { panel.open = false; });
  });
})();
