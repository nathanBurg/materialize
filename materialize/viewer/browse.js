import * as THREE from "three";
import { cameraRig } from "./camera.js";
import { parseGlb } from "./glb.js";
import { attachAnnotations } from "./browse-annotations.js";

const byId = (id) => document.getElementById(id);
const tabs = [...byId("tabs").querySelectorAll("button")];
const cadKinds = new Set(["glb", "stl", "step", "3mf"]);
const sliceKinds = new Set(["gcode", "gcode.3mf"]);
let folder = "";
let cursor = null;
let listing;
let selection;
let previewRequest;
let display;

function endpoint(action, params) {
  return "/api/store/" + action + "?" + new URLSearchParams(params);
}

async function request(action, params, signal) {
  const response = await fetch(endpoint(action, params), { signal });
  if (!response.ok) {
    const payload = await response.json();
    const error = new Error(payload.error || "Request failed (" + response.status + ")");
    error.status = response.status;
    throw error;
  }
  return response;
}

async function readJson(action, params, signal) {
  return (await request(action, params, signal)).json();
}

function showNavigationError(message, home = false) {
  byId("status").textContent = message;
  byId("list-status").textContent = message;
  const box = byId("navigation-error");
  box.replaceChildren(message);
  if (home) {
    const link = document.createElement("a");
    link.href = "/browse";
    link.textContent = "Home";
    box.append(" ", link);
  }
  box.hidden = false;
}

function clearNavigationError() {
  byId("navigation-error").hidden = true;
}

function button(text, callback) {
  const node = document.createElement("button");
  node.textContent = text;
  node.addEventListener("click", callback);
  return node;
}

let showRepo = false;
const layoutLabels = { L1: "flat snapshot", L2: "repo snapshot", L3: "published" };

function openObject(key) {
  hashFor("key", key);
  navigate();
}

function repoToggle(count, open, expanded = false) {
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = count + (expanded ? " repo files" : " repo files (hidden)");
  details.open = expanded;
  const toggle = document.createElement("button");
  toggle.textContent = expanded ? "Hide repo files" : "Show repo files";
  toggle.onclick = open;
  details.append(summary, toggle);
  return details;
}


function hashFor(mode, key, commit, root) {
  const params = new URLSearchParams({ [mode]: key });
  if (mode === "part" && commit) params.set("commit", commit);
  if (mode === "part" && commit && root && commit.length < 40) params.set("root", root);
  const hash = params.toString();
  if (location.hash.slice(1) !== hash) history.pushState(null, "", "#" + hash);
}

function commitOf(key) {
  const segments = key.split("/");
  if (["parts", "snapshots"].includes(segments[0])) return segments[1] || null;
  return segments.find((segment) => /^[0-9a-f]{7,40}$/i.test(segment)) || null;
}

function openFolder(prefix) {
  clearNavigationError();
  showRepo = false;
  hashFor("folder", prefix);
  browse(prefix);
}

function openAssembly(prefix) {
  clearNavigationError();
  hashFor("assembly", prefix);
  browse(prefix, false, "assembly");
}

async function showHome() {
  previewRequest?.abort();
  display?.dispose();
  display = null;
  selection = null;
  byId("tabs").hidden = true;
  byId("panel").hidden = true;
  byId("selected").textContent = "";
  byId("revision-picker").hidden = true;
  byId("actions").replaceChildren();
  byId("raw-object").hidden = true;
  const target = byId("home");
  target.hidden = false;
  target.textContent = "Loading revisions…";
  try {
    const homeData = await readJson("home", {});
    if (target.hidden || selection) return;
    target.replaceChildren();
    if (!homeData.groups.length) target.textContent = "No revisions found.";
    if (homeData.stale) {
      const stale = document.createElement("p");
      stale.textContent = "The store could not be listed just now. This is the last good index and may be out of date.";
      target.append(stale);
    }
    if (homeData.truncated?.length) {
      const warning = document.createElement("p");
      warning.textContent = "The index was cut short for: " + homeData.truncated.join(", ") + ". Some revisions may be missing.";
      target.append(warning);
    }
    for (const group of homeData.groups) {
      const heading = document.createElement("h2");
      heading.textContent = group.label || "Bucket";
      target.append(heading);
      for (const row of group.entries) {
        const entry = document.createElement("article");
        const title = document.createElement("strong");
        title.textContent = (row.name ? row.name + " · " : "") + row.commit + " · " + row.part_count + (row.part_count === 1 ? " part" : " parts");
        const time = document.createElement("time");
        if (row.kind === "repo snapshot") title.textContent += " · repo snapshot";
        time.dateTime = new Date(row.newest_modified * 1000).toISOString();
        time.textContent = new Date(time.dateTime).toLocaleString();
        entry.append(title, time, button("View assembly", () => openAssembly(row.prefix)),
          button("Open folder", () => openFolder(row.prefix)));
        if (row.subject || row.branch) {
          const about = document.createElement("div");
          about.className = "about";
          about.textContent = [row.subject, row.branch].filter(Boolean).join(" · ");
          entry.append(about);
        }
        const chips = document.createElement("div");
        for (const name of row.parts) chips.append(button(name, () => openFolder(row.part_keys[name])));
        entry.append(chips);
        if (row.repo_file_count) entry.append(repoToggle(row.repo_file_count, async () => {
          const details = entry.querySelector("details");
          try {
            const expanded = await readJson("home", { show_repo: "1" });
            const files = expanded.groups.flatMap((group) => group.entries)
              .find((candidate) => candidate.prefix === row.prefix)?.repo_files || [];
            const list = document.createElement("ul");
            for (const file of files) {
              const item = document.createElement("li");
              item.append(button(file.key.slice(row.prefix.length + 1), () => openObject(file.key)));
              list.append(item);
            }
            const show = details.querySelector("button");
            if (show.textContent !== "Show repo files") return;
            details.append(list);
            show.textContent = "Hide repo files";
            details.querySelector("summary").textContent = row.repo_file_count + " repo files";
            show.onclick = () => {
              list.hidden = !list.hidden;
              show.textContent = list.hidden ? "Show repo files" : "Hide repo files";
              details.querySelector("summary").textContent = row.repo_file_count
                + (list.hidden ? " repo files (hidden)" : " repo files");
              return false;
            };
          } catch (error) {
            details.append(error.message);
          }
        }));
        target.append(entry);
      }
    }
  } catch (error) {
    if (!target.hidden) showNavigationError(error.message);
  }
}

