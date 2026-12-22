import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

const poses = new Map();
const direction = new THREE.Vector3(1, -1.3, .9).normalize();

export function cameraRig(camera, canvas, stage, boundingBox, pickRoot, key, signal) {
  const saved = poses.get(key);
  camera.up.copy(saved?.up ?? new THREE.Vector3(0, 0, 1));
  const controls = new OrbitControls(camera, canvas);
  controls.screenSpacePanning = true;
  controls.zoomToCursor = true;
  controls.enableDamping = true;
  controls.dampingFactor = .08;

  function frame(restore) {
    const sphere = boundingBox().getBoundingSphere(new THREE.Sphere());
    const radius = Math.max(sphere.radius, .01);
    const halfY = THREE.MathUtils.degToRad(camera.fov / 2);
    const halfAngle = Math.min(halfY, Math.atan(Math.tan(halfY) * camera.aspect));
    const distance = 1.12 * radius / Math.sin(halfAngle);
    const active = restore ? saved : null;
    const restoredDistance = active?.position.distanceTo(active.target) ?? distance;

    // Include a restored pose even when the bed and the CAD have very different extents.
    controls.minDistance = Math.min(radius * .025, restoredDistance);
    controls.maxDistance = Math.max(distance * 25, restoredDistance);
    camera.near = Math.min(radius, restoredDistance) / 1000;
    camera.far = controls.maxDistance + radius * 4 + (active?.position.distanceTo(sphere.center) ?? 0);
    const damping = controls.enableDamping;
    controls.enableDamping = false;
    controls.update();
    controls.target.copy(active?.target ?? sphere.center);
    camera.position.copy(active?.position ?? sphere.center.clone().addScaledVector(direction, distance));
    camera.zoom = active?.zoom ?? 1;
    camera.updateProjectionMatrix();
    controls.update();
    controls.enableDamping = damping;
  }

  const fit = () => frame(false);
  document.addEventListener("keydown", (event) => {
    if (event.key.toLowerCase() !== "f" || event.ctrlKey || event.metaKey || event.altKey
        || !controls.enabled || !stage.matches(":hover, :focus-within")
        || event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    event.preventDefault();
    fit();
  }, { signal });

  const raycaster = new THREE.Raycaster();
  canvas.addEventListener("dblclick", (event) => {
    if (!controls.enabled) return;
    const rect = canvas.getBoundingClientRect();
    raycaster.setFromCamera(new THREE.Vector2(
      2 * (event.clientX - rect.left) / rect.width - 1,
      1 - 2 * (event.clientY - rect.top) / rect.height,
    ), camera);
    const hit = raycaster.intersectObject(pickRoot, true).find(({ object }) => {
      if (!object.isMesh && !object.isLine) return false;
      for (let node = object; node; node = node.parent) if (!node.visible) return false;
      return true;
    });
    if (hit) {
      controls.target.copy(hit.point);
      controls.update();
    }
  }, { signal });

  return {
    controls, fit,
    initialize: () => frame(true),
    dispose(remember) {
      if (key && remember) poses.set(key, {
        position: camera.position.clone(), target: controls.target.clone(), zoom: camera.zoom, up: camera.up.clone(),
      });
      controls.dispose();
    },
  };
}
