"""Local continuum check of a compliant clamp.

The solid comes from ``make_part()``. Declared tab length, width, thickness,
and gap are not the geometry. Gmsh meshes the STEP with quadratic tets and
CalculiX (``ccx``) solves C3D10 on this machine. Nothing is sent to a cloud
solver.

The screw preload is ``F = T / (K * d)`` with ``T`` in N*m and ``d`` in mm:

``F = (T * 1000) / (K * d)``.

Defaults are an M3 (``d`` = 3 mm), ``K`` = 0.2, and ``T`` = 0.2 N*m, which is
333 N, a firm two-finger twist. The steel proof torque is not the installation
torque. That preload is applied as pressure on the head bearing annulus around
each screw hole and as pressure on the hole wall. It is not a point force on
an arbitrary node.

The empty-gap closure force is one elastic solve scaled up to the measured tab
gap. That number is only how hard the empty collar is. The screw is then
applied at the real preload with the tube present. Bore nodes that would pass
through the tube are held on its surface by an active set, and released if
the reaction pulls on the plastic. Tab faces that would pass through each
other are held the same way. Grip is the sum of those bore reactions after
they are projected onto the outward radial direction. The .frd file is in
global coordinates, so a component index is not a radial force.

Stress is nodal in the .frd. The fillet value is the 90th percentile von
Mises on the nodes of the tab-root elements. The gated stress is not the
nodal maximum: that node sits on a sharp re-entrant corner and grows as the
mesh is refined. The gate is the volume-weighted mean von Mises in the
band from one process zone to two and a half (about 1 to 2.5 mm) off that
corner, with tube and tab-stop contact nodes left out. Grip reported to
the gate is friction times the
summed compressive radial reaction.

The screw load is internal, so the support should carry about zero. The
collar is held by symmetry: no Y motion on the back wall at y = 0, no Z
motion on the midplane, and one X pin. A rigid patch on the crown is not
used. That patch was grounded while the tube was also grounded, so it
carried hundreds of newtons and produced a mesh-dependent peak.
"""

import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from materialize.errors import CommandError

SOLVER = "calculix-c3d10"
_POISSON = 0.36
# A node may cross the tube by this much before the active set holds it.
_PENETRATION_MM = 0.01
_SUPPORT_EXCLUSION_MM = 1.0
_CONTACT_EXCLUSION_MM = 0.5
# Net support reaction may be this fraction of the tube's compressive normal
# force. An absolute newton limit trips on a fine mesh while the load is the
# same. The 0.8 mm relieved mesh put 15 N into the supports, 2.2% of a 676 N
# contact force, so a 2% line sits inside that noise. Five percent still
# flags a support that is carrying the screw load. The old grounded crown
# was about 18% of the contact force.
_SUPPORT_REACTION_FRACTION = 0.05
# The ring-to-tab junction is a sharp re-entrant edge, so the nodal von Mises
# on it grows as the element size shrinks. Elements inside one process zone
# of that edge still carry the extrapolated nodal spike when the element is
# about 1 mm. The gate averages the band outside that core. For PLA,
# L = (1/pi) * (K_Ic / yield)^2 is about 1 mm (K_Ic near 3 MPa m^0.5, yield
# 50 MPa). The band is L to 2.5 L. This length is not tuned to a pass.
_PROCESS_ZONE_MM = 1.0
_ZONE_INNER_MM = 1.0
_ZONE_OUTER_MM = 2.5
# C3D10 faces for *DLOAD: 1-based corner triples, outward when the tet is right-handed.
_FACES = {1: (0, 1, 2), 2: (0, 3, 1), 3: (1, 3, 2), 4: (2, 3, 0)}


def screw_preload_n(diameter_mm: float, torque_nm: float, coefficient: float) -> float:
    if diameter_mm <= 0 or torque_nm <= 0 or coefficient <= 0:
        raise CommandError("screw diameter, torque, and torque coefficient must be positive")
    return (torque_nm * 1000.0) / (coefficient * diameter_mm)


def missing_backends() -> list[str]:
    missing = []
    if shutil.which("ccx") is None:
        missing.append("calculix-ccx")
    try:
        import gmsh  # noqa: F401
    except (ImportError, OSError) as exc:
        reason = str(exc).strip()
        missing.append(f"gmsh ({reason})" if reason else "gmsh")
    return missing


def solve_clamp(
    solid,
    modulus_mpa: float,
    *,
    mesh_mm: float = 1.4,
    preload_n: float | None = None,
    tube_od_mm: float = 0.0,
    friction: float = 0.25,
    screw_hole_mm: float = 3.2,
    radial_clearance_extra_mm: float = 0.0,
    target_bore_mm: float = 0.0,
    target_gap_mm: float = 0.0,
) -> dict:
    """Mesh ``solid`` and return closure, fillet stress, and tube grip."""
    if modulus_mpa <= 0:
        raise CommandError("modulus must be positive")
    if mesh_mm <= 0:
        raise CommandError("mesh size must be positive")
    missing = missing_backends()
    if missing:
        names = " and ".join(missing)
        raise CommandError(
            f"clamp check needs {names} installed locally. It does not call a cloud solver."
        )
    optimize = 0
    last_error = None
    for attempt in range(2):
        nodes, tets = _mesh(solid, mesh_mm, optimize=optimize)
        try:
            return _solve(
                nodes,
                tets,
                modulus_mpa,
                mesh_mm=mesh_mm,
                preload_n=preload_n,
                tube_od_mm=tube_od_mm,
                friction=friction,
                screw_hole_mm=screw_hole_mm,
                radial_clearance_extra_mm=radial_clearance_extra_mm,
                target_bore_mm=target_bore_mm,
                target_gap_mm=target_gap_mm,
            )
        except CommandError as exc:
            last_error = exc
            if attempt == 0 and "jacobian" in str(exc).lower():
                optimize = 2
                continue
            raise
    raise last_error


