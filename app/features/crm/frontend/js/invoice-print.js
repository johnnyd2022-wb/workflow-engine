/* Print page of a Biz-E invoice (SALES-NX-PRINT): the Print button. No inline handlers (CSP). */
document.addEventListener('DOMContentLoaded', () => {
  const button = document.querySelector('[data-print-invoice]');
  if (button) button.addEventListener('click', () => window.print());
});
