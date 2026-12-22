import { parseGlb } from "./glb.js";
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { TransformControls } from "three/addons/controls/TransformControls.js";

const checks = new Map();
const runtime = new Map();
const savedPose = new Map();
let items = [];
let selection = [];
let selectedKey = "";
let listSig = "";
let booted = false;

const stage = document.getElementById("stage");
const listEl = document.getElementById("list");
const titleEl = document.getElementById("title");
const shaEl = document.getElementById("sha");
const statusEl = document.getElementById("status");
const explodeEl = document.getElementById("explode");
const followEl = document.getElementById("follow");

const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.setClearColor(0x181b21);
stage.appendChild(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x181b21);
scene.add(new THREE.HemisphereLight(0xf7f1e8, 0x2c261f, 0.9));
const keyLight = new THREE.DirectionalLight(0xffffff, 1.35);
keyLight.position.set(50, 90, 40);
scene.add(keyLight);
const fill = new THREE.DirectionalLight(0xd5e2ff, 0.35);
fill.position.set(-40, 30, -20);
scene.add(fill);
scene.add(new THREE.AmbientLight(0xffffff, 0.28));

const grid = new THREE.GridHelper(240, 24, 0x3c4452, 0x2a303a);
grid.position.y = 0;
scene.add(grid);

const sceneRoot = new THREE.Group();
scene.add(sceneRoot);

const camera = new THREE.PerspectiveCamera(40, 1, 0.1, 5000);
camera.position.set(90, 70, 90);
const orbit = new OrbitControls(camera, renderer.domElement);
orbit.enableDamping = true;
orbit.target.set(0, 10, 0);

const gizmo = new TransformControls(camera, renderer.domElement);
gizmo.setMode("translate");
gizmo.size = 0.85;
scene.add(gizmo.getHelper());
let suppressClick = false;
gizmo.addEventListener("dragging-changed", (event) => {
  orbit.enabled = !event.value;
  if (event.value) suppressClick = true;
});
gizmo.addEventListener("objectChange", () => {
  const entry = runtime.get(selectedKey);
  if (entry) syncDelta(entry);
  paintOffsets();
});

const raycaster = new THREE.Raycaster();
const pointer = new THREE.Vector2();
renderer.domElement.addEventListener("pointerup", (event) => {
  if (suppressClick) {
    suppressClick = false;
    return;
  }
  const rect = renderer.domElement.getBoundingClientRect();
  pointer.x = ((event.clientX - rect.left) / rect.width) * 2 - 1;
  pointer.y = -((event.clientY - rect.top) / rect.height) * 2 + 1;
  raycaster.setFromCamera(pointer, camera);
  const meshes = [];
  for (const entry of runtime.values()) {
    if (!entry.explode.visible) continue;
    entry.model.traverse((obj) => {
      if (obj.isMesh) meshes.push(obj);
    });
  }
  const hits = raycaster.intersectObjects(meshes, false);
  if (!hits.length) return;
  const hit = hits[0].object;
  for (const entry of runtime.values()) {
    let found = false;
    entry.model.traverse((obj) => {
      if (obj === hit) found = true;
    });
    if (found) {
      selectEntry(entry);
      return;
    }
  }
});

document.getElementById("translate").addEventListener("click", () => setMode("translate"));
document.getElementById("rotate").addEventListener("click", () => setMode("rotate"));
document.getElementById("reset").addEventListener("click", resetPoses);
document.getElementById("fit").addEventListener("click", () => fitView());
document.getElementById("together").addEventListener("click", () => showChecked());
explodeEl.addEventListener("input", () => applyExplode());

function setMode(mode) {
  gizmo.setMode(mode);
  document.getElementById("translate").classList.toggle("on", mode === "translate");
  document.getElementById("rotate").classList.toggle("on", mode === "rotate");
}

async function getJson(path) {
  const response = await fetch(path, { cache: "no-store" });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || response.statusText);
  return body;
}

function resize() {
  const rect = stage.getBoundingClientRect();
  const width = Math.max(1, rect.width);
  const height = Math.max(1, rect.height);
  camera.aspect = width / height;
  camera.updateProjectionMatrix();
  renderer.setSize(width, height, false);
}
new ResizeObserver(resize).observe(stage);
resize();

function frame() {
  orbit.update();
  renderer.render(scene, camera);
  requestAnimationFrame(frame);
}
requestAnimationFrame(frame);

function entryKey(name, partId) {
  return `${name}/${partId}`;
}

function shortSha(value) {
  if (!value) return "unknown";
  return value.slice(0, 12);
}

