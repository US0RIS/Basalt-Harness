"""Cross-platform regressions for trusted-root paths and resolver-independent validation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.secure_fs import read_bytes, replace_bytes
from harness.web import FetchError, resolve_safe


class PlatformPaths(unittest.TestCase):
    def test_trusted_root_alias_not_descendant_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "real"
            real.mkdir()
            alias = base / "alias"
            try:
                alias.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"directory symlinks unavailable: {exc}")
            (real / "data").write_bytes(b"old")
            self.assertEqual(read_bytes(alias, alias / "data"), b"old")
            self.assertEqual(read_bytes(alias, real.resolve() / "data"), b"old")
            replace_bytes(alias, alias / "data", b"new", expected=b"old")
            self.assertEqual((real / "data").read_bytes(), b"new")
            (real / "link").symlink_to(real / "data")
            with self.assertRaises((OSError, ValueError)):
                read_bytes(alias, alias / "link")


class AddressParsing(unittest.TestCase):
    def test_ambiguous_numeric_ipv4_never_resolves(self):
        with patch("harness.web.socket.getaddrinfo") as dns:
            for host in ("0177.0.0.1", "0x7f000001", "127.1", "2130706433"):
                with self.subTest(host=host), self.assertRaises(FetchError):
                    resolve_safe(host, 80, [])
            dns.assert_not_called()
