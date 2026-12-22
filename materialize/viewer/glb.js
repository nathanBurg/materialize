import * as THREE from "three";

export function parseGlb(buffer) {
  const view = new DataView(buffer);
  if (view.byteLength < 20 || view.getUint32(0, true) !== 0x46546c67) {
    throw new Error("not a glb");
  }
  let offset = 12;
  let json = null;
  let bin = null;
  while (offset + 8 <= view.byteLength) {
    const length = view.getUint32(offset, true);
    const type = view.getUint32(offset + 4, true);
    const start = offset + 8;
    if (type === 0x4e4f534a) {
      json = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, start, length)));
    } else if (type === 0x004e4942) {
      bin = buffer.slice(start, start + length);
    }
    offset = start + length;
  }
  if (!json || !bin) throw new Error("glb is missing chunks");
  const root = new THREE.Group();
  const sceneDef = json.scenes[json.scene || 0] || { nodes: [] };
  for (const index of sceneDef.nodes || []) root.add(buildNode(json, bin, index));
  return root;
}

function buildNode(json, bin, index) {
  const node = json.nodes[index];
  const group = new THREE.Group();
  group.name = node.name || "";
  if (node.matrix) {
    const matrix = new THREE.Matrix4().fromArray(node.matrix);
    matrix.decompose(group.position, group.quaternion, group.scale);
  } else {
    if (node.translation) group.position.fromArray(node.translation);
    if (node.rotation) group.quaternion.fromArray(node.rotation);
    if (node.scale) group.scale.fromArray(node.scale);
  }
  if (node.mesh !== undefined) {
    const meshDef = json.meshes[node.mesh];
    for (const primitive of meshDef.primitives || []) {
      const geometry = new THREE.BufferGeometry();
      const position = readAccessor(json, bin, primitive.attributes.POSITION);
      geometry.setAttribute("position", new THREE.BufferAttribute(position, 3));
      if (primitive.attributes.NORMAL !== undefined) {
        geometry.setAttribute("normal", new THREE.BufferAttribute(readAccessor(json, bin, primitive.attributes.NORMAL), 3));
      } else {
        geometry.computeVertexNormals();
      }
      if (primitive.indices !== undefined) {
        const indices = readAccessor(json, bin, primitive.indices);
        geometry.setIndex(new THREE.BufferAttribute(indices, 1));
      }
      const materialDef = json.materials?.[primitive.material] || {};
      const factor = materialDef.pbrMetallicRoughness?.baseColorFactor || [0.8, 0.5, 0.2, 1];
      const color = new THREE.Color();
      color.setRGB(factor[0], factor[1], factor[2], THREE.SRGBColorSpace);
      const material = new THREE.MeshStandardMaterial({
        color,
        metalness: materialDef.pbrMetallicRoughness?.metallicFactor ?? 0.04,
        roughness: materialDef.pbrMetallicRoughness?.roughnessFactor ?? 0.62,
        side: materialDef.doubleSided ? THREE.DoubleSide : THREE.FrontSide,
      });
      group.add(new THREE.Mesh(geometry, material));
    }
  }
  for (const child of node.children || []) group.add(buildNode(json, bin, child));
  return group;
}

function readAccessor(json, bin, index) {
  const accessor = json.accessors[index];
  const view = json.bufferViews[accessor.bufferView];
  const start = (view.byteOffset || 0) + (accessor.byteOffset || 0);
  const components = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4 }[accessor.type];
  const count = accessor.count * components;
  const width = { 5121: 1, 5123: 2, 5125: 4, 5126: 4 }[accessor.componentType];
  const bytes = new Uint8Array(bin, start, count * width);
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  if (accessor.componentType === 5126) return new Float32Array(copy.buffer);
  if (accessor.componentType === 5125) return new Uint32Array(copy.buffer);
  if (accessor.componentType === 5123) return new Uint16Array(copy.buffer);
  throw new Error("unsupported glTF accessor");
}
