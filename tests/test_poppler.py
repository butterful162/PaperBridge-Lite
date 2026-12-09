import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import setup_local


class PopplerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root/"local-tools.json"
        self.first = self.root/"first tools/pdftoppm.exe"
        self.second = self.root/"second tools/pdftoppm.exe"
        for path in (self.first,self.second):
            path.parent.mkdir()
            path.touch()
        env = {"PATH":os.pathsep.join(str(p.parent) for p in (self.first,self.second))}
        for fixture in (patch.dict(os.environ,env,clear=True),patch.object(setup_local,"HERE",self.root)):
            fixture.start()
            self.addCleanup(fixture.stop)

    def transport(self, args, **kwargs):
        return subprocess.CompletedProcess(args,0,b"",b"pdftoppm version 26.07.0\n")

    def test_legacy_stale_falls_back_to_first_valid_path(self):
        self.config.write_text(json.dumps({"pdftoppm":str(self.root/"missing.exe")}))
        with patch.object(setup_local.subprocess,"run",side_effect=self.transport) as run:
            result = setup_local.discover_poppler()
        self.assertEqual((result.path,result.version,result.source),(self.first,"26.07.0","PATH"))
        run.assert_called_once()
        executable, option = run.call_args.args[0]
        self.assertEqual((Path(executable),option),(self.first.resolve(),"-v"))
        self.assertEqual(run.call_args.kwargs["timeout"],10)

    def test_bad_explicit_override_or_install_never_falls_back(self):
        self.config.write_text(json.dumps({"pdftoppm_explicit":str(self.root/"missing.exe")}))
        with patch.object(setup_local.subprocess,"run") as run:
            with self.assertRaisesRegex(ValueError,"install.ps1 -PopplerExe"):
                setup_local.discover_poppler()
            run.assert_not_called()
        with (patch.dict(os.environ,{"PAPERBRIDGE_POPPLER":str(self.first)}),
              patch.object(setup_local.subprocess,"run",side_effect=OSError("invalid PE")) as run):
            with self.assertRaisesRegex(ValueError,"Correct or unset"):
                setup_local.discover_poppler()
            run.assert_called_once()

    def test_path_rejects_wrong_binary_and_tries_next(self):
        outcomes = [subprocess.CompletedProcess([],0,b"fake",b""),self.transport([],check=True)]
        with patch.object(setup_local.subprocess,"run",side_effect=outcomes) as run:
            self.assertEqual(setup_local.discover_poppler().path,self.second)
        self.assertEqual(run.call_count,2)