def convergence_study(
    solid,
    modulus_mpa: float,
    sizes=(2.0, 1.4, 1.0, 0.7),
    *,
    contact: bool = False,
    **kwargs,
) -> list[dict]:
    """Same clamp at each mesh size.

    The default is the empty collar, so closure and fillet can be compared.
    ``contact=True`` repeats the tube solve and records the gated quantities:
    grip, fillet, gated peak, tab-touch force, and the support reaction.
    """
    tube_od = float(kwargs.pop("tube_od_mm", 0.0)) if contact else 0.0
    rows = []
    for size in sizes:
        solved = solve_clamp(
            solid,
            modulus_mpa,
            mesh_mm=float(size),
            tube_od_mm=tube_od,
            **kwargs,
        )
        rows.append(
            {
                "mesh_mm": float(size),
                "nodes": solved["nodes"],
                "elements": solved["elements"],
                "gap_mm": solved["gap_mm"],
                "closure_force_n": solved["closure_force_n"],
                "fillet_stress_mpa": solved["fillet_stress_mpa"],
                "peak_stress_mpa": solved["peak_stress_mpa"],
                "gated_peak_mpa": solved["gated_peak_mpa"],
                "peak_location_mm": solved["peak_location_mm"],
                "peak_on_support": solved["peak_on_support"],
                "support_reaction_n": solved["support_reaction_n"],
                "normal_force_n": solved["normal_force_n"],
                "bore_radius_mm": solved["bore_radius_mm"],
                "grip_n": solved["grip_n"],
                "tab_touch_force_n": solved["tab_touch_force_n"],
            }
        )
    return rows


def _mesh(solid, mesh_mm: float, optimize: int = 0):
    import gmsh
    from build123d import export_step

    with tempfile.TemporaryDirectory() as tmp:
        step = Path(tmp) / "part.step"
        if not export_step(solid, step):
            raise CommandError("could not export make_part() to STEP for meshing")
        gmsh.initialize()
        try:
            gmsh.option.setNumber("General.Terminal", 0)
            gmsh.option.setNumber("General.NumThreads", 1)
            gmsh.model.add("clamp")
            gmsh.model.occ.importShapes(str(step))
            gmsh.model.occ.synchronize()
            gmsh.option.setNumber("Mesh.MeshSizeMin", mesh_mm)
            gmsh.option.setNumber("Mesh.MeshSizeMax", mesh_mm)
            gmsh.option.setNumber("Mesh.ElementOrder", 2)
            gmsh.option.setNumber("Mesh.HighOrderOptimize", float(optimize))
            gmsh.option.setNumber("Mesh.Algorithm3D", 1)
            gmsh.model.mesh.generate(3)
            tags, coords, _ = gmsh.model.mesh.getNodes()
            nodes = {int(tag): tuple(coords[3 * index : 3 * index + 3]) for index, tag in enumerate(tags)}
            types, _, connectivity = gmsh.model.mesh.getElements(3)
            tets = []
            for kind, conn in zip(types, connectivity):
                if int(kind) != 11:
                    continue
                flat = [int(node) for node in conn]
                tets.extend(flat[index : index + 10] for index in range(0, len(flat), 10))
        finally:
            gmsh.finalize()
    if len(nodes) < 20 or not tets:
        raise CommandError(f"clamp mesh at {mesh_mm:g} mm produced no C3D10 elements")
    return nodes, tets


def _solve(
    nodes: dict,
    tets: list,
    modulus_mpa: float,
    *,
    mesh_mm: float,
    preload_n: float | None,
    tube_od_mm: float,
    friction: float,
    screw_hole_mm: float,
    radial_clearance_extra_mm: float = 0.0,
    target_bore_mm: float = 0.0,
    target_gap_mm: float = 0.0,
) -> dict:
    points, elements = _remap(nodes, tets)
    groups = _classify(points, elements, screw_hole_mm)
    reference = 20.0
    free = _run_job(points, elements, modulus_mpa, groups, force=reference, tube={}, tabs={})
    closing = free["closing"]
    gap = groups["gap"]
    if closing <= 1e-6:
        raise CommandError("clamp solve did not close the tab gap")
    scale = gap / closing
    closure_force = reference * scale
    fillet_at_closure = free["fillet"] * scale
    peak_at_closure = free["peak"] * scale
    gated_at_closure = free["gated_peak"] * scale
    inward_at_closure = free["inward"] * scale
    reaction_at_closure = free["support_reaction"] * scale
    bore_r = groups["bore_radius"]
    if target_bore_mm and target_bore_mm > 0:
        radial_clearance_extra_mm = (target_bore_mm / 2.0) - bore_r + radial_clearance_extra_mm
    tube_r = tube_od_mm / 2.0 if tube_od_mm > 0 else 0.0
    # Extra clearance is radial. Negative is an undersize bore or an oversize tube.
    clearance = None if tube_r <= 0 else (bore_r + radial_clearance_extra_mm) - tube_r
    contact_tube_r = 0.0 if tube_r <= 0 else tube_r - radial_clearance_extra_mm
    if 0 < contact_tube_r < 0.5:
        contact_tube_r = 0.5
    preload = preload_n if preload_n and preload_n > 0 else closure_force
    contact_gap = target_gap_mm if target_gap_mm and target_gap_mm > 0 else gap
    loaded = None
    tab_touch = None
    gap_first = False
    if tube_r > 0 and contact_tube_r > 0:
        loaded, tab_touch, contact_before_close = _contact_ramp(
            points, elements, modulus_mpa, groups, preload, contact_tube_r, contact_gap
        )
        gap_first = not contact_before_close and loaded["n_contact"] == 0
    normal = 0.0 if loaded is None else loaded["grip"]
    # The gate's grip is the axial holding force, friction times the normal force.
    grip = normal * max(friction, 0.0)
    torque = abs(grip) * (contact_tube_r if contact_tube_r > 0 else tube_r)
    if loaded is None:
        fillet = fillet_at_closure
        peak = peak_at_closure
        gated = gated_at_closure
        peak_at = free["peak_at"]
        gated_at = free["gated_peak_at"]
        on_support = free["peak_on_support"]
        reaction = reaction_at_closure
        reaction_xyz = [value * scale for value in free["support_force_n"]]
    else:
        fillet = loaded["fillet"]
        peak = loaded["peak"]
        gated = loaded["gated_peak"]
        peak_at = loaded["peak_at"]
        gated_at = loaded["gated_peak_at"]
        on_support = loaded["peak_on_support"]
        reaction = loaded["support_reaction"]
        reaction_xyz = loaded["support_force_n"]
    return {
        "solver": SOLVER,
        "nodes": len(points),
        "elements": len(elements),
        "mesh_mm": mesh_mm,
        "gap_mm": round(gap, 4),
        "closure_force_n": round(closure_force, 3),
        "fillet_stress_mpa": round(fillet, 3),
        "peak_stress_mpa": round(peak, 3),
        "peak_location_mm": [round(float(value), 3) for value in peak_at],
        "gated_peak_mpa": round(float(gated), 3),
        "gated_peak_location_mm": [round(float(value), 3) for value in gated_at],
        "peak_on_support": on_support,
        "support": "symmetry",
        "support_reaction_n": round(reaction, 3),
        "support_force_n": [round(value, 3) for value in reaction_xyz],
        "normal_force_n": round(normal, 3),
        "empty_fillet_mpa": round(fillet_at_closure, 3),
        "empty_peak_mpa": round(peak_at_closure, 3),
        "empty_peak_location_mm": [round(value, 3) for value in free["peak_at"]],
        "bore_radius_mm": round(bore_r, 3),
        "tube_od_mm": tube_od_mm,
        "clearance_mm": None if clearance is None else round(clearance, 4),
        "radial_clearance_extra_mm": round(radial_clearance_extra_mm, 4),
        "bore_inward_at_closure_mm": round(inward_at_closure, 4),
        "gap_closes_before_grip": gap_first,
        "tab_touch_force_n": None if tab_touch is None else round(tab_touch, 3),
        "grip_n": round(grip, 3),
        "friction_torque_nmm": round(torque, 3),
        "preload_applied_n": round(preload, 3),
        "poisson": _POISSON,
    }


