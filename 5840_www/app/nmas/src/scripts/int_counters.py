#!/usr/bin/env python3

import argparse
import time
from datetime import datetime
from dev import connect, creds

def clear_counters(conn, device: str):
    """Clears all interface counters based on the device's OS driver."""
    driver = creds.get_driver(device)

    if driver == "ios":
        # IOS prompts: "Clear 'show interface' counters on all interfaces [confirm]"
        conn.device.send_command_timing("clear counters")
        conn.device.send_command_timing("\n")
    elif driver == "eos":
        conn.cli(["clear counters"])
    else:
        print(f"Counter clearing not configured for driver '{driver}'.")

def stream_interface_counters(device: str, interval: int = 5, clear: bool = False):
    """Streams live interface counters in the terminal every `interval` seconds."""
    conn = connect.get_connection(device)
    if not conn:
        return

    try:
        if clear:
            print(f"Clearing counters on {device}...")
            clear_counters(conn, device)
            time.sleep(1)

        while True:
            counters = conn.get_interfaces_counters()
            now = datetime.now().strftime("%H:%M:%S")

            # ANSI escape code clears the container terminal and resets cursor to top-left
            print("\033[2J\033[H", end="")
            print(f"Device: {device} | Updated: {now} (Ctrl+C to stop)\n")
            print(f"{'Interface':<22} {'RX Pkts':>12} {'TX Pkts':>12} {'RX Err':>8} {'TX Err':>8} {'RX Drop':>8} {'TX Drop':>8}")
            print("-" * 82)

            for intf, stats in sorted(counters.items()):
                print(
                    f"{intf:<22} "
                    f"{stats.get('rx_unicast_packets', 0):>12} "
                    f"{stats.get('tx_unicast_packets', 0):>12} "
                    f"{stats.get('rx_errors', 0):>8} "
                    f"{stats.get('tx_errors', 0):>8} "
                    f"{stats.get('rx_discards', 0):>8} "
                    f"{stats.get('tx_discards', 0):>8}"
                )

            time.sleep(interval)

    except KeyboardInterrupt:
        print("\nStopped streaming.")
    finally:
        conn.close()

def main():
    parser = argparse.ArgumentParser(description="Stream live interface counters from a network device.")
    parser.add_argument("device", help="Target device name (e.g., r3, r8)")
    parser.add_argument("-i", "--interval", type=int, default=5, help="Polling interval in seconds (default: 5)")
    parser.add_argument("-c", "--clear", action="store_true", help="Clear all interface counters before streaming")
    args = parser.parse_args()

    stream_interface_counters(args.device, interval=args.interval, clear=args.clear)

if __name__ == "__main__":
    main()