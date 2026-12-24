#!/usr/bin/env python3
"""Tell when Civil's two-factor code changed after Jackil last took it over.

``apps/mfa`` came from Civil and has changes of its own since, so the two are
never equal. ``mfa_upstream.json`` has the hash of each of Civil's files as they
were when somebody last compared them. A file that is different now may be a fix
Jackil needs too. Once that is settled, ``--accept`` writes the new hashes down.

    CIVIL_MFA_PATH=../Civil/apps/mfa python scripts/check_mfa_sync.py
"""

import hashlib
import json
import os
import sys
from pathlib import Path

SEEN = Path(__file__).resolve().with_name("mfa_upstream.json")


def hashes(root):
    """Every file of the app but its tests, which each project has its own of."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts and not path.name.startswith("test")
    }


def main(arguments):
    where = os.environ.get("CIVIL_MFA_PATH")
    if not where:
        print("Skipped: CIVIL_MFA_PATH is not set.")
        return 0
    now = hashes(Path(where).expanduser())
    if not now:
        print(f"There is no code in {where}.")
        return 1
    if "--accept" in arguments:
        SEEN.write_text(json.dumps(now, indent=2) + "\n")
        print(f"Wrote down {len(now)} files.")
        return 0

    seen = json.loads(SEEN.read_text())
    changed = [name for name in sorted(seen | now) if seen.get(name) != now.get(name)]
    if changed:
        print("Civil changed these. Take over what Jackil needs, then run this with --accept:")
        for name in changed:
            how = "new" if name not in seen else "changed" if name in now else "gone"
            print(f"  {name} ({how})")
        return 1
    print(f"Nothing new in Civil: {len(now)} files.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