async function browse(prefix, append = false, mode = "folder", objectKey = null) {
  listing?.abort();
  listing = new AbortController();
  const { signal } = listing;
  const more = byId("more");
  more.hidden = true;
  byId("list-status").textContent = "Loading…";
  if (!append) {
    folder = prefix.replace(/\/$/, "");
    cursor = null;
    byId("entries").replaceChildren();
    const crumbs = byId("crumbs");
    crumbs.replaceChildren(button("Home", goHome), button("Bucket", () => openFolder("")));
    let path = "";
    for (const name of folder.split("/").filter(Boolean)) {
      path += (path ? "/" : "") + name;
      const target = path;
      crumbs.append(button(name, () => openFolder(target)));
    }
    if (mode !== "home") {
      previewRequest?.abort();
      display?.dispose();
      display = null;
      selection = null;
      byId("home").hidden = true;
      byId("selected").textContent = folder || "Bucket";
      byId("revision-picker").hidden = true;
      byId("actions").replaceChildren();
      byId("raw-object").hidden = true;
      byId("tabs").hidden = true;
      byId("panel").hidden = true;
    }
  }
  try {
    const page = await readJson("list", { prefix: folder, cursor: cursor ?? "", show_repo: showRepo ? "1" : "0" }, signal);
    if (signal.aborted) return;
    for (const row of [...page.dirs, ...page.files]) {
      const item = document.createElement("li");
      const entry = button(row.name + (row.kind === "dir" ? "/" : ""), () => {
        if (row.kind === "dir") openFolder(row.key.replace(/\/$/, ""));
        else {
          hashFor("key", row.key);
          selectObject(row, signal);
        }
      });
      entry.className = "entry";
      entry.dataset.key = row.key;
      if (row.key === selection?.key) entry.setAttribute("aria-current", "true");
      item.append(entry);
      byId("entries").append(item);
    }
    const entries = byId("entries");
    if (page.repo_file_count && !entries.querySelector("details")) {
      const item = document.createElement("li");
      item.append(repoToggle(page.repo_file_count, () => {
        showRepo = !showRepo;
        browse(folder, false, mode, objectKey);
      }, showRepo));
      entries.append(item);
    }
    if (page.blobs_hidden) {
      const item = document.createElement("li");
      item.append("blobs/ (content copies) hidden ", button("Show blobs", () => {
        showRepo = true;
        browse(folder, false, mode, objectKey);
      }));
      entries.append(item);
    }
    cursor = page.next_cursor;
    more.hidden = !cursor;
    byId("list-status").textContent = !cursor && !byId("entries").children.length ? "Empty folder" : "";
    if (append || mode === "home") return;
    const revision = commitOf(folder);
    const commitFolder = revision && folder.endsWith("/" + revision);
    const models = ["model.glb", "model.stl", "model.3mf", "model.step"];
    const model = models.map((name) => page.files.find((row) => row.name === name)).find(Boolean);
    const code = page.files.find((row) => sliceKinds.has(row.kind));
    const assemblyFolder = commitFolder || (!model && page.dirs.length && page.files.some((row) => row.name === "view.json"));
    if (assemblyFolder || mode === "assembly") {
      byId("actions").append(button("View assembly", () => openAssembly(folder)));
    } else if (model && folder.includes("/")) {
      const parent = folder.startsWith("cad/v0/assembly/") ? folder.split("/").slice(0, 4).join("/")
        : folder.slice(0, folder.lastIndexOf("/"));
      byId("actions").append(button("View assembly", () => openAssembly(parent)));
    }
    if (objectKey) {
      const row = page.files.find((item) => item.key === objectKey) || await readJson("head", { key: objectKey }, signal);
      if (!signal.aborted) await selectObject(row, signal);
    } else if (mode === "assembly") {
      select({ key: folder, kind: "assembly", assembly: true }, null, "Assembly");
    } else if (code) {
      await selectObject(code, signal);
    } else if (model) {
      await selectObject({ kind: "dir", key: folder, fallback: model }, signal);
    } else if (assemblyFolder) {
      select({ key: folder, kind: "assembly", assembly: true }, null, "Slice");
    } else if (folder) {
      await selectObject({ key: folder, kind: "dir" }, signal);
    }
  } catch (error) {
    if (!signal.aborted) showNavigationError(error.message);
  }
}

