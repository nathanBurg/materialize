"""Read-only audit of the materialize bucket. Lists keys only. Writes nothing to R2.

Run from a materialize checkout with the same env you use for `materialize view`:
    python store_audit.py > store-audit-live.json
Only list calls are made (Class A ops, about one per 1000 keys). No secrets are printed.
"""
import collections
import json
import re
import sys

from materialize.storage import storage_from_env

SHA = r"(?:[0-9a-f]{40}|[0-9a-f]{7})"
PATTERNS = [
    ("blobs (content copies)", r"^blobs/"),
    ("tmp_compose", r"_tmp_compose"),
    ("snapshot repo dump: cad/<ns>/<track>/<sha>/<path>", rf"^cad/[^/]+/(?:assembly|[^/]+)/{SHA}/(?:projects|plan|docs|prints|tests|tools|config|\.gitignore|README|pyproject|commit_meta|manifest|files)"),
    ("flat part files: cad/<ns>/<phase>/<commit>/<part>/", rf"^cad/[^/]+/[^/]+/{SHA}/[^/]+/(?:job\.json|model\.|part\.py|provenance\.json)"),
    ("cad/history index", r"^cad/history/"),
    ("published parts: parts/<sha>/<part>/", rf"^parts/{SHA}/"),
    ("slices: published", r"/slices/[0-9a-f]{12}/"),
    ("slices: prints/p1s", r"/prints/p1s/"),
    ("slices: prints/plates", r"/prints/plates/"),
    ("snapshots/", r"^snapshots/"),
    ("runs/", r"^runs/"),
    ("logs/", r"^logs/"),
    ("plans/", r"^plans/"),
    ("components/", r"^components/"),
    ("annotations/", r"^annotations/"),
]


def main() -> int:
    store = storage_from_env()
    if store is None:
        print("no store configured", file=sys.stderr)
        return 1
    objs = store.list_objects("")
    top = collections.Counter()
    top_bytes = collections.Counter()
    pat = collections.OrderedDict((name, [0, 0]) for name, _ in PATTERNS)
    other = [0, 0]
    by_hash = collections.defaultdict(list)
    commits = collections.defaultdict(lambda: [0, 0])
    gcode = []
    for o in objs:
        seg = o.key.split("/")
        top["/".join(seg[:3]) if seg[0] == "cad" else seg[0]] += 1
        top_bytes["/".join(seg[:3]) if seg[0] == "cad" else seg[0]] += o.size
        hit = False
        for name, rx in PATTERNS:
            if re.search(rx, o.key):
                pat[name][0] += 1
                pat[name][1] += o.size
                hit = True
        if not hit:
            other[0] += 1
            other[1] += o.size
        m = re.match(rf"^((?:cad|parts|snapshots)/(?:[^/]+/)*?{SHA})/", o.key)
        if m:
            commits[m.group(1)][0] += 1
            commits[m.group(1)][1] += o.size
        if o.etag and not o.key.startswith("blobs/"):
            by_hash[(o.etag, o.size)].append(o.key)
        if o.key.endswith((".gcode.3mf", ".gcode")):
            gcode.append(o.key)
    dups = {k: v for k, v in by_hash.items() if len(v) > 1}
    dup_waste = sum(size * (len(keys) - 1) for (_, size), keys in dups.items())
    blob_bytes = pat["blobs (content copies)"][1]
    report = {
        "objects": len(objs),
        "bytes": sum(o.size for o in objs),
        "patterns": {k: {"objects": v[0], "bytes": v[1]} for k, v in pat.items()},
        "unclassified": {"objects": other[0], "bytes": other[1]},
        "top_prefixes": [{"prefix": k, "objects": n, "bytes": top_bytes[k]} for k, n in top.most_common(40)],
        "commit_folders": len(commits),
        "largest_commit_folders": sorted(
            ({"prefix": k, "objects": v[0], "bytes": v[1]} for k, v in commits.items()),
            key=lambda r: -r["bytes"])[:15],
        "duplicate_content_outside_blobs": {"groups": len(dups), "wasted_bytes": dup_waste,
                                            "examples": [v[:4] for v in list(dups.values())[:5]]},
        "blobs_bytes": blob_bytes,
        "gcode_objects": len(gcode),
        "gcode_examples": gcode[:20],
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