function cssColor(color) {
  const channels = color || [0.8, 0.5, 0.2, 1];
  const rgb = channels.slice(0, 3).map((channel) => Math.round(Number(channel) * 255));
  return `rgb(${rgb.join(",")})`;
}

function ensureChecks() {
  for (const item of items) {
    for (const part of item.parts) {
      const key = `${item.id}/${part.id}`;
      if (!checks.has(key)) checks.set(key, true);
    }
  }
}

function newestOf(name, source) {
  const matches = items.filter((item) => item.name === name && item.source === source);
  matches.sort((a, b) => Number(b.published_at) - Number(a.published_at));
  return matches[0] || null;
}

function renderList() {
  const sig = JSON.stringify({
    items: items.map((item) => ({
      id: item.id,
      version: item.version,
      git_sha: item.git_sha,
      parts: item.parts.map((part) => [part.id, part.version]),
    })),
    checks: [...checks.entries()],
    selection,
    selectedKey,
  });
  if (sig === listSig) {
    paintOffsets();
    return;
  }
  listSig = sig;
  listEl.replaceChildren();
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "No parts yet. Build a job and it will show up here.";
    listEl.appendChild(empty);
    return;
  }
  for (const item of items) {
    const card = document.createElement("div");
    card.className = "item" + (selection.some((group) => group.itemId === item.id) ? " active" : "");
    const head = document.createElement("div");
    head.className = "item-head";
    const title = document.createElement("div");
    title.className = "item-name";
    title.textContent = item.name;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = `${item.kind}\n${item.source} ${shortSha(item.git_sha)}`;
    meta.style.whiteSpace = "pre";
    head.append(title, meta);
    head.addEventListener("click", () => showItem(item));
    const parts = document.createElement("div");
    parts.className = "parts";
    for (const part of item.parts) {
      const row = document.createElement("div");
      const key = entryKey(item.name, part.id);
      row.className = "part-row" + (key === selectedKey ? " selected" : "");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = checks.get(`${item.id}/${part.id}`) !== false;
      box.addEventListener("click", (event) => event.stopPropagation());
      box.addEventListener("change", () => onCheck(item, part, box.checked));
      const swatch = document.createElement("span");
      swatch.className = "swatch";
      swatch.style.background = cssColor(part.color);
      const name = document.createElement("span");
      name.className = "part-name";
      name.textContent = part.name;
      name.addEventListener("click", (event) => {
        event.stopPropagation();
        const entry = runtime.get(key);
        if (entry && selection.some((group) => group.itemId === item.id && group.partIds.includes(part.id))) {
          selectEntry(entry);
        } else {
          showItem(item, part.id);
        }
      });
      const ver = document.createElement("span");
      ver.className = "part-ver";
      ver.textContent = part.version && part.version !== "missing" ? part.version.slice(0, 8) : "";
      row.append(box, swatch, name, ver);
      parts.appendChild(row);
      const moved = document.createElement("div");
      moved.className = "moved";
      moved.dataset.offset = key;
      moved.textContent = offsetLabel(runtime.get(key));
      parts.appendChild(moved);
    }
    card.append(head, parts);
    listEl.appendChild(card);
  }
}

function onCheck(item, part, visible) {
  checks.set(`${item.id}/${part.id}`, visible);
  const entry = runtime.get(entryKey(item.name, part.id));
  if (entry && selection.some((group) => group.itemId === item.id)) {
    entry.explode.visible = visible;
    if (!visible && selectedKey === entry.key) {
      gizmo.detach();
      selectedKey = "";
    }
    applyExplode();
    listSig = "";
    renderList();
    return;
  }
  listSig = "";
  renderList();
}

function offsetLabel(entry) {
  if (!entry) return "";
  const position = new THREE.Vector3().setFromMatrixPosition(entry.delta);
  const turned = new THREE.Quaternion().setFromRotationMatrix(entry.delta).angleTo(new THREE.Quaternion()) > 0.01;
  if (position.length() < 0.05 && !turned) return "";
  return `moved ${position.x.toFixed(1)}, ${position.y.toFixed(1)}, ${position.z.toFixed(1)} mm`;
}

function syncDelta(entry) {
  entry.pivot.updateMatrix();
  const inverse = new THREE.Matrix4().copy(entry.manifest).invert();
  entry.delta.multiplyMatrices(entry.pivot.matrix, inverse);
}

function applyPose(entry) {
  const pose = new THREE.Matrix4().multiplyMatrices(entry.delta, entry.manifest);
  pose.decompose(entry.pivot.position, entry.pivot.quaternion, entry.pivot.scale);
}

