// Ortak küçük davranışlar. Sayfaya özel betikler kendi şablonlarındadır.
(() => {
  // Pencereler: <button data-open-dialog="id"> açar, <button data-close-dialog> kapatır.
  // Yerel <dialog> odağı içeride tutar, Escape ile kapanır ve odağı açan düğmeye geri verir.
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

  // Sunucu bir formu hatayla geri döndürdüyse ilk hatalı alana odaklan.
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelector('[aria-invalid="true"]')?.focus();
  });

  // Kaydedilmemiş değişiklik: <form data-warn-unsaved> değiştirilip kaydedilmeden sayfadan çıkılırsa uyar.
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

  // Onay isteyen formlar: <form data-confirm="Mesaj">.
  // Gönderilen formun düğmesi devre dışı kalır ve "…" ile biten metni gösterir (çift gönderim olmasın).
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) {
      event.preventDefault();
      return;
    }
    if (form === unsavedForm) unsavedForm = null;  // kaydediliyor: uyarı gerekmez
    const button = event.submitter || form.querySelector('[type="submit"]');
    if (button && button.dataset.busyText) {
      // Düğmenin name/value değeri gönderime girsin diye devre dışı bırakma bir sonraki karede yapılır.
      requestAnimationFrame(() => {
        button.setAttribute("aria-busy", "true");
        button.disabled = true;
        button.textContent = button.dataset.busyText;
      });
    }
  });
})();
