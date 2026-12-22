"""OpenSCAD CLI argv. Meshes only; build123d remains the primary CAD path."""


def openscad_argv(source, dest, backend: str = "manifold", executable: str = "openscad") -> list[str]:
    return [executable, "--backend", backend, "-o", str(dest), str(source)]