def _contact_ramp(points, elements, modulus_mpa, groups, preload, tube_r, gap):
    """Raise the screw force with the tube in contact.

    The active set is updated at each force, so the ring can ovalize onto the
    tube instead of being glued into a circle at the final load. The tab-touch
    force is the interpolated screw force where the gap first closes.
    """
    tube: dict[int, float] = {}
    tabs: dict[int, float] = {}
    solved = None
    tab_touch = None
    contact_before_close = False
    prev_force = 0.0
    prev_closing = 0.0
    for fraction in (0.08, 0.16, 0.32, 0.5, 0.75, 1.0):
        force = preload * fraction
        for _ in range(3):
            solved = _run_job(points, elements, modulus_mpa, groups, force=force, tube=tube, tabs=tabs)
            updated = _tube_active(points, groups["bore"], tube_r, solved, tube)
            released = _release_tab_tension(points, groups, solved, tabs) if tabs else tabs
            if updated == tube and released == tabs:
                break
            tube = updated
            tabs = released
        if solved is None:
            raise CommandError("tube contact did not run")
        if solved["n_contact"] and solved["closing"] + 0.02 < gap:
            contact_before_close = True
        if tab_touch is None and solved["closing"] + 0.02 >= gap:
            span = solved["closing"] - prev_closing
            if span > 1e-6:
                mix = (gap - prev_closing) / span
                tab_touch = prev_force + max(0.0, min(1.0, mix)) * (force - prev_force)
            else:
                tab_touch = force
            tabs = _tab_stop(points, groups)
        prev_force = force
        prev_closing = solved["closing"]
    if solved is not None and tabs:
        # The step that first closed the gap may have been solved with the
        # tabs still free. Iterate the stop and the tube together so the
        # contact set matches the closed tabs.
        for _ in range(4):
            solved = _run_job(
                points, elements, modulus_mpa, groups, force=preload, tube=tube, tabs=tabs
            )
            released = _release_tab_tension(points, groups, solved, tabs)
            updated = _tube_active(points, groups["bore"], tube_r, solved, tube)
            if released == tabs and updated == tube:
                break
            tabs = released
            tube = updated
    return solved, tab_touch, contact_before_close


def _tube_active(points, bore, tube_r, solved, previous: dict) -> dict:
    """Keep nodes the tube is compressing. Release nodes it would pull on."""
    active = {}
    displacement = solved["displacement"]
    reactions = solved["reactions"]
    for index in bore:
        point = points[index]
        radius = math.hypot(point[0], point[1])
        gap = radius - tube_r
        if index in previous:
            reaction = reactions.get(index)
            if reaction is not None and _radial_force(reaction, point) < -0.05:
                continue
            active[index] = previous[index]
            continue
        inward = -_radial(displacement.get(index, (0.0, 0.0, 0.0)), point)
        # A node already inside the tube is pushed out to the surface. A node
        # still outside is held once it would pass the surface. A node on the
        # surface is held only when it is moving inward.
        if gap < -_PENETRATION_MM:
            active[index] = -gap
            continue
        limit = gap if gap > 0.0 else 0.0
        if inward > limit + _PENETRATION_MM:
            active[index] = -limit
    return active


def _tab_stop(points, groups) -> dict:
    """Y displacement that brings each gap-face node to the midplane."""
    held = {}
    for index in list(groups["upper_face"]) + list(groups["lower_face"]):
        held[index] = -points[index][1]
    return held


def _release_tab_tension(points, groups, solved, tabs: dict) -> dict:
    reactions = solved["reactions"]
    upper = set(groups["upper_face"])
    kept = {}
    for index, value in tabs.items():
        reaction = reactions.get(index)
        if reaction is None:
            kept[index] = value
            continue
        # A positive Y reaction on the upper face pushes that tab back open.
        # The opposite sign does the same on the lower face. A reaction of the
        # other sign is the constraint pulling the tabs shut, so drop it.
        pushing_open = reaction[1] > 0.05 if index in upper else reaction[1] < -0.05
        if pushing_open or abs(reaction[1]) <= 0.05:
            kept[index] = value
    return kept


