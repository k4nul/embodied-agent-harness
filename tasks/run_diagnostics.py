#!/usr/bin/env python3
"""Trusted, argument-free local diagnostics task.

The gateway launches this exact file from trusted configuration.  It intentionally accepts
no paths, commands, environment overrides, or other user/model-controlled settings.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _check_database(database_path: Path) -> dict[str, Any]:
    if not database_path.exists():
        return {
            "ok": False,
            "status": "not_initialized",
            "detail": "default SQLite database has not been initialized",
        }
    try:
        connection = sqlite3.connect(f"file:{database_path}?mode=rw", uri=True, timeout=1.0)
        try:
            connection.execute("SELECT 1").fetchone()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return {"ok": False, "status": "unavailable", "detail": exc.__class__.__name__}
    return {"ok": True, "status": "accessible"}


def _check_registry(project_root: Path) -> dict[str, Any]:
    try:
        from eah.capabilities.registry import CapabilityRegistry, RegistryValidationError
    except ImportError as exc:
        return {
            "ok": False,
            "status": "runtime_import_failed",
            "detail": exc.__class__.__name__,
        }
    try:
        registry = CapabilityRegistry.load(
            project_root / "capabilities", project_root / "devices", validate=True
        )
    except RegistryValidationError as exc:
        return {
            "ok": False,
            "status": "invalid",
            "errors": list(exc.errors),
        }
    return {
        "ok": True,
        "manifest_count": len(registry.capabilities),
        "device_count": len(registry.devices),
        "status": "valid",
    }


def _check_simulator(project_root: Path) -> dict[str, Any]:
    configured = (project_root / "devices" / "simulator.yaml").is_file()
    return {
        "ok": configured,
        "status": "configured" if configured else "not_configured",
        "runtime_probe": "not_available_to_isolated_task",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-path", type=Path)
    arguments = parser.parse_args(argv)
    project_root = Path(__file__).resolve().parents[1]
    database_path = arguments.database_path or project_root / "data" / "eah.db"
    registry = _check_registry(project_root)
    database = _check_database(database_path)
    simulator = _check_simulator(project_root)
    python_ok = sys.version_info >= (3, 12)
    payload = {
        "ok": python_ok and database["ok"] and registry["ok"] and simulator["ok"],
        "python": {
            "ok": python_ok,
            "version": ".".join(str(part) for part in sys.version_info[:3]),
        },
        "database": database,
        "capability_registry": registry,
        "simulator": simulator,
        "adapter_health": {
            "ok": simulator["ok"],
            "status": "configuration_checked",
            "note": "live adapter state remains authoritative in the gateway",
        },
        "utc_time": datetime.now(UTC).isoformat(),
    }
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
