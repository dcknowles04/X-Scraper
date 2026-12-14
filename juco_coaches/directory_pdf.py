#!/usr/bin/env python3
"""Build coaches.csv from the 3C2A (CCCAA) annual directory PDF.

The directory has one page per member college with a HEAD COACHES list, e.g.

    Baseball: Chris Stevens........ x3456........ cstevens@hancockcollege.edu

Every college with a Baseball line is a baseball program. Usage:

    python directory_pdf.py 3C2A_Directory.pdf

writes
    coaches_directory.csv  head coach contacts as printed in the directory
    programs.csv           college, conference, athletics site: the input for
                           `python scraper.py coaches`, which checks each
                           college's current site (the directory can be a
                           season or two old)

Needs the `pdftotext` command (poppler): `brew install poppler` on a Mac.
"""

from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIRECTORY_URL = "https://cccaa.prestosports.com/about/directory/2024-25/3C2A_Directory_11.18.24.pdf"
FIELDS = ["college", "conference", "head_coach", "email", "phone",
          "source_url", "status", "notes"]

# The directory lists each college's main conference. Baseball splits two of them.
CONFERENCES = {  # keys have spaces removed: the PDF prints "BayValley", "PCAC", ...
    "bayvalley": "Bay Valley", "bigeight": "Big 8", "big8": "Big 8",
    "centralvalley": "Central Valley", "coast": "Coast", "goldenvalley": "Golden Valley",
    "inlandempire": "Inland Empire Athletic", "ieac": "Inland Empire Athletic",
    "orangeempire": "Orange Empire", "pacificcoast": "Pacific Coast", "pcac": "Pacific Coast",
    "southcoast": "South Coast", "westernstate": "Western State",
}
SPLIT_CONFERENCES = {"Coast": "Coast-North or Coast-South",
                     "Western State": "Western State-North or Western State-South"}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"\(?(\d{3})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})")
SMALL_WORDS = {"of", "the", "and"}


def pages(pdf: Path) -> list[str]:
    try:
        text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], check=True,
                              capture_output=True, text=True).stdout
    except FileNotFoundError:
        sys.exit("pdftotext not found. Install poppler (Mac: brew install poppler).")
    return text.split("\f")


def chunks(line: str) -> list[str]:
    return [c.strip() for c in re.split(r"\s{2,}|\t", line) if c.strip()]


def title_case(s: str) -> str:
    words = s.lower().split()
    out = []
    for i, w in enumerate(words):
        if i and w in SMALL_WORDS:
            out.append(w)
        elif w.startswith("mt."):
            out.append("Mt.")
        else:
            out.append(w[:1].upper() + w[1:])
    name = " ".join(out)
    return (name.replace("Miracosta", "MiraCosta").replace("L.a.", "L.A.")
            .replace("Modesto Jr.", "Modesto Junior").replace("Santa Rosa Jr.", "Santa Rosa Junior"))


def parse_header(lines: list[str]) -> dict:
    info = {"college": "", "conference": "", "website": "", "college_phone": "", "area": ""}
    for line in lines:
        if "ADMINISTRATIVE STAFF" in line:
            m = re.search(r"\((\d{3})\)", line)
            if m:
                info["area"] = m.group(1)
            break
        m = re.search(r"Phone:\s*(\(?\d{3}\)?[\s.-]*\d{3}[\s.-]*\d{4})", line)
        if m:
            p = PHONE_RE.search(m.group(1))
            info["college_phone"] = f"({p.group(1)}) {p.group(2)}-{p.group(3)}"
            continue
        for c in chunks(line):
            low = c.lower()
            key = re.sub(r"[^a-z0-9]", "", low)
            if not info["conference"] and key in CONFERENCES:
                info["conference"] = CONFERENCES[key]
            elif not info["college"] and "college" in low and "ccd" not in low \
                    and "district" not in low and not re.search(r"\d", c):
                info["college"] = title_case(c)
            elif not info["website"] and "@" not in c and " " not in c and \
                    re.search(r"[a-z0-9-]+\.(com|edu|org|net)(/|$)", low):
                info["website"] = c
    if not info["area"] and info["college_phone"]:
        info["area"] = info["college_phone"][1:4]
    return info


def full_phone(raw: str, info: dict) -> str:
    """'x3456' -> college phone x3456; '484-8294' -> (916) 484-8294."""
    raw = raw.strip(". ")
    if not raw:
        return ""
    m = re.fullmatch(r"x\s*(\d+)", raw, re.I)
    if m:
        return f"{info['college_phone']} x{m.group(1)}" if info["college_phone"] else raw
    m = PHONE_RE.search(raw)
    if m:
        ext = re.search(r"x\s*(\d+)", raw[m.end():], re.I)
        return f"({m.group(1)}) {m.group(2)}-{m.group(3)}" + (f" x{ext.group(1)}" if ext else "")
    m = re.fullmatch(r"(\d{3})-(\d{4})(?:\s*x\s*(\d+))?", raw)
    if m and info["area"]:
        return f"({info['area']}) {m.group(1)}-{m.group(2)}" + (f" x{m.group(3)}" if m.group(3) else "")
    return raw


