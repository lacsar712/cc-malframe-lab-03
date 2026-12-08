/* 畸形字节流台 · 归档展开 */
(function () {
  const api = "/api/archives";
  const title = "归档展开";
  async function refresh() {
    const rows = await MF.get(api);
    MF.renderTable(document.getElementById("data-table"), rows.items || [],
      ["id", "status", "arc_no", "job_no", "window_limit", "frozen_window_limit"]);
    const sum = await MF.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
    const rec = await MF.get("/api/gate/reconcile");
    document.getElementById("progress-box").textContent = JSON.stringify(rec.progress_card, null, 2);
    document.getElementById("reconcile-box").innerHTML = (rec.archive_reconcile || []).map((r) =>
      '<div class="chip ' + (r.severity === "red" ? "warn" : "ok") + '">' +
      r.arc_no + " · " + (r.expandable ? "可展开" : "判红·禁假绿") +
      "</div> <span class=\"muted\">申报窗" + r.claimed_window_limit +
      " / 冻结窗" + r.frozen_window_limit + " / 正式窗" + r.formal_window_limit +
      (r.shadow_window_limit != null ? " / 影子窗" + r.shadow_window_limit : "") +
      " / " + r.job_lock_state + "</span><br/>"
    ).join("");
    await MF.renderWindowLock();
  }
  function bind() {
    MF.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => MF.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await MF.post(api, body);
        MF.flash(title + "已写入", false);
        e.target.reset();
        await refresh();
      } catch (ex) { MF.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await MF.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        MF.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { MF.flash(ex, true); }
    };

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const hex = document.getElementById("probe-hex").value.trim();
        const out = await MF.post("/api/codec/expand_archive", { hex });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { MF.flash(ex, true); }
    };
  }
  function start() {
    bind();
    setTimeout(async () => {
      try {
        await MF.boot(title); await refresh();
        setInterval(() => refresh().catch(() => {}), 4000);
      }
      catch (e) { MF.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
