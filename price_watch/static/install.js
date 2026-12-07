// Instalação do app (boas-vindas e lista de primeiros passos)
let deferredInstall = null;
function isInstalled() {
  try { if (localStorage.getItem("gerto:installed")) return true; } catch (e) {}
  return matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
}
function markInstalled() { try { localStorage.setItem("gerto:installed", "1"); } catch (e) {} }
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  deferredInstall = e;
  document.querySelectorAll("[data-install]").forEach((b) => (b.hidden = false));
});
window.addEventListener("appinstalled", () => { markInstalled(); location.reload(); });
if (matchMedia("(display-mode: standalone)").matches) markInstalled();
async function installApp() {
  if (!deferredInstall) return;
  deferredInstall.prompt();
  const r = await deferredInstall.userChoice;
  deferredInstall = null;
  if (r.outcome === "accepted") { markInstalled(); location.reload(); }
}
