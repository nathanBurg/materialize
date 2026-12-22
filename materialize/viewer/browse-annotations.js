import * as THREE from "three";

async function annotationRequest(path, options) {
  const response = await fetch("/api/annotations" + path, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Annotation request failed (" + response.status + ")");
  return payload;
}

const labels = {
  open: "open", fix_requested: "fix requested", comment: "comment",
  fix_linked: "fix linked", resolved: "resolved", reopened: "reopened",
};

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function relativeTime(created) {
  const elapsed = (Date.parse(created) - Date.now()) / 1000;
  const format = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  for (const [unit, seconds] of [["day", 86400], ["hour", 3600], ["minute", 60]]) {
    if (Math.abs(elapsed) >= seconds) return format.format(Math.round(elapsed / seconds), unit);
  }
  return format.format(Math.round(elapsed), "second");
}

function bubble(event) {
  const item = element("li", null, "annotation-event");
  const time = element("time", relativeTime(event.created));
  time.dateTime = event.created;
  time.title = new Date(event.created).toLocaleString();
  item.append(element("strong", event.actor), " · ", time, " ",
    element("span", Object.hasOwn(labels, event.type) ? labels[event.type] : event.type, "annotation-chip"));
  if (typeof event.note === "string" && event.note) item.append(element("p", event.note));
  for (const link of Array.isArray(event.links) ? event.links : []) {
    if (!link || typeof link !== "object") continue;
    try {
      const url = typeof link.key === "string"
        ? new URL("/browse#" + new URLSearchParams({ key: link.key }), location.origin)
        : new URL(link.url);
      if (!["http:", "https:"].includes(url.protocol)) continue;
      const anchor = element("a", link.label || link.key || link.url);
      anchor.href = url.href;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      item.append(anchor);
    } catch {
      // A stored link may use a format this viewer does not support.
    }
  }
  return item;
}

export function attachAnnotations({ display, kind, key, commit, parts, selected, signal, tool, list, status, raycast }) {
  const { stage, canvas, camera, controls, scene, render } = display;
  const scope = "?" + new URLSearchParams({ scope_kind: kind, scope: key });
  const heading = element("h2", "Annotations ");
  const totalBadge = element("span", null, "annotation-badge");
  totalBadge.hidden = true;
  heading.append(totalBadge);
  const events = new Map();
  const rows = new Map();
  const retries = new Map();
  const seen = new Map();
  let actor;
  let timer;
  let polling = false;
  let latest;
  let loadedEvents = false;
  const notes = document.createElement("ol");
  const detail = document.createElement("p");
  const listStatus = document.createElement("p");
  listStatus.setAttribute("role", "status");
  list.replaceChildren(heading, notes, detail, listStatus);
  tool.disabled = true;
  tool.setAttribute("aria-pressed", "false");
  status.textContent = "";
  const overlay = document.createElement("canvas");
  overlay.className = "stroke";
  overlay.setAttribute("aria-hidden", "true");
  stage.append(overlay);
  const ctx = overlay.getContext("2d");
  const markers = [];
  let records = [];
  let enabled = false;
  let pointer = null;
  let samples = [];
  let card;
  let saving = false;

  function restoreControls() {
    controls.enabled = true;
    const active = pointer;
    pointer = null;
    if (active != null && canvas.hasPointerCapture(active)) canvas.releasePointerCapture(active);
  }

  function discard() {
    restoreControls();
    samples = [];
    card?.remove();
    card = null;
    render();
  }

  function paint(points) {
    if (!points.length) return;
    const { width, height } = overlay;
    ctx.beginPath();
    for (const [x, y] of points) ctx.lineTo(x * width, y * height);
    ctx.closePath();
    ctx.strokeStyle = "#ffc76b";
    ctx.lineWidth = 2;
    ctx.stroke();
    if (points.length === 1) {
      ctx.beginPath();
      ctx.arc(points[0][0] * width, points[0][1] * height, 4, 0, Math.PI * 2);
      ctx.stroke();
    }
  }

  function update() {
    const w = Math.max(1, stage.clientWidth);
    const h = Math.max(1, stage.clientHeight);
    if (overlay.width !== w) overlay.width = w;
    if (overlay.height !== h) overlay.height = h;
    ctx.clearRect(0, 0, w, h);
    paint(samples);
    for (const { node, record, loop } of markers) {
      if (loop) {
        const { part_id, instance } = record.target;
        const part = parts.find((entry) => (entry.part_id || entry.name) === part_id && (instance == null || entry.instance === instance));
        const visible = Boolean(part?.model?.visible);
        const point = new THREE.Vector3().fromArray(record.view.surface_loop[0]).project(camera);
        node.hidden = !visible || Math.abs(point.x) > 1 || Math.abs(point.y) > 1 || Math.abs(point.z) > 1;
        node.style.left = (point.x + 1) * 50 + "%";
        node.style.top = (1 - point.y) * 50 + "%";
      } else {
        const [x, y] = record.view.stroke[0];
        node.style.left = x * 100 + "%";
        node.style.top = y * 100 + "%";
      }
    }
  }
  display.callbacks.add(update);

  function readNote(record) {
    discard();
    const row = rows.get(record.id);
    if (row) row.thread.open = true;
    markSeen(record.id);
    refreshThreads();
    const saved = record.view.camera;
    camera.position.fromArray(saved.position);
    camera.up.fromArray(saved.up);
    camera.fov = saved.fov;
    camera.updateProjectionMatrix();
    controls.target.fromArray(saved.target);
    controls.update();
    detail.textContent = record.note + " · " + new Date(record.created).toLocaleString()
      + (record.stale ? " · " + record.message : "");
    render();
  }

  function showRecords() {
    for (const { node, loop } of markers.splice(0)) {
      node.remove();
      if (loop) {
        scene.remove(loop);
        loop.geometry.dispose();
        loop.material.dispose();
      }
    }
    records.forEach((record, index) => {
      if (!rows.has(record.id)) rows.set(record.id, makeRow(record));
      notes.append(rows.get(record.id).item);
      let loop;
      if (!record.stale && record.view.surface_loop.length >= 3) {
        const points = record.view.surface_loop.map((point) => new THREE.Vector3().fromArray(point));
        loop = new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(points),
          new THREE.LineBasicMaterial({ color: 0xffc76b, depthTest: false }));
        loop.renderOrder = 1;
        scene.add(loop);
      }
      const node = document.createElement("button");
      node.className = "annotation-marker";
      node.textContent = index + 1;
      node.setAttribute("aria-label", "Annotation " + (index + 1));
      node.onclick = () => readNote(record);
      stage.append(node);
      markers.push({ node, record, loop });
    });
    refreshThreads();
  }

  function threadEvents(id) {
    return [...events.values()].filter((event) => event.annotation_id === id)
      .sort((a, b) => a.created.localeCompare(b.created) || a.id.localeCompare(b.id));
  }

  function markSeen(id) {
    const created = threadEvents(id).at(-1)?.created;
    if (!created || created <= (seen.get(id) || "")) return;
    seen.set(id, created);
    try {
      localStorage.setItem("materialize.annotation.seen." + id, created);
    } catch {
      // Keep the marker in memory when browser storage is unavailable.
    }
  }

  function makeRow(record) {
    const item = element("li");
    const summary = element("summary");
    const chip = element("span", null, "annotation-chip");
    const badge = element("span", null, "annotation-badge");
    const preview = record.note.length > 60 ? record.note.slice(0, 60) + "…" : record.note;
    summary.append(preview, " ", chip, " ", badge);
    const thread = document.createElement("details");
    const bubbles = element("ol", null, "annotation-thread");
    const input = element("textarea");
    input.maxLength = 4000;
    input.setAttribute("aria-label", "Thread reply");
    const error = element("p");
    error.setAttribute("role", "alert");
    const buttons = element("div");
    const controls = [];
    function action(label, run) {
      const button = element("button", label);
      controls.push(button);
      button.onclick = async () => {
        controls.forEach((node) => { node.disabled = true; });
        error.textContent = "";
        try {
          await run();
        } catch (failure) {
          if (!signal.aborted) error.textContent = failure.message;
        } finally {
          controls.forEach((node) => { node.disabled = false; });
        }
      };
      buttons.append(button);
      return button;
    }
    action("View loop", () => readNote(record));
    async function submit(type, note) {
      await postEvent(record, type, note);
      input.value = "";
    }
    action("Send", () => input.value.trim() && submit("comment", input.value));
    const fix = action("Fix this", async () => {
      const retry = retries.get(record.id);
      await submit("fix_requested", retry?.note ?? input.value);
      retries.delete(record.id);
      refreshThreads();
    });
    const resolve = action("Resolve", () => submit(resolve.textContent === "Reopen" ? "reopened" : "resolved",
      input.value));
    thread.ontoggle = () => {
      if (thread.open) {
        markSeen(record.id);
        refreshThreads();
      }
    };
    thread.append(summary, element("p", record.note + (record.stale ? " · " + record.message : "")),
      bubbles, input, buttons);
    item.append(thread, fix, error);
    return { item, thread, chip, badge, bubbles, fix, resolve, error };
  }

  function refreshThreads() {
    let total = 0;
    for (const { record, node, loop } of markers) {
      const row = rows.get(record.id);
      const thread = threadEvents(record.id);
      let state = loadedEvents ? "open" : record.status || "open";
      for (const event of thread) {
        if (["fix_requested", "fix_linked", "resolved"].includes(event.type)) state = event.type;
        if (event.type === "reopened") state = "open";
      }
      const resolved = state === "resolved";
      if (resolved && !row.item.classList.contains("annotation-resolved")) row.thread.open = false;
      row.item.classList.toggle("annotation-resolved", resolved);
      node.classList.toggle("annotation-resolved", resolved);
      if (loop) {
        loop.material.transparent = resolved;
        loop.material.opacity = resolved ? .28 : 1;
      }
      row.chip.textContent = labels[state];
      if (!seen.has(record.id)) {
        let saved = "";
        try {
          saved = localStorage.getItem("materialize.annotation.seen." + record.id) || "";
        } catch {
          // Browser storage can be disabled.
        }
        seen.set(record.id, saved);
      }
      if (row.thread.open && !document.hidden) markSeen(record.id);
      const unread = actor == null ? 0 : thread.filter((event) => event.actor !== actor
        && event.created > seen.get(record.id)).length;
      row.badge.hidden = !unread;
      row.badge.textContent = unread;
      total += unread;
      const eventIds = thread.map((event) => event.id).join(" ");
      if (row.eventIds !== eventIds) {
        row.bubbles.replaceChildren(...thread.map(bubble));
        row.eventIds = eventIds;
      }
      row.resolve.textContent = resolved ? "Reopen" : "Resolve";
      row.resolve.classList.toggle("annotation-primary", state === "fix_linked");
      const retry = retries.get(record.id);
      row.fix.hidden = !retry && (state === "fix_requested" || resolved);
      row.fix.textContent = retry ? "Retry Fix this" : "Fix this";
    }
    totalBadge.hidden = !total;
    totalBadge.textContent = total;
    render();
  }

  function mergeEvents(incoming) {
    for (const event of incoming) {
      events.set(event.id, event);
      if (!latest || event.created > latest) latest = event.created;
    }
    if (events.size > 500) {
      const oldest = [...events.values()].sort((a, b) => a.created.localeCompare(b.created) || a.id.localeCompare(b.id));
      for (const event of oldest.slice(0, events.size - 500)) events.delete(event.id);
    }
    loadedEvents = true;
    refreshThreads();
  }

  async function postEvent(record, type, note) {
    const event = await annotationRequest("/events", { method: "POST", signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ annotation_id: record.id, scope_kind: kind, scope: key, type, ...(note ? { note } : {}) }),
    });
    // Only a poll advances the cursor, since a write can overtake an unread event.
    events.set(event.id, event);
    refreshThreads();
  }

  async function poll() {
    if (document.hidden || signal.aborted || polling) return;
    polling = true;
    let delay = 5000;
    try {
      const since = latest ? "&" + new URLSearchParams({ since: latest }) : "";
      const result = await annotationRequest("/events" + scope + since, { signal });
      if (signal.aborted) return;
      actor = result.actor;
      mergeEvents(result.events);
      listStatus.textContent = "";
    } catch (error) {
      if (!signal.aborted) listStatus.textContent = error.message;
      delay = 30000;
    } finally {
      polling = false;
      if (!document.hidden && !signal.aborted) timer = setTimeout(poll, delay);
    }
  }

  const resumePolling = () => {
    clearTimeout(timer);
    if (!document.hidden) poll();
  };
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  document.addEventListener("visibilitychange", resumePolling, { signal });

  // Update loop visibility before rendering when visibility controls change.
  display.beforeRender = () => {
    for (const { record, loop } of markers) {
      if (!loop) continue;
      const { part_id, instance } = record.target;
      loop.visible = parts.some((part) => (part.part_id || part.name) === part_id
        && (instance == null || part.instance === instance) && part.model?.visible);
    }
  };

  function normalized(event) {
    const rect = canvas.getBoundingClientRect();
    const clamp = (value) => Math.max(0, Math.min(1, value));
    return [clamp((event.clientX - rect.left) / rect.width), clamp((event.clientY - rect.top) / rect.height)];
  }

  function append(event) {
    const point = normalized(event);
    const last = samples.at(-1);
    if (!last || Math.hypot(last[0] - point[0], last[1] - point[1]) > .001) samples.push(point);
    if (samples.length > 1600) samples = samples.filter((_, index) => index % 2 === 0);
    render();
  }

  function edit(stroke) {
    const intersections = stroke.map(([x, y]) => raycast(display, x, y));
    const part = intersections.find(Boolean)?.part || selected() || parts.find((entry) => entry.model?.visible);
    if (!part?.fingerprint || part.fingerprint.etag == null) {
      status.textContent = "Select a loaded part to annotate it.";
      discard();
      return;
    }
    const hits = intersections.map((hit) => hit ? {
      p: hit.point.toArray(), part_id: hit.part.part_id || hit.part.name, instance: hit.part.instance,
    } : null);
    const record = {
      version: 1,
      target: { scope_kind: kind, scope: key, part_key: part.part_key, part_id: part.part_id || part.name,
        instance: part.instance, object: part.fingerprint, commit },
      view: {
        camera: { position: camera.position.toArray(), target: controls.target.toArray(), up: camera.up.toArray(),
          fov: camera.fov, aspect: camera.aspect },
        canvas: { w: overlay.width, h: overlay.height }, stroke, hits,
        surface_loop: hits.filter(Boolean).map((hit) => hit.p),
      },
    };
    card = document.createElement("form");
    card.className = "annotation-card";
    const [x, y] = stroke.at(-1);
    card.style.left = Math.min(50, x * 100) + "%";
    card.style.top = Math.min(66, y * 100) + "%";
    const note = document.createElement("textarea");
    note.setAttribute("aria-label", "Annotation note");
    note.maxLength = 4000;
    note.required = true;
    const save = document.createElement("button");
    save.textContent = "Save";
    const fix = element("button", "Fix this");
    const close = document.createElement("button");
    close.type = "button";
    close.textContent = "×";
    close.setAttribute("aria-label", "Cancel annotation");
    close.onclick = discard;
    const error = document.createElement("div");
    error.setAttribute("role", "alert");
    card.append(note, save, fix, close, error);
    card.onsubmit = async (event) => {
      event.preventDefault();
      if (saving) return;
      saving = true;
      const requestFix = event.submitter === fix;
      save.disabled = fix.disabled = close.disabled = true;
      error.textContent = "";
      try {
        const saved = await annotationRequest("", { method: "POST", signal,
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...record, note: note.value }) });
        if (signal.aborted) return;
        records = [saved, ...records.filter((entry) => entry.id !== saved.id)];
        status.textContent = "";
        showRecords();
        readNote(saved);
        if (requestFix) {
          try {
            await postEvent(saved, "fix_requested", saved.note);
          } catch (failure) {
            if (signal.aborted) return;
            retries.set(saved.id, { note: saved.note });
            rows.get(saved.id).error.textContent = "Annotation saved. " + failure.message;
            refreshThreads();
          }
        }
      } catch (failure) {
        if (!signal.aborted) {
          error.textContent = failure.message;
          if (failure.message.startsWith("The R2 token is read only.")) status.textContent = failure.message;
        }
      } finally {
        saving = false;
        save.disabled = fix.disabled = close.disabled = false;
      }
    };
    stage.append(card);
    note.focus();
  }

  tool.onclick = () => {
    if (saving) return;
    enabled = !enabled;
    tool.setAttribute("aria-pressed", enabled);
    canvas.style.cursor = enabled ? "crosshair" : "";
    if (!enabled) discard();
  };
  const eventOptions = { signal: display.signal };
  canvas.addEventListener("pointerdown", (event) => {
    if (!enabled || event.button !== 0 || pointer !== null || card) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    pointer = event.pointerId;
    controls.enabled = false;
    canvas.setPointerCapture(pointer);
    append(event);
  }, { ...eventOptions, capture: true });
  canvas.addEventListener("pointermove", (event) => {
    if (event.pointerId === pointer) append(event);
  }, eventOptions);
  canvas.addEventListener("pointerup", (event) => {
    if (event.pointerId !== pointer) return;
    append(event);
    restoreControls();
    const count = Math.min(400, samples.length);
    samples = Array.from({ length: count }, (_, index) =>
      samples[count === 1 ? 0 : Math.round(index * (samples.length - 1) / (count - 1))]);
    edit(samples);
  }, eventOptions);
  for (const name of ["pointercancel", "lostpointercapture"]) canvas.addEventListener(name, (event) => {
    if (event.pointerId === pointer) discard();
  }, eventOptions);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && (samples.length || card) && !saving) discard();
  }, eventOptions);
  annotationRequest("/status", { signal }).then((result) => {
    if (signal.aborted) return;
    actor = result.actor;
    tool.disabled = !result.enabled;
    if (!result.enabled) status.textContent = "Annotations require a configured store.";
    else if (result.writable === false) status.textContent = "The annotation store rejected a write.";
    if (result.enabled) poll();
  }).catch((error) => { if (!signal.aborted) status.textContent = error.message; });
  annotationRequest(scope, { signal }).then((result) => {
    if (signal.aborted) return;
    const combined = new Map([...result.annotations, ...records].map((record) => [record.id, record]));
    records = [...combined.values()].sort((a, b) => b.created.localeCompare(a.created));
    showRecords();
  }).catch((error) => { if (!signal.aborted) listStatus.textContent = error.message; });
}
