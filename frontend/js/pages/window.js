/* 畸形字节流台 · 窗口策略附页（页面引导；窗口状态渲染在 window_lock.js） */
(function () {
  const title = "窗口策略附页";
  function start() {
    MF.wireChrome();
    setTimeout(async () => {
      try { await MF.boot(title); }
      catch (e) { MF.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
