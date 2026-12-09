"""Preflight and install explicitly configured series services without restarting them."""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import types
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Executing this file must not import the package's D-Bus runtime before preflight.
if not __package__:
    _root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(_root))
    _package = types.ModuleType("dbus_mqtt_battery")
    _package.__path__ = [str(_root / "dbus_mqtt_battery")]
    sys.modules["dbus_mqtt_battery"] = _package

from dbus_mqtt_battery.topology import (
    ChainTopology,
    decode_manifest,
    read_manifest_bytes,
)

REGISTRY_FILENAME = "topology-services.json"

DEFAULT_PACKAGE_ROOT = Path("/data/dbus-mqtt-battery")


@dataclass(frozen=True)
class ServicePlan:
    """One validated service and its fully quoted launcher."""

    name: str
    chain_id: str
    suffix: str
    instance: int
    cells: tuple[int, ...]
    output: str
    charge_voltage_limit: float | None
    system_voltage_limit: float | None
    snapshot: Path
    run: str
    log_run: str


@dataclass(frozen=True)
class InstallPlan:
    """Complete plan; construction does not mutate installation state."""

    manifest: Path
    manifest_sha256: str
    manifest_bytes: bytes
    package_root: Path
    service_root: Path
    log_root: Path
    services: tuple[ServicePlan, ...]
    live_checked: bool

    def summary(self) -> dict:
        """Describe topology changes without printing broker settings or launcher text."""
        return {
            "manifest": str(self.manifest),
            "manifest_sha256": self.manifest_sha256,
            "live_identities_checked": self.live_checked,
            "services": [
                {
                    "name": service.name,
                    "chain": service.chain_id,
                    "dbus_suffix": service.suffix,
                    "device_instance": service.instance,
                    "member_cells": service.cells,
                    "output": service.output,
                    "charge_voltage_limit": service.charge_voltage_limit,
                    "system_voltage_limit": service.system_voltage_limit,
                }
                for service in self.services
            ],
            "restarts": "Existing services are not restarted by this installer",
        }


def _registry(package_root: Path) -> dict:
    path = package_root / REGISTRY_FILENAME
    if path.is_symlink():
        raise ValueError("topology ownership registry must not be a symlink")
    if not path.exists():
        return {}
    document = json.loads(path.read_text())
    if (
        not isinstance(document, dict)
        or document.get("config_version") != 1
        or not isinstance(document.get("services"), dict)
    ):
        raise ValueError("invalid topology ownership registry")
    services = document["services"]
    if any(
        re.fullmatch(r"dbus-mqtt-chain-[a-z][a-z0-9_-]{0,63}", name) is None
        or not isinstance(value, dict)
        for name, value in services.items()
    ):
        raise ValueError("invalid owned topology service name")
    return services


def _runner_identity(path: Path) -> tuple[str | None, int | None]:
    """Read legacy launcher argv as data; never execute or source a launcher."""
    tokens = shlex.split(path.read_text())
    result: list[str | int | None] = []
    for flag in ("--service-suffix", "--instance"):
        try:
            value = tokens[tokens.index(flag) + 1]
            result.append(int(value) if flag == "--instance" else value)
        except (ValueError, IndexError):
            result.append(None)
    return result[0], result[1]  # type: ignore[return-value]


def live_battery_identities() -> dict[str, int]:
    """Read live battery identities; inability to complete the check aborts apply."""
    import dbus  # Imported only for explicitly requested live preflight or apply.

    try:
        bus = dbus.SystemBus()
        result = {}
        for name in bus.list_names():
            if not name.startswith("com.victronenergy.battery."):
                continue
            item = bus.get_object(name, "/DeviceInstance")
            instance = dbus.Interface(item, "com.victronenergy.BusItem").GetValue(timeout=5)
            result[str(name).removeprefix("com.victronenergy.battery.")] = int(instance)
        return result
    except Exception as error:
        raise RuntimeError(
            "live battery identity check failed; retry after D-Bus is available"
        ) from error


def _check_service_files(target: Path, log_dir: Path, snapshot: Path) -> None:
    files = (target / "run", target / "log/run", target / ".topology-ready", snapshot)
    directories = (target, target / "log", log_dir)
    for path in (*directories, *files):
        if path.is_symlink():
            raise ValueError(f"refusing symlink in installation path: {path}")
    for path in files:
        if path.exists() and not path.is_file():
            raise ValueError(f"launcher path is not a regular file: {path}")
    for path in directories:
        if path.exists() and not path.is_dir():
            raise ValueError(f"service path is not a directory: {path}")


