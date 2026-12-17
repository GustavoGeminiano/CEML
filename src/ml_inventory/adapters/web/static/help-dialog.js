(function () {
  function initHelpDialog() {
    var openBtn = document.getElementById("page-help-btn");
    var dialog = document.getElementById("page-help-dialog");
    if (!openBtn || !dialog) return;

    var closeBtns = dialog.querySelectorAll("[data-help-close]");
    var lastFocused = null;

    function openHelp() {
      lastFocused = document.activeElement;
      if (typeof dialog.showModal === "function") {
        if (!dialog.open) dialog.showModal();
      } else {
        dialog.setAttribute("open", "open");
      }
      var primaryClose = dialog.querySelector("[data-help-close]");
      if (primaryClose) primaryClose.focus();
    }

    function closeHelp() {
      if (typeof dialog.close === "function") {
        if (dialog.open) dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
      if (lastFocused && typeof lastFocused.focus === "function") {
        lastFocused.focus();
      } else {
        openBtn.focus();
      }
    }

    openBtn.addEventListener("click", openHelp);
    closeBtns.forEach(function (btn) {
      btn.addEventListener("click", closeHelp);
    });
    dialog.addEventListener("click", function (ev) {
      if (ev.target === dialog) {
        closeHelp();
      }
    });
    dialog.addEventListener("cancel", function (ev) {
      ev.preventDefault();
      closeHelp();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initHelpDialog);
  } else {
    initHelpDialog();
  }
})();
