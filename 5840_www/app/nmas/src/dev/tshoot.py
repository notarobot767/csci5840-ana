#!/usr/bin/env python3
"""
Automated Network Troubleshooting & Self-Healing Engine.

Executes sequential health, compliance, routing, reachability, and configuration
drift checks against target network devices in the Containerlab topology.

Streaming Output Convention:
  Every ``print()`` call uses ``flush=True`` so Flask's Server-Sent Events (SSE)
  endpoint streams lines to the browser in real time without block-buffering.
  Line prefixes drive UI and email color-coding:
    - ``test:``     -> Yellow (check starting)
    - ``success!:`` -> Green  (check or remediation succeeded)
    - ``failure!:`` -> Red    (check or remediation failed)

Exit Codes:
  - ``0``: All checks passed (including any auto-remediated items).
  - ``1``: One or more checks failed or raised an unexpected exception.
"""

import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Ensure the parent ``src/`` directory is importable when executed directly as a script
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dev import connect, creds, show


def _run_and_print(device: str, cmd: str) -> str:
    """Execute a CLI command on a device, stream both command and output, and return text.

    Args:
        device: Target device identifier (e.g., ``"r3"``).
        cmd: Privileged EXEC CLI command to execute.

    Returns:
        str: Stripped command output, or an empty string if the command failed or
        returned no output.
    """
    print(cmd, flush=True)
    raw = connect.run_cmd(device, cmd)
    result = raw.strip() if raw else ""
    if result:
        print(result, flush=True)
    return result


def ping_self(device: str) -> bool:
    """Verify IPv6 ICMP reachability from the NMAS container to the target device.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if the management IPv6 address responds to ping, ``False`` otherwise.
    """
    print(f"test: can the nmas ping {device}?", flush=True)
    dev_cred = creds.get_device_cred(device)
    if not dev_cred:
        print(f"failure!: unknown device '{device}'", flush=True)
        return False

    result = connect.ping6(dev_cred["hostname"])
    if result and result.returncode == 0:
        print(f"success!: nmas can ping {device}: {dev_cred['hostname']}", flush=True)
        return True

    print(f"failure!: NMAS cannot ping {device}: {dev_cred['hostname']}", flush=True)
    return False


def check_uptime(device: str) -> bool:
    """Verify the device has not unexpectedly reloaded within the last 24 hours.

    Parses the UTC reload timestamp from ``show version | inc System restarted``
    and compares it against the current UTC system clock.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if uptime is >= 24 hours, ``False`` if restarted within 24 hours
        or if the timestamp could not be parsed.
    """
    print("test: has device restarted in last 24hrs?", flush=True)
    raw = _run_and_print(device, "show version | inc System restarted")

    if not raw or "restarted at " not in raw:
        print(f"failure!: could not determine uptime for {device}", flush=True)
        return False

    ts_str = raw.split("restarted at ")[-1].strip()

    # Attach explicit timezone.utc so comparison with datetime.now(timezone.utc) is offset-safe
    restarted_at = datetime.strptime(ts_str, "%H:%M:%S UTC %a %b %d %Y").replace(tzinfo=timezone.utc)
    hours_since_restart = (datetime.now(timezone.utc) - restarted_at).total_seconds() / 3600

    if hours_since_restart < 24:
        print(f"failure!: {device} restarted {hours_since_restart:.2f} hours ago (within 24h)", flush=True)
        return False

    print(f"success!: {device} has been up for {hours_since_restart:.2f} hours (> 24h)", flush=True)
    return True


def check_register(device: str) -> bool:
    """Ensure the boot configuration register is ``0x2102``, auto-remediating if not.

    Matches both ``Configuration register is 0x2102`` and pending reload states
    such as ``Configuration register is 0x2142 (will be 0x2102 at next reload)``.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if the register is ``0x2102`` or was successfully updated,
        ``False`` if verification or configuration commit failed.
    """
    print("test: is register still 0x2102?", flush=True)
    result = _run_and_print(device, "show version | inc Configuration register is")

    if not result:
        print(f"failure!: could not check configuration register on {device}", flush=True)
        return False

    if "0x2102" in result:
        print("success!: register is 0x2102 (or scheduled for next reload)", flush=True)
        return True

    print("failure!: register is not 0x2102 — updating to 0x2102...", flush=True)
    conn = connect.get_connection(device)
    if not conn:
        print(f"failure!: could not connect to {device} to update config-register", flush=True)
        return False

    try:
        conn.load_merge_candidate(config="config-register 0x2102\n")
        conn.commit_config()
        print("success!: updated config-register to 0x2102 (will take effect on next reload)", flush=True)
        return True
    except Exception as exc:
        print(f"failure!: failed to update config-register on {device}: {exc}", flush=True)
        return False
    finally:
        conn.close()