let selectionRequest;

async function selectObject(row, listingSignal) {
  clearNavigationError();
  selectionRequest?.abort();
  selectionRequest = new AbortController();
  const { signal } = selectionRequest;
  if (listingSignal.aborted) return;
  listingSignal.addEventListener("abort", () => {
    if (selectionRequest.signal === signal) selectionRequest.abort();
  }, { once: true, signal });
  previewRequest?.abort();
  try {
    const resolved = await readJson("resolve", { key: row.key }, signal);
    if (signal.aborted) return;
    if (!resolved) {
      if (row.fallback || row.kind !== "dir") select(row.fallback ?? row);
      return;
    }
    const data = resolved.part
      ? await readJson("part", { name: resolved.part, commit: resolved.commit, root: resolved.root }, signal)
      : { part: null, revision: resolved.revision, revisions: [resolved.revision],
          metadata: { traceability: { git_sha: resolved.commit }, sidecars: {} } };
    if (!signal.aborted) select({ ...row, data, resolved, default_tab: resolved.default_tab,
      directSlice: sliceKinds.has(row.kind) ? row.key : null });
  } catch (error) {
    if (!signal.aborted) showNavigationError(error.message);
  }
}

function revisionLabel(revision) {
  const day = new Date(revision.newest_modified * 1000).toLocaleDateString();
  const layouts = [...new Set((revision.locations ?? [revision]).map(({ layout }) => layoutLabels[layout]))];
  return revision.commit + " · " + layouts.join(", ") + " · " + day;
}

function configureRevision(row) {
  const picker = byId("revision-picker");
  picker.hidden = !row.data;
  if (!row.data) return;
  picker.replaceChildren();
  const { part, revision, revisions } = row.data;
  byId("selected").textContent = (part ?? "Plate " + row.resolved.plate) + " at " + revision.commit
    + " from " + layoutLabels[revision.layout];
  for (const rev of revisions) {
    const option = document.createElement("option");
    option.value = rev.commit;
    option.dataset.root = (rev.locations ?? [rev])[0].root ?? "";
    option.textContent = revisionLabel(rev);
    picker.append(option);
  }
  picker.value = revision.commit;
  picker.onchange = async () => {
    const commit = picker.value;
    const root = picker.selectedOptions[0].dataset.root ?? "";
    try {
      const data = await readJson("part", { name: part, commit, root });
      if (selection !== row || picker.value !== commit) return;
      const tab = tabs.find((node) => node.getAttribute("aria-selected") === "true")?.dataset.tab;
      select({ ...row, name: null, data, directSlice: null }, null, tab);
      if (part) hashFor("part", part, commit, root);
    } catch (error) {
      if (selection === row) showNavigationError(error.message);
    }
  };
}

function cameraKey() {
  const data = selection?.data;
  return data?.part ? JSON.stringify([data.part, data.revision.id]) : null;
}

function select(row, entry, tab) {
  selection = row;
  const raw = byId("raw-object");
  raw.hidden = !row.name || row.kind === "dir";
  if (!raw.hidden) raw.href = endpoint("get", { key: row.key });
  byId("home").hidden = true;
  byId("entries").querySelector("[aria-current]")?.removeAttribute("aria-current");
  (entry || [...byId("entries").querySelectorAll(".entry")].find((node) => node.dataset.key === row.key))
    ?.setAttribute("aria-current", "true");
  byId("selected").textContent = row.key;
  configureRevision(row);
  byId("tabs").hidden = false;
  byId("panel").hidden = false;
  byId("assembly-tab").hidden = !row.assembly;
  byId("cad-tab").hidden = row.kind === "assembly";
  byId("meta-tab").hidden = row.kind === "assembly";
  const defaults = { cad: "CAD", slice: "Slice", metadata: "Metadata" };
  openTab(tab || defaults[row.default_tab] || "Metadata");
}

async function loadMesh(key, signal, onFingerprint) {
  const response = await request("mesh", { key }, signal);
  const bytes = await response.arrayBuffer();
  if (signal.aborted) return null;
  const glb = response.headers.get("Content-Type") === "model/gltf-binary";
  const model = glb ? parseGlb(bytes) : parseStl(bytes);
  if (glb) model.rotation.x = Math.PI / 2;
  if (onFingerprint) {
    onFingerprint({ key, size: Number(response.headers.get("X-Object-Size")), etag: response.headers.get("X-Object-ETag") });
  }
  return model;
}

