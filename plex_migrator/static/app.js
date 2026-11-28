(() => {
  const state = {
    sshPresets: [],
    discovered: { source: null, target: null },
    activeJobId: null,
    eventSource: null,
    mappings: [],
    mountPlan: [],
    selectedMounts: new Set(),
  };

  function $(sel) {
    return document.querySelector(sel);
  }

  // Per-run API token, injected into index.html by the server. Every /api call must send it.
  const API_TOKEN = (document.querySelector('meta[name="pm-api-token"]') || {}).content || "";

  function api(url, opts = {}) {
    const headers = Object.assign({ "X-PM-Token": API_TOKEN }, opts.headers || {});
    return fetch(url, Object.assign({}, opts, { headers }));
  }

  function esc(str) {
    const d = document.createElement("div");
    d.textContent = str == null ? "" : String(str);
    return d.innerHTML;
  }

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let val = Number(bytes);
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    return `${idx === 0 ? val : val.toFixed(1)} ${units[idx]}`;
  }

  function getHostConfig(role) {
    const form = $(`#form-${role}`);
    const fd = new FormData(form);
    return {
      host: (fd.get("host") || "").trim(),
      port: Number(fd.get("port") || 22),
      user: (fd.get("user") || "").trim(),
      auth_method: fd.get("auth_method") || "auto",
      key_path: (fd.get("key_path") || "").trim(),
      password: fd.get("password") || "",
      use_sudo: form.querySelector('input[name="use_sudo"]').checked,
      sudo_password: fd.get("sudo_password") || "",
      plex_data_dir_override: (fd.get("plex_data_dir_override") || "").trim(),
      docker_container_override: (fd.get("docker_container_override") || "").trim(),
    };
  }

  function setStatusPill(role, text, cls) {
    const pill = $(`#${role}-status-pill`);
    pill.textContent = text;
    pill.className = `conn-pill ${cls || ""}`;
  }

  async function loadSshPresets() {
    try {
      const resp = await api("/api/ssh-hosts");
      const data = await resp.json();
      state.sshPresets = data.hosts || [];
      document.querySelectorAll(".ssh-preset").forEach((sel) => {
        state.sshPresets.forEach((h) => {
          const opt = document.createElement("option");
          opt.value = h.alias;
          opt.textContent = h.hostname ? `${h.alias} (${h.user ? h.user + "@" : ""}${h.hostname})` : h.alias;
          sel.appendChild(opt);
        });
      });
    } catch (_) {
      // Ignore if unavailable
    }
  }

  document.querySelectorAll(".ssh-preset").forEach((sel) => {
    sel.addEventListener("change", (e) => {
      const role = e.target.dataset.role;
      const alias = e.target.value;
      if (!alias) return;
      const preset = state.sshPresets.find((h) => h.alias === alias);
      const form = $(`#form-${role}`);
      form.querySelector('input[name="host"]').value = alias;
      if (preset && preset.user) {
        form.querySelector('input[name="user"]').value = preset.user;
      }
      if (preset && preset.port) {
        form.querySelector('input[name="port"]').value = preset.port;
      }
    });
  });

  async function discoverHost(role) {
    const cfg = getHostConfig(role);
    const box = $(`#${role}-discovery`);
    if (!cfg.host) {
      box.className = "discovery-result discovery-error";
      box.textContent = "Please enter a host, IP, or SSH config alias.";
      box.classList.remove("hidden");
      return null;
    }

    setStatusPill(role, "Inspecting...", "busy");
    box.classList.add("hidden");

    try {
      const resp = await api("/api/discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ role, config: cfg }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        throw new Error(data.error || "Discovery failed");
      }

      const inst = data.installation;
      state.discovered[role] = inst;
      setStatusPill(
        role,
        `${inst.install_type} • ${inst.is_running ? "Running" : "Stopped"}`,
        "ok"
      );
      renderDiscovery(role, inst);

      if (role === "source") {
        autoPopulateMappings(inst);
      }
      return inst;
    } catch (err) {
      state.discovered[role] = null;
      setStatusPill(role, "Connection failed", "err");
      box.className = "discovery-result discovery-error";
      box.textContent = `Error: ${err.message}`;
      box.classList.remove("hidden");
      return null;
    }
  }

  function renderDiscovery(role, inst) {
    const box = $(`#${role}-discovery`);
    box.className = "discovery-result";
    box.classList.remove("hidden");

    const transferEst = Math.max(0, inst.total_size_bytes - inst.cache_size_bytes - inst.logs_size_bytes);
    const sizeText = role === "source"
      ? `${formatBytes(inst.total_size_bytes)} total (~${formatBytes(transferEst)} without cache/logs)`
      : `${formatBytes(inst.free_space_bytes)} free on disk`;

    let sectionsHtml = "";
    if (inst.library_sections && inst.library_sections.length) {
      const chips = inst.library_sections
        .map((s) => {
          const paths = (s.root_paths || []).join(", ");
          return `<span class="section-chip" title="${esc(paths)}">${esc(s.name)} <span class="muted">(${s.item_count})</span></span>`;
        })
        .join("");
      sectionsHtml = `<div class="sections-list"><strong>Libraries (${inst.library_sections.length})</strong><div>${chips}</div></div>`;
    }

    let candHtml = "";
    if (inst.candidates && inst.candidates.length > 1) {
      const opts = inst.candidates
        .map((c, idx) => {
          // What is in each folder, so the right one is easy to recognise.
          const bits = [];
          if (c.running) bits.push("running");
          if ("has_data" in c) {
            if (c.has_database) bits.push(`database ${formatBytes(c.db_size_bytes || 0)}`);
            else if (!c.has_data) bits.push(c.exists ? "empty" : "does not exist");
            if (c.last_used) bits.push(`last used ${new Date(c.last_used * 1000).toLocaleDateString()}`);
          }
          const extra = bits.length ? ` (${bits.join(", ")})` : "";
          return `<option value="${idx}" ${c.data_dir === inst.data_dir ? "selected" : ""}>${esc(c.install_type)}${c.container_name ? " (" + esc(c.container_name) + ")" : ""} — ${esc(c.data_dir)}${esc(extra)}</option>`;
        })
        .join("");
      candHtml = `
        <div class="candidate-select">
          <label>
            <span>Multiple Plex installations found — select one:</span>
            <select class="cand-picker" data-role="${role}">${opts}</select>
          </label>
        </div>
      `;
    }

    let warnHtml = "";
    if (inst.warnings && inst.warnings.length) {
      warnHtml = `<div style="margin-top:0.65rem;color:#f6c95b;font-size:0.82rem;">${inst.warnings.map((w) => `&#9888; ${esc(w)}`).join("<br/>")}</div>`;
    }

    box.innerHTML = `
      <div class="disc-grid">
        <div class="disc-item">
          <strong>Server &amp; OS</strong>
          <span>${esc(inst.server_name || "(Not initialized)")} • ${esc(inst.os_name || inst.os_type)}</span>
        </div>
        <div class="disc-item">
          <strong>Install Type / Status</strong>
          <span>${esc(inst.install_type)}${inst.container_name ? ` (${esc(inst.container_name)})` : ""} • ${inst.is_running ? "Running" : "Stopped"} • Plex ${esc(inst.plex_version || "version unknown")}</span>
        </div>
        <div class="disc-item">
          <strong>Storage</strong>
          <span>${esc(sizeText)}</span>
        </div>
        <div class="disc-item">
          <strong>Ownership / Account</strong>
          <span>UID:GID ${inst.plex_uid != null ? `${inst.plex_uid}:${inst.plex_gid}` : "unknown"}${inst.plex_account ? ` • ${esc(inst.plex_account)}` : ""}</span>
        </div>
      </div>
      <div style="margin-top:0.65rem;">
        <strong style="font-size:0.75rem;color:var(--muted);text-transform:uppercase;">Data Directory</strong>
        <div class="disc-path">${esc(inst.data_dir)}</div>
      </div>
      ${candHtml}
      ${sectionsHtml}
      ${warnHtml}
    `;

    const picker = box.querySelector(".cand-picker");
    if (picker) {
      picker.addEventListener("change", (ev) => {
        const chosen = inst.candidates[Number(ev.target.value)];
        if (!chosen) return;
        const form = $(`#form-${role}`);
        form.querySelector('input[name="plex_data_dir_override"]').value = chosen.data_dir || "";
        form.querySelector('input[name="docker_container_override"]').value = chosen.container_name || "";
        discoverHost(role);
      });
    }
  }

  function autoPopulateMappings(srcInst) {
    if (!srcInst || !srcInst.library_sections) return;
    const seen = new Set();
    const roots = [];
    srcInst.library_sections.forEach((sec) => {
      (sec.root_paths || []).forEach((rp) => {
        if (rp && !seen.has(rp)) {
          seen.add(rp);
          roots.push(rp);
        }
      });
    });
    if (roots.length === 0) return;
    // Only auto-fill if user hasn't manually edited mappings yet
    if (state.mappings.length === 0) {
      state.mappings = roots.map((rp) => ({
        source_prefix: rp,
        target_prefix: rp,
        migrate_media_files: false,
      }));
      renderMappings();
    }
  }

  function renderMappings() {
    const container = $("#path-mappings-list");
    if (!state.mappings.length) {
      container.innerHTML = `<div class="empty-hint">No media path remapping configured. Library paths will remain unchanged.</div>`;
      return;
    }

    container.innerHTML = "";
    state.mappings.forEach((m, idx) => {
      const row = document.createElement("div");
      row.className = "mapping-row";
      row.innerHTML = `
        <input type="text" class="map-src" value="${esc(m.source_prefix)}" placeholder="/source/media/path" />
        <span class="mapping-arrow">&rarr;</span>
        <input type="text" class="map-dst" value="${esc(m.target_prefix)}" placeholder="/target/media/path" />
        <label class="checkbox-inline" title="Copy media files under this path to target via SSH as well">
          <input type="checkbox" class="map-copy" ${m.migrate_media_files ? "checked" : ""} />
          <span>Copy media</span>
        </label>
        <button type="button" class="btn btn-secondary btn-sm map-del" title="Remove">&times;</button>
      `;

      row.querySelector(".map-src").addEventListener("input", (e) => {
        state.mappings[idx].source_prefix = e.target.value;
      });
      row.querySelector(".map-dst").addEventListener("input", (e) => {
        state.mappings[idx].target_prefix = e.target.value;
      });
      row.querySelector(".map-copy").addEventListener("change", (e) => {
        state.mappings[idx].migrate_media_files = e.target.checked;
      });
      row.querySelector(".map-del").addEventListener("click", () => {
        state.mappings.splice(idx, 1);
        renderMappings();
      });

      container.appendChild(row);
    });
  }

  function getMigrationOptions(dryRun) {
    // Only include mappings where target differs OR copy media is enabled
    const activeMappings = state.mappings
      .map((m) => ({
        source_prefix: (m.source_prefix || "").trim(),
        target_prefix: (m.target_prefix || "").trim(),
        migrate_media_files: Boolean(m.migrate_media_files),
      }))
      .filter((m) => m.source_prefix && m.target_prefix && (m.source_prefix !== m.target_prefix || m.migrate_media_files));

    return {
      transfer_mode: $("#opt-transfer-mode").value,
      compression: $("#opt-compression").value,
      exclude_cache: $("#opt-exclude-cache").checked,
      exclude_logs: $("#opt-exclude-logs").checked,
      clone_identity: $("#opt-clone-identity").checked,
      disable_auto_empty_trash: $("#opt-disable-empty-trash").checked,
      backup_target: $("#opt-backup-target").checked,
      stop_source: $("#opt-stop-source").checked,
      keep_source_stopped: $("#opt-keep-source-stopped").checked,
      verify_db_integrity: $("#opt-verify-db").checked,
      fix_ownership: $("#opt-fix-ownership").checked,
      start_target: $("#opt-start-target").checked,
      disable_source_autostart: $("#opt-disable-source-autostart").checked,
      verify_media_paths: $("#opt-verify-media").checked,
      docker_add_mounts: $("#opt-docker-add-mounts") ? $("#opt-docker-add-mounts").checked : false,
      deferred_paths: $("#opt-deferred-paths")
        ? $("#opt-deferred-paths").value.split("\n").map((p) => p.trim()).filter(Boolean)
        : [],
      docker_create: $("#opt-docker-create") ? $("#opt-docker-create").checked : false,
      docker_create_dir: $("#opt-docker-dir") ? $("#opt-docker-dir").value.trim() : "",
      docker_create_name: $("#opt-docker-name") ? $("#opt-docker-name").value.trim() : "",
      docker_install: $("#opt-docker-install") ? $("#opt-docker-install").checked : false,
      docker_create_confirm: $("#opt-docker-confirm") ? $("#opt-docker-confirm").value : "",
      apply_mounts: Array.from(state.selectedMounts),
      dry_run: Boolean(dryRun),
      path_mappings: activeMappings,
    };
  }

  function renderSteps(steps) {
    const timeline = $("#steps-timeline");
    timeline.innerHTML = "";
    const icons = {
      pending: "&#9675;",
      running: "&#9684;",
      completed: "&#10003;",
      skipped: "&#8212;",
      failed: "&#10007;",
    };
    steps.forEach((s) => {
      const li = document.createElement("li");
      li.className = `step-item ${s.status}`;
      li.id = `step-${s.id}`;
      li.innerHTML = `
        <div class="step-title"><span>${icons[s.status] || ""}</span><span>${esc(s.title)}</span></div>
        <div class="step-detail">${esc(s.detail || s.status)}</div>
      `;
      timeline.appendChild(li);
    });
  }

  function appendLog(entry) {
    const box = $("#log-box");
    const dt = new Date((entry.ts || Date.now() / 1000) * 1000);
    const ts = dt.toTimeString().slice(0, 8);
    const span = document.createElement("div");
    span.className = `log-line-${entry.level || "info"}`;
    span.textContent = `[${ts}] ${entry.message}`;
    box.appendChild(span);
    box.scrollTop = box.scrollHeight;
  }

  function setRunningUI(isRunning) {
    $("#btn-start-migration").disabled = isRunning;
    $("#btn-dry-run").disabled = isRunning;
    $("#btn-cancel-migration").classList.toggle("hidden", !isRunning);
  }

  async function startMigration(dryRun) {
    const srcCfg = getHostConfig("source");
    const dstCfg = getHostConfig("target");
    if (!srcCfg.host || !dstCfg.host) {
      alert("Please fill in both Source and Target host details.");
      return;
    }

    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }

    $("#progress-section").classList.remove("hidden");
    $("#summary-banner").classList.add("hidden");
    $("#log-box").innerHTML = "";
    $("#meter-fill").style.width = "0%";
    $("#meter-bytes").textContent = "0 B transferred";
    $("#meter-speed").textContent = "0 MB/s";
    $("#job-status-pill").textContent = dryRun ? "Dry Run" : "Running";
    $("#job-status-pill").className = "conn-pill busy";
    $("#job-subtitle").textContent = `${srcCfg.host} → ${dstCfg.host}${dryRun ? " (Simulation)" : ""}`;
    setRunningUI(true);

    try {
      const resp = await api("/api/migrate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source: srcCfg,
          target: dstCfg,
          options: getMigrationOptions(dryRun),
        }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        throw new Error(data.error || "Failed to start migration");
      }

      state.activeJobId = data.job_id;
      subscribeJob(data.job_id);
      $("#progress-section").scrollIntoView({ behavior: "smooth" });
    } catch (err) {
      setRunningUI(false);
      $("#job-status-pill").textContent = "Error";
      $("#job-status-pill").className = "conn-pill err";
      appendLog({ level: "error", message: err.message });
    }
  }

  function subscribeJob(jobId) {
    const es = new EventSource(`/api/jobs/${jobId}/events?token=${encodeURIComponent(API_TOKEN)}`);
    state.eventSource = es;
    let stepsCache = [];

    es.addEventListener("snapshot", (ev) => {
      const job = JSON.parse(ev.data);
      stepsCache = job.steps || [];
      renderSteps(stepsCache);
      $("#log-box").innerHTML = "";
      (job.logs || []).forEach(appendLog);
      if (job.bytes_transferred) {
        $("#meter-bytes").textContent = `${formatBytes(job.bytes_transferred)} / ~${formatBytes(job.estimated_bytes)}`;
        $("#meter-fill").style.width = `${job.percent || 0}%`;
      }
      if (["completed", "failed", "cancelled"].includes(job.status)) {
        finalizeJobUI(job);
      }
    });

    es.addEventListener("step", (ev) => {
      const d = JSON.parse(ev.data);
      const found = stepsCache.find((s) => s.id === d.step_id);
      if (found) {
        found.status = d.status;
        if (d.detail) found.detail = d.detail;
        renderSteps(stepsCache);
      }
    });

    es.addEventListener("progress", (ev) => {
      const d = JSON.parse(ev.data);
      const mbps = (d.speed_bps / (1024 * 1024)).toFixed(1);
      $("#meter-bytes").textContent = `${formatBytes(d.bytes_transferred)} / ~${formatBytes(d.estimated_bytes)} (${d.percent}%)`;
      $("#meter-speed").textContent = `${mbps} MB/s`;
      $("#meter-fill").style.width = `${d.percent}%`;
    });

    es.addEventListener("log", (ev) => {
      appendLog(JSON.parse(ev.data));
    });

    es.addEventListener("done", (ev) => {
      const d = JSON.parse(ev.data);
      finalizeJobUI(d);
      es.close();
      state.eventSource = null;
    });
  }

  function finalizeJobUI(d) {
    setRunningUI(false);
    const banner = $("#summary-banner");
    banner.classList.remove("hidden");

    if (d.status === "completed") {
      $("#job-status-pill").textContent = "Completed";
      $("#job-status-pill").className = "conn-pill ok";
      $("#meter-fill").style.width = "100%";
      const s = d.summary || {};
      banner.className = "summary-banner";
      if (s.switched_back) {
        banner.innerHTML = `<strong>Switched back.</strong> Plex runs on the source (<code>${esc(s.source_host || "")}</code>) again, with autostart on; the target is stopped and its autostart is off.`;
      } else if (s.dry_run) {
        banner.innerHTML = `<strong>Dry run passed!</strong> Ready to migrate to <code>${esc(s.target_data_dir || "")}</code>.`;
        if (s.docker_compose) {
          banner.innerHTML += `<div class="docker-confirm">The new Docker Plex gets this <code>${esc(s.docker_compose_file || "docker-compose.yml")}</code>:
            <pre class="compose-preview">${esc(s.docker_compose)}</pre>
            <button type="button" class="btn btn-secondary" id="btn-confirm-compose">Looks right: confirm (code ${esc(s.docker_compose_code)})</button></div>`;
          $("#btn-confirm-compose").addEventListener("click", () => {
            $("#opt-docker-confirm").value = s.docker_compose_code;
            $("#docker-confirm-note").textContent = `Confirmed (code ${s.docker_compose_code}). The live run stops if the compose file would differ.`;
            $("#btn-confirm-compose").disabled = true;
            $("#btn-confirm-compose").textContent = "Confirmed";
          });
        }
      } else {
        banner.innerHTML = `<strong>Migration complete!</strong> Transferred ${esc(formatBytes(s.bytes_transferred || 0))} (DB integrity: <code>${esc(s.db_integrity || "ok")}</code>). Target Plex is ${s.target_healthy ? "online at port 32400" : "started"}.
          <div class="switch-back-row">Something wrong on the new server?
            <button type="button" class="btn btn-secondary" id="btn-switch-back">Switch back to source</button></div>`;
        const migJobId = d.job_id || state.activeJobId;
        $("#btn-switch-back").addEventListener("click", () => switchBack(migJobId));
      }
    } else {
      $("#job-status-pill").textContent = d.status === "cancelled" ? "Cancelled" : "Failed";
      $("#job-status-pill").className = "conn-pill err";
      banner.className = "summary-banner error";
      banner.textContent = `Migration ${d.status}: ${d.error || "Check logs for details."}`;
    }
  }

  async function switchBack(migJobId) {
    const ok = confirm(
      "Switch back to the source?\n\nThis stops Plex on the target and turns its autostart off, then turns autostart " +
      "back on and starts Plex on the source. Changes made on the target since the migration are not copied back."
    );
    if (!ok) return;
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    $("#summary-banner").classList.add("hidden");
    $("#log-box").innerHTML = "";
    $("#job-status-pill").textContent = "Switching back";
    $("#job-status-pill").className = "conn-pill busy";
    setRunningUI(true);
    $("#btn-cancel-migration").classList.add("hidden"); // a switch back is not interrupted halfway
    try {
      const src = getHostConfig("source");
      const dst = getHostConfig("target");
      const pick = (c) => ({ password: c.password || "", sudo_password: c.sudo_password || "", key_path: c.key_path || "" });
      const resp = await api(`/api/jobs/${encodeURIComponent(migJobId)}/switch-back`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: pick(src), target: pick(dst) }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || "Could not start the switch back");
      state.activeJobId = data.job_id;
      subscribeJob(data.job_id);
    } catch (err) {
      setRunningUI(false);
      $("#job-status-pill").textContent = "Error";
      $("#job-status-pill").className = "conn-pill err";
      appendLog({ level: "error", message: err.message });
    }
  }

  // Wire buttons
  document.querySelectorAll(".btn-discover").forEach((btn) => {
    btn.addEventListener("click", () => discoverHost(btn.dataset.role));
  });

  $("#btn-discover-both").addEventListener("click", async () => {
    await Promise.all([discoverHost("source"), discoverHost("target")]);
  });

  function renderMounts(data) {
    const list = $("#mounts-list");
    $("#mounts-version").textContent = data.version_message || "";
    state.mountPlan = data.mounts || [];
    state.selectedMounts = new Set();
    const warnings = (data.warnings || []).map((w) => `<div class="empty-hint">&#9888; ${esc(w)}</div>`).join("");
    if (!state.mountPlan.length) {
      list.innerHTML = warnings || `<div class="empty-hint">No separate mounts hold your Plex libraries on the Source. Nothing to recreate.</div>`;
      return;
    }
    list.innerHTML = warnings;
    state.mountPlan.forEach((m) => {
      const row = document.createElement("div");
      row.className = "mapping-row mount-row";
      const selectable = m.portable && m.target_status !== "already_mounted";
      const status = m.target_status === "already_mounted" ? "already mounted on Target"
        : m.portable ? "can be recreated on Target" : "set up by hand";
      row.innerHTML = `
        <label class="checkbox-inline" style="flex:1;align-items:flex-start;">
          <input type="checkbox" class="mount-pick" ${selectable ? "" : "disabled"} />
          <span>
            <strong>${esc(m.mountpoint)}</strong> <span class="muted">(${esc(m.kind)}, ${esc(status)})</span><br/>
            <span class="muted">Source: ${esc(m.spec)} &middot; ${esc(m.fstype)} &middot; ${esc(m.options_display)}</span><br/>
            <span class="muted">Libraries: ${esc((m.libraries || []).join(", "))}</span>
            ${m.proposed_line ? `<br/><span class="muted">Target fstab line: <code>${esc(m.proposed_line)}</code></span>` : ""}
            ${(m.notes || []).map((n) => `<br/><span style="color:#f6c95b;">&#9888; ${esc(n)}</span>`).join("")}
          </span>
        </label>`;
      const cb = row.querySelector(".mount-pick");
      cb.addEventListener("change", (e) => {
        if (e.target.checked) state.selectedMounts.add(m.mountpoint);
        else state.selectedMounts.delete(m.mountpoint);
      });
      list.appendChild(row);
    });
  }

  $("#btn-plan-mounts").addEventListener("click", async () => {
    const list = $("#mounts-list");
    const src = getHostConfig("source");
    const dst = getHostConfig("target");
    if (!src.host || !dst.host) {
      list.innerHTML = `<div class="empty-hint">Enter both the Source and Target host first.</div>`;
      return;
    }
    list.innerHTML = `<div class="empty-hint">Checking mounts on both servers...</div>`;
    try {
      const resp = await api("/api/mounts/plan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: src, target: dst }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || `HTTP ${resp.status}`);
      renderMounts(data);
    } catch (err) {
      list.innerHTML = `<div class="empty-hint">Error: ${esc(err.message)}</div>`;
    }
  });

  $("#btn-add-mapping").addEventListener("click", () => {
    state.mappings.push({ source_prefix: "", target_prefix: "", migrate_media_files: false });
    renderMappings();
  });

  function resetComposeConfirm() {
    $("#opt-docker-confirm").value = "";
    $("#docker-confirm-note").textContent = "Not confirmed yet: run a dry run, check the compose file, then confirm it.";
  }
  $("#opt-docker-create").addEventListener("change", (e) => {
    $("#docker-create-fields").classList.toggle("hidden", !e.target.checked);
    resetComposeConfirm();
  });
  ["#opt-docker-dir", "#opt-docker-name", "#opt-docker-install"].forEach((sel) =>
    $(sel).addEventListener("change", resetComposeConfirm));

  $("#btn-dry-run").addEventListener("click", () => startMigration(true));
  $("#btn-start-migration").addEventListener("click", () => startMigration(false));

  $("#btn-cancel-migration").addEventListener("click", async () => {
    if (!state.activeJobId) return;
    await api(`/api/jobs/${state.activeJobId}/cancel`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  });

  $("#btn-clear-logs").addEventListener("click", () => {
    const box = $("#log-box");
    box.scrollTop = box.scrollHeight;
  });

  loadSshPresets();
})();
