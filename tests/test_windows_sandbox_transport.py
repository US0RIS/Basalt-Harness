import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET
from harness.sandbox import SandboxManager, WindowsSandboxProvider, ExecSpec
from harness.windows_sandbox import sandbox_xml, stage_files


class WindowsSandboxTransportTests(unittest.TestCase):
    def test_xml_has_only_narrow_mappings_and_disables_host_redirection(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            xml=ET.fromstring(sandbox_xml(root/"in&put",root/"output",4096))
            for key in ("Networking","vGPU","AudioInput","VideoInput","PrinterRedirection","ClipboardRedirection"):
                self.assertEqual(xml.findtext(key),"Disable")
            self.assertEqual(xml.findtext("ProtectedClient"),"Enable")
            self.assertEqual([m.findtext("ReadOnly") for m in xml.findall("MappedFolders/MappedFolder")],["true","false"])
            self.assertIn("in&put",xml.findtext("MappedFolders/MappedFolder/HostFolder"))

    def test_stage_excludes_private_data_and_enforces_budget(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            src=root/"workspace"; src.mkdir()
            (src/"file.txt").write_text("input")
            private=src/".harness"; private.mkdir()
            (private/"secret").write_text("private")
            stage_files(src,root/"staged",excluded=(private,))
            self.assertEqual((root/"staged"/"file.txt").read_text(),"input")
            self.assertFalse((root/"staged"/".harness").exists())
            with self.assertRaises(ValueError):
                stage_files(src,root/"too-small",max_bytes=2)

    def test_not_auto_selected_or_reported_strong(self):
        self.assertNotIn("windows_sandbox",SandboxManager.ORDER)
        p=WindowsSandboxProvider(Path("."),{})
        self.assertFalse(p.available()[0])
        self.assertEqual(p.iso.level,"limited")
        self.assertFalse(p.iso.verified)

    def test_writable_workspace_is_refused_before_launch(self):
        p=WindowsSandboxProvider(Path("."),{})
        with patch.object(p,"available",return_value=(True,"")), patch("harness.sandbox.run_capped") as run:
            r=p.run(ExecSpec("python","pass",Path("."),Path("."),workspace_writable=True))
            self.assertEqual(r.status,"sandbox_error")
            run.assert_not_called()