async function openTab(tab) {
  clearNavigationError();
  previewRequest?.abort();
  previewRequest = new AbortController();
  const { signal } = previewRequest;
  const { key, kind, data, directSlice } = selection;
  for (const node of tabs) {
    const active = node.dataset.tab === tab;
    node.setAttribute("aria-selected", active);
    node.tabIndex = active ? 0 : -1;
    if (active) byId("panel").setAttribute("aria-labelledby", node.id);
  }
  display?.dispose();
  display = null;
  for (const id of ["stage", "slice", "slice-picker", "metadata", "plate", "scene-side", "scene-tools"]) byId(id).hidden = true;
  byId("plate").removeAttribute("src");
  const status = byId("status");
  status.textContent = "Loading…";
  status.removeAttribute("title");
  try {
    if (tab === "CAD" && data && !data.part) {
      const names = data.revision.slices[0].parts ?? [];
      status.textContent = names.length ? "Plate parts" : "Plate has no single model";
      const target = byId("metadata");
      target.replaceChildren();
      target.hidden = !names.length;
      for (const name of names) target.append(button(name, () => {
        hashFor("part", name, data.revision.commit);
        navigate();
      }));
      return;
    }
    if (tab === "CAD" && (data || cadKinds.has(kind))) {
      const models = data?.preview_models ?? {};
      const modelKey = data ? (models.glb || models.stl || models["3mf"] || models.step) : key;
      if (!modelKey) {
        status.textContent = "No CAD preview for this revision.";
        return;
      }
      let fingerprint;
      const model = await loadMesh(modelKey, signal, (value) => { fingerprint = value; });
      if (signal.aborted) return;
      const partKey = modelKey.slice(0, modelKey.lastIndexOf("/")) || null;
      const part = { part_key: partKey, name: partKey?.split("/").at(-1) || selection.name,
        instance: null, fingerprint, model };
      show3D(model, model, cameraKey());
      configureAnnotations("object", modelKey, [part], () => part, signal);
      status.textContent = data?.model_note || "";
      return;
    } else if (tab === "Assembly") {
      const result = await readJson("assembly", { prefix: folder || key }, signal);
      if (signal.aborted) return;
      showAssembly(result, signal);
      return;
    } else if (tab === "Slice") {
      await openSlice(directSlice || key, data && !directSlice ? "part" : kind, signal, data);
      return;
    } else if (tab === "Metadata" && data) {
      showMetadata(null, data.metadata, data.disagreements, data.revision.sidecars);
    } else if (tab === "Metadata") {
      const [info, meta] = await Promise.all(["head", "meta"].map((action) => readJson(action, { key }, signal)));
      if (signal.aborted) return;
      showMetadata(info, meta);
    } else {
      status.textContent = "No " + tab.toLowerCase() + " preview for this object.";
      return;
    }
    status.textContent = "";
  } catch (error) {
    if (!signal.aborted) showNavigationError(error.message);
  }
}

async function openSlice(key, kind, signal, data) {
  const status = byId("status");
  const picker = byId("slice-picker");
  const direct = sliceKinds.has(kind);
  let loadId = 0;
  async function load(sliceKey) {
    const id = ++loadId;
    display?.dispose();
    display = null;
    byId("stage").hidden = true;
    byId("scene-tools").hidden = true;
    byId("slice").hidden = true;
    byId("plate").hidden = true;
    status.textContent = "Loading slice…";
    const result = await readJson("slice", { key: sliceKey }, signal);
    if (signal.aborted || id !== loadId) return;
    showSlice(result);
    status.textContent = "";
  }
  if (direct) {
    await load(key);
    if (signal.aborted) return;
  }
  let matches;
  try {
    matches = data ? { found: data.revision.slices.map((row) => ({ ...row, same_commit: true })),
      part: data.part, commit: data.revision.commit, searched: data.searched }
      : await readJson("slices", { key }, signal);
  } catch (error) {
    if (!direct) throw error;
    if (!signal.aborted) showNavigationError(error.message);
    return;
  }
  if (signal.aborted) return;
  if (!matches.found.length) {
    if (!direct) status.textContent = "No slice found for " + (matches.part || "this assembly") + " at "
      + (matches.commit || "this location") + ". Looked in: " + matches.searched.join(", ") + ".";
    return;
  }
  picker.replaceChildren();
  for (const row of matches.found) {
    const option = document.createElement("option");
    option.value = row.key;
    const label = row.kind === "plate" ? row.plate : row.part;
    const origin = row.source === "assembly" ? "assembly commit " : "commit ";
    option.textContent = (label ? label + " · " : "") + (row.commit ? "From " + origin + row.commit.slice(0, 7) : row.key)
      + (row.printer ? " (" + row.printer + ")" : "")
      + (!row.same_commit && matches.commit ? ". Selected snapshot is " + matches.commit.slice(0, 7) + ", different commit." : "");
    option.title = row.key;
    picker.append(option);
  }
  picker.hidden = matches.found.length < 2 && !matches.found.some((row) => row.source === "assembly");
  picker.onchange = () => load(picker.value).catch((error) => {
    if (!signal.aborted) showNavigationError(error.message);
  });
  if (direct) picker.value = key;
  else await load(matches.found[0].key);
}

function parseStl(bytes) {
  const view = new DataView(bytes);
  const count = bytes.byteLength >= 84 ? view.getUint32(80, true) : 0;
  let positions;
  if (count && 84 + count * 50 === bytes.byteLength) {
    positions = new Float32Array(count * 9);
    for (let i = 0; i < count; i++) {
      for (let j = 0; j < 9; j++) positions[i * 9 + j] = view.getFloat32(96 + i * 50 + j * 4, true);
    }
  } else {
    const text = new TextDecoder().decode(bytes);
    const vertices = text.matchAll(/\bvertex\s+(\S+)\s+(\S+)\s+(\S+)/gi);
    const coordinates = [];
    for (const [, x, y, z] of vertices) coordinates.push(Number(x), Number(y), Number(z));
    if (!coordinates.length || coordinates.length % 9) throw new Error("Invalid STL mesh");
    positions = Float32Array.from(coordinates);
  }
  if (!positions.every(Number.isFinite)) throw new Error("Invalid STL coordinates");
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.computeVertexNormals();
  const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ color: 0xe08a3c, side: THREE.DoubleSide }));
  return mesh;
}