def _check_paths(
    package_root: Path,
    service_root: Path,
    log_root: Path,
    services: Sequence[ServicePlan],
) -> None:
    """Reject paths that could redirect writes or replace an unrelated service."""
    if package_root.is_symlink() or (package_root / "service").is_symlink():
        raise ValueError("package and persistent service roots must not be symlinks")
    for service in services:
        name = service.name
        target = package_root / "service" / name
        _check_service_files(target, log_root / name, service.snapshot)
        link = service_root / name
        if link.is_symlink():
            if link.resolve() != target.resolve():
                raise ValueError(f"service link belongs to another installation: {name}")
        elif link.exists():
            raise ValueError(f"refusing to replace a real supervised service directory: {name}")


def build_plan(
    manifest: Path,
    *,
    package_root: Path = DEFAULT_PACKAGE_ROOT,
    service_root: Path = Path("/service"),
    log_root: Path = Path("/var/log"),
    options_dir: Path = Path("/data/setupOptions/dbus-mqtt-battery"),
    live_identities: dict[str, int] | None = None,
) -> InstallPlan:
    """Validate every member and collision before returning any writable plan."""
    if not manifest.is_absolute() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError("topologyFile must name an absolute regular file, not a symlink")
    manifest = manifest.resolve()
    if manifest.is_relative_to(package_root.resolve()):
        raise ValueError("keep topology configuration outside the overlaid package directory")
    payload = read_manifest_bytes(manifest)
    digest = hashlib.sha256(payload).hexdigest()
    chains = decode_manifest(payload)
    owned = _registry(package_root)
    broker = _broker(options_dir)
    services = [_service_plan(chain, package_root, log_root, broker, digest) for chain in chains]
    names = {service.name for service in services}
    retired = set(owned) - names
    if retired:
        raise ValueError(
            "explicitly retire removed topology services before applying: "
            + ", ".join(sorted(retired))
        )
    _check_paths(package_root, service_root, log_root, services)
    _check_identity_conflicts(package_root, owned, services, live_identities)
    return InstallPlan(
        manifest,
        digest,
        payload,
        package_root,
        service_root,
        log_root,
        tuple(services),
        live_identities is not None,
    )


def _broker(options_dir: Path) -> str:
    """Read the single-line broker option, defaulting to the local address."""
    broker_path = options_dir / "broker"
    broker = broker_path.read_text().strip() if broker_path.exists() else "127.0.0.1"
    if not broker or "\n" in broker or "\x00" in broker:
        raise ValueError("broker must be one nonempty value")
    return broker


def _service_plan(
    chain: ChainTopology, package_root: Path, log_root: Path, broker: str, digest: str
) -> ServicePlan:
    """Render one fully quoted launcher and logging run script for a chain."""
    name = f"dbus-mqtt-chain-{chain.id}"
    snapshot = package_root / "service" / name / f"topology-{digest}.json"
    argv = [
        "python3",
        "dbus-mqtt-battery.py",
        "--broker",
        broker,
        "--topology",
        str(snapshot),
        "--chain",
        chain.id,
    ]
    return ServicePlan(
        name,
        chain.id,
        chain.service_suffix,
        chain.device_instance,
        tuple(member.cells for member in chain.members),
        chain.output,
        (
            chain.protection_profile.cell_max_voltage * chain.total_cells
            if chain.protection_profile
            else None
        ),
        chain.system_voltage_limit,
        snapshot,
        "#!/bin/sh\nexec 2>&1\ncd "
        + shlex.quote(str(package_root))
        + " || exit 1\nexec "
        + shlex.join(argv)
        + "\n",
        "#!/bin/sh\nexec 2>&1\nexec "
        + shlex.join(["multilog", "t", "s25000", "n4", str(log_root / name)])
        + "\n",
    )


def _check_identity_conflicts(
    package_root: Path,
    owned: dict[str, Any],
    services: Sequence[ServicePlan],
    live_identities: dict[str, int] | None,
) -> None:
    """Reject identities already used by unowned or live supervised services."""
    _check_unowned_conflicts(package_root, owned, services)
    _check_live_conflicts(owned, services, live_identities)


def _same_identity(
    name: str, suffix: str | None, instance: int | None, service: ServicePlan
) -> bool:
    """True when an existing launcher already claims this service identity."""
    return name == service.name or suffix == service.suffix or instance == service.instance


def _check_unowned_conflicts(
    package_root: Path, owned: dict[str, Any], services: Sequence[ServicePlan]
) -> None:
    """Reject launchers outside the ownership registry that claim a new identity."""
    for runner in (package_root / "service").glob("*/run"):
        if runner.parent.name in owned:
            continue
        suffix, instance = _runner_identity(runner)
        if any(_same_identity(runner.parent.name, suffix, instance, s) for s in services):
            raise ValueError(
                f"identity conflicts with existing unowned service {runner.parent.name}"
            )


