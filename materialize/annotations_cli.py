"""Command-line access to annotation threads."""

import json
import math
import os
import re
import shlex
import subprocess
from urllib.parse import urlencode, urlsplit

from materialize.annotations import EVENT_TYPES, AnnotationStore, all_annotations, find_annotation, pending, with_thread
from materialize.config import load_annotation_settings, load_storage_settings, redact_credentials
from materialize.errors import CommandError
from materialize.storage import store_from_settings


def add_parser(sub):
    parser = sub.add_parser("annotations", help="read annotations and append events")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("pending", "show", "post", "resolve", "list"):
        command = commands.add_parser(action)
        command.add_argument("--json", action="store_true")
        if action in ("pending", "show"):
            command.add_argument("--viewer-url")
        if action in ("show", "post", "resolve"):
            command.add_argument("id")
        if action in ("post", "resolve"):
            command.add_argument("--note")
            command.add_argument("--actor")
        if action == "post":
            command.add_argument("--type", required=True, choices=EVENT_TYPES)
            command.add_argument("--url", action="append", default=[])
            command.add_argument("--link", action="append", default=[], metavar="KIND=URL_OR_KEY")
        if action == "show":
            command.add_argument("--full", action="store_true")
        if action == "pending":
            command.add_argument("--exec", dest="worker")
            command.add_argument("--timeout", type=float, default=3600)
        if action == "list":
            command.add_argument("--status", choices=("open", "fix_requested", "fix_linked", "resolved", "all"),
                                 default="all")


def _links(args):
    links = []
    for url in args.url:
        path = urlsplit(url).path
        links.append({"kind": "pr" if re.search(r"/(?:pull|pulls|pull-requests|merge_requests)/\d+(?:/|$)", path)
                      else "url", "url": url})
    for link in args.link:
        kind, sep, value = link.partition("=")
        if not sep:
            raise CommandError("expected --link KIND=URL_OR_KEY")
        field = "url" if re.match(r"^https?:", value, re.I) else "key"
        links.append({"kind": kind, field: value})
    return links


def _viewer_link(record, args):
    base = args.viewer_url or os.environ.get("MATERIALIZE_VIEW_URL") or "http://127.0.0.1:8765"
    return base.rstrip("/") + "/browse#" + urlencode({"key": record["target"]["object"]["key"]})


def _run_worker(command, timeout, record):
    target = record["target"]
    values = {"ID": record["id"], "NOTE": record["note"], "OBJECT_KEY": target["object"]["key"],
              "COMMIT": target.get("commit"), "PART": target.get("part_id"), "URL": record["viewer_url"]}
    env = {**os.environ, **{"MATERIALIZE_ANNOTATION_" + field: value or "" for field, value in values.items()}}
    try:
        return {"exit_code": subprocess.run(command, input=json.dumps(record), text=True, env=env,
                                            timeout=timeout, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL).returncode}
    except subprocess.TimeoutExpired:
        return {"exit_code": 124, "error": "worker timed out"}
    except (OSError, ValueError):
        return {"exit_code": 127, "error": "worker could not start"}


def _print_record(record, detail=False):
    target = record["target"]
    note = record["note"] if detail else record["note"].replace("\n", " ")[:120]
    print(f"{record['id']}  {record['status']}  {record['created']}  {target.get('part_id') or ''}")
    print(f"  {target['object']['key']}  commit {target.get('commit') or '-'}")
    print("  " + note)
    if "request" in record:
        request = record["request"]
        print(f"  Requested by {request['actor']} at {request['created']}: {request.get('note', '')}")
    if "exit_code" in record:
        print(f"  Exit code {record['exit_code']} {record.get('error', '')}".rstrip())
    if detail:
        print(f"  Scope {target['scope_kind']} {target['scope']}")
        print("  " + record["viewer_url"])
        for event in record["thread"]:
            print(f"  {event['created']}  {event['actor']}  {event['type']}  {event.get('note', '')}")
            for link in event.get("links", []):
                print(f"    {link.get('label', link['kind'])}: {link.get('url') or link.get('key')}")


def run(args):
    settings = load_storage_settings()
    store = store_from_settings(load_annotation_settings(settings) or settings)
    if store is None:
        raise CommandError("no store configured, set MATERIALIZE_STORAGE")
    annotations = AnnotationStore(store, None)
    failed = False
    if args.action == "pending":
        records = [{**row, "viewer_url": _viewer_link(row, args)} for row in pending(store)]
        if args.worker is not None:
            try:
                command = shlex.split(args.worker)
            except ValueError as exc:
                raise CommandError("invalid worker command") from exc
            if not command or not math.isfinite(args.timeout) or args.timeout <= 0:
                raise CommandError("a worker command and a positive finite timeout are required")
            for record in records:
                record.update(_run_worker(command, args.timeout, record))
            failed = any(record["exit_code"] != 0 for record in records)
    elif args.action == "list":
        records = [row for row in all_annotations(store) if args.status in ("all", row["status"])]
    else:
        record = find_annotation(store, args.id)
        scope = {field: record["target"][field] for field in ("scope_kind", "scope")}
        if args.action == "show":
            record = with_thread(record, annotations.events(**scope))
            record["viewer_url"] = _viewer_link(record, args)
            if not (args.json and args.full):
                record["view"] = {key: value for key, value in record["view"].items()
                                  if key not in ("stroke", "hits", "surface_loop")}
            result = record
        else:
            event = {"annotation_id": record["id"], **scope,
                     "type": "resolved" if args.action == "resolve" else args.type,
                     "actor": args.actor if args.actor is not None else os.environ.get("MATERIALIZE_ACTOR", "agent:cli")}
            if args.note is not None:
                event["note"] = args.note
            if args.action == "post":
                try:
                    links = _links(args)
                except ValueError as exc:
                    raise CommandError("invalid event link URL") from exc
                if links:
                    event["links"] = links
            result = annotations.add_event(event)
        records = [result]
    if args.json:
        print(redact_credentials(json.dumps(records if args.action in ("pending", "list") else result)))
    elif args.action in ("post", "resolve"):
        print(f"{result['annotation_id']}  {result['type']}  {result['actor']}  {result['created']}")
    else:
        for row in records:
            _print_record(row, detail=args.action == "show")
    return int(failed)
