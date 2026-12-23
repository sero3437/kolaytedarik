// Harici yazdırma betiği (CSP script-src 'self' politikasıyla tam uyumlu)
document.addEventListener("DOMContentLoaded", () => {
  const btn = document.getElementById("printPoBtn");
  if (btn) {
    btn.addEventListener("click", () => window.print());
  }
});
