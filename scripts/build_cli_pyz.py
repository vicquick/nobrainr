#!/usr/bin/env python3
"""Build the standalone ``nobrainr-cli.pyz`` (stdlib-only zipapp), install-cli.sh and SHA256SUMS.

Usage:
    python scripts/build_cli_pyz.py [--out dist] [--tag cli-vX.Y.Z]

With ``--tag`` the build fails unless the tag matches ``client_cli.__version__``.
The archive holds exactly one module (the client) and a ``__main__``; it runs on
any Python >= 3.10 without installing nobrainr or any third-party package.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sys
import tempfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "nobrainr" / "client_cli.py"
MAIN = """import sys

if sys.version_info < (3, 10):
    sys.exit("nobrainr-cli needs Python >= 3.10")

from nobrainr_cli import main

raise SystemExit(main())
"""


def version_of(path: Path) -> str:
    m = re.search(r'^__version__ = "([^"]+)"', path.read_text(encoding="utf-8"), re.M)
    if not m:
        raise SystemExit(f"no __version__ in {path}")
    return m.group(1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "dist"), help="output directory (default: dist)")
    ap.add_argument("--tag", help="release tag; must be cli-v<__version__>")
    args = ap.parse_args()

    version = version_of(SRC)
    if args.tag and args.tag != f"cli-v{version}":
        raise SystemExit(f"tag {args.tag} does not match client_cli.__version__ {version}")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / "nobrainr-cli.pyz"
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "app"
        stage.mkdir()
        shutil.copyfile(SRC, stage / "nobrainr_cli.py")
        (stage / "__main__.py").write_text(MAIN, encoding="utf-8")
        zipapp.create_archive(stage, target, interpreter="/usr/bin/env python3", compressed=True)
    target.chmod(0o755)

    installer = out / "install-cli.sh"
    shutil.copyfile(ROOT / "scripts" / "install-cli.sh", installer)
    installer.chmod(0o755)
    sums = []
    for f in (target, installer):
        sums.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}")
    (out / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(f"built {target} v{version}")
    print("\n".join(sums))
    return 0


if __name__ == "__main__":
    sys.exit(main())