function disposeTree(object) {
  object.traverse((node) => {
    node.geometry?.dispose();
    node.material?.dispose();
  });
}

function show3D(object, bounds = object, key = null, deferFit = false) {
  const stage = byId("stage");
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  stage.hidden = false;
  stage.replaceChildren(renderer.domElement);
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x171a20);
  const ambient = new THREE.HemisphereLight(0xffffff, 0x687285, 2);
  ambient.position.set(0, 0, 1);
  scene.add(object, ambient);
  const light = new THREE.DirectionalLight(0xffffff, 2);
  light.position.set(1, 2, 3);
  scene.add(light);
  const camera = new THREE.PerspectiveCamera(45, 1);
  const callbacks = new Set();
  const cleanup = new AbortController();
  const rig = cameraRig(camera, renderer.domElement, stage,
    () => bounds.isBox3 ? bounds : new THREE.Box3().setFromObject(bounds), object, key, cleanup.signal);
  const { controls, fit } = rig;
  let view;
  let frameId;
  let initialized = false;
  const render = () => {
    view?.beforeRender?.();
    renderer.render(scene, camera);
    for (const callback of callbacks) callback();
  };
  const frame = () => {
    if (controls.enabled) controls.update();
    render();
    frameId = requestAnimationFrame(frame);
  };
  const resize = () => {
    camera.aspect = Math.max(1, stage.clientWidth) / Math.max(1, stage.clientHeight);
    camera.updateProjectionMatrix();
    renderer.setSize(stage.clientWidth, stage.clientHeight, false);
  };
  const observer = new ResizeObserver(resize);
  observer.observe(stage);
  resize();
  const initialize = () => {
    rig.initialize();
    initialized = true;
  };
  if (!deferFit) initialize();
  view = {
    stage, canvas: renderer.domElement, scene, camera, controls, render, fit, initialize, callbacks, signal: cleanup.signal,
    dispose() {
      cleanup.abort();
      cancelAnimationFrame(frameId);
      observer.disconnect();
      rig.dispose(initialized);
      disposeTree(scene);
      renderer.dispose();
      stage.replaceChildren();
    },
  };
  byId("scene-tools").hidden = false;
  byId("fit").onclick = fit;
  byId("annotate").hidden = true;
  frameId = requestAnimationFrame(frame);
  display = view;
  return view;
}

function raycast(scene, parts, x, y) {
  const ray = new THREE.Raycaster();
  ray.setFromCamera(new THREE.Vector2(x * 2 - 1, 1 - y * 2), scene.camera);
  const targets = parts.filter((part) => part.model?.visible);
  const hit = ray.intersectObjects(targets.map((part) => part.model), true)[0];
  if (!hit) return null;
  let node = hit.object;
  while (node && !node.userData.browserPart) node = node.parent;
  return node ? { part: node.userData.browserPart, point: hit.point } : null;
}

function configureAnnotations(kind, key, parts, selected, signal) {
  const tool = byId("annotate");
  byId("scene-tools").hidden = false;
  byId("scene-side").hidden = false;
  if (kind === "object") byId("assembly-parts").replaceChildren();
  tool.hidden = false;
  for (const part of parts) if (part.model) part.model.userData.browserPart = part;
  attachAnnotations({
    display, kind, key, commit: commitOf(key), parts, selected, signal, tool,
    list: byId("annotation-list"), status: byId("annotate-status"),
    raycast: (view, x, y) => raycast(view, parts, x, y),
  });
}

