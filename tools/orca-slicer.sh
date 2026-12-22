#!/bin/sh
# Headless OrcaSlicer from an extracted AppImage.
# Orca's own AppRun does this; use this wrapper when ORCA_SLICER must be a
# single executable path and the AppImage is already extracted.
#
#   export ORCA_ROOT=$HOME/orca/squashfs-root
#   export ORCA_SLICER=$PWD/tools/orca-slicer.sh
#
# ORCA_ROOT is the directory that contains bin/orca-slicer and lib/.
# Host libraries the AppImage does not bundle (Debian 13 and Ubuntu 24.04):
#   libglu1-mesa libsoup-3.0-0 libwebkit2gtk-4.1-0
#   libjavascriptcoregtk-4.1-0 libmspack0t64
# Debian 12 and Ubuntu 22.04 install libmspack0 instead of libmspack0t64.
# `materialize preflight` checks them with ldd. slice does too, unless
# MATERIALIZE_SKIP_ORCA_PREFLIGHT=1.
set -eu
root="${ORCA_ROOT:?set ORCA_ROOT to the extracted AppImage directory}"
export APPDIR="$root"
private="$root/lib/orca-runtime"
if [ -d "$private" ]; then
    export LD_LIBRARY_PATH="$private:$root/bin${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
else
    export LD_LIBRARY_PATH="$root/bin${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
exec "$root/bin/orca-slicer" "$@"
