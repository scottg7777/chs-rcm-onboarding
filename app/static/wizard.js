/* CHS / PPS RCM Onboarding wizard. Server is the source of truth for validation (errors come back on every save). */
(() => {
  "use strict";
  const token = decodeURIComponent(location.pathname.split("/").pop());
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const STEPS = ["Welcome", "Group Information", "Provider Information", "Insurance Payer Information", "Systems Access & Usage",
    "Billing & Submission Processes", "Review & submit", "Submitted"];
  let A = {}, S = {}, L = {}, step = 0, dirty = false, saveTimer = null, pendingTin = null, shownErr = new Set(), busy = false;

  const parts = (p) => p.split(".");
  const get = (p) => parts(p).reduce((o, k) => (o == null ? undefined : o[k]), A);
  function set(p, v) {
    const ks = parts(p); let o = A;
    ks.slice(0, -1).forEach((k, i) => { if (o[k] == null || typeof o[k] !== "object") o[k] = /^\d+$/.test(ks[i + 1]) ? [] : {}; o = o[k]; });
    o[ks[ks.length - 1]] = v;
  }

  async function api(method, path, body, isForm) {
    const r = await fetch(`/api/f/${encodeURIComponent(token)}${path}`, {
      method, credentials: "same-origin",
      headers: body && !isForm ? { "Content-Type": "application/json" } : {},
      body: body ? (isForm ? body : JSON.stringify(body)) : undefined,
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(d.detail || "Something went wrong."); e.status = r.status; e.data = d; throw e; }
    return d;
  }
  function setSave(cls, text) { $("#save").className = "save-state " + cls; $("#save-text").textContent = text; }
  function queueSave() { dirty = true; setSave("saving", "Saving…"); clearTimeout(saveTimer); saveTimer = setTimeout(saveNow, 700); }
  async function saveNow() {
    clearTimeout(saveTimer);
    if (!dirty || S.status !== "draft") return;
    dirty = false;
    const body = { answers: A, step };
    if (pendingTin !== null) body.tin = pendingTin;
    try {
      const d = await api("PUT", "/answers", body);
      if (pendingTin !== null && !d.errors["group.tin"]) pendingTin = null;
      absorb(d, false);
      setSave("saved", "Saved");
    } catch (e) {
      dirty = true;
      if (e.status === 404 || e.status === 410 || e.status === 409) return fatal(e.message);
      setSave("error", "Not saved yet, retrying…");
      saveTimer = setTimeout(saveNow, 4000);
    }
  }
  function absorb(d, replaceAnswers) {
    const keepA = A;
    S = d;
    if (replaceAnswers) A = d.answers; else A = keepA;
    $("#bar").style.width = (step >= 6 ? 100 : Math.max(d.completeness_pct, 3)) + "%";
    refreshErrors();
  }
  function fatal(msg) { $("#nav").classList.add("hidden"); $("#card").innerHTML = `<div class="emoji">🔒</div><h1>${esc(msg)}</h1>`; }

  // ----------------------------------------------------------------- field builders
  const errOf = (p) => (S.errors || {})[p];
  const R = '<span class="req">*</span>';
  function wrap(path, label, inner, hint, required = true) {
    return `<div class="field" data-field="${esc(path)}"><label for="${fid(path)}">${label}${required ? R : ""}</label>${inner}${hint ? `<div class="hint">${hint}</div>` : ""}<div class="err" data-err="${esc(path)}"></div></div>`;
  }
  const fid = (p) => "f-" + p.replace(/[^a-z0-9]/gi, "-");
  function text(path, label, o = {}) {
    const v = get(path) ?? "";
    const attrs = `id="${fid(path)}" data-path="${esc(path)}" type="${o.type || "text"}" ${o.list ? `list="${o.list}"` : ""} ${o.ph ? `placeholder="${esc(o.ph)}"` : ""} ${o.min ? `min="${o.min}"` : ""} ${o.ac ? `autocomplete="${o.ac}"` : 'autocomplete="off"'} ${o.inputmode ? `inputmode="${o.inputmode}"` : ""} maxlength="${o.max || 200}"`;
    const inner = o.area ? `<textarea ${attrs}>${esc(v)}</textarea>` : `<input ${attrs} value="${esc(v)}">`;
    return wrap(path, label, inner, o.hint, o.required !== false);
  }
  function chips(path, label, opts, o = {}) {
    const v = get(path) ?? "";
    const inner = `<div class="chips ${o.small ? "small" : ""}" role="radiogroup" id="${fid(path)}">` + opts.map(([val, lab]) =>
      `<button type="button" class="chip" role="radio" data-choice="${esc(path)}" data-val="${esc(val)}" aria-pressed="${v === val}">${esc(lab)}</button>`).join("") + "</div>";
    return wrap(path, label, inner, o.hint, o.required !== false);
  }
  const YN = [["Y", "Yes"], ["N", "No"]], YNU = [["Y", "Yes"], ["N", "No"], ["U", "Unknown"]];
  function stateSel(path) {
    const v = get(path) || "";
    return wrap(path, "State", `<select id="${fid(path)}" data-path="${esc(path)}"><option value="">Choose…</option>${(L.states || []).map((s) => `<option ${s === v ? "selected" : ""}>${s}</option>`).join("")}</select>`);
  }
  function uploadBox(kind, label, hint, required = true) {
    const u = (S.uploads || []).find((x) => x.kind === kind);
    const path = "uploads." + kind;
    const inner = u
      ? `<div class="upload done"><span>📎</span><span class="fname">${esc(u.name)}</span><span class="muted">${(u.size / 1024).toFixed(0)} KB</span><span class="spacer"></span><button class="btn btn-ghost btn-small" type="button" data-unupload="${u.id}">Remove</button></div>`
      : `<div class="upload"><span>⬆️</span><input type="file" id="${fid(path)}" data-upload="${kind}" accept="${(L.allowed_ext || []).join(",")}"><span class="muted">PDF, image, Word, Excel or CSV · up to ${L.max_upload_mb || 10} MB</span></div>`;
    return wrap(path, label, inner, hint, required);
  }
  function address(i) {
    const p = `locations.${i}`;
    const title = i === 0 ? "Primary Facility Address" : `Address ${i + 1}`;
    return `<div class="addr"><h3>${title}</h3>${text(p + ".street1", "Street Address", { ac: "address-line1" })}
      ${text(p + ".street2", "Street Address Line 2", { required: false, ac: "address-line2" })}
      <div class="row-3">${text(p + ".city", "City")}${stateSel(p + ".state")}${text(p + ".zip", "Zip Code", { inputmode: "numeric", max: 10 })}</div>
      ${text(p + ".group_npi", i === 0 ? "Primary Facility Group NPI#" : `Address ${i + 1} Group NPI#`, { inputmode: "numeric", max: 12, ph: "10 digits or N/A" })}</div>`;
  }

  // ----------------------------------------------------------------- steps
  const views = {
    0() {
      const who = S.invited_contact_name ? `, ${esc(S.invited_contact_name.split(" ")[0])}` : "";
      return `<div class="emoji">👋</div><p class="eyebrow">CHS / PPS RCM Onboarding</p><h1>Welcome${who}!</h1>
        <p class="lead">Please answer the following questions about your group/practice. The information on this form needs to be filled out in its entirety; please do not leave any blanks. For any fields that are not applicable, enter <b>N/A</b> or choose the "Does not apply" option.</p>
        <p>You do not have to complete this form in one sitting. Your answers save automatically, and you can come back any time with your private link below. Your information is <b>not</b> submitted to PPS until you click <b>Submit</b>.</p>
        <div class="resume"><b>Your private link</b> (bookmark or copy it to finish later):<br><code id="rl">${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>
        <div class="callout privacy">Five short sections: Group, Providers, Payers, Systems access, and Billing. Please have your W-9, IRS EIN letter, TIN, NPIs and Medicare PTANs handy. Don't enter any patient information.</div>
        <span class="hipaa">🛡️ HIPAA-conscious · encrypted TIN · private uploads</span>`;
    },
    1() {
      const n = { "1": 1, "2": 2, "3": 3, "4+": 3 }[get("group.location_count")] || 1;
      return `<p class="eyebrow">Section 1 of 5</p><h1>Group Information</h1>
        ${chips("group.group_type", "Is this a brand new or established Group?", [["brand_new", "Brand new Group"], ["established_cred_billing", "Established Group with PPS Credentialing and Billing"], ["established_billing_only", "Established Group PPS Billing only"]])}
        ${chips("group.pps_credentialing", "Is Physician Practice Specialists handling the credentialing for you as well?", YN)}
        ${text("group.legal_name", "Practice Legal Business Name", { ac: "organization" })}
        ${text("group.go_live_date", "When would you like your Go-Live Date set for?", { type: "date", min: S.earliest_go_live, hint: `Cannot be within 10 business days of submitting. Earliest available: <b>${fmtDate(S.earliest_go_live)}</b>.` })}
        <div class="sec-title">Billing contacts</div>
        <div class="row">${text("contacts.primary.first", "Primary Contact for Billing · First Name")}${text("contacts.primary.last", "Last Name")}</div>
        <div class="row">${text("contacts.primary.email", "Primary Billing Contact Email", { type: "email", ph: "ex: myname@example.com" })}${text("contacts.primary.phone", "Primary Billing Contact Phone", { type: "tel", ph: "(000) 000-0000" })}</div>
        <div class="row">${text("contacts.secondary.first", "Secondary Contact for Billing · First Name")}${text("contacts.secondary.last", "Last Name")}</div>
        <div class="row">${text("contacts.secondary.email", "Secondary Billing Contact Email", { type: "email", ph: "ex: myname@example.com" })}${text("contacts.secondary.phone", "Secondary Billing Contact Phone", { type: "tel", ph: "(000) 000-0000" })}</div>
        <div class="sec-title">Locations</div>
        ${chips("group.location_count", "How many locations do you have?", [["1", "1"], ["2", "2"], ["3", "3"], ["4+", "4+"]], { small: true })}
        ${Array.from({ length: n }, (_, i) => address(i)).join("")}
        ${get("group.location_count") === "4+" ? uploadBox("address_file", "If you have 4+ locations, please upload an address file including the Group NPI for each location") : ""}
        <div class="sec-title">Identifiers &amp; billing setup</div>
        ${wrap("group.tin", "Practice TIN", `<input id="f-group-tin" data-tin="1" type="text" inputmode="numeric" maxlength="11" autocomplete="off" placeholder="${S.tin_on_file ? "On file " + esc(S.tin_masked) + " · type to replace" : "12-3456789"}" value="${pendingTin !== null ? esc(pendingTin) : ""}">`, "Stored encrypted. Only the last 4 digits are ever shown back.")}
        <div class="row">${text("group.type2_npi", "Practice Type 2 NPI", { inputmode: "numeric", max: 12, ph: "10 digits" })}${text("group.medicare_group_ptan", "Medicare Group PTAN", { max: 20, ph: "or N/A" })}</div>
        ${text("group.specialty", "Specialty of Group", { list: "dl-spec" })}
        ${chips("group.treats_medicare", "Will you treat Medicare patients?", YN)}
        ${chips("group.billing_npi_mode", "Does your practice bill charges under the group NPI, individual NPI or both?", [["group", "Group NPI"], ["individual", "Individual NPI"], ["both", "Both"]])}
        ${chips("group.bills_facility_charges", "Do you bill Facility Charges?", YNU)}
        <datalist id="dl-spec">${(L.specialties || []).map((x) => `<option value="${esc(x)}">`).join("")}</datalist>`;
    },
    2() {
      const over = !!get("providers.over_10");
      let rows = get("providers.list") || [];
      if (!rows.length) { rows = [{ name: "", npi: "", ptan: "" }]; set("providers.list", rows); }
      return `<p class="eyebrow">Section 2 of 5</p><h1>Provider Information</h1>
        <p class="lead">Provide us with a list of your current providers (NPIs and approved individual Medicare PTAN). If more than 10, upload a roster.</p>
        <div class="prow-head"><span>Provider Name${R}</span><span>Provider NPI${R}</span><span>Provider PTAN${R}</span><span></span></div>
        ${rows.map((r, i) => `<div class="prow">
            ${cell(`providers.list.${i}.name`, "Provider Name", "Full name")}${cell(`providers.list.${i}.npi`, "Provider NPI", "10 digits", "numeric")}${cell(`providers.list.${i}.ptan`, "Provider PTAN", "PTAN or N/A")}
            <button class="btn-link" type="button" data-delrow="${i}" ${rows.length < 2 ? "disabled" : ""} aria-label="Remove provider ${i + 1}">✕</button></div>`).join("")}
        <div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="addprov" ${rows.length >= 10 ? "disabled" : ""}>+ Add Provider</button>
        <label class="muted"><input type="checkbox" id="over10" ${over ? "checked" : ""}> I have more than 10 providers</label></div>
        ${rows.length >= 10 && !over ? `<p class="hint">That's 10 rows. If you have more providers, tick the box above and upload a roster.</p>` : ""}
        ${over ? uploadBox("provider_roster", "Upload your provider roster", "Include each provider's name, NPI and individual Medicare PTAN.") : ""}`;
    },
    3() {
      return `<p class="eyebrow">Section 3 of 5</p><h1>Insurance Payer Information</h1>
        ${text("payers.in_network_text", "What Insurance Payers are you in network with currently?", { area: true, max: 5000, hint: "One per line is easiest, e.g. Medicare (Novitas), Texas Medicaid, BCBS of Texas, Aetna, Cigna, UnitedHealthcare." })}
        ${chips("payers.fee_schedules", "Do you have your Payers' fee schedules or access to them?", YNU)}`;
    },
    4() {
      const uses = get("systems.uses_clearinghouse");
      return `<p class="eyebrow">Section 4 of 5</p><h1>Systems Access &amp; Usage</h1>
        ${text("systems.pm_emr", "What Practice Management and/or EMR system do you utilize?", { list: "dl-ehr" })}
        ${chips("systems.pm_emr_access", "Do you have login access to your PM/EMR system?", YN)}
        ${chips("systems.payer_portal_access", "Do you have login access to your payer insurance websites? (required prior to go-live)", YN)}
        ${chips("systems.uses_clearinghouse", "Do you currently utilize a Clearinghouse?", YN)}
        ${uses === "Y" ? text("systems.clearinghouse_name", "What Clearinghouse do you currently utilize?", { list: "dl-ch" })
          + chips("systems.clearinghouse_access", "Do you have login access to your Clearinghouse? (required prior to go-live)", YN)
          + (get("systems.clearinghouse_access") === "Y" ? text("systems.clearinghouse_login_holder", "Who holds the Clearinghouse login?", { ph: "Name and role, e.g. Jane Doe, office manager" }) : "")
          + `<div class="secnote">🔐 <b>Please don't enter any usernames or passwords here.</b> Your CHS / PPS team will set up secure access with the login holder at kickoff.</div>` : ""}
        ${uses === "N" ? `<div class="callout">No problem. Your RCM team will help you choose and set up a clearinghouse.</div>` : ""}
        <datalist id="dl-ehr">${(L.ehrs || []).map((x) => `<option value="${esc(x)}">`).join("")}</datalist>
        <datalist id="dl-ch">${(L.clearinghouses || []).map((x) => `<option value="${esc(x)}">`).join("")}</datalist>`;
    },
    5() {
      return `<p class="eyebrow">Section 5 of 5</p><h1>Billing &amp; Submission Processes</h1>
        ${text("billing.procedure_summary", "Please provide your current Standard Billing Procedure Summary (if any)", { area: true, max: 5000, hint: "Who enters charges, how often, who works denials today. Enter N/A if you're a brand new group." })}
        ${chips("billing.billing_rules_engine", "Do you utilize the Billing Rules Engine?", YN)}
        ${chips("billing.coding_rules_engine", "Do you have your Coding Rules Engine set up?", YN)}
        ${chips("billing.claims_timing", "Claims Submission Timing", [["daily", "Daily"], ["weekly", "Weekly"], ["other", "Other"]])}
        ${get("billing.claims_timing") === "other" ? text("billing.claims_timing_other", "Claims Submission if Other, describe", { area: true, max: 500 }) : ""}
        <div class="sec-title">Your goals</div>
        <p class="muted">What are the three most important objectives you hope to achieve through this partnership with CHS/PPS RCM in the first 90 days?${R}</p>
        ${[0, 1, 2].map((i) => text(`billing.objectives.${i}`, `Objective ${i + 1}`, { max: 1000 })).join("")}
        <div class="sec-title">Documents</div>
        ${uploadBox("w9", "Please provide your W9")}
        ${uploadBox("ein_letter", "EIN/IRS Letter", "IRS CP-575 or 147C letter.")}`;
    },
    6() {
      const e = S.errors || {};
      const n = Object.keys(e).length;
      const g = A.group || {}, c = A.contacts || {}, sy = A.systems || {}, b = A.billing || {};
      const lab = { brand_new: "Brand new Group", established_cred_billing: "Established Group with PPS Credentialing and Billing", established_billing_only: "Established Group PPS Billing only", Y: "Yes", N: "No", U: "Unknown", group: "Group NPI", individual: "Individual NPI", both: "Both", daily: "Daily", weekly: "Weekly", other: "Other" };
      const L2 = (v) => lab[v] || v || "—";
      const up = (k) => ((S.uploads || []).find((u) => u.kind === k) || {}).name || "—";
      const sec = (s, title, kv) => {
        const cnt = Object.keys(e).filter((k) => stepOf(k) === s).length;
        return `<div class="review-sec"><div class="head"><h3>${title}</h3>${cnt ? `<span class="pill bad">${cnt} to fix</span>` : '<span class="pill ok">Complete</span>'}<button class="btn btn-ghost btn-small" type="button" data-goto="${s}">Edit</button></div><dl class="kv">${kv.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd>`).join("")}</dl></div>`;
      };
      return `<p class="eyebrow">Almost done</p><h1>Review &amp; submit</h1>
        <p class="lead">Check your answers. Nothing is sent to PPS until you click Submit.</p>
        ${n ? `<div class="err-list"><b>${n} answer${n > 1 ? "s" : ""} still need attention</b> before you can submit. Use Edit to jump to each section.</div>` : ""}
        ${sec(1, "Group Information", [["Group", L2(g.group_type)], ["PPS credentialing", L2(g.pps_credentialing)], ["Legal name", g.legal_name], ["Go-live date", fmtDate(g.go_live_date)],
          ["Primary billing contact", `${c.primary?.first || ""} ${c.primary?.last || ""} · ${c.primary?.email || ""} · ${c.primary?.phone || ""}`],
          ["Secondary billing contact", `${c.secondary?.first || ""} ${c.secondary?.last || ""} · ${c.secondary?.email || ""} · ${c.secondary?.phone || ""}`],
          ["Locations", g.location_count], ...(A.locations || []).map((l, i) => [i ? `Address ${i + 1}` : "Primary facility", `${l.street1 || ""} ${l.street2 || ""}, ${l.city || ""}, ${l.state || ""} ${l.zip || ""} · NPI ${l.group_npi || ""}`]),
          ...(g.location_count === "4+" ? [["Address file", up("address_file")]] : []),
          ["Practice TIN", S.tin_masked || "—"], ["Type 2 NPI", g.type2_npi], ["Medicare group PTAN", g.medicare_group_ptan], ["Specialty", g.specialty],
          ["Treats Medicare", L2(g.treats_medicare)], ["Bills under", L2(g.billing_npi_mode)], ["Facility charges", L2(g.bills_facility_charges)]])}
        ${sec(2, "Provider Information", [...(A.providers?.list || []).filter((p) => p.name || p.npi).map((p, i) => [`Provider ${i + 1}`, `${p.name} · NPI ${p.npi} · PTAN ${p.ptan}`]), ...(A.providers?.over_10 ? [["Roster", up("provider_roster")]] : [])])}
        ${sec(3, "Insurance Payer Information", [["In-network payers", A.payers?.in_network_text], ["Fee schedules", L2(A.payers?.fee_schedules)]])}
        ${sec(4, "Systems Access & Usage", [["PM / EMR", sy.pm_emr], ["PM/EMR login access", L2(sy.pm_emr_access)], ["Payer website access", L2(sy.payer_portal_access)], ["Uses a clearinghouse", L2(sy.uses_clearinghouse)], ...(sy.uses_clearinghouse === "Y" ? [["Clearinghouse", sy.clearinghouse_name], ["Clearinghouse access", L2(sy.clearinghouse_access)], ["Login holder", sy.clearinghouse_login_holder]] : [])])}
        ${sec(5, "Billing & Submission Processes", [["Billing procedure", b.procedure_summary], ["Billing rules engine", L2(b.billing_rules_engine)], ["Coding rules engine", L2(b.coding_rules_engine)], ["Claims timing", L2(b.claims_timing) + (b.claims_timing === "other" ? ` (${b.claims_timing_other || ""})` : "")], ...(b.objectives || []).map((o, i) => [`Objective ${i + 1}`, o]), ["W-9", up("w9")], ["EIN / IRS letter", up("ein_letter")]])}
        <div class="btn-row"><button class="btn btn-primary" type="button" id="submit" ${n ? "disabled" : ""}>Submit</button></div>
        <p class="mt"><span class="hipaa">🛡️ HIPAA-conscious · encrypted TIN · private uploads</span></p>`;
    },
    7() {
      return `<div class="center"><div class="emoji">✅</div><h1>Thank you! Your RCM onboarding form is submitted.</h1>
        <p class="lead">Your CHS / PPS team will verify everything and walk through next steps and go-live timing with you at kickoff. We'll set up secure system access with your login holders then; please don't email passwords.</p>
        <p class="muted">Submitted ${esc(new Date(S.submitted_at || Date.now()).toLocaleString())}</p></div>`;
    },
  };
  function cell(path, label, ph, im) {
    const v = get(path) ?? "";
    return `<div class="field tight" data-field="${esc(path)}"><input aria-label="${esc(label)}" id="${fid(path)}" data-path="${esc(path)}" type="text" value="${esc(v)}" placeholder="${esc(ph)}" ${im ? `inputmode="${im}"` : ""} maxlength="120" autocomplete="off"><div class="err" data-err="${esc(path)}"></div></div>`;
  }
  const stepOf = (p) => p.startsWith("providers.") || p === "uploads.provider_roster" ? 2 : p.startsWith("payers.") ? 3 : p.startsWith("systems.") ? 4
    : p.startsWith("billing.") || p === "uploads.w9" || p === "uploads.ein_letter" ? 5 : 1;
  function fmtDate(iso) { if (!iso) return "—"; const [y, m, d] = iso.split("-"); return `${m}-${d}-${y}`; }

  // ----------------------------------------------------------------- render / errors / navigation
  function render(keepScroll) {
    const y = window.scrollY;
    $("#card").innerHTML = views[step]();
    $("#card").className = "card";
    $("#step-name").textContent = STEPS[step];
    $("#step-count").textContent = step >= 1 && step <= 5 ? `Section ${step} of 5` : "";
    $("#bar").style.width = (step >= 6 ? 100 : Math.max(S.completeness_pct || 0, 3)) + "%";
    const nav = $("#nav");
    nav.classList.toggle("hidden", step === 7);
    $("#back").style.visibility = step === 0 ? "hidden" : "visible";
    $("#next").textContent = step === 0 ? "Let's start" : step === 5 ? "Review" : "Next";
    $("#next").classList.toggle("hidden", step === 6);
    $("#later").classList.toggle("hidden", step >= 6);
    refreshErrors();
    window.scrollTo(0, keepScroll ? y : 0);
  }
  function refreshErrors() {
    document.querySelectorAll("[data-err]").forEach((el) => {
      const p = el.dataset.err, m = errOf(p), show = m && shownErr.has(stepOf(p));
      el.textContent = show ? m : "";
      el.closest(".field")?.classList.toggle("has-err", !!show);
    });
  }
  async function go(to) {
    if (busy) return;
    busy = true;
    try {
      dirty = true; await saveNow();
      if (to > step && step >= 1 && step <= 5) {
        const bad = Object.keys(S.errors || {}).filter((k) => stepOf(k) === step);
        if (bad.length) {
          shownErr.add(step); refreshErrors();
          const el = document.querySelector(`[data-field="${CSS.escape(bad[0])}"]`);
          if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
          toast(`${bad.length} answer${bad.length > 1 ? "s" : ""} on this page need attention.`);
          return;
        }
      }
      step = to;
      const d = await api("GET", ""); absorb(d, true);
      if (step === 6) [1, 2, 3, 4, 5].forEach((s) => shownErr.add(s));
      render();
    } catch (e) { toast(e.message); } finally { busy = false; }
  }
  function toast(msg) { const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t); setTimeout(() => t.remove(), 3200); }

  document.addEventListener("input", (ev) => {
    const el = ev.target;
    if (el.dataset.path) { set(el.dataset.path, el.value); queueSave(); }
    else if (el.dataset.tin) { pendingTin = el.value; queueSave(); }
  });
  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    if (el.id === "over10") { set("providers.over_10", el.checked); dirty = true; await saveNow(); render(true); }
    if (el.dataset.upload) {
      const f = el.files[0]; if (!f) return;
      if (f.size > (L.max_upload_mb || 10) * 1048576) return toast("That file is larger than 10 MB.");
      const fd = new FormData(); fd.append("file", f);
      setSave("saving", "Uploading…");
      try { dirty = true; await saveNow(); const d = await api("POST", `/uploads?kind=${encodeURIComponent(el.dataset.upload)}`, fd, true); absorb(d, false); setSave("saved", "Uploaded"); render(true); }
      catch (e) { setSave("error", "Upload failed"); toast(e.message); el.value = ""; }
    }
  });
  document.addEventListener("click", async (ev) => {
    const t = ev.target.closest("button"); if (!t) return;
    if (t.dataset.choice) {
      set(t.dataset.choice, t.dataset.val);
      dirty = true; await saveNow(); render(true); return;
    }
    if (t.dataset.goto) return go(+t.dataset.goto);
    if (t.dataset.delrow) { const rows = get("providers.list"); rows.splice(+t.dataset.delrow, 1); dirty = true; await saveNow(); render(true); return; }
    if (t.dataset.unupload) { try { const d = await api("DELETE", `/uploads/${t.dataset.unupload}`); absorb(d, false); render(true); } catch (e) { toast(e.message); } return; }
    switch (t.id) {
      case "next": return go(step + 1);
      case "back": return go(step - 1);
      case "addprov": { const rows = get("providers.list") || []; if (rows.length < 10) rows.push({ name: "", npi: "", ptan: "" }); set("providers.list", rows); render(true); return; }
      case "copy": try { await navigator.clipboard.writeText(S.resume_link); toast("Link copied"); } catch { toast("Copy the link shown above"); } return;
      case "later": {
        dirty = true; await saveNow();
        $("#card").insertAdjacentHTML("afterbegin", `<div class="resume" id="later-box"><b>Saved.</b> Come back any time with your private link:<br><code>${esc(S.resume_link)}</code><div class="btn-row"><button class="btn btn-ghost btn-small" type="button" id="copy">Copy link</button></div></div>`);
        window.scrollTo(0, 0); return;
      }
      case "submit": {
        t.disabled = true;
        try { await saveNow(); const d = await api("POST", "/submit", {}); absorb(d, true); step = 7; render(); }
        catch (e) {
          if (e.status === 422 && e.data) { S.errors = e.data.errors; [1, 2, 3, 4, 5].forEach((s) => shownErr.add(s)); render(true); toast(e.message); }
          else { toast(e.message); t.disabled = false; }
        }
      }
    }
  });
  document.addEventListener("visibilitychange", () => { if (document.hidden) saveNow(); });

  (async () => {
    try {
      [L, S] = await Promise.all([fetch("/api/lists").then((r) => r.json()), api("GET", "")]);
      A = S.answers;
      step = S.status !== "draft" ? 7 : Math.min(S.current_step || 0, 6);
      setSave("saved", S.status === "draft" ? "Your answers save automatically" : "Submitted");
      render();
    } catch (e) { fatal(e.message); }
  })();
})();
