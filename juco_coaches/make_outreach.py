#!/usr/bin/env python3
"""Fill outreach_template.txt for each coach in coaches_directory.csv -> outreach.csv.

Only rows with the head coach's own email get send=yes. Rows whose email is the
athletic director's, or whose address looks wrong, get send=no with a reason.
"""

import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Coaches Dylan asked to leave out of the outreach.
EXCLUDED_COLLEGES = {"El Camino College", "Cerritos College", "Palomar College"}


def main() -> None:
    subject_line, _, body = (HERE / "outreach_template.txt").read_text().partition("\n")
    subject = subject_line.removeprefix("Subject:").strip()
    body = body.strip() + "\n"
    out = []
    for r in csv.DictReader((HERE / "coaches_directory.csv").open(encoding="utf-8")):
        last = r["head_coach"].split()[-1] if r["head_coach"] else ""
        reason = ""
        if r["college"] in EXCLUDED_COLLEGES:
            reason = "excluded by request"
        elif r["status"] != "found":
            reason = "email is not the head coach's (" + r["notes"] + ")"
        elif r["email"].endswith(".ecu"):
            reason = "email misprinted in directory (.ecu); confirm the address first"
        out.append({
            "send": "no" if reason else "yes",
            "college": r["college"], "coach": r["head_coach"], "to": r["email"],
            "subject": subject, "body": body.replace("[Last Name]", last),
            "reason": reason,
        })
    with (HERE / "outreach.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["send", "college", "coach", "to", "subject", "body", "reason"])
        w.writeheader()
        w.writerows(out)
    yes = [o for o in out if o["send"] == "yes"]
    print(f"{len(yes)} ready to send, {len(out) - len(yes)} held back -> outreach.csv")
    for o in out:
        if o["send"] == "no":
            print(f"  held: {o['college']}: {o['reason']}")


if __name__ == "__main__":
    main()