function paintOffsets() {
  for (const entry of runtime.values()) {
    const node = listEl.querySelector(`[data-offset="${CSS.escape(entry.key)}"]`);
    if (node) node.textContent = offsetLabel(entry);
  }
}

async function showItem(item, onlyPart) {
  const partIds = onlyPart ? [onlyPart] : item.parts.map((part) => part.id);
  for (const partId of partIds) checks.set(`${item.id}/${partId}`, true);
  selection = [{ itemId: item.id, partIds }];
  await rebuild(true);
}

async function showChecked() {
  const groups = [];
  for (const item of items) {
    const partIds = item.parts.filter((part) => checks.get(`${item.id}/${part.id}`)).map((part) => part.id);
    if (partIds.length) groups.push({ itemId: item.id, partIds });
  }
  if (!groups.length) {
    setStatus("Check a part first.");
    return;
  }
  selection = groups;
  await rebuild(true);
}

async function rebuild(fit) {
  rememberPoses();
  for (const entry of runtime.values()) sceneRoot.remove(entry.holder);
  runtime.clear();
  gizmo.detach();
  const loaded = [];
  const groups = selection.filter((group) => group.partIds.length);
  let cursor = 0;
  for (const group of groups) {
    const manifest = await getJson(`/api/manifest?item=${encodeURIComponent(group.itemId)}`);
    const holder = new THREE.Group();
    sceneRoot.add(holder);
    const wanted = manifest.parts.filter((part) => group.partIds.includes(part.id));
    for (const part of wanted) {
      const entry = await mountPart(holder, manifest, part);
      const show = checks.get(`${group.itemId}/${part.id}`) !== false;
      entry.explode.visible = show;
    }
    if (groups.length > 1) {
      const box = new THREE.Box3().setFromObject(holder);
      const width = Math.max(box.getSize(new THREE.Vector3()).x, 10);
      holder.position.x = cursor;
      cursor += width + 18;
    }
    loaded.push(manifest);
  }
  applyExplode();
  paintHeader(loaded);
  if (fit) fitView();
  const still = runtime.get(selectedKey);
  if (still) selectEntry(still);
  else selectedKey = "";
  listSig = "";
  renderList();
}

async function mountPart(holder, manifest, part) {
  const key = entryKey(manifest.name, part.id);
  const model = await loadModel(part.url);
  const explode = new THREE.Group();
  const pivot = new THREE.Group();
  const matrix = new THREE.Matrix4().fromArray(part.transform || identity());
  const delta = savedPose.get(key) ? savedPose.get(key).clone() : new THREE.Matrix4();
  pivot.add(model);
  explode.add(pivot);
  holder.add(explode);
  const entry = {
    key,
    holder,
    explode,
    pivot,
    manifest: matrix,
    delta,
    model,
    version: part.version,
    name: part.name,
    itemId: manifest.id,
  };
  applyPose(entry);
  tagModel(entry);
  runtime.set(key, entry);
  return entry;
}

async function replaceGeometry(entry, part) {
  const model = await loadModel(part.url);
  entry.pivot.clear();
  entry.pivot.add(model);
  entry.model = model;
  entry.version = part.version;
  entry.manifest = new THREE.Matrix4().fromArray(part.transform || identity());
  applyPose(entry);
  tagModel(entry);
  applyExplode();
  if (selectedKey === entry.key) selectEntry(entry);
  setStatus(`reloaded ${part.name}`);
}

function tagModel(entry) {
  entry.model.traverse((obj) => {
    if (obj.isMesh) obj.userData.entryKey = entry.key;
  });
}

async function loadModel(url) {
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error(`mesh ${response.status}`);
  return parseGlb(await response.arrayBuffer());
}

function rememberPoses() {
  for (const entry of runtime.values()) {
    syncDelta(entry);
    savedPose.set(entry.key, entry.delta.clone());
  }
}

function selectEntry(entry) {
  if (selectedKey && runtime.get(selectedKey) && selectedKey !== entry.key) {
    clearEmissive(runtime.get(selectedKey));
  }
  selectedKey = entry.key;
  entry.model.traverse((obj) => {
    if (obj.isMesh && obj.material && obj.material.emissive) {
      obj.material.emissive.setHex(0x3a2a16);
    }
  });
  gizmo.attach(entry.pivot);
  listSig = "";
  renderList();
}

function clearEmissive(entry) {
  if (!entry) return;
  entry.model.traverse((obj) => {
    if (obj.isMesh && obj.material && obj.material.emissive) obj.material.emissive.setHex(0x000000);
  });
}

