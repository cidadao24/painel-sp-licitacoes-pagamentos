"""Offline regression tests for the collector, transform and publication step."""

import json
import os
import pathlib
import re
import runpy
import subprocess
import tempfile
import unittest
from datetime import date
from unittest.mock import patch


ROOT = pathlib.Path(__file__).resolve().parents[1]
PROCESSED = pathlib.Path("data/processed")
RAW = pathlib.Path("data/raw/pncp")
FILES = ("fatos_contratos.json", "fatos_pagamentos.json", "fornecedores.json", "flags.json")
MUNICIPAL = {
    "orgaoEntidade": {"razaoSocial": "MUNICIPIO DE SAO PAULO"}, "unidadeOrgao": {
        "municipioNome": "São Paulo", "ufSigla": "SP",
    }, "objetoContrato": "Contrato de teste", "valorGlobal": 123,
}
FOREIGN = {"orgaoEntidade": {"razaoSocial": "PREFEITURA MUNICIPAL DE CURITIBA"},
           "unidadeOrgao": {"municipioNome": "Curitiba", "ufSigla": "PR"}}


def cmd(*args, check=True):
    return subprocess.run(args, text=True, capture_output=True, check=check)


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        previous = pathlib.Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.temp.name)
        cmd("git", "init", "-b", "main")
        cmd("git", "config", "user.name", "Tester")
        cmd("git", "config", "user.email", "tester@example.invalid")

    def transform(self, records, *, partial=False, success=True):
        save(RAW / "contratos.json", records)
        save(RAW / "status_fetch_success.json", {"success": success, "partial": partial})
        with patch.dict(os.environ, {"CNPJ_ENRICH_LIMIT": "0"}):
            runpy.run_path(str(ROOT / "scripts" / "03_transform_and_flags.py"), run_name="__main__")
        return load(PROCESSED / "flags.json")

    def test_partial_or_empty_keeps_snapshot_and_marks_stale(self):
        initial = self.transform([MUNICIPAL, FOREIGN])
        self.assertEqual(initial["contracts_after_filter"], 1)
        old = load(PROCESSED / "fatos_contratos.json")
        for records, partial in (([FOREIGN], True), ([MUNICIPAL], True), ([], False)):
            flags = self.transform(records, partial=partial, success=bool(records))
            self.assertTrue(flags["snapshot_stale"])
            self.assertFalse(flags["fetch_failed"])
            self.assertEqual(flags["snapshot_as_of"], initial["snapshot_as_of"])
            self.assertEqual(load(PROCESSED / "fatos_contratos.json"), old)
        good = self.transform([{**MUNICIPAL, "valorGlobal": 456}])
        self.assertFalse(good["snapshot_stale"])
        self.assertEqual(load(PROCESSED / "fatos_contratos.json")[0]["valor_contratado"], 456)

    def test_recover_prior_commit_when_current_snapshot_already_empty(self):
        original = self.transform([MUNICIPAL])
        cmd("git", "add", "--", str(PROCESSED))
        cmd("git", "commit", "-m", "Usable snapshot")
        for name in FILES:
            save(PROCESSED / name, {"contracts_after_filter": 0} if name == "flags.json" else [])
        cmd("git", "add", "--", str(PROCESSED))
        cmd("git", "commit", "-m", "Empty snapshot")
        flags = self.transform([FOREIGN], partial=True)
        self.assertTrue(flags["snapshot_stale"])
        self.assertEqual(flags["contracts_after_filter"], 1)
        self.assertEqual(flags["snapshot_as_of"], original["snapshot_as_of"])
        self.assertEqual(len(load(PROCESSED / "fornecedores.json")), 1)

    def test_first_partial_snapshot_is_labeled(self):
        flags = self.transform([FOREIGN, MUNICIPAL], partial=True)
        self.assertEqual(flags["contracts_after_filter"], 1)
        self.assertTrue(flags["fetch_partial"])
        self.assertFalse(flags["snapshot_stale"])
        self.assertIn("parciais", flags["warning"])

    def test_partial_pages_and_skipped_chunks_are_counted(self):
        collector = runpy.run_path(str(ROOT / "scripts" / "02_fetch_pncp.py"))
        fetch = collector["fetch_targeted_contracts"]
        with patch.dict(fetch.__globals__, {"fetch_paginated": lambda *a, **k: ([MUNICIPAL], False, "timeout")}):
            rows, total, failed, _ = fetch(date(2026, 1, 1), date(2026, 1, 28), collector["FetchDiagnostics"]())
        self.assertTrue(rows)
        self.assertEqual((total, failed), (4, 4))

    def test_commit_step_does_not_push_tracked_large_raw_file(self):
        workflow = (ROOT / ".github" / "workflows" / "data-refresh.yml").read_text()
        script = re.search(r"(?m)^      - name: Commitar dados processados\n        shell: bash\n        run: \|\n((?:^ {10}.*\n?|^\n)*)", workflow)[1]
        script = "\n".join(line[10:] for line in script.splitlines())
        save(RAW / "contratos.json", [{"original": True}])
        payments_raw = pathlib.Path("data/raw/sp/placeholder.json")
        payments_raw.parent.mkdir(parents=True)
        save(payments_raw, {"original": True})
        for name in FILES:
            save(PROCESSED / name, [])
        cmd("git", "add", ".")
        cmd("git", "commit", "-m", "Initial snapshot")
        cmd("git", "init", "--bare", "origin.git")
        cmd("git", "remote", "add", "origin", str(pathlib.Path("origin.git").resolve()))
        cmd("git", "push", "-u", "origin", "main")
        with (RAW / "contratos.json").open("wb") as f:
            f.truncate(139_000_000)
        save(payments_raw, {"rewritten": True})
        save(PROCESSED / "flags.json", {"updated": True})
        cmd("bash", "-eo", "pipefail", "-c", script)
        changed = cmd("git", "diff", "--name-only", "origin/main^", "origin/main").stdout.splitlines()
        self.assertEqual(changed, ["data/processed/flags.json"])
        self.assertEqual((RAW / "contratos.json").stat().st_size, 139_000_000)
        self.assertEqual(load(payments_raw), {"rewritten": True})
        published = cmd("git", "rev-parse", "origin/main").stdout.strip()
        self.assertEqual(json.loads(cmd("git", "show", f"{published}:{payments_raw}").stdout), {"original": True})
        self.assertEqual(json.loads(cmd("git", "show", f"{published}:{RAW / 'contratos.json'}").stdout), [{"original": True}])

        # Our collector checkout still points to its initial revision. An
        # independent publication advanced main, so this snapshot must not win.
        save(PROCESSED / "flags.json", {"stale_update": True})
        stale = cmd("bash", "-eo", "pipefail", "-c", script, check=False)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("main avançou", stale.stdout)
        self.assertEqual(cmd("git", "rev-parse", "origin/main").stdout.strip(), published)
        with (PROCESSED / "flags.json").open("wb") as f:
            f.truncate(105_000_000)
        blocked = cmd("bash", "-eo", "pipefail", "-c", script, check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("excede o limite", blocked.stdout)
        self.assertEqual(cmd("git", "rev-parse", "origin/main").stdout.strip(), published)


if __name__ == "__main__":
    unittest.main()
