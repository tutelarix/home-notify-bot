"""
Run the offline WebRTC player fixture when Node.js is available.
"""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_webrtc_player_browser_behaviour() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the offline WebRTC player tests")
    fixture = Path(__file__).with_suffix(".cjs")
    result = subprocess.run(
        [node, "--test", str(fixture)],
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
