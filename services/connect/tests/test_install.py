"""Verify the installer keeps receiver state separate from managed runtimes."""

import importlib.util
import io
import json
from pathlib import Path
import platform
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch


@unittest.skipUnless(importlib.util.find_spec("aixand_filesystem"), "Managed installer dependencies are required")
class InstallerTests(unittest.TestCase):
    def test_upgrade_retains_settings_and_an_earlier_interpreter(self):
        import companion_install as installer

        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch)
            root, project = work / "installed", work / "project"
            project.mkdir()

            def bundle(version):
                path = work / version
                interpreter = path / installer.PYTHON
                interpreter.parent.mkdir(parents=True)
                interpreter.write_bytes(version.encode())
                (path / "bin").mkdir()
                (path / "companion.pyz").write_bytes(b"fixture")
                (path / "install.py").write_bytes(b"fixture installer")
                (path / "runtime.json").write_text(json.dumps(dict(connect=version, platform=platform.system(),
                                                                   arch=platform.machine(), installer=1)))
                return path

            older = bundle("0.1.0-alpha.3")
            newer = bundle("0.1.0-alpha.4")
            with redirect_stdout(io.StringIO()), patch.object(installer, "BUNDLE", older):
                installer.main(["--install-dir", str(root), "--bind", "100.64.1.2", "--project-root", str(project)])
            settings = (root / installer.SETTINGS).read_bytes()
            (root / "state").mkdir()
            (root / "state/pairing").write_text("retained")

            with redirect_stdout(io.StringIO()), patch.object(installer, "BUNDLE", newer):
                installer.main(["--install-dir", str(root)])
                installer.main(["--install-dir", str(root)])
            self.assertEqual((root / installer.SETTINGS).read_bytes(), settings)
            self.assertEqual((root / "state/pairing").read_text(), "retained")
            versions = sorted((root / "versions").iterdir())
            self.assertEqual([version.name.split("-")[1] for version in versions], ["alpha.3", "alpha.4"])
            self.assertEqual((versions[0] / installer.PYTHON).read_bytes(), b"0.1.0-alpha.3")
            launcher = root / ("aixand-connect.cmd" if installer.WINDOWS else "aixand-connect")
            self.assertIn(versions[1].name, launcher.read_text())
