// Notificações do app (Conta e boas-vindas): permissão, registro do aparelho e remoção
function keyBytes(b64) {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
}
function pushHint(msg) { const h = document.getElementById("push-hint"); if (h) h.textContent = msg; }
async function pushReady() {
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
    pushHint("Este navegador não suporta notificações. No Android, use o Chrome com o app instalado.");
    return null;
  }
  return navigator.serviceWorker.ready;
}
async function pushOn(btn, onDone) {
  const reg = await pushReady(); if (!reg) return;
  btn.disabled = true;
  try {
    if (await Notification.requestPermission() !== "granted") {
      pushHint("Permissão negada. Libere as notificações do Gerto nas configurações do celular.");
      return;
    }
    const { key } = await (await fetch("/push/key")).json();
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(key) });
    const r = await fetch("/push/subscribe", { method: "POST", headers: { "Content-Type": "application/json" },
                                               body: JSON.stringify(sub) });
    if (r.ok) (onDone || (() => location.reload()))(); else pushHint("Não consegui ativar. Tente de novo.");
  } catch (e) { pushHint("Não consegui ativar (" + e.name + ")."); }
  finally { btn.disabled = false; }
}
async function pushOff(btn) {
  const reg = await pushReady(); if (!reg) return;
  const sub = await reg.pushManager.getSubscription();
  if (sub) {
    await fetch("/push/unsubscribe", { method: "POST", headers: { "Content-Type": "application/json" },
                                       body: JSON.stringify({ endpoint: sub.endpoint }) });
    await sub.unsubscribe();
  }
  location.reload();
}
