"""Check built distributions before they are published: one version, in every file and every pin.

Reads the metadata inside each wheel and sdist, not its filename: the version must be VERSION, and
every `auryn-*==` requirement must pin VERSION too, so `falkordb-auryn==X` installs exactly the X
of every plugin. PyPI doesn't let a published file be replaced, so a mismatch has to stop here.

Usage: python .github/scripts/check_dist.py VERSION DIST_DIR   (needs `packaging`)
Used by release.yml (the release version) and tests.yml (the local-only version of install tests).
"""

import email.message
import pathlib
import sys
import tarfile
import zipfile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version


def _metadata(path: pathlib.Path) -> email.message.Message:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as z:
            name = next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
            return email.message_from_bytes(z.read(name))
    with tarfile.open(path) as t:
        name = next(n for n in t.getnames() if n.count("/") == 1 and n.endswith("/PKG-INFO"))
        return email.message_from_bytes(t.extractfile(name).read())


def problems(version: str, dist: pathlib.Path) -> list[str]:
    # Compared as versions, not text: the tag `0.4.0-rc.1` builds `0.4.0rc1`.
    want = Version(version)
    files = sorted([*dist.glob("*.whl"), *dist.glob("*.tar.gz")])
    found = [] if files else [f"no wheel or sdist in {dist}"]
    for path in files:
        meta = _metadata(path)
        if Version(meta["Version"]) != want:
            found.append(f"{path.name}: version {meta['Version']}, expected {want}")
        for line in meta.get_all("Requires-Dist", []):
            requirement = Requirement(line)
            if not canonicalize_name(requirement.name).startswith("auryn-"):
                continue
            for pin in requirement.specifier:
                if pin.operator == "==" and Version(pin.version) != want:
                    found.append(f"{path.name}: requires {line}, expected =={want}")
    return found


if __name__ == "__main__":
    found = problems(sys.argv[1], pathlib.Path(sys.argv[2]))
    for problem in found:
        print(f"::error::{problem}")
    if found:
        raise SystemExit(1)
    print(f"every file and every auryn-* pin is at {Version(sys.argv[1])}")
