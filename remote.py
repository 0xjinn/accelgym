#!/usr/bin/env python3
"""Standalone remote build wrapper.

Pushes local commits, pulls on the remote, runs a given script
there, and downloads build artifacts.

Usage:
    python remote.py accelgym/platform/sqrl_acorn_gemmini.py --build

    python remote.py --dry-run accelgym/platform/sqrl_acorn_gemmini.py --build

Environment variables:
    VIVADO_REMOTE       SSH host/alias (required)
    VIVADO_REMOTE_DIR   Remote project directory (default: accelgym)
"""

import os
import shlex
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent


def _sync(host, remote_dir, script, verilog_dir="verilog", dry_run=False):
    """Upload the platform script and verilog sources to the remote."""
    files = [script]
    vdir = PROJECT_ROOT / verilog_dir
    if vdir.is_dir():
        files += list(vdir.glob("*.v"))

    if dry_run:
        print(f"[dry-run] scp {' '.join(str(f) for f in files)} {host}:{remote_dir}/")
        return

    # Ensure remote dirs exist
    rel_script_dir = str(Path(script).resolve().relative_to(PROJECT_ROOT).parent)
    subprocess.run(["ssh", host, f"mkdir -p {remote_dir}/{rel_script_dir} {remote_dir}/{verilog_dir}"], check=True)

    # Upload script
    subprocess.run(["scp", str(script), f"{host}:{remote_dir}/{rel_script_dir}/"], check=True)

    # Upload verilog + config
    v_files = list(vdir.glob("*.v")) if vdir.is_dir() else []
    json_files = list(vdir.glob("*.json")) if vdir.is_dir() else []
    upload_files = v_files + json_files
    if upload_files:
        subprocess.run(["scp"] + [str(f) for f in upload_files] + [f"{host}:{remote_dir}/{verilog_dir}/"], check=True)
        print(f"[remote] uploaded {len(v_files)} .v file(s) + {len(json_files)} config(s) + script")


def _download_artifacts(host, remote_dir, local_output, dry_run=False):
    """Download build artifacts from the remote."""
    remote_build = f"{remote_dir}/build/sqrl_acorn"

    reports_dir = os.path.join(local_output, "reports")
    scp_cmds = [
        ["scp", "-T", f"{host}:{remote_build}/gateware/*.bit", f"{host}:{remote_build}/gateware/*.bin",
         os.path.join(local_output, "gateware") + "/"],
        ["scp", "-T", f"{host}:{remote_build}/csr.*",
         local_output + "/"],
        ["scp", "-T", f"{host}:{remote_build}/gateware/*_timing_summary.rpt",
         f"{host}:{remote_build}/gateware/*_utilization.rpt",
         f"{host}:{remote_build}/gateware/*_utilization_place.rpt",
         f"{host}:{remote_build}/gateware/*_synth_utilization.rpt",
         f"{host}:{remote_build}/gateware/*_utilization_hierarchical.rpt",
         reports_dir + "/"],
    ]

    if dry_run:
        for cmd in scp_cmds:
            print(f"[dry-run] {' '.join(cmd)}")
    else:
        os.makedirs(os.path.join(local_output, "gateware"), exist_ok=True)
        os.makedirs(reports_dir, exist_ok=True)
        print(f"[remote] downloading artifacts from {host}:{remote_build}/")
        for cmd in scp_cmds:
            subprocess.run(cmd, check=False)


def main():
    host = os.environ.get("VIVADO_REMOTE")
    if not host:
        print("error: VIVADO_REMOTE environment variable not set", file=sys.stderr)
        sys.exit(1)
    remote_dir = os.environ.get("VIVADO_REMOTE_DIR", "accelgym")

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
    _sync(host, remote_dir, script, dry_run=dry_run)

    # 2. Run remotely
    rel_script = Path(script).resolve().relative_to(PROJECT_ROOT)
    build_cmd = f"cd {remote_dir} && .venv/bin/python {rel_script} {' '.join(shlex.quote(a) for a in script_args)}"

    if dry_run:
        print(f"[dry-run] ssh {host} {build_cmd}")
    else:
        print(f"[remote] {build_cmd}")
        ret = subprocess.run(["ssh", host, f"source {remote_dir}/env.sh && {build_cmd}"])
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
