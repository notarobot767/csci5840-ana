#!/usr/bin/env python3
"""
Network Troubleshooting Email Notification Module.

Formats diagnostic troubleshooting reports into color-coded HTML emails with
plain-text fallbacks, gathers supporting configuration/CLI/unit-test files as
`.txt` attachments, and delivers them to administrators via Gmail SMTP/SSL.

Expected configuration in ``secrets/email_config.yaml``::

    smtp_server: smtp.gmail.com
    smtp_port: 465
    sender_email: sender@gmail.com
    app_password: "xxxx xxxx xxxx xxxx"
    admins:
      - admin1@example.com
      - admin2@example.com
"""

import html
import smtplib
import subprocess
import sys
from email.message import EmailMessage

import file_object
from dev import connect, show


def get_email_config() -> dict:
    """Load SMTP credentials and administrator recipient settings from YAML.

    Returns:
        dict: Configuration dictionary loaded from ``secrets/email_config.yaml``,
        or an empty dictionary if the file is missing or invalid.
    """
    return file_object.read_file_yaml("secrets/email_config.yaml", default={}) or {}


def _format_html_report(device: str, passed: bool, report_text: str) -> str:
    """Render plain-text diagnostic logs into a styled HTML email body.

    Applies syntax highlighting to match the live web terminal color scheme:
      - ``success!:`` lines are rendered in bold green.
      - ``failure!:`` lines are rendered in bold red.
      - ``test:`` lines are rendered in amber/yellow.

    Args:
        device: Target hostname/identifier (e.g., ``"r3"``).
        passed: Overall pass/fail status used for the header status badge.
        report_text: Raw stdout captured from ``tshoot.py``.

    Returns:
        str: Complete HTML document string ready for MIME attachment.
    """
    status_color = "#28a745" if passed else "#dc3545"
    status_label = "PASSED" if passed else "FAILED"

    colored_lines = []
    for line in report_text.splitlines():
        # Escape raw router CLI characters (<, >, &) so they cannot break HTML tags
        escaped = html.escape(line)
        lower = line.strip().lower()

        if lower.startswith("success!:"):
            colored_lines.append(f'<span style="color: #28a745; font-weight: bold;">{escaped}</span>')
        elif lower.startswith("failure!:"):
            colored_lines.append(f'<span style="color: #dc3545; font-weight: bold;">{escaped}</span>')
        elif lower.startswith("test:"):
            colored_lines.append(f'<span style="color: #d39e00;">{escaped}</span>')
        else:
            colored_lines.append(escaped)

    body_pre = "\n".join(colored_lines)
    return f"""
    <html>
      <body style="font-family: Arial, sans-serif; color: #222;">
        <h2>Troubleshooting Report: <code>{html.escape(device)}</code>
          <span style="background:{status_color}; color:#fff; padding:3px 8px; border-radius:4px; font-size:14px;">
            {status_label}
          </span>
        </h2>
        <pre style="background:#1e1e1e; color:#f1f1f1; padding:14px; border-radius:6px; font-family:monospace; font-size:13px; overflow-x:auto;">{body_pre}</pre>
      </body>
    </html>
    """


def _run_unit_tests_output() -> str:
    """Execute the local pytest suite and capture combined console output.

    Runs ``pytest -v -n auto`` in a subprocess with a 120-second safeguard timeout
    so unit test results can be bundled alongside live router diagnostics.

    Returns:
        str: Formatted report header (exit code and pass/fail status) followed by
        combined stdout and stderr output, or an error summary on failure.
    """
    try:
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-v", "-n", "auto"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = (res.stdout or "") + (f"\n{res.stderr}" if res.stderr else "")
        status_header = (
            f"Exit Code: {res.returncode} ({'PASSED' if res.returncode == 0 else 'FAILED'})\n"
            f"{'=' * 60}\n"
        )
        return status_header + (output.strip() or "(no pytest output)")
    except Exception as exc:
        return f"Error running unit tests: {exc}"

