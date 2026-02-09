#!/usr/bin/env python3
"""Standalone remote build wrapper.

Syncs the local project tree to a remote SSH host, runs a given script
there, and downloads build artifacts.  Keeps platform/target scripts
completely untouched.

Usage:
    python remote.py accelgym/platform/sqrl_acorn_gemmini.py --build

    python remote.py --dry-run accelgym/platform/sqrl_acorn_gemmini.py --build

Environment variables:
    VIVADO_REMOTE       SSH host/alias (required)
    VIVADO_REMOTE_DIR   Remote project directory (default: ~/accelgym)
"""

import os
import shlex
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


def _sync(host, remote_dir, dry_run=False):
    """Rsync the project tree to the remote, if needed."""
    rsync_base = [
        "rsync", "-az", "--delete",
        "--exclude", "__pycache__/",
        "--exclude", ".venv/",
        "--exclude", "build/",
        "--exclude", ".git/",
        str(PROJECT_ROOT) + "/",
        f"{host}:{remote_dir}/",
    ]

    dry = subprocess.run(
        rsync_base + ["--dry-run", "--itemize-changes"],
        capture_output=True, text=True,
    )
    if dry.stdout.strip():
        if dry_run:
            print("[dry-run] files to sync:")
            print(dry.stdout.rstrip())
        else:
            print("[remote] syncing project tree …")
            subprocess.run(rsync_base, check=True)
    else:
        print("[remote] project tree already in sync.")


def _download_artifacts(host, remote_dir, local_output, dry_run=False):
    """Download build artifacts from the remote."""
    remote_build = f"{remote_dir}/build/sqrl_acorn"

    scp_cmds = [
        ["scp", "-T", f"{host}:{remote_build}/gateware/*.bit", f"{host}:{remote_build}/gateware/*.bin",
         os.path.join(local_output, "gateware") + "/"],
        ["scp", "-T", f"{host}:{remote_build}/csr.*",
         local_output + "/"],
    ]

    if dry_run:
        for cmd in scp_cmds:
            print(f"[dry-run] {' '.join(cmd)}")
    else:
        os.makedirs(os.path.join(local_output, "gateware"), exist_ok=True)
        print(f"[remote] downloading artifacts from {host}:{remote_build}/")
        for cmd in scp_cmds:
            subprocess.run(cmd, check=False)


def main():
    host = os.environ.get("VIVADO_REMOTE")
    if not host:
        print("error: VIVADO_REMOTE environment variable not set", file=sys.stderr)
        sys.exit(1)
    remote_dir = os.environ.get("VIVADO_REMOTE_DIR", "~/accelgym")

    args = sys.argv[1:]
    dry_run = False
    if "--dry-run" in args:
        dry_run = True
        args.remove("--dry-run")

    if len(args) < 1:
        print("usage: remote.py [--dry-run] <script> [script-args ...]", file=sys.stderr)
        sys.exit(1)

    script = args[0]
    script_args = args[1:]

    # 1. Sync
    _sync(host, remote_dir, dry_run)

    # 2. Run remotely
    rel_script = Path(script).resolve().relative_to(PROJECT_ROOT)
    cmd_parts = ["python3", f"{remote_dir}/{rel_script}"] + script_args
    remote_cmd = " ".join(shlex.quote(p) for p in cmd_parts)
    ssh_cmd = f"cd {remote_dir} && {remote_cmd}"

    if dry_run:
        print(f"[dry-run] ssh -tt {host} {ssh_cmd}")
    else:
        print(f"[remote] {ssh_cmd}")
        ret = subprocess.run(["ssh", "-tt", host, ssh_cmd])
        if ret.returncode != 0:
            print(f"[remote] build failed (exit {ret.returncode})", file=sys.stderr)
            sys.exit(ret.returncode)

    # 3. Download artifacts
    _download_artifacts(host, remote_dir, "build/sqrl_acorn", dry_run)

    if dry_run:
        print("[dry-run] no commands were executed.")
    else:
        print("[remote] done.")


if __name__ == "__main__":
    main()
