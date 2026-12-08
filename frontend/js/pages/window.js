/* 畸形字节流台 · 窗口策略附页 */
(function () {
  const title = "窗口策略";
  let lastState = null;

  function applyLockUi(st) {
    const locked = !!(st && st.lock && st.lock.locked);
    document.querySelectorAll("#window-form input, #window-form button, #btn-promote, #btn-direct")
      .forEach((el) => {
        if (el.id === "btn-direct") return; // 直写按钮保留，用于活跑期验证被后端 409 拒绝
        el.disabled = locked;
        el.title = locked ? "活跑锁：解压进行中，窗口参数冻结" : "";
      });
    const formal = st && st.formal;
    if (formal) document.getElementById("base-version").value = formal.version;
  }

  async function refresh() {
    const st = await MF.get("/api/window/state");
    lastState = st;
    document.getElementById("formal-box").textContent = JSON.stringify(st.formal, null, 2);
    document.getElementById("shadow-box").textContent = st.shadow
      ? JSON.stringify(st.shadow, null, 2) : "（无待提升影子窗）";
    document.getElementById("convention-box").textContent =
      (st.read_convention || "") + "\n热修模式：" + (st.hot_patch || "");
    applyLockUi(st);
    await MF.renderWindowLock();
  }

  function bind() {
    MF.wireChrome();
    document.getElementById("window-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        const out = await MF.post("/api/window/intent", body);
        MF.flash(out.accepted === "shadow"
          ? "活跑锁：改窗意图已入影子窗，正式窗未变"
          : "闲时：已直接形成新正式窗版本", false);
        await refresh();
      } catch (ex) { MF.flash(ex, true); await refresh(); }
    };
    document.getElementById("btn-promote").onclick = async () => {
      try {
        const base = document.getElementById("base-version").value;
        const out = await MF.post("/api/window/promote", { base_version: base });
        MF.flash("影子窗已提升为正式 v" + out.formal.version, false);
        await refresh();
      } catch (ex) { MF.flash(ex, true); await refresh(); }
    };
    document.getElementById("btn-direct").onclick = async () => {
      try {
        const v = document.querySelector("#window-form input[name=window_limit]").value || 99;
        await MF.post("/api/window", { window_limit: v });
        MF.flash("直写成功（仅闲时允许）", false);
      } catch (ex) { MF.flash("后端拦截：" + ex.message, true); }
      await refresh();
    };
  }

  function start() {
    bind();
    setTimeout(async () => {
      try {
        await MF.boot(title);
        await refresh();
        setInterval(refresh, 4000);
      } catch (e) { MF.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
