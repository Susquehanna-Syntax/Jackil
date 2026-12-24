"""python -m unittest scripts.test_check_mfa_sync"""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import check_mfa_sync


class CheckMfaSyncTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.civil = Path(folder.name) / "mfa"
        self.write("views.py", "one")
        self.write("static/keys.js", "two")
        self.enterContext(patch.object(check_mfa_sync, "SEEN", Path(folder.name) / "seen.json"))
        self.enterContext(patch.dict(os.environ, {"CIVIL_MFA_PATH": str(self.civil)}))
        self.check("--accept")

    def write(self, name, text):
        path = self.civil / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, *arguments):
        with redirect_stdout(io.StringIO()) as out:
            code = check_mfa_sync.main(arguments)
        return code, out.getvalue()

    def test_nothing_changed(self):
        self.write("tests.py", "Civil's own")
        self.write("__pycache__/views.pyc", "x")
        self.assertEqual(self.check(), (0, "Nothing new in Civil: 2 files.\n"))

    def test_what_changed_is_named_until_it_is_accepted(self):
        self.write("views.py", "a fix")
        self.write("throttle.py", "three")
        (self.civil / "static/keys.js").unlink()
        code, out = self.check()
        self.assertEqual(code, 1)
        for line in ("views.py (changed)", "throttle.py (new)", "static/keys.js (gone)"):
            self.assertIn(line, out)
        self.check("--accept")
        self.assertEqual(self.check()[0], 0)

    def test_a_wrong_path_is_not_a_pass(self):
        with patch.dict(os.environ, {"CIVIL_MFA_PATH": str(self.civil / "nowhere")}):
            self.assertEqual(self.check()[0], 1)
            self.assertEqual(self.check("--accept")[0], 1)

    def test_without_a_path_it_is_skipped(self):
        with patch.dict(os.environ):
            del os.environ["CIVIL_MFA_PATH"]
            self.assertEqual(self.check()[0], 0)
