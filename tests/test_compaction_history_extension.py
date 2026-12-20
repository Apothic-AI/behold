"""The companion Pi extension: what it writes at a compaction and at the next assistant turn, and that a
failure never escapes into Pi. The TypeScript runs under node's type stripping, as the fleet's other
extension gates do."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

from tests import isolation  # noqa: F401  (fail-closed guard for this process)
from tests.helpers import ROOT

EXTENSION_URL = pathlib.Path(ROOT, "pi-extension", "compaction-history.ts").as_uri()
NODE = shutil.which("node")
DRIVER = open(os.path.join(os.path.dirname(__file__), "node", "compaction_history_driver.mjs"), encoding="utf-8").read()


class CompactionHistoryExtensionTests(unittest.TestCase):
    @unittest.skipUnless(NODE, "node is not installed")
    def test_the_extension_contract_holds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            driver = os.path.join(tmp, "driver.mjs")
            with open(driver, "w", encoding="utf-8") as fh:
                fh.write("const MODULE = %s;\n" % json.dumps(EXTENSION_URL) + DRIVER)
            proc = subprocess.run([NODE, "--experimental-strip-types", driver], capture_output=True,
                                  text=True, timeout=120, cwd=tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"^ok \d+ checks")


if __name__ == "__main__":
    unittest.main()
