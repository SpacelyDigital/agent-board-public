"""Launch the local coding and visible-window collector."""

import sys
import os
import json
import plistlib
from pathlib import Path


def sandbox_build_required():
    """Read the policy embedded in the signed sandbox helper, not its argv."""
    if not getattr(sys, "frozen", False):
        return False
    contents = Path(sys.executable).parent.parent
    bundle_requires_sandbox = False
    if contents.name == "Contents" and (contents / "Info.plist").is_file():
        try:
            info = plistlib.loads((contents / "Info.plist").read_bytes())
            bundle_requires_sandbox = info.get("AgentBoardSandboxed") is True
        except (OSError, ValueError, TypeError, AttributeError):
            raise SystemExit("The packaged collector policy is invalid.") from None
        # PyInstaller's _MEIPASS aliases this resource through Frameworks. Read
        # its regular signed resource directly, without weakening link checks.
        policy = contents / "Resources/sandbox-collector-policy.json"
    else:
        policy = Path(sys._MEIPASS) / "sandbox-collector-policy.json"
    if not policy.exists() and not policy.is_symlink():
        if bundle_requires_sandbox:
            raise SystemExit("The packaged collector policy is missing.")
        return False
    if policy.is_symlink() or not policy.is_file() or policy.stat().st_size > 1024:
        raise SystemExit("The packaged collector policy is invalid.")
    try:
        value = json.loads(policy.read_text(encoding="utf-8"))
        if (value != {"version": 1, "sandbox_required": True}
                or type(value["version"]) is not int
                or value["sandbox_required"] is not True):
            raise ValueError
    except (OSError, ValueError, UnicodeError):
        raise SystemExit("The packaged collector policy is invalid.") from None
    return True


def main():
    if sandbox_build_required():
        os.environ["AGENT_BOARD_SANDBOX"] = "1"
    # Store presentation is also signed configuration. An inherited shell flag
    # cannot change which support/payment controls this bundle exposes.
    os.environ.pop("AGENT_BOARD_STORE_PROFILE", None)
    if getattr(sys, "frozen", False):
        os.environ.pop("AGENT_BOARD_LOCAL_SOURCES_ONLY", None)
        info_path = Path(sys.executable).parent.parent / "Info.plist"
        try:
            info = plistlib.loads(info_path.read_bytes())
            if info.get("AgentBoardLocalSourcesOnly") is True:
                os.environ["AGENT_BOARD_LOCAL_SOURCES_ONLY"] = "1"
            elif "AgentBoardLocalSourcesOnly" in info and type(info["AgentBoardLocalSourcesOnly"]) is not bool:
                raise ValueError
            if info.get("AgentBoardStoreDistribution") is True:
                if (info.get("AgentBoardSandboxed") is not True
                        or info.get("AgentBoardStoreSupportStrategy") not in {"hidden", "us-external"}):
                    raise ValueError
                os.environ["AGENT_BOARD_STORE_PROFILE"] = "1"
                os.environ["AGENT_BOARD_SANDBOX"] = "1"
        except (OSError, ValueError, TypeError, AttributeError):
            raise SystemExit("The packaged collector distribution profile is invalid.") from None
    if sys.argv[1:2] in (
            ["--read-claude-usage"], ["--read-projects"], ["--read-claude-chats"], ["--authorize-claude"],
            ["--reader-watchdog"], ["--reader-launch"]):
        # A sandbox build must never fall back to saved credentials or spawn
        # a provider executable, even if a helper mode is invoked directly.
        if os.environ.get("AGENT_BOARD_SANDBOX") == "1":
            raise SystemExit("This account helper is unavailable in the sandbox preview.")
        raise SystemExit("This account helper is unavailable in this edition.")
    if os.getpgid(0) != os.getpid():
        os.setsid()
    from server import main as run_server
    run_server()


if __name__ == "__main__":
    main()
