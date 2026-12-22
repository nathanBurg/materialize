"""Project print inventory and plate commands."""

from pathlib import Path

from materialize import prints
from materialize.config import find_config
from materialize.errors import CommandError


def add_parser(sub):
    parser = sub.add_parser("prints", help="local project print inventory and plate queue")
    commands = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (("status", "show all inventory and plates"), ("left", "show remaining work")):
        report = commands.add_parser(action, help=help_text)
        report.add_argument("--json", action="store_true")
    require = commands.add_parser("require", help="set a required count without a manual")
    require.add_argument("part")
    require.add_argument("qty", type=int)
    plan = commands.add_parser("plan", help="add one plate attempt")
    plan.add_argument("plate")
    plan.add_argument("parts", metavar="PART=QTY", nargs="+")
    plan.add_argument("--revision")
    move = commands.add_parser("set", help="record a plate transition")
    move.add_argument("plate")
    move.add_argument("state", choices=prints.TRANSITIONS)
    move.add_argument("--reason")
    move.add_argument("--by", help="person holding the plate")
    broken = commands.add_parser("broken", help="report broken or superseded good copies")
    broken.add_argument("part")
    broken.add_argument("qty", type=int)
    broken.add_argument("--reason", required=True)
    broken.add_argument("--revision")
    broken.add_argument("--reprint", action="store_true", help="classify as superseded instead of failed")


def _parts(items):
    parts = {}
    for item in items:
        name, _, qty = item.rpartition("=")
        if not name or not qty.isdecimal() or name in parts:
            raise CommandError("use one PART=QTY per part")
        parts[name] = int(qty)
    return parts


def _change(data, groups, args):
    prints.inventory(data, groups)
    if args.action == "require":
        if groups:
            raise CommandError("edit the manual plate table to change requirements")
        data["required"][args.part] = args.qty
    elif args.action == "plan":
        prints.plan(data, groups, args.plate, _parts(args.parts), args.revision)
    elif args.action == "set":
        prints.transition(data, args.plate, args.state, args.reason, args.by)
    elif args.action == "broken":
        data["losses"].append({
            "part": args.part, "qty": args.qty, "reason": args.reason, "revision": args.revision,
            "kind": "superseded" if args.reprint else "failed",
        })
    return {"parts": prints.inventory(data, groups), "plates": data["plates"]}


def execute(args):
    config = find_config(Path.cwd())
    root = config.parent if config else Path.cwd()
    tracker = prints.LocalTracker(root)
    groups = prints.manual_groups(root)
    if args.action not in {"status", "left"}:
        return tracker.update(lambda data: _change(data, groups, args))

    data = tracker.read()
    if not groups and not data["required"]:
        raise CommandError("no requirements: add a manual plate table or use prints require")
    parts = prints.inventory(data, groups)
    plates = data["plates"]
    if args.action == "left":
        parts = {name: row for name, row in parts.items() if row["needed"]}
        plates = {name: plate for name, plate in plates.items() if plate["state"] != "done"}
    if args.json:
        return {"parts": parts, "plates": plates}
    print("Parts" if parts else "No parts to show")
    for name, row in parts.items():
        print(f"  {name}  need {row['needed']}  required {row['required']}  good {row['good']}"
              f"  failed {row['failed']}  superseded {row['superseded']}")
        if args.action == "status":
            for loss in row["losses"]:
                revision = loss.get("revision") or "unknown"
                print(f"    {loss['kind']} {loss['qty']} (CAD {revision})  {loss['reason']}")
    print("Plates" if plates else "No plates to show")
    for name, plate in plates.items():
        supplies = ", ".join(f"{qty} x {part}" for part, qty in plate["parts"].items())
        state = plate["state"]
        if state == "held":
            state = f"HELD by {plate['held_by']} (resume {plate['resume']})"
        if "reason" in plate:
            state += f" ({plate['reason']})"
        print(f"  {name}  {state}  {supplies}")