function showAssembly(result, signal) {
  const root = new THREE.Group();
  const models = new THREE.Group();
  const grid = new THREE.GridHelper(200, 20, 0x727d8f, 0x384251);
  grid.rotation.x = Math.PI / 2;
  root.add(grid, models);
  const view = show3D(root, models, "assembly:" + result.prefix, true);
  const { parts, placement, prefix } = result;
  const status = byId("status");
  status.textContent = placement.banner;
  status.title = placement.convention;
  const panel = byId("assembly-parts");
  const list = document.createElement("ul");
  let selected;
  let metadataRequest;
  const visible = (part, show) => {
    part.checkbox.checked = show;
    if (part.model) part.model.visible = show;
  };
  const standIns = parts.filter((part) => part.kind === "placeholder");
  const legend = document.createElement("p");
  legend.className = "assembly-legend";
  if (standIns.length) {
    const swatch = (color) => {
      const dot = document.createElement("span");
      dot.textContent = "\u25a0 ";
      dot.style.color = color;
      return dot;
    };
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = true;
    toggle.setAttribute("aria-label", "Show purchased-part stand-ins");
    toggle.onchange = () => {
      standIns.forEach((part) => visible(part, toggle.checked));
      view.render();
    };
    legend.append(swatch("#c4813d"), (parts.length - standIns.length) + " printed (colored)  ",
      swatch("#9aa0a8"), standIns.length + " purchased-part stand-ins (grey, placeholder geometry) ", toggle);
  }
  panel.replaceChildren(legend, button("Show all", () => {
    parts.forEach((part) => visible(part, true));
    view.render();
  }), button("Hide all", () => {
    parts.forEach((part) => visible(part, false));
    view.render();
  }), list);
  async function selectPart(part) {
    selected = part;
    for (const entry of parts) {
      entry.button.setAttribute("aria-selected", entry === part);
      entry.model?.traverse((node) => node.material?.emissive?.setHex(entry === part ? 0x483012 : 0));
    }
    view.render();
    metadataRequest?.abort();
    const requestController = new AbortController();
    metadataRequest = requestController;
    const details = byId("metadata");
    details.hidden = false;
    const label = document.createElement("p");
    label.textContent = "Placement: " + part.placement.source + (part.placement.note ? " · " + part.placement.note : "");
    details.replaceChildren(label, pretty(part.meta));
    if (!part.meta_key) return;
    try {
      const [info, meta] = await Promise.all(["head", "meta"].map((action) =>
        readJson(action, { key: part.meta_key }, requestController.signal)));
      if (signal.aborted || requestController.signal.aborted) return;
      showMetadata(info, meta);
      details.prepend(label, pretty(part.meta));
    } catch (error) {
      if (!signal.aborted && !requestController.signal.aborted) showNavigationError(error.message);
    }
  }
  signal.addEventListener("abort", () => metadataRequest?.abort(), { once: true });
  for (const part of parts) {
    const item = document.createElement("li");
    part.checkbox = document.createElement("input");
    part.checkbox.type = "checkbox";
    part.checkbox.checked = true;
    part.checkbox.setAttribute("aria-label", "Show " + part.id);
    part.checkbox.onchange = () => {
      visible(part, part.checkbox.checked);
      view.render();
    };
    part.button = button(part.name + (part.instance ? ":" + part.instance : "") + (part.kind === "placeholder" ? " (stand-in)" : ""),
      () => part.part_key && openFolder(part.part_key));
    if (!part.part_key) part.button.title = "No part folder: stand-in geometry from the assembly bundle";
    part.state = document.createElement("span");
    part.state.textContent = part.mesh_reason || "Loading";
    const isolate = button("Isolate", () => {
      parts.forEach((entry) => visible(entry, entry === part));
      selectPart(part);
    });
    item.append(part.checkbox, part.button, isolate, part.state);
    if (!part.placement.matrix) item.append(" · not placed");
    list.append(item);
  }
  let start;
  view.canvas.addEventListener("pointerdown", (event) => { start = [event.clientX, event.clientY]; });
  view.canvas.addEventListener("pointerup", (event) => {
    if (!start || Math.hypot(event.clientX - start[0], event.clientY - start[1]) > 4
        || byId("annotate").getAttribute("aria-pressed") === "true") return;
    const rect = view.canvas.getBoundingClientRect();
    const hit = raycast(view, parts, (event.clientX - rect.left) / rect.width, (event.clientY - rect.top) / rect.height);
    if (hit) selectPart(hit.part);
  });
  byId("scene-side").hidden = false;
  byId("scene-tools").hidden = false;
  byId("annotate").disabled = true;
  byId("annotate").setAttribute("aria-pressed", "false");
  byId("annotate-status").textContent = "";
  byId("annotation-list").replaceChildren();
  const meshRequests = new Map();
  const placedBounds = new THREE.Box3();
  const stageModels = () => {
    const span = placedBounds.getSize(new THREE.Vector3()).length();
    const gap = Math.max(5, span * .05);
    let x = placedBounds.isEmpty() ? 0 : placedBounds.max.x + gap;
    for (const part of parts) {
      if (!part.model || part.placement.matrix) continue;
      part.model.position.set(0, 0, 0);
      const box = new THREE.Box3().setFromObject(part.model);
      if (box.isEmpty()) continue;
      part.model.position.set(x - box.min.x, -box.min.y, -box.min.z);
      x += box.max.x - box.min.x + gap;
    }
  };
  async function loadPart(part) {
    if (!part.mesh_key) return;
    let promise = meshRequests.get(part.mesh_key);
    if (!promise) {
      let fingerprint;
      promise = loadMesh(part.mesh_key, signal, (value) => { fingerprint = value; })
        .then((model) => ({ model, fingerprint }));
      meshRequests.set(part.mesh_key, promise);
    }
    try {
      const { model, fingerprint } = await promise;
      if (signal.aborted) return;
      const copy = model.clone(true);
      // Each instance can be highlighted independently.
      copy.traverse((node) => {
        if (node.material) node.material = node.material.clone();
      });
      const group = new THREE.Group();
      group.add(copy);
      group.userData.browserPart = part;
      part.model = group;
      part.fingerprint = fingerprint;
      group.visible = part.checkbox.checked;
      const matrix = part.placement.matrix;
      if (matrix) {
        group.applyMatrix4(new THREE.Matrix4().fromArray(matrix));
        placedBounds.union(new THREE.Box3().setFromObject(group));
      }
      models.add(group);
      part.state.textContent = "";
      if (part === selected) group.traverse((node) => node.material?.emissive?.setHex(0x483012));
      stageModels();
      view.render();
    } catch (error) {
      if (!signal.aborted) {
        part.state.textContent = "Failed: " + error.message;
        showNavigationError(error.message);
      }
    }
  }
  let next = 0;
  async function worker() {
    while (!signal.aborted && next < parts.length) await loadPart(parts[next++]);
  }
  Promise.all(Array.from({ length: Math.min(4, parts.length) }, worker)).then(async () => {
    for (const promise of meshRequests.values()) {
      // Clones own their materials and share the original geometry.
      const { model } = await promise.catch(() => ({}));
      model?.traverse((node) => {
        node.material?.dispose();
        if (signal.aborted) node.geometry?.dispose();
      });
    }
    if (!signal.aborted) {
      view.initialize();
      configureAnnotations("commit", prefix, parts, () => selected, signal);
    }
  }).catch((error) => {
    if (!signal.aborted) showNavigationError(error.message);
  });
}

