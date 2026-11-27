(() => {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = (iso) => { if (!iso) return "—"; const [y, m, d] = iso.slice(0, 10).split("-"); return `${m}-${d}-${y}`; };
  const local = (iso) => iso ? new Date(iso).toLocaleString("en-US", { timeZone: "America/Los_Angeles", dateStyle: "medium", timeStyle: "short" }) + " PT" : "—";
  const STATUSES = ["Not Started", "In Progress", "Blocked", "Complete", "N/A"];
  let current = null, tab = "tasks";

  async function api(method, path, body) {
    const r = await fetch(path, { method, credentials: "same-origin", headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({}));
    if (r.status === 401) { showLogin(); throw new Error(d.detail || "Please sign in."); }
    if (!r.ok) throw new Error(d.detail || "Something went wrong.");
    return d;
  }
  function showLogin() { $("#login").classList.remove("hidden"); $("#dash").classList.add("hidden"); $("#logout").classList.add("hidden"); }
  async function showDash() {
    $("#login").classList.add("hidden"); $("#dash").classList.remove("hidden"); $("#logout").classList.remove("hidden");
    loadList();
    api("GET", "/api/admin/customers").then((d) => {
      $("#i-cust").insertAdjacentHTML("beforeend", d.customers.map((c) => `<option value="${c.id}">${esc(c.practice_name)} (#${c.id})</option>`).join(""));
    }).catch(() => {});
  }
  async function loadList() {
    const d = await api("GET", "/api/admin/submissions");
    $("#list").innerHTML = d.submissions.length ? `<table class="inv"><thead><tr><th>#</th><th>Practice</th><th>Status</th><th>Completeness</th><th>Go-live</th><th>Tasks</th><th>Gates</th><th>Customer link</th><th>Updated</th><th></th></tr></thead><tbody>${d.submissions.map((s) => `
      <tr><td>${s.id}</td><td><b>${esc(s.practice || "(not entered yet)")}</b>${s.is_test ? '<span class="test-flag">TEST</span>' : ""}<br><span class="muted">${esc(s.contact)} · ${esc(s.source)}</span></td>
      <td><span class="status ${s.status}">${esc(s.status)}</span></td>
      <td><div class="meter"><span data-w="${s.completeness_pct}"></span></div>${s.completeness_pct}%</td>
      <td>${md(s.go_live_date)}${s.golive_risk ? `<br><span class="pill bad">risk · earliest ${md(s.earliest_feasible)}</span>` : ""}</td>
      <td>${s.tasks_total ? `${s.tasks_done}/${s.tasks_total}` : "—"}</td><td>${s.tasks_total ? `${s.gates_done}/10` : "—"}</td>
      <td>${s.customer_link ? esc(s.customer_link.customer_practice_name) + ` (#${s.customer_link.customer_id})` : "—"}</td>
      <td>${local(s.updated_at)}</td><td><button class="btn btn-ghost btn-small" data-open="${s.id}" type="button">Open</button></td></tr>`).join("")}</tbody></table>` : '<p class="muted">No forms yet.</p>';
    // CSP blocks inline style attributes; apply meter widths via CSSOM
    $("#list").querySelectorAll(".meter>span").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  }
  async function openDetail(id) {
    current = await api("GET", `/api/admin/submissions/${id}`);
    renderDetail();
    $("#detail").scrollIntoView({ behavior: "smooth" });
  }
  function renderDetail() {
    const d = current, s = d.summary, a = d.answers, Lb = (v) => d.labels[v] || v || "—";
    const g = a.group, c = a.contacts, sy = a.systems, b = a.billing;
    const errs = Object.entries(d.errors || {});
    const tasks = d.tasks;
    const open = tasks.filter((t) => !["Complete", "N/A"].includes(t.status)).length;
    const blocked = tasks.filter((t) => t.status === "Blocked").length;
    const custTasks = tasks.filter((t) => t.owner_role === "Customer" && t.status !== "Complete").length;
    let html = `<div class="toolbar"><h2 class="grow">#${s.id} · ${esc(s.practice || "(no name yet)")}</h2>${s.is_test ? '<span class="test-flag">TEST</span>' : ""}<span class="status ${s.status}">${esc(s.status)}</span><span class="spacer"></span>
      ${s.status === "submitted" ? '<button class="btn btn-teal btn-small" data-act="verify" type="button">Mark verified</button>' : ""}
      ${s.status !== "draft" ? '<button class="btn btn-ghost btn-small" data-act="reopen" type="button">Reopen for edits</button><button class="btn btn-ghost btn-small" data-act="regen" type="button">Regenerate tasks</button>' : ""}
      <button class="btn btn-ghost btn-small" data-act="npi" type="button">Run NPI checks</button>
      <a class="btn btn-ghost btn-small" href="/api/admin/submissions/${s.id}/tasks.xlsx">Tasks XLSX</a><a class="btn btn-ghost btn-small" href="/api/admin/submissions/${s.id}/submission.xlsx">Full XLSX</a></div>
      <p class="muted">Customer link: <code>${esc(s.link)}</code> · submitted ${local(s.submitted_at)} · completeness ${s.completeness_pct}%</p>`;
    if (s.golive_risk) html += `<div class="risk-banner">⚠️ Go-live date risk: requested ${md(s.go_live_date)}, earliest feasible ${md(s.earliest_feasible)}. See task RCM-00.</div>`;
    html += `<div class="kpis"><div class="kpi"><b>${tasks.length}</b><span>tasks generated</span></div><div class="kpi"><b>${open}</b><span>open</span></div><div class="kpi"><b>${blocked}</b><span>blocked</span></div><div class="kpi"><b>${s.gates_done}/10</b><span>go-live gates complete</span></div><div class="kpi"><b>${custTasks}</b><span>waiting on customer</span></div><div class="kpi"><b>${md(s.earliest_feasible)}</b><span>earliest feasible go-live</span></div></div>`;
    html += `<div class="tabs" role="tablist">${[["tasks", "Task list"], ["answers", "Answers"], ["checks", "NPI checks & uploads"], ["link", "Customer link"], ["audit", "Audit"]].map(([k, l]) => `<button role="tab" aria-selected="${tab === k}" data-tab="${k}" type="button">${l}</button>`).join("")}</div>`;
    if (tab === "tasks") {
      if (!tasks.length) html += `<p class="muted">The task list is generated when the customer submits the form.${errs.length ? ` ${errs.length} answers are still missing or need fixing.` : ""}</p>`;
      else {
        let ms = "";
        html += `<div class="tablewrap"><table class="tasks"><thead><tr><th>ID</th><th>Task</th><th>Owner</th><th>Named owner</th><th>Depends on</th><th>BD</th><th>Start</th><th>Due</th><th>Status</th></tr></thead><tbody>`;
        for (const t of tasks) {
          if (t.milestone + t.phase !== ms) { ms = t.milestone + t.phase; html += `<tr class="ms"><td colspan="9">${esc(t.milestone)} · ${esc(t.phase)}</td></tr>`; }
          html += `<tr class="${t.task_code === "RCM-00" ? "risk" : t.status === "Complete" ? "done" : ""}"><td>${esc(t.task_code)}</td>
            <td>${t.gate_no ? `<span class="gate">G${t.gate_no}</span> ` : ""}${esc(t.title)}<div class="rule">${esc(t.rule || "")}${t.kickoff_ref ? " · kickoff " + esc(t.kickoff_ref) : ""}</div>${t.notes ? `<div class="rule">📝 ${esc(t.notes)}</div>` : ""}</td>
            <td>${esc(t.owner_role)}</td><td><input type="text" value="${esc(t.named_owner || "")}" data-owner="${t.id}" placeholder="name" aria-label="Named owner for ${esc(t.task_code)}"></td>
            <td>${esc((t.depends_on || "").split(",").join(", "))}</td><td>${t.duration_bd}</td><td>${md(t.start_date)}</td><td>${md(t.due_date)}</td>
            <td><select data-status="${t.id}" aria-label="Status for ${esc(t.task_code)}">${STATUSES.map((x) => `<option ${x === t.status ? "selected" : ""}>${x}</option>`).join("")}</select></td></tr>`;
        }
        html += `</tbody></table></div>`;
      }
    } else if (tab === "answers") {
      if (errs.length) html += `<div class="err-list"><b>${errs.length} answers missing or invalid</b><ul>${errs.slice(0, 25).map(([k, m]) => `<li><code>${esc(k)}</code>: ${esc(m)}</li>`).join("")}</ul></div>`;
      const kv = (rows) => `<dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl>`;
      html += `<div class="review-sec"><h3>Group Information</h3>${kv([["Group", Lb(g.group_type)], ["PPS credentialing", Lb(g.pps_credentialing)], ["Legal name", g.legal_name], ["Go-live", md(g.go_live_date)], ["Locations", g.location_count], ["Type 2 NPI", g.type2_npi], ["Medicare group PTAN", g.medicare_group_ptan], ["Specialty", g.specialty], ["Treats Medicare", Lb(g.treats_medicare)], ["Bills under", Lb(g.billing_npi_mode)], ["Facility charges", Lb(g.bills_facility_charges)]])}
        <dl class="kv"><dt>Practice TIN</dt><dd><span id="tin">${esc(d.tin_masked || "—")}</span> ${d.tin_masked ? '<button class="btn btn-ghost btn-small" data-act="reveal" type="button">Reveal (logged)</button>' : ""}</dd></dl>
        ${kv([["Primary billing", `${c.primary.first} ${c.primary.last} · ${c.primary.email} · ${c.primary.phone}`], ["Secondary billing", `${c.secondary.first} ${c.secondary.last} · ${c.secondary.email} · ${c.secondary.phone}`]])}
        ${kv(a.locations.map((l, i) => [i ? `Address ${i + 1}` : "Primary facility", `${l.street1} ${l.street2}, ${l.city}, ${l.state} ${l.zip} · Group NPI ${l.group_npi}`]))}</div>
        <div class="review-sec"><h3>Providers</h3>${kv(a.providers.list.map((p, i) => [`Provider ${i + 1}`, `${p.name} · NPI ${p.npi} · PTAN ${p.ptan}`]).concat(a.providers.over_10 ? [["Roster", "More than 10 providers (roster uploaded)"]] : []))}</div>
        <div class="review-sec"><h3>Payers</h3>${kv([["In-network (raw)", a.payers.in_network_text], ["Parsed", d.payers.map((p) => `${p.payer_name} [${p.payer_class}]`).join("; ")], ["Fee schedules", Lb(a.payers.fee_schedules)]])}</div>
        <div class="review-sec"><h3>Systems</h3>${kv([["PM / EMR", sy.pm_emr], ["PM/EMR access", Lb(sy.pm_emr_access)], ["Payer portal access", Lb(sy.payer_portal_access)], ["Clearinghouse", Lb(sy.uses_clearinghouse) + (sy.clearinghouse_name ? " · " + sy.clearinghouse_name : "")], ["Clearinghouse access", Lb(sy.clearinghouse_access)], ["Login holder", sy.clearinghouse_login_holder]])}</div>
        <div class="review-sec"><h3>Billing</h3>${kv([["Procedure", b.procedure_summary], ["Billing rules engine", Lb(b.billing_rules_engine)], ["Coding rules engine", Lb(b.coding_rules_engine)], ["Claims timing", Lb(b.claims_timing) + (b.claims_timing_other ? " · " + b.claims_timing_other : "")], ...b.objectives.map((o, i) => [`Objective ${i + 1}`, o])])}</div>`;
    } else if (tab === "checks") {
      html += `<h3>NPPES checks</h3>${d.npi_checks.length ? `<table class="tasks"><thead><tr><th>NPI</th><th>Used for</th><th>Result</th><th>NPPES name</th><th>Type</th><th>Checked</th></tr></thead><tbody>${d.npi_checks.map((x) => `<tr><td>${esc(x.npi)}</td><td>${esc(x.used_for)}</td><td><span class="pill ${x.result === "found" ? "ok" : "bad"}">${esc(x.result)}</span></td><td>${esc(x.nppes_name)}</td><td>${esc(x.enumeration_type)}</td><td>${local(x.checked_at)}</td></tr>`).join("")}</tbody></table>` : '<p class="muted">Not run yet.</p>'}
        <h3 class="mt">Uploads</h3>${d.uploads.length ? `<ul>${d.uploads.map((u) => `<li><b>${esc(u.kind)}</b>: <a href="/api/admin/submissions/${s.id}/uploads/${u.id}">${esc(u.name)}</a> (${Math.round(u.size / 1024)} KB)</li>`).join("")}</ul>` : '<p class="muted">None.</p>'}`;
    } else if (tab === "link") {
      const l = s.customer_link;
      html += `<p>${l ? `Linked to <b>${esc(l.customer_practice_name)}</b> (customer #${l.customer_id}${l.deal_id ? `, deal #${l.deal_id}` : ""}${l.project_id ? `, project ${esc(l.project_id)}` : ""}) · ${esc(l.match_method)}` : "Not linked to a customers.db customer yet."}</p>
        <div class="row"><div class="field"><label for="lk-sel">Customer</label><select id="lk-sel"><option value="">Loading…</option></select></div><div class="field"><label>&nbsp;</label><div class="btn-row"><button class="btn btn-primary btn-small" data-act="link" type="button">Save link</button>${l ? '<button class="btn btn-ghost btn-small" data-act="unlink" type="button">Unlink</button>' : ""}</div></div></div>
        <p class="hint">customers.db is read-only here; the link is stored in this app's rcm_customer_links table.</p>`;
      setTimeout(loadLinkOptions, 0);
    } else {
      html += `<table class="tasks"><thead><tr><th>When</th><th>Actor</th><th>Action</th><th>Detail</th></tr></thead><tbody>${d.audit.map((x) => `<tr><td>${local(x.at)}</td><td>${esc(x.actor)}</td><td>${esc(x.action)}</td><td>${esc(x.detail)}</td></tr>`).join("")}</tbody></table>`;
    }
    $("#detail").innerHTML = html;
    $("#detail").classList.remove("hidden");
  }
  async function loadLinkOptions() {
    const [sug, all] = await Promise.all([api("GET", `/api/admin/submissions/${current.summary.id}/link-suggestions`), api("GET", "/api/admin/customers")]);
    const cur = current.summary.customer_link?.customer_id;
    const opt = (c) => `<option value="${c.id}" ${c.id === cur ? "selected" : ""}>${esc(c.practice_name)} (#${c.id})</option>`;
    $("#lk-sel").innerHTML = `<option value="">Choose…</option>${sug.suggestions.length ? `<optgroup label="Suggested">${sug.suggestions.map(opt).join("")}</optgroup>` : ""}<optgroup label="All customers">${all.customers.map(opt).join("")}</optgroup>`;
  }
  async function patchTask(id, body) {
    const t = await api("PATCH", `/api/admin/tasks/${id}`, body);
    const i = current.tasks.findIndex((x) => x.id === t.id); current.tasks[i] = t;
  }

  document.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (ev.target.id === "login-form") {
      try { await api("POST", "/api/admin/login", { password: $("#pw").value }); $("#pw").value = ""; showDash(); }
      catch (e) { $("#login-msg").textContent = e.message; }
    }
    if (ev.target.id === "invite-form") {
      const cid = $("#i-cust").value;
      const d = await api("POST", "/api/admin/invites", { practice: $("#i-pr").value, contact_name: $("#i-cn").value, contact_email: $("#i-ce").value, is_test: $("#i-test").checked, customer_id: cid ? +cid : null });
      $("#new-result").innerHTML = `<div class="resume"><b>Secure link created</b> (send it yourself; this app never emails):<br><code>${esc(d.link)}</code></div>`;
      $("#new-result").classList.remove("hidden"); ev.target.reset(); loadList();
    }
  });
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    if (el.dataset.status) { await patchTask(+el.dataset.status, { status: el.value }); current.summary.gates_done = current.tasks.filter((t) => t.gate_no && t.status === "Complete").length; renderDetail(); }
    if (el.dataset.owner) await patchTask(+el.dataset.owner, { named_owner: el.value });
  });
  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button"); if (!t) return;
    const id = current?.summary.id;
    try {
      if (t.dataset.open) return openDetail(+t.dataset.open);
      if (t.dataset.tab) { tab = t.dataset.tab; return renderDetail(); }
      if (t.id === "refresh") return loadList();
      if (t.id === "logout") { await api("POST", "/api/admin/logout"); return showLogin(); }
      switch (t.dataset.act) {
        case "verify": await api("POST", `/api/admin/submissions/${id}/verify`); break;
        case "reopen": if (!confirm("Send this form back to the customer for edits? They can use the same link.")) return; await api("POST", `/api/admin/submissions/${id}/reopen`); break;
        case "regen": await api("POST", `/api/admin/submissions/${id}/regenerate-tasks`); break;
        case "npi": t.disabled = true; t.textContent = "Checking NPPES…"; await api("POST", `/api/admin/submissions/${id}/npi-check`); tab = "checks"; break;
        case "reveal": { const r = await api("POST", `/api/admin/submissions/${id}/reveal-tin`); $("#tin").textContent = r.tin || "—"; t.remove(); return; }
        case "link": { const v = $("#lk-sel").value; if (!v) return; await api("POST", `/api/admin/submissions/${id}/link`, { customer_id: +v }); break; }
        case "unlink": await api("POST", `/api/admin/submissions/${id}/link`, { customer_id: null }); break;
        default: return;
      }
      await openDetail(id); loadList();
    } catch (e) { alert(e.message); }
  });
  api("GET", "/api/admin/me").then(showDash).catch(showLogin);
})();
