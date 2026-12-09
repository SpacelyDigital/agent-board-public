#!/usr/bin/env python3
"""Create an inspected, private source snapshot. Never uploads anything."""

import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import time

ROOT = Path(__file__).resolve().parent
TOP_LEVEL = (
    ".gitignore", "README.md", "PRIVACY.md", "DISTRIBUTION.md", "HARDENING.md", "REAL_ENVIRONMENT_TEST_PLAN.md",
    "APP_STORE_READINESS.md", "APP_STORE_PACKAGING.md", "ENGINEERING_CHECKPOINT.json",
    "MacApp.swift", "CollectorRuntime.swift", "ClaudeChatStatus.swift", "ChatGPTChatStatus.swift", "server.py", "board_store.py",
    "codex_source.py", "claude_source.py", "claude_project_source.py",
    "chatgpt_source.py", "chatgpt_status.py", "chatgpt_monitor.py", "chatgpt_reply_source.py",
    "claude_chat_source.py", "claude_chat_monitor.py",
    "chat_links.py", "usage_source.py", "collector_entry.py", "install.py",
    "privacy_network.py", "source_access.py", "sandbox_sources.py",
    "entitlements/sandbox-app.plist", "entitlements/sandbox-helper.plist", "entitlements/sandbox-collector-policy.json",
    "build_support.py", "build_release.py", "build_store.py", "bootstrap_build.py", "requirements-build.txt", "prepare_source.py", "THIRD_PARTY.md",
    "privacy/PrivacyInfo.xcprivacy", "privacy/CollectorPrivacyInfo.xcprivacy",
    "assets/AgentBoard.icns", "tools/build_icon.swift", "tools/review_samples.py", "static/about/store.html",
    "tools/generate_alert_sounds.py", "static/sounds/README.md",
    "store-listing/README.md", "store-listing/APP_STORE_METADATA.md", "store-listing/PRIVACY_ANSWERS.md",
    "store-listing/REVIEW_NOTES.md", "store-listing/REVIEW_SAMPLES.md", "store-listing/site/privacy.html", "store-listing/site/direct-privacy.html", "store-listing/site/support.html", "store-listing/site/site.css",
)
TESTS = (
    "test_board.py", "test_board_write_budget.py", "collector_disk_budget.py", "test_chat_links.py", "test_claude.py", "test_claude_project.py", "test_claude_project_retry.py", "test_project_fresh_status.py",
    "test_codex.py", "test_usage.py", "test_display_access.py", "fixture_control.py", "native_runtime_smoke.py",
    "test_adapter_redteam.py", "test_http_security.py", "test_store_redteam.py",
    "reader_lifetime_smoke.py", "privacy_network_smoke.py", "stress_browser.py", "stress_browser.cjs",
    "stress_browser.md", "native_state_smoke.py", "native_notification_smoke.py",
    "native_parent_lifetime_smoke.py", "native_navigation_smoke.py", "native_menu_recovery_smoke.py",
    "native_sample_login_smoke.py", "native_sample_preferences_smoke.py",
    "packaged_workflow_smoke.py", "packaged_workflow_smoke.cjs",
    "test_history_notifications.py", "native_history_notification_smoke.py",
    "test_privacy_network.py", "test_sandbox_policy.py", "test_claude_large_records.py",
    "native_sandbox_smoke.py", "SandboxRuntimeProof.swift",
    "native_chat_link_smoke.py",
    "build_native_ui_fixture.py",
    "test_native_launch_cleanup.py", "test_source_opt_in.py",
    "test_sandbox_grant_health.py",
    "test_store_support.py", "native_store_support_smoke.py",
    "test_store_packaging.py", "test_store_branding.py", "test_store_privacy.py", "test_sample_board.py", "test_codex_history_store.py", "test_codex_history_verification.py", "test_codex_sqlite_snapshot.py", "test_source_discovery.py",
    "test_local_quota.py", "test_local_quota_workflow.py", "local_quota_mod_smoke.mjs", "local_quota_ui_smoke.cjs", "source_revocation_ui_smoke.cjs", "test_review_samples.py",
    "focus_retention_ui_smoke.cjs", "theme_compatibility_ui_smoke.cjs",
    "native_log_storage_smoke.py",
    "native_startup_wait_smoke.py",
    "test_alert_sounds.py", "native_alert_sounds_smoke.py", "alert_sounds_ui_smoke.cjs",
    "test_claude_desktop_chats.py", "ClaudeChatStatusProof.swift", "ChatGPTChatStatusProof.swift",
    "test_desktop_identity_migration.py", "test_chatgpt_catalog.py", "test_chatgpt_status.py", "test_chatgpt_monitor.py",
    "test_claude_chat_source.py", "test_claude_chat_monitor.py", "test_chatgpt_reply_source.py",
    "test_collector_recovery.py", "test_release_provenance.py",
    "codex_concurrent_workflow.py", "process_tree_resources.py",
)
SENSITIVE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    r"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}|"
    r"\bsk-(?:ant-|proj-)[A-Za-z0-9_-]{20,}|" + "/" + r"Users/[A-Za-z0-9][A-Za-z0-9._-]{0,80}/"
)


