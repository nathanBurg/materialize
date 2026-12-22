"""QA for part IDs.

The gate is opt-in. A part that declares PART_ID, PART_CODE, PART_REV, or MARKING is
checked; a part that declares none of them is not. Applying it to every part waits for
marking to ship.
"""

from materialize import partid
from materialize.errors import CommandError
from materialize.idregistry import Registry
from materialize.marking import marking_spec

DECLARATIONS = ("PART_ID", "PART_CODE", "PART_REV", "MARKING")


def _error(message: str) -> dict:
    return {"check": "part_id", "severity": "error", "message": message}


def _registry():
    from materialize.storage import open_mode

    store, _settings = open_mode("artifacts", required=False)
    return None if store is None else Registry(store)


def declared(module) -> bool:
    return any(getattr(module, name, None) is not None for name in DECLARATIONS)


def check_declaration(module, name: str) -> list[dict]:
    """MARKING, format and check character, agreement with PART_CODE and PART_REV, and the registry entry."""
    if not declared(module):
        return []
    findings = []
    try:
        marking_spec(module)
    except CommandError as exc:
        findings.append(_error(str(exc)))
    code = getattr(module, "PART_CODE", None)
    rev = getattr(module, "PART_REV", None)
    text = getattr(module, "PART_ID", None)
    try:
        code = None if code is None else partid.validate_code(code)
        rev = None if rev is None else partid.validate_rev(rev)
        pid = None if text is None else partid.parse_id(text)
    except partid.PartIdError as exc:
        return findings + [_error(f"part ID is invalid: {exc}")]
    if pid is not None:
        if code and code != pid.code:
            findings.append(_error(f"PART_CODE {code} does not match the code in {pid}"))
        if rev and rev != pid.rev:
            findings.append(_error(f"PART_REV {rev} does not match the revision in {pid}"))
    if code is None and pid is None:
        return findings
    try:
        registry = _registry()
        if registry is None:
            if pid is not None:
                findings.append(_error(f"{pid} cannot be confirmed: no artifact store is configured for the registry"))
            return findings
        registered = registry.code_for(name)
        if registered is None:
            if pid is not None:
                findings.append(_error(f"{name} has no part code in the registry; run materialize id assign"))
        elif code and code != registered:
            findings.append(_error(f"PART_CODE {code} is not the registered code {registered} for {name}"))
        if pid is not None:
            record = registry.get(str(pid))
            if record is None:
                findings.append(_error(f"{pid} is not in the registry"))
            elif record["part"] != name or record["code"] != pid.code or record["rev"] != pid.rev:
                findings.append(_error(f"{pid} is registered to {record['part']} rev {record['rev']}, not {name}"))
    except CommandError as exc:
        findings.append(_error(str(exc)))
    return findings


def check_slice(module, name: str, settings_hash: str) -> list[str]:
    """The declared ID must have been issued for this exact slice: the model, its settings, and so its CAD."""
    if getattr(module, "PART_ID", None) is None:
        return []
    messages = [item["message"] for item in check_declaration(module, name)]
    if messages:
        return messages
    record = _registry().get(module.PART_ID)
    if record["settings_hash"] != settings_hash:
        messages.append(
            f"{record['id']} was issued for a different model or slice settings; issue a new ID for this slice"
        )
    return messages