const featureColors = {
  "outer wall": 0xff622a, "inner wall": 0xffdb46, "overhang wall": 0x547cea,
  "sparse infill": 0xa43838, "internal solid infill": 0x996bed, "top surface": 0xf73748,
  "bottom surface": 0x7590ad, bridge: 0x30d2c6, support: 0x48bd67, "support interface": 0x86df78,
  skirt: 0xd9af7b, brim: 0xd9af7b, "skirt and brim": 0xd9af7b, "gap infill": 0xbab3a9,
};

function showSlice(result) {
  const { bbox, layers, totals, truncated } = result;
  byId("slice").hidden = false;
  const stats = [layers.length + " layers", result.extrusion_count + " extrusions", result.travel_count + " travel moves"];
  if (bbox) stats.unshift("Bounds: " + bbox.min.join(", ") + " to " + bbox.max.join(", ") + " mm");
  for (const [field, label] of Object.entries({
    estimated_seconds: "s estimated", estimated_grams: "g filament", filament_mm: "mm filament", filament_cm3: "cm³ filament",
  })) if (totals[field] != null) stats.push(totals[field] + " " + label);
  if (truncated) stats.push("Extrusion lines sampled for preview");
  byId("slice-stats").textContent = stats.join(" · ");
  const plate = byId("plate");
  const legend = byId("slice-legend");
  legend.replaceChildren();
  if (result.preview_key || result.preview_png) {
    plate.src = result.preview_key ? endpoint("get", { key: result.preview_key }) : "data:image/png;base64," + result.preview_png;
    plate.hidden = false;
  }
  if (!layers.length) return;

  const model = new THREE.Group();
  const palette = new Map();
  for (const { type, count } of result.types) {
    const color = new THREE.Color(featureColors[type.toLowerCase()] ?? 0xa7aeb8);
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = true;
    const label = document.createElement("label");
    label.style.color = "#" + color.getHexString();
    label.append(toggle, type + " (" + count + ")");
    legend.append(label);
    palette.set(type, { toggle, bright: new THREE.LineBasicMaterial({ color }),
      dim: new THREE.LineBasicMaterial({ color: color.clone().multiplyScalar(.38) }) });
  }
  const paths = layers.map((layer) => layer.types.map(({ type, segments }) => {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.Float32BufferAttribute(segments, 3));
    const lines = new THREE.LineSegments(geometry, palette.get(type).bright);
    model.add(lines);
    return { lines, colors: palette.get(type) };
  }));
  const bed = result.bed || bbox;
  if (bed) {
    const [x, y] = bed.min;
    const [u, v] = bed.max;
    const points = [[x, y], [u, y], [u, v], [x, v]].map(([a, b]) => new THREE.Vector3(a, b, 0));
    model.add(new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(points),
      new THREE.LineBasicMaterial({ color: 0x738199 })));
  }
  const bounds = new THREE.Box3().setFromObject(model);
  if (bbox) bounds.union(new THREE.Box3(new THREE.Vector3(...bbox.min), new THREE.Vector3(...bbox.max)));
  const view = show3D(model, bounds, cameraKey());
  const tools = document.createElement("div");
  tools.id = "layer-controls";
  const slider = document.createElement("input");
  slider.id = "slider";
  slider.type = "range";
  slider.setAttribute("aria-label", "Layer");
  slider.min = 1;
  slider.max = layers.length;
  slider.value = layers.length;
  const label = document.createElement("output");
  label.id = "layer-label";
  label.htmlFor = slider.id;
  const change = () => {
    const index = Number(slider.value) - 1;
    for (const [layer, entries] of paths.entries()) {
      for (const { lines, colors } of entries) {
        lines.visible = layer <= index && colors.toggle.checked;
        lines.material = layer === index ? colors.bright : colors.dim;
      }
    }
    const fraction = layers.length === 1 ? 1 : index / (layers.length - 1);
    label.style.bottom = "calc(" + (fraction * 100) + "% + " + (2 - fraction * 5) + "rem)";
    label.textContent = "Layer " + (index + 1) + " / " + layers.length + ", Z " + layers[index].z.toFixed(2) + " mm";
    slider.setAttribute("aria-valuetext", label.textContent);
    view.render();
  };
  const move = (delta) => {
    slider.value = Math.max(1, Math.min(layers.length, Number(slider.value) + delta));
    change();
  };
  const plus = button("+", () => move(1));
  const minus = button("-", () => move(-1));
  plus.setAttribute("aria-label", "Next layer");
  minus.setAttribute("aria-label", "Previous layer");
  tools.append(plus, slider, minus, label);
  view.stage.append(tools);
  slider.oninput = change;
  for (const colors of palette.values()) {
    colors.toggle.onchange = change;
    view.signal.addEventListener("abort", () => {
      colors.bright.dispose();
      colors.dim.dispose();
    }, { once: true });
  }
  document.addEventListener("keydown", (event) => {
    if (!view.stage.matches(":hover, :focus-within") || event.target.closest("textarea, select, input:not(#slider)")) return;
    const steps = { ArrowUp: 1, ArrowDown: -1, PageUp: 10, PageDown: -10, Home: -layers.length, End: layers.length };
    if (!Object.hasOwn(steps, event.key)) return;
    event.preventDefault();
    move(steps[event.key]);
  }, { signal: view.signal });
  change();
}

