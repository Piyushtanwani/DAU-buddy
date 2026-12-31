// Semester refresh wizard on the maintainer page — docs/admin-ingestion.md.
// Every call goes to /api/admin/ingestion with the signed-in Credential as a
// Bearer token; the server refuses anyone not on the Maintainer list.
// Server text is only ever set through textContent.
(() => {
    const API = "/api/admin/ingestion";
    const POLL_MS = 2000;
    const STATE_LABEL = {
        pending: "Pending", previewed: "Previewed — awaiting decision", applied: "Applied",
        skipped: "Skipped", failed: "Failed",
    };

    let credential = null;
    let root = null;
    let datasets = {};          // key -> Dataset description from /datasets
    let refresh = null;         // the open Refresh, with steps
    let history = [];           // every Refresh, newest first
    let jobs = {};              // id -> job, for jobs this page shows
    let chosen = {};            // dataset key -> {upload name -> {id, name}}
    let activeJob = null;       // id of the queued or running job
    let logs = {};              // job id -> {text, offset}
    let pollTimer = null;
    let message = null;         // {kind: "error" | "info", text}

    // ── DOM ──────────────────────────────────────────────────────────────────
    function h(tag, attrs, ...children) {
        const el = document.createElement(tag);
        for (const [k, v] of Object.entries(attrs || {})) {
            if (v === undefined || v === null || v === false) continue;
            if (k === "class") el.className = v;
            else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
            else el.setAttribute(k, v === true ? "" : v);
        }
        for (const c of children.flat()) {
            if (c === null || c === undefined || c === false) continue;
            el.append(c instanceof Node ? c : document.createTextNode(String(c)));
        }
        return el;
    }

    const when = (iso) => (iso ? new Date(iso).toLocaleString() : "—");

    // ── API ──────────────────────────────────────────────────────────────────
    async function api(path, { method = "GET", json, form } = {}) {
        const headers = { Authorization: `Bearer ${credential}` };
        let body;
        if (json !== undefined) {
            headers["Content-Type"] = "application/json";
            body = JSON.stringify(json);
        } else if (form) {
            body = form;
        }
        const response = await fetch(API + path, { method, headers, body });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            const detail = typeof data.detail === "string" ? data.detail : `${response.status} ${response.statusText}`;
            throw new Error(detail);
        }
        return data;
    }

    async function act(fn) {
        message = null;
        try {
            await fn();
        } catch (e) {
            message = { kind: "error", text: e.message };
        }
        await safeReload();
    }

    // A failed reload keeps the last state on screen, says so, and stops polling.
    async function safeReload() {
        try {
            await reload();
        } catch (e) {
            clearTimeout(pollTimer);
            message = { kind: "error", text: `Could not refresh this section: ${e.message}. Reload the page to retry.` };
            render();
        }
    }

    // ── State ────────────────────────────────────────────────────────────────
    async function reload() {
        history = await api("/refreshes");
        const open = history.find((r) => r.status === "open");
        refresh = open ? await api(`/refreshes/${open.id}`) : null;
        const ids = new Set();
        if (refresh) {
            if (refresh.backup_job_id) ids.add(refresh.backup_job_id);
            refresh.steps.forEach((s) => s.last_job_id && ids.add(s.last_job_id));
        }
        const recent = await api("/jobs");
        const active = recent.find((j) => j.status === "queued" || j.status === "running");
        activeJob = active ? active.id : null;
        if (activeJob) ids.add(activeJob);
        for (const id of ids) jobs[id] = await api(`/jobs/${id}`);
        for (const job of Object.values(jobs)) {
            if (job.kind === "apply" && job.preview_job_id && !jobs[job.preview_job_id]) {
                jobs[job.preview_job_id] = await api(`/jobs/${job.preview_job_id}`);
            }
        }
        render();
        schedulePoll();
    }

    function schedulePoll() {
        clearTimeout(pollTimer);
        if (activeJob) pollTimer = setTimeout(poll, POLL_MS);
    }

    async function poll() {
        const id = activeJob;
        try {
            jobs[id] = await api(`/jobs/${id}`);
            await readLog(id);
        } catch (e) {
            message = { kind: "error", text: e.message };
        }
        if (jobs[id] && jobs[id].status !== "queued" && jobs[id].status !== "running") {
            await safeReload();
        } else {
            render();
            schedulePoll();
        }
    }

    async function readLog(id) {
        const log = logs[id] || { text: "", offset: 0 };
        const part = await api(`/jobs/${id}/log?offset=${log.offset}`);
        logs[id] = { text: log.text + part.text, offset: part.next_offset };
    }

    // ── Actions ──────────────────────────────────────────────────────────────
    const openRefresh = (name) => act(() => api("/refreshes", { method: "POST", json: { name } }));

    const upload = (key, spec, file) => act(async () => {
        const form = new FormData();
        form.append("dataset", key);
        form.append("upload_name", spec.name);
        form.append("file", file);
        const { upload_id } = await api("/uploads", { method: "POST", form });
        chosen[key] = { ...(chosen[key] || {}), [spec.name]: { id: upload_id, name: file.name } };
    });

    // The Upload stays archived; the next Preview just stops reading it.
    const unchoose = (key, spec) => {
        delete (chosen[key] || {})[spec.name];
        render();
    };

    const preview = (key) => act(async () => {
        const upload_ids = Object.values(chosen[key] || {}).map((u) => u.id);
        const { job_id } = await api(`/refreshes/${refresh.id}/datasets/${key}/preview`,
            { method: "POST", json: { upload_ids } });
        activeJob = job_id;
        delete chosen[key];
    });

    const apply = (previewId) => act(() => api(`/jobs/${previewId}/apply`, { method: "POST" }));
    const reject = (previewId) => act(() => api(`/jobs/${previewId}/reject`, { method: "POST" }));

    const skip = (key, title) => {
        const reason = window.prompt(`Skip ${title}? Give the reason, for the audit log:`);
        if (reason === null) return;
        act(() => api(`/refreshes/${refresh.id}/datasets/${key}/skip`, { method: "POST", json: { reason } }));
    };

    const restore = (applyId) => act(async () => {
        const plan = await api(`/jobs/${applyId}/restore`);
        let text = `Restore ${plan.tables.join(", ")} to how they were before apply job ${applyId}?`;
        if (plan.later_applies.length) {
            text += `\n\nThis also removes what later apply job(s) ${plan.later_applies.join(", ")} wrote to these tables.`;
        }
        if (!window.confirm(text)) return;
        const { job_id } = await api(`/jobs/${applyId}/restore`, { method: "POST" });
        activeJob = job_id;
    });

    const retryBackup = () => act(async () => {
        const { job_id } = await api(`/refreshes/${refresh.id}/backup`, { method: "POST" });
        activeJob = job_id;
    });

    const closeRefresh = () => {
        if (!window.confirm(`Close ${refresh.name}? Maintainers are emailed the before/after counts.`)) return;
        act(() => api(`/refreshes/${refresh.id}/close`, { method: "POST" }));
    };

    const toggleLog = (id) => act(async () => {
        if (logs[id] && logs[id].shown) { logs[id].shown = false; return; }
        await readLog(id);
        logs[id].shown = true;
    });

    // ── Rendering ────────────────────────────────────────────────────────────
    function badge(state) {
        return h("span", { class: `ing-badge ing-${state}` }, STATE_LABEL[state] || state);
    }

    function jobLine(job) {
        const verb = { backup: "Backup", preview: "Preview", apply: "Apply", restore: "Restore" }[job.kind];
        return h("div", { class: "ing-job-line" },
            h("span", { class: `ing-badge ing-job-${job.status}` }, `${verb} #${job.id}: ${job.status}`),
            " ", h("span", { class: "ing-muted" }, `${job.requested_by} · ${when(job.finished_at || job.created_at)}`),
            " ", h("button", { class: "ing-link", onclick: () => toggleLog(job.id) },
                logs[job.id] && logs[job.id].shown ? "hide log" : "log"));
    }

    function logBox(job) {
        const log = logs[job.id];
        const live = job.id === activeJob;
        if (!live && !(log && log.shown)) return null;
        return h("pre", { class: "ing-log" }, (log && log.text) || "Waiting for the worker…");
    }

    function summaryView(summary) {
        if (!summary) return null;
        const counts = Object.entries(summary)
            .filter(([, v]) => v && typeof v === "object" && "live" in v && "staged" in v)
            .map(([table, v]) => h("li", {}, h("code", {}, table), `: ${v.live} rows now → ${v.staged} staged`));
        return h("div", { class: "ing-summary" },
            summary.source && h("div", { class: "ing-muted" }, "Source: ", summary.source),
            counts.length > 0 && h("ul", {}, counts),
            (summary.warnings || []).map((w) => h("div", { class: "ing-warning" }, "⚠ ", w)),
            (summary.sections || []).map((section) => h("details", { open: section.rows.length <= 25 },
                h("summary", {}, `${section.title} (${section.rows.length})`),
                h("table", { class: "data-table ing-table" },
                    h("thead", {}, h("tr", {}, section.columns.map((c) => h("th", {}, c)))),
                    h("tbody", {}, section.rows.map((row) => h("tr", {}, row.map((cell) => h("td", {}, cell)))))))));
    }

    function checksView(checks) {
        if (!checks || !checks.length) return null;
        return h("ul", { class: "ing-checks" }, checks.map((c) =>
            h("li", { class: c.passed ? "ing-pass" : "ing-fail" }, c.passed ? "✓ " : "✗ ", c.rule,
                c.detail && h("span", { class: "ing-muted" }, ` — ${c.detail}`))));
    }

    function uploadsView(key, dataset, busy) {
        return dataset.uploads.map((spec) => {
            const picked = (chosen[key] || {})[spec.name];
            const input = h("input", { type: "file", accept: spec.extensions.join(","), disabled: busy,
                onchange: (e) => e.target.files[0] && upload(key, spec, e.target.files[0]) });
            return h("div", { class: "ing-upload" },
                h("label", {}, spec.label, spec.optional ? " (optional)" : "", ": ", input),
                picked && h("span", { class: "ing-muted" }, ` uploaded ${picked.name}; the next Preview reads it `),
                picked && h("button", { class: "ing-link", disabled: busy, onclick: () => unchoose(key, spec) },
                    "remove"));
        });
    }

    function datasetView(step) {
        const dataset = datasets[step.dataset] || { title: step.title, uploads: [] };
        const last = step.last_job_id ? jobs[step.last_job_id] : null;
        const busy = Boolean(activeJob);
        const running = activeJob && jobs[activeJob] && jobs[activeJob].dataset === step.dataset ? jobs[activeJob] : null;
        const decided = step.state === "applied" || step.state === "skipped";
        const awaiting = step.state === "previewed" && last && last.kind === "preview" && last.status === "succeeded";
        const shown = last && last.kind === "apply" ? jobs[last.preview_job_id] : last;
        const blocked = (dataset.requires || []).filter((k) => {
            const s = refresh.steps.find((x) => x.dataset === k);
            return s && s.state !== "applied";
        });

        const actions = h("div", { class: "ing-actions" },
            !decided && !awaiting && h("button", { class: "ing-btn", disabled: busy || blocked.length > 0,
                title: blocked.length ? `Apply ${blocked.join(", ")} first` : null,
                onclick: () => preview(step.dataset) }, step.state === "failed" ? "Preview again" : "Preview"),
            awaiting && h("button", { class: "ing-btn ing-primary", disabled: busy, onclick: () => apply(last.id) }, "Apply"),
            awaiting && h("button", { class: "ing-btn", disabled: busy, onclick: () => reject(last.id) }, "Reject"),
            last && last.kind === "apply" && last.finished_at && h("button", { class: "ing-btn ing-danger",
                disabled: busy, onclick: () => restore(last.id) }, "Restore"),
            !decided && h("button", { class: "ing-btn ing-quiet", disabled: busy,
                onclick: () => skip(step.dataset, dataset.title) }, "Skip"));

        return h("div", { class: "ing-dataset" },
            h("div", { class: "ing-dataset-head" }, h("strong", {}, dataset.title), " ", badge(step.state)),
            step.state === "skipped" && h("div", { class: "ing-muted" }, `Skipped by ${step.updated_by}: ${step.skip_reason}`),
            !decided && !awaiting && uploadsView(step.dataset, dataset, busy),
            running && running.id !== (last && last.id) && [jobLine(running), logBox(running)],
            last && [jobLine(last), logBox(last)],
            last && last.error && h("div", { class: "ing-warning" }, last.error),
            shown && shown.kind === "preview" && (awaiting || last.kind === "apply") && summaryView(shown.summary),
            last && checksView(last.checks),
            actions);
    }

    function backupView() {
        const job = refresh.backup_job_id ? jobs[refresh.backup_job_id] : null;
        return h("div", { class: "ing-step" },
            h("h4", {}, "Step 0 — Backup and baseline"),
            job ? [jobLine(job), logBox(job)] : h("div", { class: "ing-muted" }, "No backup job."),
            !refresh.backed_up && job && job.status === "failed" && [
                h("div", { class: "ing-warning" }, "The backup failed, so no step can run until it succeeds."),
                h("div", { class: "ing-actions" }, h("button", { class: "ing-btn ing-primary",
                    disabled: Boolean(activeJob), onclick: retryBackup }, "Retry backup"))],
            refresh.backed_up && h("div", { class: "ing-muted" },
                "Baseline: ", Object.entries(refresh.baseline || {}).map(([t, n]) => `${t} ${n}`).join(" · ")));
    }

    function refreshView() {
        const byStep = {};
        refresh.steps.forEach((s) => (byStep[s.step] = byStep[s.step] || []).push(s));
        const complete = refresh.steps.every((s) => s.state === "applied" || s.state === "skipped");
        return h("div", {},
            h("div", { class: "ing-refresh-head" },
                h("div", {}, h("strong", {}, refresh.name), h("span", { class: "ing-muted" },
                    ` · opened by ${refresh.opened_by}, ${when(refresh.opened_at)}`))),
            backupView(),
            Object.keys(byStep).sort((a, b) => a - b).map((n) => h("div", { class: "ing-step" },
                h("h4", {}, `Step ${n} — ${byStep[n].map((s) => (datasets[s.dataset] || s).title).join(", ")}`),
                byStep[n].map(datasetView))),
            h("div", { class: "ing-step" },
                h("h4", {}, "Close"),
                h("div", { class: "ing-muted" }, complete
                    ? "Every step is applied or skipped."
                    : "A Refresh closes once every step is applied or skipped."),
                h("button", { class: "ing-btn ing-primary", disabled: !complete || Boolean(activeJob),
                    onclick: closeRefresh }, "Close refresh")));
    }

    function openView() {
        const input = h("input", { type: "text", class: "ing-input", placeholder: "e.g. Winter 2026-27" });
        const closed = history.filter((r) => r.status === "closed");
        return h("div", {},
            h("p", { class: "ing-muted" },
                "Opening a refresh backs up the database and records the row counts every step is checked against."),
            h("div", { class: "ing-actions" }, input,
                h("button", { class: "ing-btn ing-primary", disabled: Boolean(activeJob),
                    onclick: () => openRefresh(input.value) }, "Open refresh")),
            closed.length > 0 && h("table", { class: "data-table ing-table" },
                h("thead", {}, h("tr", {}, ["Refresh", "Opened", "Closed"].map((c) => h("th", {}, c)))),
                h("tbody", {}, closed.map((r) => h("tr", {},
                    h("td", {}, r.name), h("td", {}, `${when(r.opened_at)} · ${r.opened_by}`),
                    h("td", {}, `${when(r.closed_at)} · ${r.closed_by}`))))));
    }

    function render() {
        root.replaceChildren(h("div", {},
            h("h2", { class: "ing-title" }, "Semester refresh"),
            message && h("div", { class: message.kind === "error" ? "ing-error" : "ing-info" }, message.text),
            h("div", { class: "chart-card" }, refresh ? refreshView() : openView())));
    }

    // ── Start ────────────────────────────────────────────────────────────────
    document.addEventListener("DOMContentLoaded", async () => {
        root = document.getElementById("ingestion-wizard");
        if (!root) return;
        let auth;
        try {
            auth = JSON.parse(localStorage.getItem("dau_buddy_auth") || "null");
        } catch (e) {
            auth = null;
        }
        if (!auth || !auth.credential || !auth.role || !auth.role.includes("Maintainer")) return;
        credential = auth.credential;
        root.style.display = "block";
        try {
            for (const d of await api("/datasets")) datasets[d.key] = d;
            await reload();
        } catch (e) {
            message = { kind: "error", text: `Semester refresh unavailable: ${e.message}` };
            render();
        }
    });
})();
