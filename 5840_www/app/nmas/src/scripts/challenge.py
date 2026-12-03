#!/usr/bin/env python3

import time
from dev import connect


def _join_newline(data: dict) -> str:
    return "\n\n".join(f"--- {cmd} ---\n{out}" for cmd, out in data.items() if out)


def push_ios_config(device: str, config_lines: list[str]) -> str | None:
    """Push configuration commands to Cisco IOS-XE via Netmiko."""
    conn = connect.get_connection(device)
    if not conn:
        print(f"[{device}] Failed to establish connection.")
        return None

    try:
        output = conn.device.send_config_set(config_lines)
        conn.device.save_config()
        return output
    except Exception as exc:
        print(f"[{device}] Config push failed: {exc}")
        return None
    finally:
        conn.close()


def push_eos_config(device: str, config_block: str) -> str | None:
    """Push configuration block to Arista EOS via NAPALM load_merge_candidate()."""
    conn = connect.get_connection(device)
    if not conn:
        print(f"[{device}] Failed to establish connection.")
        return None

    try:
        conn.load_merge_candidate(config=config_block)
        diff = conn.compare_config()
        conn.commit_config()
        conn.cli(["write memory"])
        return diff if diff else "Already applied (no diff)"
    except Exception as exc:
        print(f"[{device}] EOS merge failed: {exc}")
        try:
            conn.discard_config()
        except Exception:
            pass
        return None
    finally:
        conn.close()


def configure_traffic_engineering() -> dict[str, str]:
    """
    Configure end-to-end asymmetric traffic engineering with full failover redundancy:
      - Inbound (r5 -> r3 -> s3 -> r1): Strictly via left side.
      - Outbound (r2 -> s4 -> r4 -> r5): Strictly via right side.
    """
    results = {}

    # 1. r3 (Left Border - IOS-XE)
    r3_cmds = [
        "interface GigabitEthernet3",
        "ospfv3 21 ipv6 cost 1000",
        "exit",
        "router ospfv3 21",
        "address-family ipv6 unicast",
        "default-information originate metric 100 metric-type 1",
        "exit-address-family",
        "exit",
        "router bgp 26",
        "address-family ipv6",
        "no neighbor FE80::5%GigabitEthernet2 route-map RM-BGP-TO-R5-OUT out",
        "exit-address-family",
        "exit",
    ]
    results["r3_config"] = push_ios_config("r3", r3_cmds)

    # 2. r4 (Right Border - IOS-XE)
    r4_cmds = [
        "interface GigabitEthernet3",
        "ospfv3 21 ipv6 cost 1000",
        "exit",
        "route-map RM-BGP-TO-R5-OUT permit 10",
        "set as-path prepend 26 26",
        "exit",
        "router ospfv3 21",
        "address-family ipv6 unicast",
        "default-information originate metric 20 metric-type 1",
        "exit-address-family",
        "exit",
        "router bgp 26",
        "address-family ipv6",
        "neighbor FE80::5%GigabitEthernet2 route-map RM-BGP-TO-R5-OUT out",
        "exit-address-family",
        "exit",
    ]
    results["r4_config"] = push_ios_config("r4", r4_cmds)

    # 3. r1 (Left Core - Arista EOS):
    #    - distance 105 in IS-IS prevents OSPFv3 external routes (AD 110) from overriding native IS-IS routes
    #    - IS-IS -> OSPFv3 metric 10 (pulls inbound down left side: r3 -> s3 -> r1)
    #    - OSPFv3 external (::/0) -> IS-IS metric 500 (stops core switches from sending outbound ::/0 to r1)
    r1_cfg = """
route-map RM-ISIS-TO-OSPF3 permit 20
   set metric 10
   set metric-type type-1
   set tag 115
!
route-map RM-OSPF3-EXT-TO-ISIS deny 10
   match tag 115
!
route-map RM-OSPF3-EXT-TO-ISIS permit 20
   set metric 500
   set tag 110
!
router isis CORE
   address-family ipv6 unicast
      distance 105
      no redistribute ospfv3 match external
      redistribute ospfv3 match external route-map RM-OSPF3-EXT-TO-ISIS
!
router ospfv3
   address-family ipv6
      no redistribute isis level-2
      redistribute isis level-2 route-map RM-ISIS-TO-OSPF3
!
"""
    results["r1_config"] = push_eos_config("r1", r1_cfg)

    # 4. r2 (Right Core - Arista EOS):
    #    - distance 105 in IS-IS prevents OSPFv3 external routes (AD 110) from overriding native IS-IS routes
    #    - IS-IS -> OSPFv3 metric 500 (stops s3 from crossing right to s4 -> r2)
    #    - OSPFv3 external (::/0) -> IS-IS metric 10 (pulls outbound strictly via r2 -> s4 -> r4 -> r5)
    r2_cfg = """
route-map RM-ISIS-TO-OSPF3 permit 20
   set metric 500
   set metric-type type-1
   set tag 115
!
route-map RM-OSPF3-EXT-TO-ISIS deny 10
   match tag 115
!
route-map RM-OSPF3-EXT-TO-ISIS permit 20
   set metric 10
   set tag 110
!
router isis CORE
   address-family ipv6 unicast
      distance 105
      no redistribute ospfv3 match external
      redistribute ospfv3 match external route-map RM-OSPF3-EXT-TO-ISIS
!
router ospfv3
   address-family ipv6
      no redistribute isis level-2
      redistribute isis level-2 route-map RM-ISIS-TO-OSPF3
!
"""
    results["r2_config"] = push_eos_config("r2", r2_cfg)

    time.sleep(3)

    # 5. Soft refresh BGP outbound on r3 and r4
    results["r3_bgp_clear"] = connect.run_cmd(
        "r3", "clear bgp ipv6 unicast FE80::5%GigabitEthernet2 soft out"
    )
    results["r4_bgp_clear"] = connect.run_cmd(
        "r4", "clear bgp ipv6 unicast FE80::5%GigabitEthernet2 soft out"
    )

    return results


def verify_traffic_engineering() -> str:
    checks = {
        "r3 route to h1 subnet (Expected: via GigabitEthernet4 / s3)": connect.run_cmd(
            "r3", "show ipv6 route 2600:bad:c0de:110::1"
        ),
        "s3 route to h1 subnet (Expected: via Ethernet3 / r1, metric ~30)": connect.run_cmd(
            "s3", "show ipv6 route 2600:bad:c0de:110::1"
        ),
        "s1 default route ::/0 (Expected: via s2 only)": connect.run_cmd(
            "s1", "show ipv6 route ::/0"
        ),
        "r3 BGP advertised to r5 (Expected: no prepend)": connect.run_cmd(
            "r3", "show bgp ipv6 unicast neighbors FE80::5%GigabitEthernet2 advertised-routes"
        ),
        "r4 BGP advertised to r5 (Expected: 26 26)": connect.run_cmd(
            "r4", "show bgp ipv6 unicast neighbors FE80::5%GigabitEthernet2 advertised-routes"
        ),
    }
    return _join_newline(checks)


def main():
    print("=== Applying End-to-End Inbound (Left) / Outbound (Right) Policy ===")
    for step, res in configure_traffic_engineering().items():
        print(f"  {step}: {'OK' if res is not None else 'FAILED'}")

    print("\n=== Verification ===")
    print(verify_traffic_engineering())


if __name__ == "__main__":
    main()