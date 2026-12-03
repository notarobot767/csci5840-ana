#!/usr/bin/env python3

import time
from dev import connect, creds
from gui import add

def r4_tftp_file():
    dev = "r4"
    conn = connect.get_connection(dev)
    if not conn:
        print("Failed to connect to r4")
        return False

    channel = conn.device

    # Arista EOS bootstrap configuration for r6
    # r4:Gi5 connects to r6:eth1 (Ethernet1 in EOS)
    r6_config = """
!
transceiver qsfp default-mode 4x10G
!
hostname r6
!
ipv6 routing
!
username ztp privilege 15 secret cisco
!
router ospfv3 21
   router-id 6.6.6.0
   passive-interface default
   no passive-interface Ethernet1
!
interface Ethernet1
   description Uplink-to-r4
   no switchport
   ipv6 enable
   ipv6 ospfv3 21 area 0.0.0.10
   ipv6 ospfv3 21 network point-to-point
   ipv6 ospfv3 21 hello-interval 1
   no shutdown
!
interface Loopback0
   description Global-IPv6-Loopback
   ipv6 enable
   ipv6 address 2600:bad:c0de::6/128
   ipv6 ospfv3 21 area 0.0.0.10
!
aaa authorization exec default local
aaa authentication policy local allow-nopassword-remote-login
!
end
""".strip().splitlines()

    print("Writing bootflash:r6.cfg on r4 via tclsh...")
    try:
        channel.send_command_timing("tclsh")
        channel.send_command_timing('set outfile [open "bootflash:r6.cfg" w+]')

        for line in r6_config:
            sanitized = line.replace('"', '\\"').replace('[', '\\[').replace(']', '\\]').replace('$', '\\$')
            channel.send_command_timing(f'puts $outfile "{sanitized}"')

        channel.send_command_timing('close $outfile')
        channel.send_command_timing('tclquit')

        print("Successfully created bootflash:r6.cfg on r4!")
        verify_output = channel.send_command("more bootflash:r6.cfg")
        print("\n--- Staged File Content ---")
        print(verify_output)
        print("---------------------------\n")
        return True

    except Exception as e:
        print(f"Error writing file via tclsh: {e}")
        return False
    finally:
        conn.close()

def r4_config_gi5():
    dev = "r4"
    conn = connect.get_connection(dev)
    if not conn:
        print("Failed to connect to r4")
        return False

    iface = "GigabitEthernet5"

    # Option 59: tftp://[2600:bad:c0de:46::4]/r6.cfg
    # Hex: 746674703a2f2f5b323630303a6261643a633064653a34363a3a345d2f72362e636667
    cmd_list = f"""
tftp-server bootflash:r6.cfg
ipv6 unicast-routing
!
ipv6 dhcp pool ZTP-R6
 address prefix 2600:bad:c0de:46::/64
 option 59 hex 746674703a2f2f5b323630303a6261643a633064653a34363a3a345d2f72362e636667
!
router ospfv3 21
  address-family ipv6 unicast
    passive-interface default
    no passive-interface {iface}
  exit-address-family
!
interface {iface}
  shut
  ipv6 enable
  ipv6 address 2600:bad:c0de:46::4/64
  ipv6 dhcp server ZTP-R6
  ipv6 nd managed-config-flag
  ipv6 nd other-config-flag
  no ipv6 nd suppress-ra
  ospfv3 21 ipv6 network point-to-point
  ospfv3 21 ipv6 hello-interval 1
  ospfv3 21 ipv6 area 10
  no shut
!
end
""".strip().splitlines()

    print(f"Configuring {iface}, TFTP, and DHCPv6 services on {dev}...")
    output = conn.device.send_config_set(cmd_list)
    verify_output = conn.device.send_command(f"show running-config interface {iface}")
    conn.close()
    print(output)
    print(verify_output)
    print("Configured!")
    return True

def r4_check_ospf_neighbor():
    dev = "r4"
    conn = connect.get_connection(dev)
    if conn:
        output = conn.device.send_command("show ipv6 ospf neighbor")
        conn.close()
        return output
    return ""

def add_r6_device():
    dev = "r6"
    if dev not in creds.get_devices():
        add.add_device(
            hostname=dev,
            ipv6_addr="2600:bad:c0de:46::6",
            vendor="ios",
            template="core",
            username="cisco",
            password="cisco"
        )
        print(f"device {dev} added!")
        return True
    print(f"device {dev} alredy exists!")
    return False

def main():
    if not r4_tftp_file():
        print("TFTP file staging failed.")
        return False
    time.sleep(2)

    if not r4_config_gi5():
        print("r4 configuration failed.")
        return False

    add_r6_device()

    print("\nr4 configured and serving TFTP. Waiting for r6 (Arista) to complete ZTP and establish OSPFv3...")
    for check in range(1, 19):
        neighbors = r4_check_ospf_neighbor()
        if "FULL" in neighbors and "6.6.6.0" in neighbors:
            print(f"\nSuccess! OSPFv3 neighbor 6.6.6.0 (r6) is FULL on attempt {check}:")
            print(neighbors)
            return True
        print(f"Check {check}/18: r6 not adjacent yet. Waiting 10s...")
        time.sleep(10)

    print("Timed out waiting for r6 to complete ZTP.")
    return False

if __name__ == "__main__":
    main()