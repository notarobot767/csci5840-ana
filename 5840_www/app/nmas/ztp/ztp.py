#!/usr/bin/env python3
import sys
import os
import subprocess

def configure_cisco():
    """
    Executes inside Cisco IOS-XE Guest Shell during Day-0 ZTP.
    Configures hostname, domain, RSA keys, user credentials, and VTY access.
    """
    print("[*] Detected Cisco IOS-XE environment.")
    import cli

    config_commands = [
        "hostname ztp.local",
        "ip domain name ztp.local",
        "username ztp privilege 15 secret cisco",
        "ip ssh version 2",
        "line vty 0 4",
        "transport input ssh",
        "login local",
        "license smart enable",
        "license smart reservation",
        "license boot level network-advantage addon dna-advantage",
        "license smart transport off"
    ]

    print("[*] Applying baseline configuration commands...")
    cli.configurep(config_commands)

    print("[*] Generating crypto RSA key pair (2048 bits)...")
    # Generates 2048-bit RSA keys non-interactively
    try:
        cli.execute("crypto key generate rsa modulus 2048")
    except Exception as e:
        print(f"[-] Key generation warning/notice: {e}")

    print("[*] Saving running-config to startup-config...")
    cli.cli("write memory")
    print("[+] Cisco configuration applied successfully.")


def configure_arista():
    """
    Executes in Arista EOS Aboot ZTP environment.
    Applies configuration and persists it directly into startup-config.
    """
    print("[*] Detected Arista EOS environment.")

    # Arista generates SSH host keys automatically if the SSH server is enabled
    # and a username with privilege 15 exists.
    commands = """enable
configure terminal
hostname ztp.local
ip domain-name ztp.local
username ztp privilege 15 role network-admin secret cisco
management ssh
   authentication mode password
   no shutdown
end
copy running-config startup-config
"""

    print("[*] Pushing configuration through FastCli...")
    fastcli_path = "/usr/bin/FastCli" if os.path.exists("/usr/bin/FastCli") else "FastCli"
    proc = subprocess.Popen(
        [fastcli_path, "-p", "15"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )
    stdout, stderr = proc.communicate(input=commands.encode())

    if proc.returncode != 0:
        print(f"[-] FastCli error: {stderr.decode()}", file=sys.stderr)
        sys.exit(proc.returncode)

    print("[+] FastCli response:\n", stdout.decode())
    print("[+] Arista configuration applied successfully.")


def main():
    print("[*] Initiating unified network bootstrap (ztp.py)...")

    # 1. Check for Cisco IOS-XE Guest Shell Python environment
    try:
        import cli
        configure_cisco()
        return
    except ImportError:
        pass

    # 2. Check for Arista EOS environment
    if os.path.exists("/usr/bin/FastCli") or os.path.exists("/etc/Eos-release"):
        configure_arista()
        return

    print("[-] Error: Unrecognized NOS environment. Exiting.", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()