def regular_input(root, relative):
    path = root / relative
    if (not path.is_file() or not path.resolve().is_relative_to(root)
            or any(item.is_symlink() for item in (path, *path.parents) if item.is_relative_to(root))):
        raise ValueError(f"Missing or substituted source file: {relative}")
    return path


def source_names(root):
    from install import RUNTIME_FILES
    inventory = json.loads(regular_input(root, "licenses/provenance.json").read_bytes())
    notices = {"licenses/README.md", "licenses/provenance.json"}
    for entry in inventory["files"]:
        name = Path(entry["file"])
        if name.is_absolute() or ".." in name.parts:
            raise ValueError("Invalid license inventory path.")
        notices.add((Path("licenses") / name).as_posix())
    actual = {p.relative_to(root).as_posix() for p in (root / "licenses").rglob("*") if p.is_file() or p.is_symlink()}
    if actual != notices:
        raise ValueError("License folder differs from its reviewed inventory.")
    return sorted(set(TOP_LEVEL) | set(RUNTIME_FILES) | {"tests/" + name for name in TESTS}
                  | {"static/icons/README.md"} | notices)


def manifest_bytes(root, captured=None):
    records = []
    for name in source_names(root):
        source = regular_input(root, name)
        content = source.read_bytes()
        if SENSITIVE.search(content.decode("utf-8", errors="ignore")):
            raise ValueError(f"Review potential private content before export: {name}")
        mode = 0o755 if source.stat().st_mode & 0o111 else 0o644
        if captured is not None:
            captured[name] = (content, mode)
        records.append({"path": name, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(), "mode": mode})
    result = {"source_files": len(records), "automated_private_content_scan": "passed",
              "publication": "not uploaded", "open_source_license": "not selected", "files": records}
    return (json.dumps(result, indent=2) + "\n").encode()


def source_identity(root, *, frozen):
    root = root.resolve()
    manifest = manifest_bytes(root)
    identity = {"source_files": len(json.loads(manifest)["files"]),
                "source_manifest_sha256": hashlib.sha256(manifest).hexdigest()}
    if frozen:
        if regular_input(root, "SOURCE-MANIFEST.json").read_bytes() != manifest:
            raise ValueError("Frozen source files differ from SOURCE-MANIFEST.json. Export again from the intended revision.")
        receipt = json.loads(regular_input(root, "BUILD-RECEIPT.json").read_bytes())
        if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in identity.items()):
            raise ValueError("BUILD-RECEIPT.json does not identify this source manifest.")
    return identity


def verify_app_source(app, digest):
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    if info.get("AgentBoardSourceManifestSHA256") != digest:
        raise ValueError("The app does not identify this source manifest. Rebuild from the frozen source.")


def export(root):
    captured = {}
    manifest = manifest_bytes(root, captured)
    destination = root / ".local/source-exports" / (time.strftime("%Y%m%d-%H%M%S") + "-" + str(time.time_ns()))
    destination.mkdir(parents=True, mode=0o700)
    for name, (content, mode) in captured.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(mode)
    (destination / "SOURCE-MANIFEST.json").write_bytes(manifest)
    receipt = {"product": "Agent Board", "kind": "source snapshot", "source_files": len(captured),
               "source_manifest_sha256": hashlib.sha256(manifest).hexdigest()}
    (destination / "BUILD-RECEIPT.json").write_text(json.dumps(receipt, indent=2) + "\n")
    source_identity(destination, frozen=True)
    return destination, receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", type=Path, metavar="SOURCE_DIRECTORY",
                        help="Check the source files and their manifest against the receipt in this directory.")
    args = parser.parse_args()
    if args.verify:
        print(json.dumps(source_identity(args.verify, frozen=True)))
    else:
        destination, receipt = export(ROOT)
        print(json.dumps({"path": str(destination), **receipt, "scan": "passed", "uploaded": False}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(str(error))