def _run_job(points, elements, modulus_mpa, groups, *, force: float, tube: dict, tabs: dict) -> dict:
    lines = ["*HEADING", "clamp", "*NODE"]
    for index, (x, y, z) in points.items():
        lines.append(f"{index}, {x:.5f}, {y:.5f}, {z:.5f}")
    lines.append("*ELEMENT, TYPE=C3D10, ELSET=ALL")
    for index, tet in enumerate(elements, 1):
        lines.append(str(index) + ", " + ", ".join(str(node) for node in tet))
    lines.extend(
        [
            "*MATERIAL, NAME=MAT",
            "*ELASTIC",
            f"{modulus_mpa}, {_POISSON}",
            "*SOLID SECTION, ELSET=ALL, MATERIAL=MAT",
        ]
    )
    if tube:
        lines.extend(_nset("TUBE", tube))
        # The cylindrical system is only for the boundary condition. The .frd
        # reactions stay in global coordinates, so grip projects them afterward.
        lines.extend(["*TRANSFORM, NSET=TUBE, TYPE=C", "0, 0, 0, 0, 0, 1"])
    # Symmetry only. Uy on the back wall at y = 0, Uz on the midplane, and
    # one X pin. The screw loads cancel, so the net reaction on these nodes
    # is the check that the support is not carrying the clamp.
    y_nodes, z_nodes, pin = _symmetry_supports(points, groups["bore_radius"])
    # A tube node is in a cylindrical transform, where DOF 2 is tangential
    # rather than global Y. Keep those nodes out of the Y restraint.
    y_nodes = [node for node in y_nodes if node not in tube]
    # The X pin only stops the empty collar translating. Once the tube is
    # holding the bore, the pin would also stop the back wall springing, so
    # it is left off and the tube supplies that restraint.
    use_pin = not tube
    # Peak exclusion is the back-wall restraint, not every midplane node.
    # The ring-to-tab corner sits near z = 0 and is a real hot spot.
    support_nodes = set(y_nodes)
    if use_pin:
        support_nodes.add(pin)
    lines.extend(["*STEP", "*STATIC", "*BOUNDARY"])
    for node in y_nodes:
        lines.append(f"{node}, 2, 2, 0")
    for node in z_nodes:
        lines.append(f"{node}, 3, 3, 0")
    if use_pin:
        lines.append(f"{pin}, 1, 1, 0")
    for node, value in tube.items():
        lines.append(f"{node}, 1, 1, {value:.6f}")
    for node, value in tabs.items():
        lines.append(f"{node}, 2, 2, {value:.6f}")
    lines.append("*DLOAD")
    for elem, face, pressure in _pressures(groups, force):
        lines.append(f"{elem}, P{face}, {pressure:.6f}")
    lines.extend(["*NODE FILE", "U, RF", "*EL FILE", "S", "*END STEP"])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "job.inp"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        proc = subprocess.run(
            ["ccx", "job"],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        frd = Path(tmp) / "job.frd"
        if "Job finished" not in proc.stdout or not frd.is_file():
            text = proc.stdout or proc.stderr or ""
            errors = [line.strip() for line in text.splitlines() if "ERROR" in line or "error" in line]
            detail = " | ".join(errors[-4:]) if errors else text.strip()[-500:]
            raise CommandError(f"CalculiX did not finish the clamp solve: {detail}")
        text = frd.read_text(encoding="utf-8", errors="replace")
    displacement = {key: values[0] for key, values in _parse_frd(text, "DISP").items()}
    reactions = {key: values[0] for key, values in _parse_frd(text, "FORC").items()}
    if not reactions:
        reactions = {key: values[0] for key, values in _parse_frd(text, "RF").items()}
    stress = _parse_frd(text, "STRESS")
    upper = groups["upper_face"]
    lower = groups["lower_face"]
    closing = (
        sum(displacement[index][1] for index in lower) / len(lower)
        - sum(displacement[index][1] for index in upper) / len(upper)
    )
    inward_values = []
    for index in groups["bore"]:
        inward_values.append(-_radial(displacement[index], points[index]))
    inward = sum(inward_values) / len(inward_values) if inward_values else 0.0
    nodal = _nodal_von_mises(stress)
    fillet_nodes = set()
    for elem in groups["fillet"]:
        fillet_nodes.update(elements[elem - 1])
    # Gap-face nodes are held on the midplane once the tabs meet. Their stress
    # is the constraint, not the tab-root bend, and the fillet band includes
    # that face.
    held_face = set(tabs)
    samples = [nodal[node] for node in fillet_nodes if node in nodal and node not in held_face]
    if not samples:
        samples = list(nodal.values())
    if not samples:
        raise CommandError("CalculiX wrote no nodal stress")
    fillet = _percentile(samples, 0.9)
    peak_node = max(nodal, key=nodal.get)
    # Tube nodes and tab-stop nodes are both contact. A spike on either edge
    # is the constraint, not the part.
    contact_nodes = set(tube) | set(tabs)
    gated_value, gated_at = _process_zone_stress(points, elements, nodal, contact_nodes, support_nodes)
    reaction_nodes = set(y_nodes) | set(z_nodes)
    if use_pin:
        reaction_nodes.add(pin)
    support_reaction = _support_reaction(reactions, reaction_nodes)
    grip = 0.0
    grip_net = 0.0
    radial_samples = []
    for index in tube:
        reaction = reactions.get(index)
        if reaction is None:
            continue
        # .frd reactions are global. Project onto the outward radial direction
        # of this node. Positive is the tube pushing the plastic out.
        radial = _radial_force(reaction, points[index])
        radial_samples.append(radial)
        grip_net += radial
        grip += max(0.0, radial)
    return {
        "closing": closing,
        "inward": inward,
        "fillet": fillet,
        "peak": nodal[peak_node],
        "peak_node": peak_node,
        "peak_at": points[peak_node],
        "peak_on_support": _near_any(points, peak_node, support_nodes, _SUPPORT_EXCLUSION_MM),
        "gated_peak": gated_value,
        "gated_peak_at": gated_at,
        "support_reaction": support_reaction[0],
        "support_force_n": [round(value, 3) for value in support_reaction[1:]],
        "grip": grip,
        "grip_net": grip_net,
        "displacement": displacement,
        "reactions": reactions,
        "stress_p50": _percentile(samples, 0.5),
        "stress_max": nodal[peak_node],
        "n_contact": len(tube),
        "n_react": len(radial_samples),
        "react_p50": _percentile(radial_samples, 0.5) if radial_samples else 0.0,
        "react_max": max(radial_samples) if radial_samples else 0.0,
    }


def _nset(name: str, nodes) -> list[str]:
    lines = [f"*NSET, NSET={name}"]
    chunk: list[str] = []
    for node in nodes:
        chunk.append(str(node))
        if len(chunk) == 16:
            lines.append(", ".join(chunk))
            chunk = []
    if chunk:
        lines.append(", ".join(chunk))
    return lines


def _pressures(groups, force: float) -> list[tuple[int, int, float]]:
    """Head annuli carry the closing force. The hole wall is loaded too."""
    loads = []
    for key in ("upper_head", "lower_head"):
        faces = groups[key]
        area = sum(face[2] for face in faces)
        if area <= 1e-6:
            raise CommandError("screw head bearing face has no area")
        pressure = force / area
        for elem, face, _area in faces:
            loads.append((elem, face, pressure))
    hole = groups["hole_faces"]
    hole_area = sum(face[2] for face in hole)
    if hole_area > 1e-6:
        pressure = force / hole_area
        for elem, face, _area in hole:
            loads.append((elem, face, pressure))
    return loads


def _remap(nodes: dict, tets: list):
    ids = sorted(nodes)
    remap = {old: index + 1 for index, old in enumerate(ids)}
    points = {remap[key]: nodes[key] for key in ids}
    elements = []
    for tet in tets:
        order = [remap[node] for node in tet]
        # Gmsh type 11 mid nodes are edges 12, 23, 31, 14, 34, 24.
        # CalculiX C3D10 wants 12, 23, 31, 14, 24, 34.
        mids = order[4:]
        order = order[:4] + [mids[0], mids[1], mids[2], mids[3], mids[5], mids[4]]
        elements.append(_orient(points, order))
    return points, elements


def _orient(points, order: list[int]) -> list[int]:
    corners = order[:4]
    mids = order[4:]
    if _volume(*(points[node] for node in corners)) >= 0:
        return order
    # Swap corners 3 and 4 and the mid-edge nodes that those corners own.
    new_corners = [corners[0], corners[1], corners[3], corners[2]]
    new_mids = [mids[0], mids[4], mids[3], mids[2], mids[1], mids[5]]
    return new_corners + new_mids


def _classify(points: dict, elements: list, screw_hole_mm: float) -> dict:
    screw_r = screw_hole_mm / 2.0
    ring_r = _ring_radius(points)
    tabs = [index for index, point in points.items() if point[0] > ring_r + 0.4]
    upper = [index for index in tabs if points[index][1] > 0.2]
    lower = [index for index in tabs if points[index][1] < -0.2]
    if len(upper) < 8 or len(lower) < 8:
        raise CommandError("clamp mesh did not find two screw tabs past the ring")
    hole_x, hole_z = _hole_center(points, upper + lower, screw_r)
    upper_face = _gap_face(points, upper, sign=1, hole=(hole_x, hole_z), screw_r=screw_r)
    lower_face = _gap_face(points, lower, sign=-1, hole=(hole_x, hole_z), screw_r=screw_r)
    gap = _median(points[index][1] for index in upper_face) - _median(
        points[index][1] for index in lower_face
    )
    if gap <= 0.05:
        raise CommandError("measured tab gap is not positive")
    inner_y = abs(_median(points[index][1] for index in upper_face))
    bore_ids, bore_r = _bore_nodes(points, elements, ring_r)
    if len(bore_ids) < 8:
        raise CommandError("clamp mesh has no bore surface to seat a tube on")
    upper_head = _bearing_faces(points, elements, upper, hole_x, hole_z, screw_r, sign=1)
    lower_head = _bearing_faces(points, elements, lower, hole_x, hole_z, screw_r, sign=-1)
    hole_faces = _hole_faces(points, elements, hole_x, hole_z, screw_r)
    if not upper_head or not lower_head:
        raise CommandError("clamp mesh has no screw-head bearing face to load")
    fillet = _fillet_elements(points, elements, ring_r, inner_y)
    return {
        "upper_face": upper_face,
        "lower_face": lower_face,
        "upper_head": upper_head,
        "lower_head": lower_head,
        "hole_faces": hole_faces,
        "gap": gap,
        "bore": bore_ids,
        "bore_radius": bore_r,
        "tube_radius": bore_r,
        "fillet": fillet,
        "ring_radius": ring_r,
    }


def _ring_radius(points: dict) -> float:
    """Outer radius from the back of the ring, so the tabs are not part of it."""
    back = [point for point in points.values() if point[0] < 0]
    if len(back) < 8:
        back = list(points.values())
    return max(math.hypot(point[0], point[1]) for point in back)


def _hole_center(points, indexes, screw_r: float) -> tuple[float, float]:
    """Center of the clearance hole: a full circle of nodes and an empty interior.

    A coarse grid locks onto the tab tip, where a few nodes happen to sit one
    radius away. Step across the tab and keep the circle that is actually empty.
    """
    xs = [points[index][0] for index in indexes]
    zs = [points[index][2] for index in indexes]
    coords = [(points[index][0], points[index][2]) for index in indexes]
    best = None
    cx = min(xs) + screw_r
    limit_x = max(xs) - screw_r
    while cx <= limit_x:
        cz = min(zs) + screw_r
        limit_z = max(zs) - screw_r
        while cz <= limit_z:
            ring = 0
            inside = 0
            bins = [0] * 12
            for x, z in coords:
                distance = math.hypot(x - cx, z - cz)
                if abs(distance - screw_r) <= 0.5:
                    ring += 1
                    angle = math.atan2(z - cz, x - cx)
                    bins[int((angle + math.pi) / (2 * math.pi) * 12) % 12] += 1
                elif distance < screw_r - 0.5:
                    inside += 1
            covered = sum(1 for count in bins if count >= 2)
            if inside == 0 and covered >= 8 and ring >= 12:
                score = covered * 100 + ring
                if best is None or score > best[0]:
                    best = (score, cx, cz)
            cz += 0.45
        cx += 0.45
    if best is None:
        raise CommandError("clamp mesh has no screw hole through the tabs")
    return best[1], best[2]


def _gap_face(points, indexes, *, sign: int, hole, screw_r: float) -> list[int]:
    """Nodes on the tab face that looks across the slot, excluding the hole wall."""
    ys = [points[index][1] for index in indexes]
    limit = min(ys) + 0.55 if sign > 0 else max(ys) - 0.55
    chosen = []
    for index in indexes:
        point = points[index]
        if sign > 0 and point[1] > limit:
            continue
        if sign < 0 and point[1] < limit:
            continue
        if math.hypot(point[0] - hole[0], point[2] - hole[1]) < screw_r + 0.35:
            continue
        chosen.append(index)
    if len(chosen) < 4:
        raise CommandError("clamp mesh could not find the tab faces that form the gap")
    return chosen


def _boundary_nodes(elements) -> set[int]:
    """Corner nodes that lie on a face owned by only one tet."""
    counts: dict[tuple[int, int, int], int] = {}
    for tet in elements:
        for corners in _FACES.values():
            face = tuple(sorted(tet[corner] for corner in corners))
            counts[face] = counts.get(face, 0) + 1
    found = set()
    for face, count in counts.items():
        if count == 1:
            found.update(face)
    return found


def _bore_nodes(points, elements, ring_r: float) -> tuple[list[int], float]:
    """Nodes on the bore cylinder, and the median radius of that cylinder.

    A radius histogram picks the fullest 0.5 mm bucket. On a fine mesh of the
    relieved collar that bucket is the relief surface, not the bore, and the
    bucket key itself is wrong by up to a quarter millimetre. The bore is the
    inner surface that wraps the circle. The relief is a patch on the back.
    The returned radius is the median of the selected nodes, not a bin center.
    """
    candidates = []
    slot_x = ring_r * 0.15
    # Interior nodes of the wall sit at every radius and wrap the circle, so a
    # radius histogram cannot see the bore. Only the surface can.
    surface = set(points) if not elements else _boundary_nodes(elements)
    for index, point in points.items():
        if index not in surface:
            continue
        radius = math.hypot(point[0], point[1])
        if radius <= 1.0 or radius >= ring_r * 0.85:
            continue
        # The slot is the opening on +X. Those nodes are not a cylinder wall.
        if point[0] > slot_x and abs(point[1]) < 1.0:
            continue
        candidates.append((index, radius))
    if len(candidates) < 8:
        return [], 0.0
    # Narrow bins, not a chain. A chain joins the bore to the relief wherever
    # a few nodes sit between them, and the relief then outnumbers the bore.
    bins: dict[float, list[tuple[int, float]]] = {}
    for index, radius in candidates:
        key = round(radius * 10.0) / 10.0
        bins.setdefault(key, []).append((index, radius))

    def _coverage(items) -> int:
        sectors = set()
        for index, _radius in items:
            point = points[index]
            # Fifteen degree sectors. A full bore fills most of the 24.
            sector = int(math.floor((math.atan2(point[1], point[0]) + math.pi) / (math.pi / 12.0)))
            sectors.add(sector)
        return len(sectors)

    # Angular wrap first. A tie goes to the smaller radius, which is the bore
    # rather than a relief surface just outside it.
    winner = max(bins, key=lambda key: (_coverage(bins[key]), -key))
    median = _median(radius for _index, radius in bins[winner])
    band = [index for index, radius in candidates if abs(radius - median) <= 0.15]
    if len(band) < 8:
        band = [index for index, _radius in bins[winner]]
    return band, _median(math.hypot(points[index][0], points[index][1]) for index in band)


def _bearing_faces(points, elements, tab_nodes, hole_x, hole_z, screw_r, sign: int):
    tab = set(tab_nodes)
    ys = [points[index][1] for index in tab_nodes]
    outer = max(ys) if sign > 0 else min(ys)
    face_nodes = set()
    for index in tab_nodes:
        point = points[index]
        if abs(point[1] - outer) > 0.45:
            continue
        distance = math.hypot(point[0] - hole_x, point[2] - hole_z)
        if screw_r + 0.25 <= distance <= screw_r + 3.2:
            face_nodes.add(index)
    if len(face_nodes) < 3:
        for index in tab_nodes:
            point = points[index]
            if abs(point[1] - outer) > 0.45:
                continue
            if math.hypot(point[0] - hole_x, point[2] - hole_z) > screw_r + 0.2:
                face_nodes.add(index)
    return _faces_on(points, elements, face_nodes, outward_y=float(sign))


def _hole_faces(points, elements, hole_x, hole_z, screw_r):
    wall = set()
    for index, point in points.items():
        distance = math.hypot(point[0] - hole_x, point[2] - hole_z)
        if abs(distance - screw_r) <= 0.55 and point[0] > 0:
            wall.add(index)
    found = []
    for elem_index, tet in enumerate(elements, 1):
        for face, corners in _FACES.items():
            nodes = [tet[corner] for corner in corners]
            if not all(node in wall for node in nodes):
                continue
            area, _normal = _face_geometry(points, nodes)
            if area <= 1e-8:
                continue
            # Corner order on a positive tet points into the material. The face
            # is on the hole because every corner is a hole-wall node.
            found.append((elem_index, face, area))
    return found


def _faces_on(points, elements, face_nodes: set, outward_y: float):
    found = []
    for elem_index, tet in enumerate(elements, 1):
        for face, corners in _FACES.items():
            nodes = [tet[corner] for corner in corners]
            if not all(node in face_nodes for node in nodes):
                continue
            area, _normal = _face_geometry(points, nodes)
            if area <= 1e-8:
                continue
            found.append((elem_index, face, area))
    return found


def _fillet_elements(points, elements, ring_r: float, inner_y: float) -> list[int]:
    found = []
    for elem_index, tet in enumerate(elements, 1):
        center = _mean(points[node] for node in tet[:4])
        if center[0] < ring_r + 0.3 or center[0] > ring_r + 3.2:
            continue
        if abs(abs(center[1]) - inner_y) > 2.2:
            continue
        found.append(elem_index)
    return found


def _symmetry_supports(points, bore_radius: float) -> tuple[list[int], list[int], int]:
    """Back-wall Y nodes, midplane Z nodes, and one X pin.

    The collar is symmetric about y = 0 and z = 0. The slot and the tabs are
    on +X, so the Y restraint is only the back wall. One node is pinned in X
    so the empty solve is not free to translate. The net reaction on this set
    should be about zero, because the screw load is internal.
    """
    y_cut = -max(float(bore_radius) * 0.5, 4.0)
    back = [index for index, point in points.items() if point[0] < y_cut]
    if len(back) < 3:
        raise CommandError("clamp mesh has no back wall to support")
    # Only nodes that actually sit on the plane. A thicker band freezes a
    # slice of the wall and that slice carries load.
    y_nodes = [index for index in back if abs(points[index][1]) <= 0.05]
    if len(y_nodes) < 3:
        y_nodes = sorted(back, key=lambda index: abs(points[index][1]))[:8]
    z_nodes = [index for index, point in points.items() if abs(point[2]) <= 0.05]
    if len(z_nodes) < 3:
        z_nodes = sorted(points, key=lambda index: abs(points[index][2]))[:12]
    pin = min(y_nodes, key=lambda index: (points[index][0], abs(points[index][2]), abs(points[index][1])))
    return y_nodes, z_nodes, pin


def _support_reaction(reactions: dict, nodes) -> tuple[float, float, float, float]:
    total = [0.0, 0.0, 0.0]
    for index in nodes:
        reaction = reactions.get(index)
        if reaction is None:
            continue
        for axis in range(3):
            total[axis] += reaction[axis]
    magnitude = math.sqrt(sum(value * value for value in total))
    return magnitude, total[0], total[1], total[2]


def _node_grid(points, nodes, cell: float) -> dict:
    buckets: dict[tuple[int, int, int], list[int]] = {}
    for node in nodes:
        point = points.get(node)
        if point is None:
            continue
        key = (
            int(math.floor(point[0] / cell)),
            int(math.floor(point[1] / cell)),
            int(math.floor(point[2] / cell)),
        )
        buckets.setdefault(key, []).append(node)
    return buckets


def _near_grid(points, node: int, buckets, cell: float, radius: float) -> bool:
    point = points.get(node)
    if point is None:
        return False
    limit = radius * radius
    span = int(math.ceil(radius / cell))
    ix = int(math.floor(point[0] / cell))
    iy = int(math.floor(point[1] / cell))
    iz = int(math.floor(point[2] / cell))
    for dx in range(-span, span + 1):
        for dy in range(-span, span + 1):
            for dz in range(-span, span + 1):
                for other in buckets.get((ix + dx, iy + dy, iz + dz), ()):
                    other_point = points[other]
                    dist = (point[0] - other_point[0]) ** 2
                    dist += (point[1] - other_point[1]) ** 2
                    dist += (point[2] - other_point[2]) ** 2
                    if dist <= limit:
                        return True
    return False


def _near_any(points, node: int, others, radius: float) -> bool:
    return _near_grid(points, node, _node_grid(points, others, radius), radius, radius)


def _ring_tab_corners(points, elements) -> list[tuple[float, float]]:
    """XY location of the two lines where the outer cylinder meets a tab.

    The lines run along Z, so distance to a line is the distance in XY.
    A thick tab crosses the cylinder on its inboard face. A thin tab meets
    the cylinder on its outer edge instead. Which one is the re-entrant
    corner follows from those two measured planes, not from the mesh size.
    """
    if len(points) < 8:
        return []
    # The back of the ring, not the tab tip. The tabs stick out past the cylinder.
    outer = _ring_radius(points)
    if outer < 1.0:
        return []
    surface = _boundary_nodes(elements)
    # Past the cylinder these nodes can only be the tab, so their largest |y|
    # is the tab's outer face.
    tab_y = [abs(points[index][1]) for index in surface if points[index][0] > outer + 0.3]
    if len(tab_y) < 8:
        return []
    tab_y.sort()
    y_tab = float(tab_y[int(len(tab_y) * 0.95)])
    xs = []
    for index in surface:
        point = points[index]
        # The flat inboard face of the tab, just inside the cylinder, off the slot.
        if point[0] < outer - 1.8 or point[0] > outer - 0.4:
            continue
        if abs(point[1]) < 0.4 or abs(point[1]) > y_tab + 0.4:
            continue
        xs.append(point[0])
    if len(xs) < 8:
        return []
    bins: dict[float, list[float]] = {}
    for value in xs:
        key = round(value * 5.0) / 5.0
        bins.setdefault(key, []).append(value)
    x_face = _median(max(bins.values(), key=len))
    y_on_cylinder = math.sqrt(max(outer * outer - x_face * x_face, 0.0))
    if y_tab > y_on_cylinder + 0.3:
        # The tab spans past the intersection, so the corner is on the face.
        corner = (x_face, y_on_cylinder)
    else:
        # The tab's outer edge hits the cylinder before the face does.
        corner = (math.sqrt(max(outer * outer - y_tab * y_tab, 0.0)), y_tab)
    return [corner, (corner[0], -corner[1])]


def _process_zone_stress(points, elements, nodal, contact_nodes, support_nodes) -> tuple[float, tuple]:
    """Volume-weighted mean von Mises one process zone off the sharp corner.

    The nodal maximum on the ring-to-tab edge does not converge, and neither
    does a band that still touches that edge. Elements whose centroids lie
    between one and two and a half process zones from the edge are outside
    the singular core. Elements that touch a support node or a contact node
    (tube or tab stop) are left out.
    """
    corners = _ring_tab_corners(points, elements)
    excluded = set(contact_nodes) | set(support_nodes)
    if not corners:
        node = _gated_peak(nodal, points, support_nodes, contact_nodes)
        return nodal[node], points[node]
    total = 0.0
    weight = 0.0
    centroid = [0.0, 0.0, 0.0]
    for tet in elements:
        if any(node in excluded for node in tet[:4]):
            continue
        corner_points = [points[node] for node in tet[:4] if node in points]
        if len(corner_points) < 4:
            continue
        center = _mean(corner_points)
        distance = min(
            math.hypot(center[0] - corner[0], center[1] - corner[1]) for corner in corners
        )
        if distance < _ZONE_INNER_MM or distance > _ZONE_OUTER_MM:
            continue
        samples = [nodal[node] for node in tet if node in nodal]
        if not samples:
            continue
        volume = abs(_volume(*corner_points)) / 6.0
        if volume <= 1e-9:
            continue
        value = sum(samples) / len(samples)
        total += value * volume
        weight += volume
        for axis in range(3):
            centroid[axis] += center[axis] * volume
    if weight <= 1e-9:
        node = _gated_peak(nodal, points, support_nodes, contact_nodes)
        return nodal[node], points[node]
    return total / weight, tuple(axis / weight for axis in centroid)


def _gated_peak(nodal: dict, points, support_nodes, contact_nodes) -> int:
    """Hottest node that is not sitting on a support or a contact edge.

    ``contact_nodes`` is the tube set and the tab-stop set. A node within
    0.5 mm of either is a contact-edge spike, not the gate.
    """
    support_grid = _node_grid(points, support_nodes, _SUPPORT_EXCLUSION_MM)
    contact_grid = _node_grid(points, contact_nodes, _CONTACT_EXCLUSION_MM) if contact_nodes else {}
    chosen = None
    chosen_value = None
    for node, value in nodal.items():
        if _near_grid(points, node, support_grid, _SUPPORT_EXCLUSION_MM, _SUPPORT_EXCLUSION_MM):
            continue
        if contact_grid and _near_grid(
            points, node, contact_grid, _CONTACT_EXCLUSION_MM, _CONTACT_EXCLUSION_MM
        ):
            continue
        if chosen_value is None or value > chosen_value:
            chosen = node
            chosen_value = value
    if chosen is None:
        return max(nodal, key=nodal.get)
    return chosen


def _nodal_von_mises(stress: dict) -> dict[int, float]:
    """Von Mises at each node. The .frd stress block is keyed by node id."""
    nodal = {}
    for node, records in stress.items():
        if not records:
            continue
        nodal[node] = max(_von_mises(component) for component in records)
    return nodal


def _radial_force(reaction, point) -> float:
    """Global reaction projected onto the outward radial direction."""
    radius = math.hypot(point[0], point[1])
    if radius <= 1e-9 or len(reaction) < 2:
        return 0.0
    return (float(reaction[0]) * point[0] + float(reaction[1]) * point[1]) / radius


def _face_geometry(points, nodes):
    a, b, c = (points[node] for node in nodes)
    normal = (
        (b[1] - a[1]) * (c[2] - a[2]) - (b[2] - a[2]) * (c[1] - a[1]),
        (b[2] - a[2]) * (c[0] - a[0]) - (b[0] - a[0]) * (c[2] - a[2]),
        (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]),
    )
    length = math.sqrt(sum(component * component for component in normal))
    if length <= 1e-12:
        return 0.0, (0.0, 0.0, 0.0)
    return 0.5 * length, tuple(component / length for component in normal)


