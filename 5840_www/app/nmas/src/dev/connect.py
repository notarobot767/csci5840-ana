#!/usr/bin/env python3

import copy
import signal
from contextlib import contextmanager
from napalm import get_network_driver
from napalm.base.exceptions import CommandErrorException, ConnectionException
import dev.creds
import subprocess
import ast
import ssl

def ping6(target: str, count: int = 2, timeout: int = 2):
    cmd = ["ping", "-6", "-c", str(count), "-w", str(timeout), target]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True
    )
    return result

def _open_and_test(driver_cls, cred):
    conn = driver_cls(**cred)
    conn.open()
    conn.get_facts()
    return conn

@contextmanager
def time_limit(seconds: int):
    """Enforce a strict timeout using POSIX alarm signals."""
    def signal_handler(signum, frame):
        raise TimeoutError(f"Connection attempt timed out after {seconds} seconds.")

    # Register the signal handler and set the alarm
    signal.signal(signal.SIGALRM, signal_handler)
    signal.alarm(seconds)
    try:
        yield
    finally:
        # Cancel the alarm once the block finishes
        signal.alarm(0)


def get_connection(device: str, max_retries: int = 3, timeout_sec: int = 3):
    cred = dev.creds.get_device_cred(device)
    if not cred:
        print(f"Device '{device}' not found in credentials.")
        return None

    hostname = cred.get("hostname")
    driver = cred.get("driver")

    # Fast IPv6 ping check
    ping_res = subprocess.run(
        ["ping", "-6", "-c", "2", "-w", "2", hostname],
        capture_output=True,
        text=True
    )
    if ping_res.returncode != 0:
        print(f"Unable to ping: {hostname}")
        return None

    driver_cls = get_network_driver(driver)

    optional_args = {"timeout": timeout_sec}
    if driver == "eos":
        optional_args["transport"] = "http"
        #ctx = ssl.create_default_context()
        #ctx.check_hostname = False
        #ctx.verify_mode = ssl.CERT_NONE
        #ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        #optional_args["ssl_context"] = ctx

    for attempt in range(1, max_retries + 1):
        try:
            # Enforce strict hard cutoff (kills SSL handshake stalls immediately)
            with time_limit(timeout_sec):
                conn = driver_cls(
                    hostname=hostname,
                    username=cred.get("username", "cisco"),
                    password=cred.get("password", "cisco"),
                    optional_args=optional_args
                )
                conn.open()
                return conn

        except TimeoutError:
            print(f"[Attempt {attempt}/{max_retries}] Device '{device}' stalled past {timeout_sec}s. Aborting and retrying...")
            continue
        except Exception as exc:
            print(f"[Attempt {attempt}/{max_retries}] Connection error on '{device}': {exc}")
            continue

    print(f"Failed to connect to '{device}' after {max_retries} attempts.")
    return None

def run_cmd(device: str, cmd: str, timeout: int = 10) -> str | None:
    if device and cmd:
        try:
            conn = get_connection(device)
        except ConnectionException:
            return None

        if conn:
            try:
                with time_limit(timeout):
                    if hasattr(conn, "device") and hasattr(conn.device, "send_command"):
                        output = conn.device.send_command(cmd, read_timeout=timeout).strip()
                    else:
                        result = conn.cli([cmd])
                        output = next(iter(result.values())).strip()
                return output
            except Exception as exc:
                print(f"Command '{cmd}' failed on '{device}': {exc}")
                return None
            finally:
                conn.close()
    return None

def run_cmd_set(device: str, cmd_lst: list[str], timeout: int = 10) -> dict[str, str | None]:
    if not device or not cmd_lst:
        return {}

    try:
        conn = get_connection(device)
    except ConnectionException:
        return {}

    if not conn:
        return {}

    results = {}
    try:
        has_netmiko = hasattr(conn, "device") and hasattr(conn.device, "send_command")

        if has_netmiko:
            # IOS / Netmiko: send commands sequentially over the same SSH channel
            for cmd in cmd_lst:
                try:
                    with time_limit(timeout):
                        results[cmd] = conn.device.send_command(cmd, read_timeout=timeout).strip()
                except Exception as exc:
                    print(f"Command '{cmd}' failed on '{device}': {exc}")
                    results[cmd] = None
        else:
            # EOS / eAPI: conn.cli() natively accepts a list of commands in one batch
            try:
                with time_limit(timeout * len(cmd_lst)):
                    raw_results = conn.cli(cmd_lst)
                    for cmd in cmd_lst:
                        val = raw_results.get(cmd)
                        results[cmd] = val.strip() if isinstance(val, str) else val
            except Exception as exc:
                print(f"Command batch failed on '{device}': {exc}")
                for cmd in cmd_lst:
                    results[cmd] = None
    finally:
        conn.close()

    return results

def get_facts(device: str) -> dict:
    conn = get_connection(device)
    if conn:
        return conn.get_facts()
    return None

def main():
    pass

if __name__ == "__main__":
    main()