def parse_entry(line: str, info: dict) -> tuple[str, str, str, str]:
    """'Title: Name....phone....email' -> (title, name, phone, email)."""
    title, _, rest = line.strip().partition(":")
    email_m = EMAIL_RE.search(rest)
    email = email_m.group(0).lower() if email_m else ""
    if email_m:
        rest = rest[:email_m.start()]
    parts = [p.strip() for p in re.split(r"\.{2,}|\s{3,}|\t", rest) if p.strip(" .")]
    name = parts[0].strip() if parts else ""
    phone = full_phone(" ".join(parts[1:]), info) if len(parts) > 1 else ""
    return title.strip(), name, phone, email


AD_RE = [(re.compile(r"director of athletics|athletics? director|/AD\b|\bAD\b", re.I), 0),
         (re.compile(r"dean.{0,30}athletics|athletics.{0,10}dean", re.I), 1)]
NOT_AD_RE = re.compile(r"\b(asst|assist|assistant|associate athletic director|secretary|"
                       r"admin|clerk|trainer|sid|counselor)\b", re.I)


def ad_rank(title: str) -> int | None:
    if NOT_AD_RE.search(title):
        return None
    for rx, rank in AD_RE:
        if rx.search(title):
            return rank
    return None


def colleges(pdf: Path):
    """Yield (page number, header info, body lines) per college; continuation pages merged."""
    current = None
    for n, page in enumerate(pages(pdf), 1):
        lines = page.splitlines()
        if any("ADMINISTRATIVE STAFF" in ln for ln in lines):
            if current:
                yield current
            current = (n, parse_header(lines), lines)
        elif current and any(re.match(r"\s*[A-Z][\w .&()/'-]*:\s", ln) for ln in lines):
            current = (current[0], current[1], current[2] + lines)
        elif current:
            yield current
            current = None
    if current:
        yield current


def build(pdf: Path) -> tuple[list[dict], list[str]]:
    rows, no_baseball = [], []
    for page_no, info, lines in colleges(pdf):
        baseball = [ln for ln in lines if re.match(r"\s*Baseball\s*(\([^)]*\))?\s*:", ln)]
        if not baseball:
            no_baseball.append(info["college"])
            continue
        _, coach, phone, email = parse_entry(baseball[0], info)
        notes = []
        if info["conference"] in SPLIT_CONFERENCES:
            notes.append(f"directory says {info['conference']}; baseball plays "
                         f"{SPLIT_CONFERENCES[info['conference']]}")
        if not info["conference"]:
            notes.append("conference not found on directory page")
        if info["website"]:
            notes.append(f"athletics site: {info['website']}")
        if coach.upper() in ("TBA", "TBD", "VACANT", ""):
            coach = ""
            notes.append("head coach listed as TBA")
        if email:
            domain = email.split("@")[1]
            if not domain.endswith((".edu", ".us", ".org")):
                notes.append(f"email as printed in the directory uses {domain}, not a college address")
            if domain.endswith(".ecu"):
                notes.append("directory shows '.ecu', probably a misprint of '.edu'")
        status = "found" if email and coach else ""
        if not status:
            # Fallback: athletic director's email and the college phone.
            best = None
            for ln in lines:
                if ":" not in ln or ln.lstrip().startswith("Baseball"):
                    continue
                t, n, p, e = parse_entry(ln, info)
                r = ad_rank(t)
                if r is not None and e and (best is None or r < best[0]):
                    best = (r, t, n, e)
            if best:
                email = best[3]
                notes.append(f"email is the athletic director's ({best[2]}, {best[1]})")
            if not phone and info["college_phone"]:
                phone = info["college_phone"]
                notes.append("phone is the college main line")
            status = "fallback" if (best or phone) else "not_found"
        rows.append({
            "college": info["college"], "conference": info["conference"],
            "head_coach": coach, "email": email, "phone": phone,
            "source_url": f"{DIRECTORY_URL}#page={page_no}",
            "status": status, "notes": "; ".join(notes),
            "athletics_url": ("https://" + info["website"]) if info["website"]
            and not info["website"].startswith("http") else info["website"],
        })
    rows.sort(key=lambda r: (r["conference"] or "zzz", r["college"]))
    return rows, no_baseball


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", type=Path)
    ap.add_argument("-o", "--out", type=Path, default=HERE / "coaches_directory.csv")
    ap.add_argument("--programs", type=Path, default=HERE / "programs.csv")
    args = ap.parse_args()
    rows, no_baseball = build(args.pdf)
    with args.out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    with args.programs.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["college", "conference", "athletics_url"],
                           extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(f"programs list for scraper.py -> {args.programs}")
    counts = {s: sum(r["status"] == s for r in rows) for s in ("found", "fallback", "not_found")}
    print(f"{len(rows)} baseball programs -> {args.out}")
    for s, n in counts.items():
        print(f"  {s:10} {n}")
    print(f"colleges in the directory without a baseball line: {len(no_baseball)}")
    for r in rows:
        if r["status"] != "found":
            print(f"  {r['status']}: {r['college']}  {r['notes']}")


if __name__ == "__main__":
    main()
