/* 畸形字节流台 · malframe-03 窗口策略活跑锁 / 窗冻结 / 对账（三页共用）
 *
 * 单一状态口 GET /api/window/state 驱动：
 *   - 活跑锁徽章（live=活跑锁 / closed=已闭 / idle=无活跑，三态互斥，绝不同写）
 *   - 窗冻结标记与冻结窗拒因
 *   - 不停服热修指示（进程 PID / 启动时刻 / hotfix 序号）
 *   - 窗口策略表单（锁定期禁用 + expected_version CAS；409 冻结/争用分别落红态）
 *   - 现行灯 / 对账表 / 归档进度卡片（可展开态全部来自服务端，前端不刷绿）
 */
(function () {
  "use strict";
  const W = (window.MFWindow = window.MFWindow || {});
  const STATE_URL = "/api/window/state";
  let latest = null;
  let inflateRows = [];
  let pollTimer = null;

  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  async function apiFetch(url, opts) {
    const r = await fetch(url, Object.assign({ credentials: "same-origin", headers: MF.headers() }, opts || {}));
    let data = {};
    try { data = await r.json(); } catch (_) { data = {}; }
    return { status: r.status, ok: r.ok, data };
  }

  async function postJson(url, body) {
    return apiFetch(url, {
      method: "POST",
      headers: MF.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {}),
    });
  }

  W.refresh = async function () {
    const [st, inf] = await Promise.all([
      apiFetch(STATE_URL),
      apiFetch("/api/inflate").catch(() => ({ status: 0, data: { items: [] } })),
    ]);
    if (st.status === 401) { location.href = "/login"; return null; }
    latest = st.data;
    inflateRows = (inf && inf.data && inf.data.items) || [];
    renderAll();
    return latest;
  };

  W.refreshInflate = async function () {
    const inf = await apiFetch("/api/inflate").catch(() => ({ data: { items: [] } }));
    inflateRows = (inf.data && inf.data.items) || [];
    renderInflateReconcile();
  };

  // ---------------------------------------------------------------- 渲染
  function badgeHtml(s) {
    const lock = s.lock || {};
    const st = lock.badge_state || "idle";
    if (st === "live") {
      return '<span class="wl-badge wl-badge-live" data-wl-badge data-state="live" title="解压活跑进行中，窗口已冻结">' +
        '<span class="wl-dot"></span>活跑锁</span>';
    }
    if (st === "closed") {
      return '<span class="wl-badge wl-badge-closed" data-wl-badge data-state="closed" title="解压已闭解，窗口收敛现行">' +
        '<span class="wl-dot"></span>已闭</span>';
    }
    return '<span class="wl-badge wl-badge-idle" data-wl-badge data-state="idle" title="当前无解压活跑">' +
      '<span class="wl-dot"></span>无活跑</span>';
  }

  function freezeHtml(s) {
    const lock = s.lock || {};
    if (lock.locked && lock.run) {
      return '<span class="chip wl-freeze" data-wl-freeze>窗冻结 · ' +
        esc(lock.run.frozen_value) + " " + esc(s.policy && s.policy.unit || "字节") +
        "（v" + esc(lock.run.frozen_version) + "）</span>";
    }
    if (lock.badge_state === "closed") {
      return '<span class="chip wl-freeze-closed" data-wl-freeze>窗已解闭 · 读现行 v' +
        esc(s.policy && s.policy.version) + "</span>";
    }
    return '<span class="chip" data-wl-freeze>窗未冻结 · 可推进现行</span>';
  }

  function hotfixHtml(s, withButton) {
    const h = s.hotfix || {};
    const btn = withButton
      ? '<button type="button" class="wl-hotfix-btn" data-wl-hotfix-btn>热修自检（不停服）</button>'
      : "";
    return '<span class="chip wl-hot" data-wl-hotfix title="进程启动 ' + esc(h.process_started_at) +
      ' · pid ' + esc(h.pid) + ' · 服务时间 ' + esc(h.server_time) + '">' +
      "不停服热修 · 在线生效 · seq " + esc(h.hotfix_seq) + "</span>" + btn;
  }

  function renderMarkers(root, s, withHotButton) {
    const holder = root.querySelector("[data-wl-markers]");
    if (holder) holder.innerHTML = badgeHtml(s) + freezeHtml(s) + hotfixHtml(s, withHotButton);
    const banner = root.querySelector("[data-wl-banner]");
    if (banner) banner.innerHTML = bannerHtml(s);
    const hotbar = root.querySelector("[data-wl-hotbar]");
    if (hotbar) hotbar.innerHTML = hotbarHtml(s);
    bindHotfixButtons(root);
  }

  function bannerHtml(s) {
    const lock = s.lock || {};
    const rc = s.reconcile || {};
    if (lock.locked) {
      const run = lock.run || {};
      const incident = rc.incident;
      let html = '<div class="wl-banner wl-banner-live" data-wl-banner-state="live">' +
        '<div class="wl-banner-title"><strong>活跑锁已合上</strong> · ' + esc(lock.badge) +
        " · 窗口策略与归档进度同读冻结窗拒因</div>" +
        '<p class="wl-reason">' + esc(lock.reject_reason) + "</p>" +
        '<div class="wl-run-meta mono">run=' + esc(run.run_no) +
        " · job=" + esc(run.job_no || run.job_id || "—") +
        " · bytes_emitted=" + esc(run.bytes_emitted) +
        " · started_at=" + esc(run.started_at) + "</div>";
      if (incident) {
        html += '<div class="wl-incident"><strong>事故面对账：</strong>' + esc(incident.title) +
          "——正式窗列观测值 " + esc(incident.observed_official_edge) + " ≠ 冻结窗 " +
          esc(incident.expected_frozen_edge) + "；三页挂起并标红，归档不得展开。</div>";
      }
      html += "</div>";
      return html;
    }
    if (lock.badge_state === "closed") {
      const c = lock.last_closed || {};
      return '<div class="wl-banner wl-banner-closed" data-wl-banner-state="closed">' +
        '<div class="wl-banner-title"><strong>已闭徽</strong> · 解压 ' + esc(c.run_no || "") +
        " 已闭解（" + esc(c.close_reason || "闭解") + "）</div>" +
        '<p class="wl-reason">两侧收敛为现行正式窗边 v' + esc(s.policy && s.policy.version) +
        "=" + esc(s.policy && s.policy.value) + "；闭解前的活改意图已作废，不会再点亮改窗。</p></div>";
    }
    return '<div class="wl-banner wl-banner-idle" data-wl-banner-state="idle">' +
      '<div class="wl-banner-title"><strong>无活跑锁</strong> · 窗口参数可按现行版推进</div>' +
      '<p class="wl-reason">启动解压（状态置“进行中”）后，本页与解压详情、归档进度卡片将同显活跑锁与窗冻结。</p></div>';
  }

  function hotbarHtml(s) {
    const h = s.hotfix || {};
    return '<div class="wl-hotbar mono">热修通道：' + esc(h.label) + "（" + esc(h.indicator) +
      "）｜ enforcement=" + esc(h.enforcement_version) + "｜ pid=" + esc(h.pid) +
      "｜ process_started_at=" + esc(h.process_started_at) + "</div>";
  }

  function renderLights(el, s) {
    const lights = (s.lights || s.reconcile && s.reconcile.lights) || [];
    if (!lights.length) { el.innerHTML = '<p class="muted">暂无窗灯</p>'; return; }
    el.innerHTML = '<div class="wl-lights">' + lights.map((l) => {
      const cls = l.state === "current" ? "wl-light-current"
        : l.state === "drift" ? "wl-light-drift"
        : l.state === "locked_frozen" ? "wl-light-frozen"
        : "wl-light-shadow";
      const stateText = l.state === "current" ? "现行"
        : l.state === "drift" ? "覆写偏离"
        : l.state === "locked_frozen" ? "冻结生效"
        : "影子·未生效";
      return '<div class="wl-light ' + cls + '" data-wl-light="' + esc(l.kind) + '" data-state="' + esc(l.state) + '">' +
        '<span class="wl-light-dot"></span><span class="wl-light-label">' + esc(l.label) + "</span>" +
        '<span class="wl-light-value mono">' + esc(l.value) + " " + esc(l.unit || "") +
        (l.version ? " · v" + esc(l.version) : "") + "</span>" +
        '<span class="wl-light-state">' + stateText + "</span></div>";
    }).join("") + "</div>";
  }

  function renderReconcile(el, s) {
    const rc = s.reconcile || {};
    const rows = [
      ["窗口键", esc(s.key)],
      ["正式窗边（正式窗列）", esc(s.policy.value) + " " + esc(s.policy.unit || "字节") + " · 修订 v" + esc(s.policy.version) + "（" + esc(s.policy.updated_by || "") + "）"],
      ["活跑冻结窗", rc.frozen_edge === null || rc.frozen_edge === undefined ? "—" : esc(rc.frozen_edge) + " · v" + esc((s.lock.run || {}).frozen_version || (s.lock.last_closed || {}).frozen_version || "—")],
      ["活改影子窗", rc.shadow_edge === null || rc.shadow_edge === undefined ? "无" : esc(rc.shadow_edge) + "（已拒绝·不得当正式）"],
      ["对账结论", rc.consistent ? '<span class="chip ok">账实一致 · ' + esc(rc.status) + "</span>"
        : '<span class="chip warn">账实不符 · ' + esc(rc.status) + "</span>"],
    ];
    el.innerHTML = '<table class="wl-table"><tbody>' + rows.map(([k, v]) =>
      "<tr><th>" + k + "</th><td>" + v + "</td></tr>").join("") + "</tbody></table>";
  }

  function renderInflateReconcile(el) {
    if (!el) return;
    const s = latest || {};
    const rc = s.reconcile || {};
    const runs = s.runs || [];
    const runByJob = {};
    runs.forEach((r) => { if (r.job_id !== null && r.job_id !== undefined) runByJob[String(r.job_id)] = r; });
    const runByNo = {};
    runs.forEach((r) => { if (r.job_no) runByNo[r.job_no] = r; });
    if (!inflateRows.length) { el.innerHTML = '<p class="muted">暂无解压主行</p>'; return; }
    const rows = inflateRows.map((j) => {
      const run = runByJob[String(j.id)] || runByNo[j.job_no] || null;
      const live = run && run.state === "running";
      const isRunningStatus = String(j.status || "") === "进行中";
      let edge, conclusion, cls;
      if (live || isRunningStatus) {
        const fv = run ? run.frozen_value : (rc.frozen_edge ?? "—");
        const drift = rc.incident && run && Number(rc.official_edge) !== Number(run.frozen_value);
        edge = "冻结边 " + esc(fv);
        if (drift) { conclusion = '<span class="chip warn">主行与窗口边不一致·正式窗列被改</span>'; cls = "wl-row-drift"; }
        else { conclusion = '<span class="chip warn">活跑锁·读冻结窗拒因</span>'; cls = "wl-row-live"; }
      } else {
        edge = "现行边 " + esc(s.policy ? s.policy.value : rc.official_edge);
        conclusion = '<span class="chip ok">已闭/未活跑·收敛现行</span>';
        cls = "wl-row-closed";
      }
      return "<tr class=\"" + cls + "\"><td>" + esc(j.id) + "</td><td>" + esc(j.job_no) + "</td>" +
        "<td>" + MF.chipForStatus(j.status) + "</td><td class=\"mono\">" + edge + "</td>" +
        "<td>" + (run ? esc(run.run_no) + (live ? "（活跑）" : "（已闭）") : "—") + "</td><td>" + conclusion + "</td></tr>";
    }).join("");
    el.innerHTML = '<table><thead><tr><th>id</th><th>解压主行 job_no</th><th>状态</th><th>对账窗口边</th><th>INF-RUN</th><th>对账结论</th></tr></thead>' +
      "<tbody>" + rows + "</tbody></table>";
  }

  function renderCards(el, s) {
    const cards = s.cards || (s.reconcile && s.reconcile.cards) || [];
    if (!cards.length) { el.innerHTML = '<p class="muted">暂无归档进度卡片</p>'; return; }
    el.innerHTML = '<div class="wl-cards">' + cards.map((c) => {
      const toneCls = c.tone === "ok" ? "wl-card-ok" : c.tone === "drift" ? "wl-card-drift" : "wl-card-blocked";
      const badgeCls = c.expandable ? "chip ok" : "chip warn";
      return '<article class="wl-card ' + toneCls + '" data-arc="' + esc(c.arc_no) +
        '" data-expandable="' + (c.expandable ? "true" : "false") + '" data-tone="' + esc(c.tone) + '">' +
        '<div class="wl-card-head"><strong>' + esc(c.arc_no) + "</strong>" +
        '<span class="' + badgeCls + '" data-wl-card-badge>' + esc(c.badge) + "</span></div>" +
        '<div class="wl-card-meta muted">关联解压单 ' + esc(c.job_no || "—") +
        " · 归档状态 " + esc(c.arc_status || "—") + " · 内层 " + esc(c.inner_count) + " / 深度 " + esc(c.depth) + "</div>" +
        '<div class="wl-progress"><div class="wl-progress-bar" style="width:' + Number(c.progress_pct || 0) + '%"></div></div>' +
        '<div class="wl-progress-pct mono">' + esc(c.progress_pct) + "%</div>" +
        '<div class="wl-card-edge mono">窗口口径：' +
        (c.basis === "frozen" ? "冻结窗 " + esc(c.frozen_edge) : c.basis === "drift" ? "偏离·正式 " + esc(c.official_edge) + " / 冻结 " + esc(c.frozen_edge) : "现行窗 " + esc(c.official_edge)) +
        "（" + esc(c.basis) + "）</div>" +
        '<p class="wl-card-reason">' + esc(c.reason) + "</p></article>";
    }).join("") + "</div>";
  }

  function renderLog(el, s) {
    const logs = s.change_log || [];
    if (!logs.length) { el.innerHTML = '<p class="muted">暂无改窗台账</p>'; return; }
    const outcomeText = {
      applied: ["已生效", "ok"], rejected_frozen: ["冻结拒绝", "warn"],
      conflict: ["版本争用冲突", "warn"], invalid: ["参数无效", "warn"],
    };
    el.innerHTML = '<table><thead><tr><th>时间</th><th>键</th><th>请求值</th><th>基版</th><th>结果</th><th>原因</th><th>终端</th></tr></thead><tbody>' +
      logs.slice(0, 15).map((l) => {
        const [txt, cls] = outcomeText[l.outcome] || [l.outcome, ""];
        return "<tr><td class=\"mono\">" + esc(l.created_at) + "</td><td>" + esc(l.key) + "</td>" +
          "<td class=\"mono\">" + esc(l.requested_value) + "</td><td class=\"mono\">" + esc(l.base_version) + "</td>" +
          '<td><span class="chip ' + cls + '">' + txt + "</span></td>" +
          "<td>" + esc(l.reason) + "</td><td>" + esc(l.actor) + "</td></tr>";
      }).join("") + "</tbody></table>";
  }

  // ---------------------------------------------------------------- 表单
  function syncForm(form, s, role) {
    if (!form) return;
    const val = form.querySelector("[data-wl-value]");
    const ver = form.querySelector("[data-wl-version]");
    const submit = form.querySelector("[data-wl-submit]");
    const lock = s.lock || {};
    const canWrite = role === "dispatcher";
    if (ver) ver.value = s.policy ? s.policy.version : "";
    if (val) {
      const focused = document.activeElement === val;
      if (!focused && val.dataset.dirty !== "1") val.value = s.policy ? s.policy.value : "";
      val.disabled = lock.locked || !canWrite;
      val.min = String((s.policy && s.policy.min_value) || 256);
      val.max = String((s.policy && s.policy.max_value) || 1048576);
    }
    if (submit) {
      submit.disabled = lock.locked || !canWrite;
      submit.textContent = lock.locked ? "活跑锁定期 · 禁止改窗" : "提交新滑窗上限";
    }
    form.classList.toggle("is-locked", !!lock.locked);
    form.classList.toggle("is-readonly", !canWrite);
    const hint = form.querySelector("[data-wl-form-hint]");
    if (hint) {
      hint.textContent = lock.locked
        ? "活跑锁生效中：窗边已冻结为 " + (lock.run ? lock.run.frozen_value : "—") + "，闭解后才可改"
        : (canWrite ? "基于修订 v" + (s.policy && s.policy.version) + " 提交；双终端同基版抢改时败者收版本冲突" : "只读账号不可写");
      hint.className = "wl-form-hint " + (lock.locked ? "wl-hint-locked" : "muted");
    }
  }

  function bindForm(form, roleGetter) {
    if (form.dataset.wlBound === "1") return;
    form.dataset.wlBound = "1";
    const val = form.querySelector("[data-wl-value]");
    if (val) val.addEventListener("input", () => { val.dataset.dirty = "1"; });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const conflictBox = form.parentElement.querySelector("[data-wl-conflict]") ||
        document.querySelector("[data-wl-conflict][data-for='" + form.id + "']");
      if (conflictBox) conflictBox.innerHTML = "";
      const body = {
        key: (form.dataset.wlKey || "slide_window_max"),
        value: val ? val.value : "",
        expected_version: form.querySelector("[data-wl-version]").value,
        note: (form.querySelector("[data-wl-note]") || {}).value || "",
      };
      const btn = form.querySelector("[data-wl-submit]");
      if (btn) btn.disabled = true;
      try {
        const res = await postJson("/api/window/policy", body);
        if (res.ok && res.data && res.data.ok) {
          if (val) { val.dataset.dirty = "0"; }
          if (typeof MF !== "undefined" && MF.flash) MF.flash("滑窗上限已落正式窗边 v" + res.data.item.version +
            "=" + res.data.item.value + "（不停服热修即时生效）", false);
          await W.refresh();
        } else {
          const d = res.data || {};
          if (d.code === "WINDOW_FROZEN_BY_RUN") {
            if (typeof MF !== "undefined" && MF.flash) MF.flash(d.error || "活跑中禁止改窗", true);
            if (d.state) { latest = d.state; renderAll(); } else { await W.refresh(); }
            showConflict(conflictBox, d, "freeze");
          } else if (d.code === "WINDOW_VERSION_CONFLICT") {
            if (typeof MF !== "undefined" && MF.flash) MF.flash(d.error || "窗口版本争用", true);
            if (d.policy) {
              const ver = form.querySelector("[data-wl-version]");
              if (ver) ver.value = d.policy.version;
              if (val && document.activeElement !== val) { val.value = d.policy.value; val.dataset.dirty = "0"; }
            }
            showConflict(conflictBox, d, "conflict");
            await W.refresh();
          } else {
            if (typeof MF !== "undefined" && MF.flash) MF.flash(d.error || ("提交失败 HTTP " + res.status), true);
          }
        }
      } catch (ex) {
        if (typeof MF !== "undefined" && MF.flash) MF.flash(ex.message || String(ex), true);
      } finally {
        const s = latest || {};
        syncForm(form, s, roleGetter());
      }
    });
  }

  function showConflict(box, d, kind) {
    if (!box) return;
    if (kind === "freeze") {
      const run = (d.lock && d.lock.run) || d.run || {};
      box.innerHTML = '<div class="wl-conflict wl-conflict-freeze" data-wl-conflict-state="frozen">' +
        "<strong>改窗被活跑锁拒绝（409 · 窗冻结拒因）</strong>" +
        "<p>" + esc(d.error || "") + "</p>" +
        '<p class="mono">run=' + esc(run.run_no || "") + " · 冻结边=" + esc(run.frozen_value || (d.policy && d.policy.value)) +
        " · 正式窗列未被改写</p></div>";
    } else {
      const c = d.conflict || {};
      box.innerHTML = '<div class="wl-conflict wl-conflict-race" data-wl-conflict-state="conflict">' +
        "<strong>争用红：另一终端已抢先改写正式窗边（版本 CAS 落败）</strong>" +
        "<p>" + esc(d.error || "") + "</p>" +
        '<p class="mono">你提交基版 v' + esc(c.expected_version) +
        "，现行 v" + esc(c.current_version) + "=" + esc(c.current_value) +
        "；你的请求值 " + esc(c.requested_value) + " 未生效。</p>" +
        '<button type="button" class="wl-retry-btn" data-wl-retry>刷新窗边并重试</button></div>';
      const btn = box.querySelector("[data-wl-retry]");
      if (btn) btn.addEventListener("click", async () => {
        box.innerHTML = "";
        await W.refresh();
        const form = document.querySelector("form[data-wl-form]");
        if (form) {
          const v = form.querySelector("[data-wl-value]");
          if (v) v.focus();
        }
      });
    }
  }

  function bindHotfixButtons(root) {
    (root || document).querySelectorAll("[data-wl-hotfix-btn]").forEach((btn) => {
      if (btn.dataset.wlBound === "1") return;
      btn.dataset.wlBound = "1";
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        btn.textContent = "热修自检中…";
        try {
          const res = await postJson("/api/window/hotfix", {});
          if (res.ok && res.data && res.data.enforced) {
            if (typeof MF !== "undefined" && MF.flash) MF.flash("不停服热修生效：锁/CAS/对账规则已在当前进程就绪（pid " +
              res.data.hotfix.pid + "，seq " + res.data.hotfix_seq + "），服务未重启", false);
            await W.refresh();
          } else {
            MF.flash((res.data || {}).error || "热修自检失败", true);
          }
        } catch (ex) {
          MF.flash(ex.message || String(ex), true);
        } finally {
          btn.disabled = false;
          btn.textContent = "热修自检（不停服）";
        }
      });
    });
  }

  // ---------------------------------------------------------------- 总渲染
  let role = "dispatcher";
  async function loadRole() {
    try {
      const me = await apiFetch("/api/me");
      if (me.data && me.data.user) role = me.data.user.role || "observer";
    } catch (_) { role = "observer"; }
  }

  function renderAll() {
    const s = latest;
    if (!s) return;
    document.querySelectorAll("[data-wl-page]").forEach((page) => {
      const withHot = page.hasAttribute("data-wl-hot-button");
      renderMarkers(page, s, withHot);
      const lights = page.querySelector("[data-wl-view='lights']");
      if (lights) renderLights(lights, s);
      const recon = page.querySelector("[data-wl-view='reconcile']");
      if (recon) renderReconcile(recon, s);
      const cards = page.querySelector("[data-wl-view='cards']");
      if (cards) renderCards(cards, s);
      const log = page.querySelector("[data-wl-view='log']");
      if (log) renderLog(log, s);
      const infl = page.querySelector("[data-wl-view='infl-reconcile']");
      if (infl) renderInflateReconcile(infl);
    });
    document.querySelectorAll("form[data-wl-form]").forEach((f) => {
      bindForm(f, () => role);
      syncForm(f, s, role);
    });
    bindHotfixButtons(document);
    // 页面级刷新按钮
    document.querySelectorAll("[data-wl-refresh]").forEach((b) => {
      if (b.dataset.wlBound === "1") return;
      b.dataset.wlBound = "1";
      b.addEventListener("click", () => W.refresh().catch((e) => MF.flash(e, true)));
    });
  }

  W.start = async function () {
    if (W._started) return;
    W._started = true;
    await loadRole();
    await W.refresh();
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => { W.refresh().catch(() => {}); }, 3000);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) W.refresh().catch(() => {});
    });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => W.start().catch(() => {}));
  } else {
    W.start().catch(() => {});
  }
})();