function pretty(value) {
  const pre = document.createElement("pre");
  pre.textContent = JSON.stringify(value, null, 2);
  return pre;
}

function showMetadata(info, metadata, disagreements = [], keys = {}) {
  const target = byId("metadata");
  target.hidden = false;
  target.replaceChildren();
  if (info) {
    const { size, etag, modified, content_type, kind } = info;
    target.append(pretty({ bytes: size, etag, modified: new Date(modified * 1000).toISOString(), content_type, kind }));
  }
  for (const text of disagreements) {
    const warning = document.createElement("p");
    warning.textContent = text;
    target.append(warning);
  }
  const trace = metadata.traceability;
  const hashes = document.createElement("div");
  hashes.id = "hashes";
  const groups = [
    ["Revision", ["git_sha", "diff_sha256", "files"]],
    ["Slice", ["slice_id", "gcode_sha256", "printer", "printer_model", "profile_names", "profiles", "bed_type", "estimated_seconds", "estimated_grams"]],
    ["Tool versions", ["tools"]],
    ["Print and approval", ["approval", "print_status", "run_id", "status", "outcome"]],
  ];
  function hashButtons(value, path = []) {
    if (typeof value === "string" && /^[0-9a-f]{7,64}$/i.test(value) && /sha|hash/i.test(path.at(-1))) {
      const label = "Copy " + path.join(" / ");
      const copy = button(label, async () => {
        try {
          await navigator.clipboard.writeText(value);
          copy.textContent = "Copied";
        } catch {
          copy.textContent = "Copy unavailable";
        }
      });
      hashes.append(copy);
    } else if (value && typeof value === "object") {
      for (const [key, child] of Object.entries(value)) hashButtons(child, [...path, key]);
    }
  }
  hashButtons(trace);
  if (hashes.children.length) target.append(hashes);
  for (const [title, fields] of groups) {
    const rows = Object.fromEntries(fields.filter((field) => Object.hasOwn(trace, field)).map((field) => [field, trace[field]]));
    if (!Object.keys(rows).length) continue;
    const heading = document.createElement("h2");
    heading.textContent = title;
    target.append(heading, pretty(rows));
  }
  for (const [name, value] of Object.entries(metadata.sidecars)) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = name;
    details.append(summary, ...(keys[name] ? [pretty(keys[name])] : []), pretty(value));
    target.append(details);
  }
}

function goHome() {
  clearNavigationError();
  showRepo = false;
  if (location.hash) history.pushState(null, "", location.pathname);
  browse("", false, "home");
  showHome();
}

async function showNamedPart(name, commit, root) {
  listing?.abort();
  selectionRequest?.abort();
  selectionRequest = new AbortController();
  const { signal } = selectionRequest;
  previewRequest?.abort();
  display?.dispose();
  display = null;
  selection = null;
  for (const id of ["home", "tabs", "panel", "revision-picker", "raw-object"]) byId(id).hidden = true;
  byId("selected").textContent = "";
  byId("actions").replaceChildren();
  try {
    if (/^\[\s*"/.test(name)) {
      const legacy = JSON.parse(name);
      if (!Array.isArray(legacy) || typeof legacy[0] !== "string") throw new Error("Invalid part link");
      [name, commit = ""] = legacy;
    }
    const data = await readJson("part", { name, commit, root }, signal);
    if (!signal.aborted) select({ key: name, kind: "part", data, default_tab: "cad" });
  } catch (error) {
    if (!signal.aborted) showNavigationError(error.status === 404 ? "No part named " + name : error.message, true);
  }
}

function navigate() {
  clearNavigationError();
  selectionRequest?.abort();
  showRepo = false;
  const hash = new URLSearchParams(location.hash.slice(1));
  if (hash.has("part")) {
    showNamedPart(hash.get("part"), hash.get("commit") ?? "", hash.get("root") ?? "");
  } else if (hash.has("assembly")) browse(hash.get("assembly"), false, "assembly");
  else if (hash.has("folder")) browse(hash.get("folder"));
  else if (hash.has("key") || location.hash) {
    let key = hash.get("key");
    try {
      key ??= decodeURIComponent(location.hash.slice(1));
    } catch {
      key = location.hash.slice(1);
    }
    if (key.endsWith("/")) browse(key);
    else {
      const slash = key.lastIndexOf("/");
      browse(slash < 0 ? "" : key.slice(0, slash), false, "folder", key);
    }
  } else goHome();
}

byId("home-link").onclick = (event) => { event.preventDefault(); goHome(); };
byId("more").onclick = () => browse(folder, true);
for (const tab of tabs) {
  tab.onclick = () => openTab(tab.dataset.tab);
  tab.onkeydown = (event) => {
    const offsets = { ArrowRight: 1, ArrowLeft: -1 };
    if (!Object.hasOwn(offsets, event.key)) return;
    event.preventDefault();
    const visible = tabs.filter((node) => !node.hidden);
    const next = visible[(visible.indexOf(tab) + offsets[event.key] + visible.length) % visible.length];
    next.focus();
    openTab(next.dataset.tab);
  };
}
window.addEventListener("hashchange", navigate);
navigate();
