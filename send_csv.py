"""Batch reward payout sender driven by a CSV file.

Reads a CSV (default ``rewards.csv``; one ``address,amount[,extra]`` payout per line) and, for each row,
runs :mod:`send_nogui_noconf` to sign locally and broadcast the payment via a running node. Without
``--yes`` it only prints what it would send (dry run); with ``--yes`` it actually sends.

Example ``rewards.csv``::

    25125e9bb305fafd51ceb2858d355f77da99550b933ec0923cd156ff,1310.4750655411829,5111
    8f2d03c817c3d36a864c99a27f6b6179eb1898a631bc007a7e0ffa39,603.0595488461871,2352

The amount actually sent is the CSV amount minus ``--fee`` (default 0.01, the static base fee; post-fork
the node's base fee is congestion-responsive — see ``GET /api/fee`` — so set it accordingly), so the
payout plus its fee equals the CSV figure. A row is counted as sent ONLY when send_nogui_noconf exits 0
(the node answered "Success"); failures are reported and summarised, never counted as sent.

NO SAFETY there beyond that: be sure what you do.
"""

import argparse
import os
import subprocess
import sys
import time
from decimal import Decimal, InvalidOperation

from wallet_helpers import amount_str

__version__ = "0.1.0"

# resolved next to this script, not against the cwd (run from elsewhere, every row used to "fail")
SEND_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "send_nogui_noconf.py")
PYTHON_EXECUTABLE = sys.executable or "python3"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Bismuth batch reward sender")
    parser.add_argument("-y", "--yes", action="store_true", help="actually send (default: dry run)")
    parser.add_argument("-w", "--wallet", required=True, help="path to wallet.der")
    parser.add_argument("-f", "--file", default="rewards.csv", help="payout CSV (address,amount[,extra])")
    parser.add_argument("--fee", default="0.01", help="fee deducted from each payout (default 0.01)")
    args = parser.parse_args(argv)

    fee = Decimal(args.fee)
    total, sent, failed = Decimal(0), 0, []
    with open(args.file, "r") as f:
        rows = [line.strip().split(",") for line in f if line.strip()]
    for data in rows:
        if len(data) < 2:
            continue
        address = data[0].strip()
        try:
            gross = Decimal(data[1].strip())
            amount = amount_str(gross - fee)
        except (InvalidOperation, ValueError):
            print("Skipping row with bad amount: %s" % data)
            failed.append(address)
            continue
        if Decimal(amount) <= 0:
            print("Skipping %s: amount %s does not cover the fee %s" % (address, gross, fee))
            failed.append(address)
            continue
        command = [PYTHON_EXECUTABLE, SEND_PATH, amount, address, "", "", args.wallet, "--fee", str(fee)]
        if not args.yes:
            print("Would run: %s (pass --yes to send)" % " ".join(command))
            continue
        print("Running: %s" % " ".join(command))
        rc = subprocess.call(command)
        if rc == 0:
            sent += 1
            total += gross
        else:
            print("FAILED (exit %d): %s %s" % (rc, address, amount))
            failed.append(address)
        time.sleep(1)

    print("%d transactions sent, %s $BIS total (gross)." % (sent, total))
    if failed:
        print("%d FAILED: %s" % (len(failed), ", ".join(failed)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
