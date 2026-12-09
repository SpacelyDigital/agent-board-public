"""An export and both Mac editions must agree about the source that was built."""

import hashlib
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

import build_release
from build_support import AppConfiguration
import prepare_source


class SourceProvenanceTests(unittest.TestCase):
    def test_export_verifies_exact_bytes_modes_file_set_and_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            first = root / "engine.py"
            first.write_bytes(b"print(1)\n")
            other = root / "tests" / "workflow.py"
            other.parent.mkdir()
            other.write_bytes(b"pass\n")
            other.chmod(0o755)
            (root / "private-note.txt").write_text("Private test note.")
            with patch.object(prepare_source, "source_names", return_value=["engine.py", "tests/workflow.py"]):
                saved, receipt = prepare_source.export(root)
                proof = prepare_source.source_identity(saved, frozen=True)
                self.assertEqual(receipt["source_manifest_sha256"], proof["source_manifest_sha256"])
                self.assertEqual(proof["source_files"], 2)
                self.assertFalse((saved / "private-note.txt").exists())
                manifest = saved / "SOURCE-MANIFEST.json"
                self.assertEqual(hashlib.sha256(manifest.read_bytes()).hexdigest(), proof["source_manifest_sha256"])
                (saved / "tests/workflow.py").chmod(0o644)
                with self.assertRaisesRegex(ValueError, "Frozen source files differ"):
                    prepare_source.source_identity(saved, frozen=True)
                (saved / "tests/workflow.py").chmod(0o755)
                (saved / "engine.py").write_bytes(b"print(2)\n")
                with self.assertRaisesRegex(ValueError, "Frozen source files differ"):
                    prepare_source.source_identity(saved, frozen=True)
                (saved / "engine.py").write_bytes(first.read_bytes())
                (saved / "BUILD-RECEIPT.json").write_text(json.dumps({**receipt, "source_manifest_sha256": "0" * 64}))
                with self.assertRaisesRegex(ValueError, "receipt|RECEIPT"):
                    prepare_source.source_identity(saved, frozen=True)
                (saved / "BUILD-RECEIPT.json").write_text(json.dumps(receipt))
                with patch.object(prepare_source, "source_names", return_value=["engine.py"]):
                    with self.assertRaisesRegex(ValueError, "Frozen source files differ"):
                        prepare_source.source_identity(saved, frozen=True)
                (saved / "engine.py").unlink()
                (saved / "engine.py").symlink_to(first)
                with self.assertRaisesRegex(ValueError, "substituted"):
                    prepare_source.source_identity(saved, frozen=True)

    def test_direct_skip_build_rejects_stale_bundle_before_packaging(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = AppConfiguration("local.agentboard.display", "0.2.5", "123")
            args, _ = build_release.parse_arguments(["--version", config.version, "--build-number",
                                                      config.build_number, "--skip-build"])
            app = root / "build/Agent Board.app"
            header = {"CFBundleShortVersionString": config.version, "CFBundleVersion": config.build_number,
                      "AgentBoardLocalSourcesOnly": True}
            for bundle, ident in ((app, config.bundle_id),
                                  (app / "Contents/Helpers/AgentBoardCollector.app", config.helper_id)):
                (bundle / "Contents").mkdir(parents=True)
                info = dict(CFBundleIdentifier=ident, **header)
                (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
            identity = {"source_files": 200, "source_manifest_sha256": "a" * 64}
            with patch.object(build_release, "ROOT", root), patch.object(build_release, "source_identity", return_value=identity), \
                    patch.object(build_release, "parse_arguments", return_value=(args, config)), \
                    patch.object(build_release, "run", side_effect=AssertionError("Premature native tool run")):
                with self.assertRaisesRegex(ValueError, "does not identify"):
                    build_release.main()
                self.assertFalse((root / "dist").exists())
                info = dict(CFBundleIdentifier=config.bundle_id, AgentBoardSourceManifestSHA256="a" * 64, **header)
                (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
                prepare_source.verify_app_source(app, identity["source_manifest_sha256"])

    def test_direct_policy_required_on_app_and_helper(self):
        with tempfile.TemporaryDirectory() as temp:
            app = Path(temp) / "Agent Board.app"
            config = AppConfiguration("local.agentboard.display", "0.2.5", "123")
            helper = app / "Contents/Helpers/AgentBoardCollector.app"
            for bundle, ident in ((app, config.bundle_id), (helper, config.helper_id)):
                (bundle / "Contents").mkdir(parents=True, exist_ok=True)
                metadata = {"CFBundleIdentifier": ident, "CFBundleShortVersionString": "0.2.5",
                            "CFBundleVersion": "123", "AgentBoardLocalSourcesOnly": True}
                (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps(metadata))
            build_release.verify_release_identity(app, config)
            for bundle in (helper, app):
                plist = bundle / "Contents/Info.plist"
                original = plist.read_bytes()
                metadata = plistlib.loads(original)
                del metadata["AgentBoardLocalSourcesOnly"]
                plist.write_bytes(plistlib.dumps(metadata))
                with self.assertRaisesRegex(ValueError, "local source policy"):
                    build_release.verify_release_identity(app, config)
                plist.write_bytes(original)

    def test_all_python_regression_tests_are_in_the_export_allowlist(self):
        root = prepare_source.ROOT
        tests = {item.name for item in (root / "tests").glob("test_*.py")}
        self.assertTrue(tests <= set(prepare_source.TESTS), f"Missing test files: {sorted(tests - set(prepare_source.TESTS))}")
