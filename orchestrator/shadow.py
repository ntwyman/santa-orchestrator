"""Read-only view of the existing santai handoff. Never claims or launches."""
import argparse
import hashlib
import json
import re
from pathlib import Path

HEADING = re.compile(r"^## (RD-\d{3})\b[^\n]*", re.M)
ALLOCATION = re.compile(r"^Allocation ID (RD-\d{3}-R\d+): up to ([1-9]\d*) CPU-minutes per specialist, at most (one|two) proof specialists\.$",re.M)

def inspect(director, cross_repo, codex):
    pin=hashlib.sha256((director.strip()+"\0"+cross_repo.strip()).encode("utf-8")).hexdigest()
    headings=list(HEADING.finditer(director))
    if not headings:
        return {"state":"manual_review","reason":"no director heading","pin":pin}
    latest=headings[-1]
    section=director[latest.start():]
    matches=list(ALLOCATION.finditer(section))
    out={"pin":pin,"section":latest.group(1),"state":"manual_review"}
    if re.search(r"^PAUSE\s*$",section,re.M):
        return {**out,"reason":"director pause"}
    if len(matches)!=1 or len(re.findall(r"^Allocation ID ",section,re.M))!=1:
        return {**out,"reason":"no unique well-formed latest allocation"}
    aid,minutes,count=matches[0].groups()
    if not aid.startswith(latest.group(1)+"-") or int(minutes)>30:
        return {**out,"reason":"allocation does not match section or exceeds protocol cap"}
    out.update(allocation_id=aid,minutes_per_specialist=int(minutes),specialists=1 if count=="one" else 2)
    receipt=f"Allocation-receipt: {aid} {pin}"
    director_receipt=f"Director-receipt: {pin}"
    lines=set(codex.splitlines())
    if receipt in lines and director_receipt in lines:
        out["state"]="completed"
    elif any(line.startswith(f"Allocation-receipt: {aid} ") for line in lines) or director_receipt in lines:
        out.update(state="manual_review",reason="partial or different-pin receipt")
    else:
        out.update(state="outstanding",reason="no matching remote receipts; local process status unknown")
    return out

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory",type=Path,help="directory containing the three files from one pinned snapshot")
    a=p.parse_args()
    texts=[(a.directory/f).read_text(encoding="utf-8") for f in ("DIRECTOR.md","CROSS_REPO.md","CODEX.md")]
    print(json.dumps(inspect(*texts),indent=2))
if __name__=="__main__":main()