def _live_conflict(owned: dict[str, Any], service: ServicePlan, suffix: str, instance: int) -> bool:
    """True when a live identity is not already owned by this same service."""
    owner = owned.get(service.name, {})
    same_owned = (
        owner.get("service_suffix") == suffix == service.suffix
        and owner.get("device_instance") == instance == service.instance
    )
    return (suffix == service.suffix or instance == service.instance) and not same_owned


def _check_live_conflicts(
    owned: dict[str, Any],
    services: Sequence[ServicePlan],
    live_identities: dict[str, int] | None,
) -> None:
    """Reject live battery identities that a new launcher would shadow."""
    if live_identities is None:
        return
    for suffix, instance in live_identities.items():
        if any(_live_conflict(owned, service, suffix, instance) for service in services):
            raise ValueError(f"identity conflicts with live battery service {suffix}")


def _atomic_write(path: Path, content: bytes, mode: int) -> None:
    """Replace one owned regular file without truncating a launcher in place."""
    descriptor, temporary = tempfile.mkstemp(prefix=".topology-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def apply_plan(plan: InstallPlan) -> None:
    """Install only a validated managed plan; preserve supervised directories."""
    if any(service.output != "managed" for service in plan.services):
        raise ValueError("offline chains cannot be installed as supervised battery services")
    if not plan.live_checked:
        raise ValueError("apply requires a successful live D-Bus identity check")
    if read_manifest_bytes(plan.manifest) != plan.manifest_bytes:
        raise ValueError("topology changed after preflight; build a new plan")
    _check_paths(
        plan.package_root,
        plan.service_root,
        plan.log_root,
        plan.services,
    )
    files = _planned_files(plan)
    previous = {
        path: (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
        for path in files
    }
    written: list[Path] = []
    links: list[Path] = []
    directories: list[Path] = []
    try:
        _ensure_directory(plan.service_root, directories)
        for service in plan.services:
            _ensure_directory(plan.log_root / service.name, directories)
        # Every launcher is complete before /service links appear. Existing
        # supervisors and processes are never restarted or replaced here.
        for path, (content, mode) in files.items():
            _ensure_directory(path.parent, directories)
            written.append(path)
            _atomic_write(path, content, mode)
        _link_services(plan, links)
    except OSError as error:
        if links:
            # svscan may already have started a newly linked service. Preserve
            # its complete runtime paths; another preflight/apply reconciles links.
            raise RuntimeError(
                "service activation interrupted after launchers completed; "
                "preserved state requires another preflight/apply"
            ) from error
        _rollback(written, previous, directories)
        raise


def _planned_files(plan: InstallPlan) -> dict[Path, tuple[bytes, int]]:
    """Collect every owned file and mode without touching installation state."""
    files: dict[Path, tuple[bytes, int]] = {}
    for service in plan.services:
        # The launcher can safely switch generations in one atomic replacement.
        # Never replace a snapshot already named by an installed launcher.
        if service.snapshot.exists():
            if read_manifest_bytes(service.snapshot) != plan.manifest_bytes:
                raise ValueError(f"commissioned topology snapshot differs: {service.snapshot}")
        else:
            files[service.snapshot] = (plan.manifest_bytes, 0o600)
        target = plan.package_root / "service" / service.name
        files[target / "log/run"] = (service.log_run.encode(), 0o755)
    registry = {
        "config_version": 1,
        "manifest": str(plan.manifest),
        "manifest_sha256": plan.manifest_sha256,
        "services": {
            service.name: {
                "chain_id": service.chain_id,
                "service_suffix": service.suffix,
                "device_instance": service.instance,
            }
            for service in plan.services
        },
    }
    files[plan.package_root / REGISTRY_FILENAME] = (
        (json.dumps(registry, indent=2) + "\n").encode(),
        0o600,
    )
    for service in plan.services:
        files[plan.package_root / "service" / service.name / ".topology-ready"] = (
            (plan.manifest_sha256 + "\n").encode(),
            0o600,
        )
    for service in plan.services:
        # Publish new launcher references only once the snapshot and all
        # ancillary files are ready, even if a supervisor restarts meanwhile.
        target = plan.package_root / "service" / service.name
        files[target / "run"] = (service.run.encode(), 0o755)
    return files


def _ensure_directory(path: Path, directories: list[Path]) -> None:
    """Create a directory tree and record the directories this run created."""
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    path.mkdir(parents=True, exist_ok=True)
    directories.extend(reversed(missing))


def _link_services(plan: InstallPlan, links: list[Path]) -> None:
    """Link each complete launcher into the supervisor service root."""
    for service in plan.services:
        link = plan.service_root / service.name
        if not link.is_symlink():
            link.symlink_to(plan.package_root / "service" / service.name)
            links.append(link)


def _rollback(
    written: list[Path], previous: dict[Path, tuple[bytes, int] | None], directories: list[Path]
) -> None:
    """Restore pre-run bytes and remove directories created by this run."""
    for path in reversed(written):
        old = previous[path]
        if old is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write(path, old[0], old[1])
    for directory in reversed(directories):
        directory.rmdir()


def _require_quiescent(service: Path) -> None:
    """Require stopped child and supervisor before moving their persistent paths."""
    for directory in (service / "supervise", service / "log/supervise"):
        status = directory / "status"
        ok = directory / "ok"
        if directory.is_symlink() or status.is_symlink() or ok.is_symlink():
            raise ValueError("supervisor state must not be symlinked for retirement")
        if status.exists():
            _require_stopped_child(service, status)
        if _supervisor_running(ok):
            raise ValueError(f"supervisor is still running: {service.name}")


def _require_stopped_child(service: Path, status: Path) -> None:
    """Reject a status file that still records a live child process."""
    data = status.read_bytes()
    # daemontools 18-byte status: TAI64N[12], little-endian child PID[4], flags[2].
    if len(data) != 18 or int.from_bytes(data[12:16], "little") != 0:
        raise ValueError(f"service child is not confirmed stopped: {service.name}")


def _supervisor_running(ok: Path) -> bool:
    """Probe the supervisor control pipe without writing to it."""
    try:
        descriptor = os.open(ok, os.O_WRONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as error:
        if error.errno == errno.ENXIO:
            return False
        raise
    os.close(descriptor)
    return True


def retire_service(
    chain_id: str,
    *,
    package_root: Path = DEFAULT_PACKAGE_ROOT,
    service_root: Path = Path("/service"),
) -> Path:
    """Explicitly retire one stopped owned service; retain its state for rollback."""
    if re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", chain_id) is None:
        raise ValueError("invalid chain id for retirement")
    name = f"dbus-mqtt-chain-{chain_id}"
    owned = _registry(package_root)
    if name not in owned:
        raise ValueError("retirement only accepts installer-owned topology services")
    link = service_root / name
    if link.exists() or link.is_symlink():
        raise ValueError("stop the main/log supervisors and unlink the service before retirement")
    target = package_root / "service" / name
    if target.is_symlink() or not target.is_dir() or (target / "log").is_symlink():
        raise ValueError("owned persistent service directory is missing or symlinked")
    _require_quiescent(target)
    retired = package_root / "retired-topology"
    destination = retired / name
    if retired.is_symlink() or destination.exists() or destination.is_symlink():
        raise ValueError("retirement destination is symlinked or already contains recovery state")
    retired.mkdir(exist_ok=True)
    target.rename(destination)
    del owned[name]
    try:
        _atomic_write(
            package_root / REGISTRY_FILENAME,
            (json.dumps({"config_version": 1, "services": owned}, indent=2) + "\n").encode(),
            0o600,
        )
    except OSError:
        destination.rename(target)
        raise
    return destination


def require_no_owned_services(package_root: Path = DEFAULT_PACKAGE_ROOT) -> None:
    """Prevent legacy uninstall from silently abandoning topology-owned services."""
    if _registry(package_root):
        raise ValueError("explicitly retire every topology service with --retire before uninstall")


def main() -> int:
    """Print a preflight plan by default; only --apply creates launchers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, nargs="?")
    parser.add_argument(
        "--check-live", action="store_true", help="Also inspect live D-Bus identities"
    )
    parser.add_argument(
        "--apply", action="store_true", help="Install managed services after live preflight"
    )
    parser.add_argument(
        "--retire", metavar="CHAIN_ID", help="Retire one stopped, unlinked owned service"
    )
    parser.add_argument(
        "--check-uninstall",
        action="store_true",
        help="Refuse uninstall while topology services remain",
    )
    args = parser.parse_args()
    try:
        if args.retire or args.check_uninstall:
            if (
                args.manifest
                or args.apply
                or args.check_live
                or (args.retire and args.check_uninstall)
            ):
                raise ValueError("retirement/uninstall check must be used alone")
            if args.retire:
                print(retire_service(args.retire))
            else:
                require_no_owned_services()
            return 0
        if args.manifest is None:
            raise ValueError("a manifest is required for preflight/apply")
        identities = live_battery_identities() if args.check_live or args.apply else None
        plan = build_plan(args.manifest, live_identities=identities)
        if args.apply:
            apply_plan(plan)
        print(json.dumps(plan.summary(), indent=2))
    except (OSError, ValueError, ImportError, RuntimeError) as error:
        parser.exit(1, f"Topology installation refused: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
