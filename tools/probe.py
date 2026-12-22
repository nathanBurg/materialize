#!/usr/bin/env python3
"""Record status and optional JPEGs using materialize-printer and its PRINTER_* environment."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--camera-frames", type=int, default=0)
    parser.add_argument("--frame-dir", type=Path)
    actual = sys.argv[1:] if argv is None else argv
    if any(arg.split("=", 1)[0] == "--access-code" for arg in actual):
        parser.error("set PRINTER_ACCESS_CODE in the environment")
    args = parser.parse_args(actual)
    if not os.environ.get("PRINTER_ACCESS_CODE"):
        print(json.dumps({"ok": False, "error": "set PRINTER_ACCESS_CODE"}))
        return 1

    # Only use the Rust client's verified JPEG path, even if the parent opted into RTSPS.
    env = os.environ.copy()
    env.pop("MATERIALIZE_ALLOW_INSECURE_X1_CAMERA", None)
    try:
        result = subprocess.run(
            ["materialize-printer", "status"], env=env, capture_output=True, check=True
        )
        status = json.loads(result.stdout)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(status) + "\n", encoding="utf-8")
        frame_dir = args.frame_dir or args.out.with_suffix("")
        for index in range(args.camera_frames):
            frame_dir.mkdir(parents=True, exist_ok=True)
            path = frame_dir / f"frame_{index + 1:04d}.jpg"
            subprocess.run(
                ["materialize-printer", "frame", "--out", str(path)],
                env=env, capture_output=True, check=True,
            )
    except subprocess.CalledProcessError as exc:
        print(json.dumps({"ok": False, "error": f"materialize-printer {exc.cmd[1]} failed"}))
        return 1
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({
        "ok": True,
        "firmware": status.get("firmware"),
        "camera_frames": args.camera_frames,
        "out": str(args.out),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
