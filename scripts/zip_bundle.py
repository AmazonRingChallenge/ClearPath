"""Zip backend/dist for uploading in the AWS console, after scripts/build_lambda.sh.

    python scripts/zip_bundle.py                 writes backend/build/clearpath-lambda.zip

The same code always gives the same file. It prints two checksums. The second is the one AWS shows on
the function's Code tab as "Code SHA-256", so you can see that the upload is the file you meant.
"""

from __future__ import annotations

import base64
import hashlib
import sys
import zipfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
LONG_AGO = (1980, 1, 1, 0, 0, 0)  # when a file was written must not change the checksum


def main() -> None:
    dist = BACKEND / "dist"
    if not (dist / "clearpath").is_dir():
        sys.exit("backend/dist is missing. Run scripts/build_lambda.sh first.")
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else BACKEND / "build" / "clearpath-lambda.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(p for p in dist.rglob("*") if p.is_file()):
            entry = zipfile.ZipInfo(path.relative_to(dist).as_posix(), LONG_AGO)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16  # readable by the Lambda, wherever this was built
            bundle.writestr(entry, path.read_bytes())
    digest = hashlib.sha256(target.read_bytes())
    print(f"{target}: {target.stat().st_size / 1e6:.1f} MB")
    print(f"sha256             {digest.hexdigest()}")
    print(f"AWS Code SHA-256   {base64.b64encode(digest.digest()).decode()}")


if __name__ == "__main__":
    main()