def check_license_installed(device: str) -> bool:
    """Verify Cisco Smart Licensing authorization status is ``INSTALLED``.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if an active license is installed, ``False`` otherwise.
    """
    print("test: does device have a license installed?", flush=True)
    result = _run_and_print(device, "show license authorization | inc Status:")
    if "INSTALLED on " in result:
        print("success!: device has a valid license", flush=True)
        return True
    print("failure!: no license installed", flush=True)
    return False


def check_throughput_level(device: str) -> bool:
    """Ensure IOS-XE throughput is set to ``400000000 kb/s`` (Tier T5), remediating up to 3x.

    Note:
        IOS-XE rejects ``platform hardware throughput level`` inside file-based
        ``copy ... running-config`` merges (used by NAPALM's ``load_merge_candidate``),
        so remediation is sent interactively via Netmiko's ``send_config_set()``.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if throughput is at 400 Gbps (or successfully raised to T5),
        ``False`` after 3 failed attempts.
    """
    for _ in range(3):
        print("test: is device speed set to 400000000 kb/s?", flush=True)
        result = _run_and_print(device, "show platform hardware throughput level")
        if not result:
            print(f"failure!: could not check throughput level on {device}", flush=True)
            return False

        if "400000000 kb/s" in result:
            print("success!: device is set to correct speed", flush=True)
            return True

        print("failure!: device is not set to correct speed", flush=True)
        print("setting device to T5", flush=True)

        conn = connect.get_connection(device)
        if not conn:
            print(f"failure!: could not connect to {device}", flush=True)
            return False

        try:
            cfg_cmd = "platform hardware throughput level MB T5"
            print(cfg_cmd, flush=True)
            out = conn.device.send_config_set([cfg_cmd])
            print(out, flush=True)
            print("sleeping for 15 seconds", flush=True)
            time.sleep(15)
        except Exception as exc:
            print(f"failure!: failed to set throughput level on {device}: {exc}", flush=True)
            return False
        finally:
            conn.close()

    return False


def _ping_target(device: str, target_name: str, target_ip: str) -> bool:
    """Execute a 5-packet IPv6 ping sourced from Loopback0 to a target IPv6 address.

    Args:
        device: Source device identifier.
        target_name: Human-readable destination name for log messages.
        target_ip: Destination IPv6 address.

    Returns:
        bool: ``True`` if 100% of ICMPv6 echo replies are received, ``False`` otherwise.
    """
    print(f"test: can device ping {target_name}?", flush=True)
    result = _run_and_print(device, f"ping ipv6 {target_ip} source l0")
    if "Success rate is 100 percent" in result:
        print(f"success!: {target_name} reachable", flush=True)
        return True
    print(f"failure!: {target_name} is not reachable", flush=True)
    return False


def ping_r3(device: str) -> bool:
    """Verify IPv6 reachability from ``device`` Loopback0 to ``r3`` (``2600:bad:c0de::3``)."""
    return _ping_target(device, "r3", "2600:bad:c0de::3")


def ping_r4(device: str) -> bool:
    """Verify IPv6 reachability from ``device`` Loopback0 to ``r4`` (``2600:bad:c0de::4``)."""
    return _ping_target(device, "r4", "2600:bad:c0de::4")


def ping_r5(device: str) -> bool:
    """Verify IPv6 reachability from ``device`` Loopback0 to ``r5`` (``2600:cafe:babe::1``)."""
    return _ping_target(device, "r5", "2600:cafe:babe::1")


def ping_webserver(device: str) -> bool:
    """Verify IPv6 reachability from ``device`` Loopback0 to the web server."""
    return _ping_target(device, "webserver", "2600:cafe:babe:f00d::10")


def traceroute_webserver(device: str) -> bool:
    """Verify end-to-end IPv6 traceroute completion to the web server.

    Args:
        device: Source device identifier.

    Returns:
        bool: ``True`` if the web server's IPv6 address appears in the traceroute hops.
    """
    print("test: can device traceroute web server?", flush=True)
    result = _run_and_print(device, "traceroute ipv6 2600:cafe:babe:f00d::10 source l0")
    if "2600:CAFE:BABE:F00D::10" in result.upper():
        print("success!: webserver traceable", flush=True)
        return True
    print("failure!: webserver is not traceable", flush=True)
    return False


def has_default_route(device: str) -> bool:
    """Verify the device has an active IPv6 default route (``::/0``) in its RIB.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if ``::/0`` is installed in the IPv6 routing table.
    """
    print("test: does device have a default route ::/0 ?", flush=True)
    result = _run_and_print(device, "sh ipv6 route ::/0")
    if "Known via " in result:
        print("success!: default route detected", flush=True)
        return True
    print("failure!: no default route detected", flush=True)
    return False