def _fetch_live_device_outputs(device: str) -> dict[str, str]:
    """Fetch running config and show outputs in a fresh process (main-thread safe for SIGALRM)."""
    code = (
        "import json, sys; sys.path.insert(0, 'src'); "
        "from dev import connect; "
        "dev = sys.argv[1]; "
        "conn = connect.get_connection(dev); "
        "out = {}; "
        "exec('''"
        "if conn:\\n"
        "  try:\\n"
        "    out['running_config'] = (conn.get_config('running') or {}).get('running', '').strip()\\n"
        "    for k, c in [('sh_ipv6_route','show ipv6 route'),('sh_ipv6_int_brief','show ipv6 interface brief'),('sh_int_desc','show interface description')]:\\n"
        "      out[k] = conn.device.send_command(c, read_timeout=15).strip() if hasattr(conn,'device') else next(iter(conn.cli([c]).values())).strip()\\n"
        "  finally:\\n"
        "    conn.close()\\n"
        "'''); "
        "print(json.dumps(out))"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-c", code, device],
            capture_output=True,
            text=True,
            timeout=45,
        )
        if res.returncode == 0 and res.stdout.strip():
            import json
            return json.loads(res.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return {}

def _collect_attachments(device: str) -> list[tuple[str, str]]:
    """Gather local files and live device outputs as ``(filename, content)`` tuples."""
    attachments = []

    # 1. Golden config (local file on disk)
    golden_cfg = show.get_golden(device)
    if golden_cfg:
        attachments.append((f"{device}_golden_config.txt", golden_cfg))

    # 2. Unit tests output (local pytest suite)
    #attachments.append((f"{device}_unit_tests.txt", _run_unit_tests_output()))

    # 3. Live device config + show commands (run in subprocess so SIGALRM works with threaded=True)
    live = _fetch_live_device_outputs(device)
    for key in ("running_config", "sh_ipv6_route", "sh_ipv6_int_brief", "sh_int_desc"):
        content = live.get(key) or f"Unable to retrieve {key} from {device}."
        attachments.append((f"{device}_{key}.txt", content))

    return attachments

def send_tshoot_report(device: str, report_text: str, passed: bool) -> tuple[bool, str]:
    """Build and send a troubleshooting report email with diagnostic attachments.

    Constructs a multipart MIME email containing a plain-text body, a color-coded
    HTML body, and `.txt` attachments for configs, CLI state, and unit tests,
    then transmits it over SSL to the configured SMTP server.

    Args:
        device: Target device identifier (e.g., ``"r3"``).
        report_text: Full console log output produced by ``tshoot.py``.
        passed: ``True`` if all troubleshooting checks passed (exit code 0),
            ``False`` otherwise.

    Returns:
        tuple[bool, str]: A ``(success, status_message)`` tuple suitable for
        streaming back to the web UI terminal.
    """
    cfg = get_email_config()
    sender = cfg.get("sender_email")
    password = cfg.get("app_password")
    admins = cfg.get("admins", [])
    smtp_server = cfg.get("smtp_server", "smtp.gmail.com")
    smtp_port = int(cfg.get("smtp_port", 465))

    if not sender or not password or not admins:
        return False, "Missing sender_email, app_password, or admins in secrets/email_config.yaml"

    status_tag = "PASS" if passed else "ALERT - FAIL"
    msg = EmailMessage()
    msg["Subject"] = f"[{status_tag}] Network Troubleshoot Report: {device}"
    msg["From"] = sender
    msg["To"] = ", ".join(admins)

    # Set plain-text fallback first, then attach colorized HTML alternative
    msg.set_content(report_text)
    msg.add_alternative(_format_html_report(device, passed, report_text), subtype="html")

# Attach configs, CLI state snapshots, and pytest results as separate .txt files
    attachments = _collect_attachments(device)
    for filename, content in attachments:
        msg.add_attachment(
            content.encode("utf-8"),
            maintype="text",
            subtype="plain",
            filename=filename,
        )

    try:
        with smtplib.SMTP_SSL(smtp_server, smtp_port, timeout=15) as server:
            server.login(sender, password)
            server.send_message(msg)
        return True, f"Report emailed to {len(admins)} admin(s) with {len(attachments)} attachment(s)"
    except Exception as exc:
        return False, f"Failed to send email: {exc}"