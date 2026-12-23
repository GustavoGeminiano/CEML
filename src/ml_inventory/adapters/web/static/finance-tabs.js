/* Accessible workspace tabs for /financeiro — offline, zero external dependencies. */
(function () {
  var STORAGE_KEY = "cefml:fin-tab";
  var HASH_TO_TAB = {
    "balanco-dre": "resumo",
    "fin-canais-ads": "resumo",
    "fin-conferencia": "resumo",
    "fin-caixa": "resumo",
    "fin-produtos": "resumo",
    "fin-fechamento": "resumo",
    "checklist-contas": "contas",
    "fin-nova-conta-modelo": "contas",
    "gastos-lancamentos": "lancamentos",
    "fin-novo-lancamento": "lancamentos",
    "fin-recorrentes": "lancamentos",
    "custos-pecas": "custos",
    "fin-regras-custo": "custos",
    "fin-custos-externos": "custos",
    "patrimonio": "patrimonio",
    "fin-gerir-contas": "patrimonio"
  };

  function initFinanceTabs() {
    var tablist = document.querySelector("[data-fin-tablist]");
    if (!tablist) return;

    var tabs = Array.from(tablist.querySelectorAll("[data-fin-tab]"));
    var panels = Array.from(document.querySelectorAll("[data-fin-panel]"));
    var showAllBtn = document.querySelector("[data-fin-show-all]");
    if (!tabs.length || !panels.length) return;

    var validNames = tabs.map(function (t) { return t.dataset.finTab; });
    var showingAll = false;
    var activeTab = validNames[0];

    function safeGetStorage() {
      try { return sessionStorage.getItem(STORAGE_KEY); } catch (_) { return null; }
    }

    function safeSetStorage(val) {
      try { sessionStorage.setItem(STORAGE_KEY, val); } catch (_) {}
    }

    function tabForHash() {
      if (!location.hash) return null;
      var id;
      try { id = decodeURIComponent(location.hash.slice(1)); } catch (_) { return null; }
      if (!id) return null;
      if (HASH_TO_TAB[id]) return HASH_TO_TAB[id];
      var el = document.getElementById(id);
      if (!el) return null;
      var panel = el.closest("[data-fin-panel]");
      return panel ? panel.dataset.finPanel : null;
    }

    function revealAncestors(el) {
      for (var node = el; node; node = node.parentElement) {
        if (node.tagName === "DETAILS") node.open = true;
      }
    }

    function applyState(name, persist) {
      if (validNames.indexOf(name) === -1) name = validNames[0];
      activeTab = name;
      showingAll = false;

      tabs.forEach(function (tab) {
        var selected = tab.dataset.finTab === name;
        tab.setAttribute("aria-selected", selected ? "true" : "false");
        tab.setAttribute("tabindex", selected ? "0" : "-1");
      });

      panels.forEach(function (panel) {
        panel.hidden = panel.dataset.finPanel !== name;
      });

      if (showAllBtn) {
        showAllBtn.setAttribute("aria-pressed", "false");
        showAllBtn.textContent = "Ver tudo";
      }

      if (persist) safeSetStorage(name);
    }

    function applyShowAll() {
      showingAll = true;
      tabs.forEach(function (tab) {
        tab.setAttribute("aria-selected", "false");
        tab.setAttribute("tabindex", "-1");
      });
      if (tabs[0]) tabs[0].setAttribute("tabindex", "0");
      panels.forEach(function (panel) {
        panel.hidden = false;
      });
      if (showAllBtn) {
        showAllBtn.setAttribute("aria-pressed", "true");
        showAllBtn.textContent = "Voltar às abas";
      }
      safeSetStorage("all");
    }

    tabs.forEach(function (tab, idx) {
      tab.addEventListener("click", function () {
        applyState(tab.dataset.finTab, true);
      });

      tab.addEventListener("keydown", function (ev) {
        var nextIdx = null;
        if (ev.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
        else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
        else if (ev.key === "Home") nextIdx = 0;
        else if (ev.key === "End") nextIdx = tabs.length - 1;
        if (nextIdx === null) return;
        ev.preventDefault();
        var targetTab = tabs[nextIdx];
        applyState(targetTab.dataset.finTab, true);
        targetTab.focus();
      });
    });

    if (showAllBtn) {
      showAllBtn.addEventListener("click", function () {
        if (showingAll) applyState(activeTab, true);
        else applyShowAll();
      });
    }

    panels.forEach(function (panel) {
      panel.addEventListener("submit", function () {
        if (!showingAll) safeSetStorage(panel.dataset.finPanel);
      }, true);
    });

    document.addEventListener("invalid", function (ev) {
      var panel = ev.target && ev.target.closest ? ev.target.closest("[data-fin-panel]") : null;
      if (panel && panel.hidden) {
        applyState(panel.dataset.finPanel, true);
      }
    }, true);

    function syncFromHash() {
      var hashTab = tabForHash();
      if (!hashTab) return false;
      applyState(hashTab, true);
      var id = decodeURIComponent(location.hash.slice(1));
      var target = document.getElementById(id);
      if (target) {
        revealAncestors(target);
        requestAnimationFrame(function () {
          target.scrollIntoView({ block: "start" });
        });
      }
      return true;
    }

    window.addEventListener("hashchange", syncFromHash);

    var hiddenBeforePrint = [];
    window.addEventListener("beforeprint", function () {
      hiddenBeforePrint = panels.filter(function (p) { return p.hidden; });
      hiddenBeforePrint.forEach(function (p) { p.hidden = false; });
    });
    window.addEventListener("afterprint", function () {
      hiddenBeforePrint.forEach(function (p) { p.hidden = true; });
      hiddenBeforePrint = [];
    });

    if (!syncFromHash()) {
      var saved = safeGetStorage();
      if (saved === "all") {
        applyShowAll();
      } else if (saved && validNames.indexOf(saved) !== -1) {
        applyState(saved, false);
      } else {
        applyState(validNames[0], false);
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initFinanceTabs);
  } else {
    initFinanceTabs();
  }
})();