function resetPoses() {
  savedPose.clear();
  for (const entry of runtime.values()) {
    entry.delta.identity();
    applyPose(entry);
  }
  explodeEl.value = "0";
  applyExplode();
  paintOffsets();
  listSig = "";
  renderList();
  setStatus("Reset part moves.");
}

function applyExplode() {
  const amount = Number(explodeEl.value) / 100;
  const holders = new Set([...runtime.values()].map((entry) => entry.holder));
  for (const holder of holders) {
    const members = [...runtime.values()].filter((entry) => entry.holder === holder);
    const centers = members.map((entry) => designCenter(entry));
    const origin = new THREE.Vector3();
    if (centers.length) {
      for (const center of centers) origin.add(center);
      origin.multiplyScalar(1 / centers.length);
    }
    let radius = 12;
    for (const center of centers) radius = Math.max(radius, center.distanceTo(origin));
    members.forEach((entry, index) => {
      const dir = centers[index].clone().sub(origin);
      if (dir.lengthSq() < 1e-8 || amount === 0) entry.explode.position.set(0, 0, 0);
      else entry.explode.position.copy(dir.normalize().multiplyScalar(amount * radius * 1.5));
    });
  }
}

function designCenter(entry) {
  return new THREE.Vector3().setFromMatrixPosition(entry.manifest);
}

function fitView() {
  const box = new THREE.Box3().setFromObject(sceneRoot);
  if (box.isEmpty()) return;
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());
  const radius = Math.max(size.x, size.y, size.z, 8) * 0.5;
  camera.near = Math.max(radius / 200, 0.05);
  camera.far = Math.max(radius * 80, 1000);
  camera.position.copy(center).add(new THREE.Vector3(1.15, 0.72, 1.25).normalize().multiplyScalar(radius * 3.2));
  orbit.target.copy(center);
  camera.updateProjectionMatrix();
  orbit.update();
}

function paintHeader(manifests) {
  if (!manifests.length) {
    titleEl.textContent = "Nothing loaded";
    shaEl.textContent = "";
    return;
  }
  titleEl.textContent = manifests.map((manifest) => manifest.name).join(" + ");
  const shas = [...new Set(manifests.map((manifest) => shortSha(manifest.git_sha)))];
  shaEl.textContent = `git ${shas.join(", ")}`;
}

function setStatus(text) {
  statusEl.textContent = text;
}

function identity() {
  return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];
}

let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const body = await getJson("/api/catalog");
    items = body.items || [];
    ensureChecks();
    if (!booted) {
      booted = true;
      const assembly = items.find((item) => item.kind === "assembly") || items[0];
      if (assembly) await showItem(assembly);
      else renderList();
    }
    if (followEl.checked) {
      let moved = false;
      const next = [];
      for (const group of selection) {
        const current = items.find((item) => item.id === group.itemId);
        const name = current ? current.name : group.name;
        const source = current ? current.source : group.source;
        const newest = name ? newestOf(name, source) : null;
        if (newest && newest.id !== group.itemId) {
          moved = true;
          next.push({ itemId: newest.id, partIds: group.partIds, name: newest.name, source: newest.source });
          for (const partId of group.partIds) checks.set(`${newest.id}/${partId}`, checks.get(`${group.itemId}/${partId}`) !== false);
        } else {
          next.push({ ...group, name, source });
        }
      }
      selection = next;
      if (moved) {
        await rebuild(false);
        setStatus("Loaded a newer published version.");
        return;
      }
    }
    let reloaded = false;
    for (const group of selection) {
      const item = items.find((entry) => entry.id === group.itemId);
      if (!item) continue;
      group.name = item.name;
      group.source = item.source;
      for (const part of item.parts) {
        if (!group.partIds.includes(part.id)) continue;
        const entry = runtime.get(entryKey(item.name, part.id));
        if (!entry || entry.version === part.version) continue;
        const manifest = await getJson(`/api/manifest?item=${encodeURIComponent(item.id)}`);
        const fresh = manifest.parts.find((candidate) => candidate.id === part.id);
        if (!fresh) continue;
        await replaceGeometry(entry, fresh);
        reloaded = true;
        shaEl.textContent = `git ${shortSha(manifest.git_sha)}`;
      }
    }
    renderList();
    if (!reloaded && statusEl.dataset.sticky !== "1") {
      /* leave the last status */
    }
  } catch (error) {
    setStatus(String(error.message || error));
  } finally {
    polling = false;
  }
}

setInterval(poll, 1000);
poll();
