FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
# apt-packages.txt includes calculix-ccx and gmsh so the clamp check can run.
COPY tools/apt-packages.txt /tmp/apt-packages.txt
RUN apt-get update \
    && grep -vE '^[[:space:]]*(#|$)' /tmp/apt-packages.txt \
        | xargs -r apt-get install -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* /tmp/apt-packages.txt

# Ubuntu 24.04 AppImage, extracted so the container does not need FUSE.
ARG ORCA_URL=https://github.com/SoftFever/OrcaSlicer/releases/download/v2.4.2/OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.4.2.AppImage
RUN curl -fsSL "$ORCA_URL" -o /tmp/orca.AppImage \
    && chmod +x /tmp/orca.AppImage \
    && cd /opt && /tmp/orca.AppImage --appimage-extract \
    && mv squashfs-root /opt/orca \
    && ln -s /opt/orca/AppRun /usr/local/bin/orca-slicer \
    && rm /tmp/orca.AppImage

ARG OPENSCAD_URL=https://files.openscad.org/snapshots/OpenSCAD-2026.11.01-x86_64.AppImage
RUN curl -fsSL "$OPENSCAD_URL" -o /tmp/openscad.AppImage \
    && chmod +x /tmp/openscad.AppImage \
    && cd /opt && /tmp/openscad.AppImage --appimage-extract \
    && mv squashfs-root /opt/openscad \
    && ln -s /opt/openscad/AppRun /usr/local/bin/openscad \
    && rm /tmp/openscad.AppImage

WORKDIR /src
COPY . /src
RUN python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install /src

ENV PATH=/opt/venv/bin:$PATH \
    MATERIALIZE_PROFILES=/src/profiles/orca \
    ORCA_SLICER=/usr/local/bin/orca-slicer \
    ORCA_SLICER_VERSION=2.4.2 \
    OPENSCAD=/usr/local/bin/openscad

WORKDIR /work
CMD ["materialize", "--help"]