def _radial(vector, point) -> float:
    radius = math.hypot(point[0], point[1])
    if radius <= 1e-9:
        return 0.0
    return (vector[0] * point[0] + vector[1] * point[1]) / radius


def _median(values) -> float:
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise CommandError("clamp mesh measurement had no nodes")
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def _percentile(values, fraction: float) -> float:
    ordered = sorted(values)
    index = int(round(fraction * (len(ordered) - 1)))
    return ordered[max(0, min(index, len(ordered) - 1))]


def _mean(points):
    points = list(points)
    count = float(len(points))
    return (
        sum(point[0] for point in points) / count,
        sum(point[1] for point in points) / count,
        sum(point[2] for point in points) / count,
    )


def _volume(a, b, c, d) -> float:
    return (
        (b[0] - a[0]) * ((c[1] - a[1]) * (d[2] - a[2]) - (c[2] - a[2]) * (d[1] - a[1]))
        - (b[1] - a[1]) * ((c[0] - a[0]) * (d[2] - a[2]) - (c[2] - a[2]) * (d[0] - a[0]))
        + (b[2] - a[2]) * ((c[0] - a[0]) * (d[1] - a[1]) - (c[1] - a[1]) * (d[0] - a[0]))
    )


def _von_mises(component) -> float:
    sxx, syy, szz, sxy, syz, szx = component[:6]
    return math.sqrt(
        0.5 * ((sxx - syy) ** 2 + (syy - szz) ** 2 + (szz - sxx) ** 2)
        + 3.0 * (sxy**2 + syz**2 + szx**2)
    )


def _parse_frd(text: str, key: str) -> dict:
    """CalculiX .frd blocks are fixed width: 10-wide node id, then 12-wide fields."""
    active = False
    parsed: dict[int, list] = {}
    for line in text.splitlines():
        if line.startswith(" -4") and key in line:
            active = True
            continue
        if active and (line.startswith(" -3") or (line.startswith(" -4") and key not in line)):
            break
        if not active or not line.startswith(" -1"):
            continue
        node = int(line[3:13])
        rest = line[13:]
        values = []
        for index in range(0, len(rest), 12):
            chunk = rest[index : index + 12].strip()
            if chunk:
                values.append(float(chunk))
        if values:
            parsed.setdefault(node, []).append(tuple(values))
    return parsed