def check_and_no_shut_interfaces(device: str) -> bool:
    """Detect administratively down interfaces (excluding ``unused``) and enable them.

    Parses ``sh interface description`` for rows containing ``admin down``. Any
    interface whose description does not contain ``unused`` (case-insensitive) is
    re-enabled with ``no shutdown``, retrying verification up to 3 times.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` once no active interfaces remain administratively shut down,
        ``False`` if remediation fails after 3 iterations.
    """
    for _ in range(3):
        print("test: does device have any admin shut interfaces?", flush=True)
        result = _run_and_print(device, "sh interface description")
        if not result:
            print(f"failure!: could not retrieve interfaces on {device}", flush=True)
            return False

        admin_down_intfs = []
        for line in result.splitlines():
            if "admin down" in line.lower():
                parts = line.split()
                intf = parts[0]
                # Columns: [0]=Interface, [1]="admin", [2]="down", [3:]=Description
                desc = " ".join(parts[3:]) if len(parts) > 3 else ""
                if "unused" not in desc.lower():
                    admin_down_intfs.append((intf, desc))

        if not admin_down_intfs:
            print("success!: no active interfaces are admin down", flush=True)
            return True

        print(f"failure!: found admin down interfaces: {[i for i, _ in admin_down_intfs]}", flush=True)

        conn = connect.get_connection(device)
        if not conn:
            print(f"failure!: could not connect to {device} to enable interfaces", flush=True)
            return False

        try:
            cfg_cmds = []
            for intf, _ in admin_down_intfs:
                print(f"enabling {intf} (no shutdown)", flush=True)
                cfg_cmds.extend([f"interface {intf}", "no shutdown"])

            if hasattr(conn, "device") and hasattr(conn.device, "send_config_set"):
                out = conn.device.send_config_set(cfg_cmds)
                print(out, flush=True)
            else:
                conn.load_merge_candidate(config="\n".join(cfg_cmds) + "\n")
                conn.commit_config()
        except Exception as exc:
            print(f"failure!: failed to enable interfaces on {device}: {exc}", flush=True)
            return False
        finally:
            conn.close()

        print("waiting 20 seconds for interfaces and routing protocols to converge...", flush=True)
        time.sleep(20)

    return False


def check_bgp_neighbors(device: str) -> bool:
    """Verify edge routers ``r3`` and ``r4`` maintain their BGP peering to ``r5``.

    Devices other than ``r3`` and ``r4`` do not run external BGP in this topology
    and automatically pass this check.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if expected BGP neighbor is present or BGP is N/A, ``False`` otherwise.
    """
    print("test: does device have appropriate BGP neighbors?", flush=True)
    if device in ["r3", "r4"]:
        result = _run_and_print(device, "sh ip bgp all summary")
        if "FE80::5%GigabitEthernet2" in result:
            print("success!: BGP neighbor to R5", flush=True)
            return True
        print("failure!: no BGP neighbor to R5", flush=True)
        return False

    print("success!: BGP N/A to this device", flush=True)
    return True


def check_ospf_neighbors(device: str) -> bool:
    """Verify expected OSPFv3 neighbor router IDs are present on OSPF-enabled routers.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if all expected neighbor Router IDs appear in
        ``show ospfv3 neighbor`` (or if OSPF is N/A for the device), ``False`` otherwise.
    """
    print("test: does device have expected OSPFv3 neighbors?", flush=True)
    match device:
        case "r3":
            neighbors = ["3.3.3.1", "4.4.4.0"]
        case _:
            neighbors = None

    if neighbors is None:
        print("success!: device is not configured for OSPF", flush=True)
        return True

    print(f"expecting the following neighbors:\n{', '.join(neighbors)}", flush=True)
    result = _run_and_print(device, "show ospfv3 neighbor")
    for n in neighbors:
        if n not in result:
            print("failure!: device does not have expected OSPFv3 neighbors", flush=True)
            return False

    print("success!: device has the expected OSPFv3 neighbors", flush=True)
    return True


def _print_diff(left_cfg: str, right_cfg: str, left_label: str, right_label: str) -> None:
    """Render a fixed-width side-by-side configuration diff to stdout.

    Uses ``show.build_side_by_side_diff()`` to align matching lines and flag
    added, deleted, or modified lines with a ``!`` center gutter marker.

    Args:
        left_cfg: Baseline configuration text (e.g., startup or golden config).
        right_cfg: Comparison configuration text (e.g., running or startup config).
        left_label: Column header for the left configuration.
        right_label: Column header for the right configuration.
    """
    rows = show.build_side_by_side_diff(left_cfg, right_cfg)
    if not rows:
        return

    col_w = 48
    print(f"{left_label:<{col_w}} | {right_label}", flush=True)
    print("-" * (col_w * 2 + 3), flush=True)

    for row in rows:
        if row["is_separator"]:
            print(f"{'...':<{col_w}} | ...", flush=True)
        else:
            left_str = f"{row['left_num']:>3} {row['left_line']}" if row["left_line"] else ""
            right_str = f"{row['right_num']:>3} {row['right_line']}" if row["right_line"] else ""
            marker = "!" if row["left_status"] != "equal" or row["right_status"] != "equal" else " "
            print(f"{left_str:<{col_w}} {marker} {right_str}", flush=True)


