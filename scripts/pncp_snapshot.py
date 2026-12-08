"""Reuse a coherent published snapshot when the PNCP collection is unusable."""

import json
import pathlib
import subprocess


FILES = ("fatos_contratos.json", "fatos_pagamentos.json", "fornecedores.json", "flags.json")
HISTORY_LIMIT = 30


def read_snapshot(read):
    try:
        snapshot = {name: json.loads(read(name)) for name in FILES}
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    facts, payments, suppliers, flags = (snapshot[name] for name in FILES)
    if (
        isinstance(facts, list) and facts
        and isinstance(payments, list) and isinstance(suppliers, list)
        and isinstance(flags, dict) and not flags.get("fetch_failed")
        and flags.get("contracts_after_filter") == len(facts)
        and flags.get("suppliers_after_filter") == len(suppliers)
    ):
        return snapshot
    return None


def git(*args):
    return subprocess.check_output(["git", *args], text=True, encoding="utf-8", stderr=subprocess.DEVNULL)


def latest_usable_snapshot(processed):
    current = read_snapshot(lambda name: (processed / name).read_text(encoding="utf-8"))
    if current:
        # Retain the original date across consecutive stale runs.
        stamp = current["flags.json"].get("snapshot_as_of")
        if not stamp:
            try:
                stamp = git("log", "-1", "--format=%cI", "--", str(processed / FILES[0])).strip()
            except (OSError, subprocess.SubprocessError):
                pass
        return current, stamp

    # Bootstrap when the checked-in snapshot is already empty. Read every file
    # from the same revision (not the latest nonempty revision of each file).
    try:
        history = git("log", "--first-parent", f"-{HISTORY_LIMIT}", "--format=%H %cI", "--", str(processed / FILES[0]))
    except (OSError, subprocess.SubprocessError):
        return None, None
    for line in history.splitlines():
        revision, stamp = line.split(maxsplit=1)
        previous = read_snapshot(lambda name: git("show", f"{revision}:{(processed / name).as_posix()}"))
        if previous:
            return previous, previous["flags.json"].get("snapshot_as_of") or stamp
    return None, None


def preserve_if_unusable(processed, fetch_status, raw_count, municipal_count):
    failed = not fetch_status.get("success", False)
    partial = bool(fetch_status.get("partial"))
    if municipal_count and not (failed or partial):
        return False
    snapshot, as_of = latest_usable_snapshot(processed)
    if not snapshot:
        return False

    flags = snapshot["flags.json"]
    flags.update({
        "fetch_status": fetch_status,
        "fetch_failed": False,  # There is usable data to render.
        "fetch_partial": partial,
        "raw_contracts_loaded": raw_count,
        "contracts_latest_fetch": municipal_count,
        "snapshot_stale": True,
        "snapshot_as_of": as_of or None,
        "warning": "A coleta atual não pôde substituir a base. Exibindo os últimos dados utilizáveis.",
    })
    for name in FILES:
        path = processed / name
        temp = pathlib.Path(f"{path}.tmp")
        temp.write_text(json.dumps(snapshot[name], ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    return True
