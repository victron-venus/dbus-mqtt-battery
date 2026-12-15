"""Validate the shipped archive rather than importing the source checkout."""

import hashlib
import json
import shutil

# Reviewed test harness: fixed commands and isolated fixture paths; no shell interpolation.
import subprocess  # nosec B404
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest

from scripts import version_plan
from scripts.build_release import build_archive

ROOT = Path(__file__).resolve().parents[1]
TAG = "v" + (ROOT / "version").read_text().strip().removeprefix("v")


@pytest.fixture()
def staged(tmp_path):
    """Return the tree the release workflow packages: the base stamped over placeholders."""
    root = tmp_path / "tree"
    shutil.copytree(
        ROOT,
        root,
        ignore=shutil.ignore_patterns(".git", ".venv*", "__pycache__", "*.pyc", "release-dist"),
    )
    policy = json.loads((root / ".release-policy.json").read_text())
    plan = version_plan.create_plan(TAG.removeprefix("v"), "stable", None, "0" * 40, policy)
    version_plan.sync_versions(root, policy, plan)
    return root


def test_archive_contains_importable_runtime(staged, tmp_path):
    """Require reproducible, version-consistent files and a working extracted import."""
    archive = build_archive(staged, TAG, tmp_path)
    checksum = archive.with_suffix(".gz.sha256").read_text().split()[0]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == checksum
    assert tomllib.loads((staged / "pyproject.toml").read_text())["project"][
        "version"
    ] == TAG.removeprefix("v")
    first_bytes = archive.read_bytes()
    assert build_archive(staged, TAG, tmp_path).read_bytes() == first_bytes
    with tarfile.open(archive) as package:
        assert package.getmember("dbus-mqtt-battery/setup").mode == 0o755
        package.extractall(tmp_path / "extracted", filter="data")
    root = tmp_path / "extracted/dbus-mqtt-battery"
    assert (root / "version").read_text().strip() == TAG
    # Reviewed test harness: fixed commands and isolated fixture paths; no shell interpolation.
    subprocess.run(["bash", "-n", str(root / "setup")], check=True)  # nosec B603, B607
    # Only device-specific libraries are mocked. The package, DVCC module,
    # entrypoint, paho client and version all come from the actual archive.
    smoke = """
import runpy
import sys
import types
for name in ("dbus", "dbus.mainloop", "dbus.mainloop.glib", "gi", "gi.repository", "vedbus"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["dbus.mainloop.glib"].DBusGMainLoop = lambda **kwargs: None
sys.modules["gi.repository"].GLib = types.ModuleType("GLib")
sys.modules["vedbus"].VeDbusService = type("VeDbusService", (), {})
sys.path.insert(0, sys.argv[1])
entry = runpy.run_path(sys.argv[1] + "/dbus-mqtt-battery.py", run_name="package_smoke")
assert entry["VERSION"] == sys.argv[2]
assert entry["create_poll_function"].__module__ == "dbus_mqtt_battery.dbus_utils"
assert "dbus_shared" not in sys.modules
"""
    # Reviewed test harness: fixed commands and isolated fixture paths; no shell interpolation.
    subprocess.run(  # nosec B603
        [sys.executable, "-I", "-c", smoke, str(root), TAG.removeprefix("v")],
        cwd=tmp_path,
        check=True,
    )


def test_release_tag_must_match_version(staged, tmp_path):
    """Reject accidental publication under a different version tag."""
    with pytest.raises(ValueError, match="committed version"):
        build_archive(staged, "v0.0.0", tmp_path)


def test_archive_can_preflight_topology_without_device_libraries_or_checkout(staged, tmp_path):
    """Ship the full opt-in runtime and run its standalone preflight in isolation."""
    archive = build_archive(staged, TAG, tmp_path)
    with tarfile.open(archive) as package:
        names = set(package.getnames())
        required = {
            "dbus-mqtt-battery/dvcc.py",
            "dbus-mqtt-battery/dbus_mqtt_battery/topology.py",
            "dbus-mqtt-battery/dbus_mqtt_battery/telemetry_v2.py",
            "dbus-mqtt-battery/dbus_mqtt_battery/topology_install.py",
        }
        assert required <= names
        assert not any("/tests/" in name or "/examples/" in name for name in names)
        package.extractall(tmp_path / "extracted", filter="data")
    manifest = tmp_path / "operator-topology.json"
    manifest.write_bytes((ROOT / "examples/topology-16s-offline.json").read_bytes())
    installer = tmp_path / "extracted/dbus-mqtt-battery/dbus_mqtt_battery/topology_install.py"
    # Fixed local extracted script and synthetic operator configuration; no shell.
    result = subprocess.run(  # nosec B603
        [sys.executable, "-I", str(installer), str(manifest)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    plan = json.loads(result.stdout)
    assert plan["live_identities_checked"] is False
    assert plan["services"][0]["member_cells"] == [16]
    assert plan["services"][0]["output"] == "offline"