def check_running_config_drift(device: str) -> bool:
    """Check for unsaved configuration drift between startup and running configs.

    Normalizes both configs via ``show.sanitize_config()`` to ignore benign
    differences (such as NVRAM byte counters, timestamps, and PKI certificates).
    Prints a side-by-side diff if drift is detected.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if sanitized running and startup configs match, ``False`` otherwise.
    """
    print(f"test: does running config match startup config on {device}?", flush=True)
    startup_raw = show.get_startup(device)
    running_raw = show.get_running(device)

    if startup_raw is None or running_raw is None:
        print(f"failure!: could not retrieve running or startup config from {device}", flush=True)
        return False

    if show.sanitize_config(startup_raw) == show.sanitize_config(running_raw):
        print(f"success!: running config matches startup config on {device}", flush=True)
        return True

    print(f"failure!: running config has drifted from startup config on {device}", flush=True)
    _print_diff(startup_raw, running_raw, "Startup Config", "Running Config")
    return False


def check_golden_config_drift(device: str) -> bool:
    """Check for baseline configuration drift between golden and startup configs.

    Compares the local golden baseline (``/golden/<device>.cfg``) against the
    device's startup configuration after sanitizing non-functional metadata.
    Prints a side-by-side diff if drift is detected.

    Args:
        device: Target device identifier.

    Returns:
        bool: ``True`` if sanitized golden and startup configs match, ``False`` otherwise.
    """
    print(f"test: does startup config match golden config on {device}?", flush=True)
    golden_raw = show.get_golden(device)
    startup_raw = show.get_startup(device)

    if golden_raw is None:
        print(f"failure!: golden config not found for {device}", flush=True)
        return False

    if startup_raw is None:
        print(f"failure!: could not retrieve startup config from {device}", flush=True)
        return False

    if show.sanitize_config(golden_raw) == show.sanitize_config(startup_raw):
        print(f"success!: startup config matches golden config on {device}", flush=True)
        return True

    print(f"failure!: startup config has drifted from golden config on {device}", flush=True)
    _print_diff(golden_raw, startup_raw, "Golden Config", "Startup Config")
    return False


def main(device: str = "r3") -> int:
    """Execute the full ordered diagnostic suite against ``device``.

    Runs management reachability first (failing fast if unreachable), followed
    by hardware/license checks, interface remediation, routing/reachability tests,
    and configuration drift audits.

    Args:
        device: Target device identifier (defaults to ``"r3"``).

    Returns:
        int: Process exit code (``0`` if all checks passed, ``1`` if any failed).
    """
    checks = [
        ping_self,
        check_uptime,
        check_register,
        check_license_installed,
        check_throughput_level,
        check_and_no_shut_interfaces,
        has_default_route,
        ping_r3,
        ping_r4,
        ping_r5,
        ping_webserver,
        traceroute_webserver,
        check_bgp_neighbors,
        check_ospf_neighbors,
        check_running_config_drift,
        check_golden_config_drift,
    ]

    print(f"=== Starting Troubleshooting Checks for {device} ===", flush=True)
    passed = 0
    failed = 0

    for check_fn in checks:
        try:
            ok = check_fn(device)
            if ok:
                passed += 1
            else:
                failed += 1
        except Exception as exc:
            failed += 1
            print(f"failure!: {check_fn.__name__} raised an error: {exc}", flush=True)

        # Fail-fast if management reachability itself is down to avoid cascading timeouts
        if check_fn is ping_self and failed > 0:
            print(f"failure!: aborting remaining SSH/API checks because {device} is unreachable", flush=True)
            break

    print(f"=== Troubleshooting Complete for {device} ===", flush=True)
    if failed == 0:
        print(f"success!: {passed}/{passed + failed} checks passed on {device}", flush=True)
        return 0
    else:
        print(f"failure!: {passed}/{passed + failed} checks passed ({failed} failed) on {device}", flush=True)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run automated network troubleshooting checks.")
    parser.add_argument("--device", default="r3", help="Target device name (e.g., r3, r4, s1)")
    args = parser.parse_args()
    sys.exit(main(args.device))