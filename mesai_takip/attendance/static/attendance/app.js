(() => {
  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-open-dialog]");
    if (opener) {
      const dialog = document.getElementById(opener.dataset.openDialog);
      if (dialog && typeof dialog.showModal === "function") dialog.showModal();
      return;
    }
    const closer = event.target.closest("[data-close-dialog]");
    if (closer) closer.closest("dialog")?.close();
  });

  document.addEventListener("DOMContentLoaded", () => {
    document.querySelector('[aria-invalid="true"]')?.focus();
  });

  let unsavedForm = null;
  document.addEventListener("change", (event) => {
    const form = event.target.closest("form[data-warn-unsaved]");
    if (form) unsavedForm = form;
  });
  window.addEventListener("beforeunload", (event) => {
    if (unsavedForm) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
      event.preventDefault();
      return;
    }
    if (form === unsavedForm) unsavedForm = null;
    const button = event.submitter || form.querySelector('[type="submit"]');
    if (button && button.dataset.busyText) {
      requestAnimationFrame(() => {
        button.setAttribute("aria-busy", "true");
        button.disabled = true;
        button.textContent = button.dataset.busyText;
      });
    }
  });
})();