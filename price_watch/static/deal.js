// Ofertas: copiar cupom e compartilhar
function copyCoupon(btn) {
  const code = btn.dataset.code;
  const done = () => { const b = btn.querySelector("b"); const old = b.textContent; b.textContent = "copiado!"; setTimeout(() => (b.textContent = old), 1500); };
  if (navigator.clipboard) navigator.clipboard.writeText(code).then(done, done); else done();
}
async function shareDeal(btn) {
  const data = { title: btn.dataset.title, url: location.href };
  try {
    if (navigator.share) { await navigator.share(data); return; }
    await navigator.clipboard.writeText(data.url);
    btn.querySelector("span").textContent = "Link copiado";
  } catch (e) {}
}
