r"""
flash.py - Flash build/jason_fw.bin by copying it onto the Nucleo's ST-LINK USB drive
("NOD_F439ZI"). Works on Windows and Ubuntu with no ST software installed.

    python flash.py            # find the drive automatically
    python flash.py E:\        # or give its mount point
    python flash.py --backup   # restore the pre-FreeRTOS super-loop firmware (backup/superloop)
"""
import os
import shutil
import string
import sys
import time
from pathlib import Path

BIN = Path(__file__).parent / "build" / "jason_fw.bin"
BACKUP_BIN = Path(__file__).parent / "backup" / "superloop" / "jason_fw.bin"


def find_drive() -> Path | None:
    if os.name == "nt":
        roots = [Path(f"{d}:\\") for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
    else:
        user = os.environ.get("USER", "")
        roots = [p for base in (f"/media/{user}", f"/run/media/{user}", "/media")
                 if Path(base).is_dir() for p in Path(base).iterdir()]
    for r in roots:
        if (r / "MBED.HTM").exists() or (r / "DETAILS.TXT").exists():
            return r
    return None


def main() -> int:
    global BIN
    args = sys.argv[1:]
    if "--backup" in args:
        args.remove("--backup")
        BIN = BACKUP_BIN
    if not BIN.exists():
        print(f"{BIN} not found - build first (see README)")
        return 1
    drive = Path(args[0]) if args else find_drive()
    if not drive:
        print("Nucleo drive (NOD_F439ZI) not found. Is the board plugged into the ST-LINK USB port?")
        return 1
    print(f"Flashing {BIN.name} ({BIN.stat().st_size} bytes) -> {drive}")
    shutil.copyfile(BIN, drive / BIN.name)
    # ST-LINK programs, then the drive re-enumerates; FAIL.TXT appears on error.
    for _ in range(30):
        time.sleep(1)
        if (drive / "FAIL.TXT").exists():
            print("Flash FAILED:", (drive / "FAIL.TXT").read_text(errors="replace"))
            return 1
        if (drive / "MBED.HTM").exists() and not (drive / BIN.name).exists():
            break
    print("Done. The board resets and starts sending telemetry.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
