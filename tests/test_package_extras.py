"""The install design, checked on the workspace's pyproject files.

- `pip install falkordb-auryn` installs the core and every plugin.
- `pip install "auryn-core[python,http]"` installs the core and only the plugins named.
- Extras on the umbrella are only the heavy optional parts.
- Every auryn-* pin is `==` (lockstep). The number in these files is a placeholder: a package's
  version comes from git (see tests/core/test_version.py), every build pins to the version it is
  built at (hatch_build.py), and release.yml checks the built files (check_dist.py).
"""

import importlib.util
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UMBRELLA_EXTRAS = {"embedded", "oracle-live", "sql-all", "all"}
# Core extras that are not one-plugin-each.
CORE_OWN_EXTRAS = {"llm", "embedded", "all"}
CORE_DRIVER_EXTRAS = {"oracle-live": "auryn-oracle[live]", "sql-all": "auryn-sql[all]"}


def _name(requirement: str) -> str:
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
    assert match, requirement
    return re.sub(r"[-_.]+", "-", match.group().lower())


def _project(path: Path) -> dict:
    # The requirements that carry an auryn-* pin are dynamic: they are declared under the build
    # hook's table and become [project] fields at build time (hatch_build.py). Read them as such.
    data = tomllib.loads(path.read_text())
    return data["project"] | data["tool"]["hatch"].get("metadata", {}).get("hooks", {}).get("custom", {})


def _members() -> dict[str, dict]:
    return {_project(p)["name"]: _project(p) for p in sorted((ROOT / "packages").glob("*/pyproject.toml"))}


def _version() -> str:
    # The version the pins carry in the repo, read off the umbrella's pin on the core.
    core = next(r for r in _project(ROOT / "pyproject.toml")["dependencies"] if _name(r) == "auryn-core")
    return core.partition("==")[2]


def _plugins() -> set[str]:
    return set(_members()) - {"auryn-core"}


def test_umbrella_installs_core_and_every_plugin():
    deps = _project(ROOT / "pyproject.toml")["dependencies"]
    assert {_name(r) for r in deps} == _plugins() | {"auryn-core"}
    assert sorted(deps) == sorted(f"{name}=={_version()}" for name in _plugins() | {"auryn-core"})


def test_umbrella_extras_are_only_the_heavy_optional_parts():
    extras = _project(ROOT / "pyproject.toml")["optional-dependencies"]
    v = _version()
    assert set(extras) == UMBRELLA_EXTRAS
    assert extras["embedded"] == [f"auryn-core[embedded]=={v}"]
    assert extras["oracle-live"] == [f"auryn-oracle[live]=={v}"]
    assert extras["sql-all"] == [f"auryn-sql[all]=={v}"]
    assert sorted(extras["all"]) == sorted([f"auryn-oracle[live]=={v}", f"auryn-sql[all]=={v}"])


def test_core_has_one_extra_per_plugin():
    extras = _project(ROOT / "packages/core/pyproject.toml")["optional-dependencies"]
    v = _version()
    plugin_extras = set(extras) - CORE_OWN_EXTRAS - set(CORE_DRIVER_EXTRAS)
    assert plugin_extras == {name.removeprefix("auryn-") for name in _plugins()}
    for extra in plugin_extras:
        assert extras[extra] == [f"auryn-{extra}=={v}"]
    for extra, requirement in CORE_DRIVER_EXTRAS.items():
        assert extras[extra] == [f"{requirement}=={v}"]


def test_core_all_is_every_plugin_and_both_drivers():
    # The same set as `falkordb-auryn[all]`, so `[all]` means the same on both packages.
    v = _version()
    core_all = _project(ROOT / "packages/core/pyproject.toml")["optional-dependencies"]["all"]
    drivers = {"auryn-oracle": "auryn-oracle[live]", "auryn-sql": "auryn-sql[all]"}
    assert sorted(core_all) == sorted(f"{drivers.get(name, name)}=={v}" for name in _plugins())


def test_plugin_to_plugin_dependencies_are_pinned_to_the_same_release():
    # A plugin that reuses another (auryn-cuda -> auryn-cpp, auryn-oracle -> auryn-sql) must get
    # that plugin's same release. The dependency on auryn-core stays unpinned on purpose: the
    # runtime plugin auto-install (core/plugins.py) installs a plugin into a running core and must
    # not move the core under it.
    plugins, version = _plugins(), _version()
    for name, project in _members().items():
        for requirement in project.get("dependencies", []):
            dep = _name(requirement)
            if dep in plugins:
                assert requirement.split("#")[0].strip() == f"{dep}=={version}", (name, requirement)


def test_every_summary_fits_pypi():
    # PyPI rejects an upload whose summary (the `description` field) is over 512 characters.
    projects = [_project(ROOT / "pyproject.toml"), *_members().values()]
    too_long = {p["name"]: len(p["description"]) for p in projects if len(p["description"]) > 512}
    assert not too_long, too_long


def test_every_pin_is_declared_where_the_build_hook_fills_it_in():
    # hatch_build.py fills the pins in at build time, from its own table. A pin left under
    # [project] would be shipped as written. The hook has to be inside each package that has pins
    # (an sdist holds one package's directory), so there are copies, and they must not drift.
    hooks = []
    for f in [ROOT / "pyproject.toml", *sorted((ROOT / "packages").glob("*/pyproject.toml"))]:
        data = tomllib.loads(f.read_text())
        static = data["project"].get("dependencies", []) + [
            r for rs in data["project"].get("optional-dependencies", {}).values() for r in rs
        ]
        assert not [r for r in static if _name(r).startswith("auryn-") and "==" in r], f
        hooked = data["tool"]["hatch"].get("metadata", {}).get("hooks", {}).get("custom")
        if hooked:
            assert set(hooked) <= set(data["project"]["dynamic"]), f
            assert {"file": "hatch_build.py"} in data["tool"]["uv"]["cache-keys"], f  # an edit to it rebuilds
            hooks.append((f.parent / "hatch_build.py").read_text())
    assert len(hooks) > 1 and len(set(hooks)) == 1


def test_installed_auryn_packages_satisfy_each_others_pins():
    # `pip check`, for the Auryn packages of this environment: built from one tree they fit
    # together whatever version git gave them. With fixed `==0.1.0` pins they did not.
    from importlib.metadata import distributions

    from packaging.requirements import Requirement

    ours = {_name(d.metadata["Name"]): d for d in distributions()}
    ours = {name: d for name, d in ours.items() if name == "falkordb-auryn" or name.startswith("auryn-")}
    assert "auryn-core" in ours
    for name, dist in ours.items():
        for r in dist.requires or []:
            requirement = Requirement(r)
            if _name(requirement.name) in ours:
                installed = ours[_name(requirement.name)].version
                assert requirement.specifier.contains(installed, prereleases=True), (name, r, installed)


def test_no_plugin_requires_the_umbrella():
    for project in _members().values():
        requirements = project.get("dependencies", []) + [
            r for rs in project.get("optional-dependencies", {}).values() for r in rs
        ]
        assert "falkordb-auryn" not in {_name(r) for r in requirements}


def _wheel(folder: Path, name: str, version: str, *requires: str) -> None:
    lines = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}", *(f"Requires-Dist: {r}" for r in requires)]
    stem = f"{name.replace('-', '_')}-{version}"
    with zipfile.ZipFile(folder / f"{stem}-py3-none-any.whl", "w") as z:
        z.writestr(f"{stem}.dist-info/METADATA", "\n".join(lines) + "\n")


def test_check_dist_finds_a_wrong_version_and_a_wrong_pin(tmp_path):
    spec = importlib.util.spec_from_file_location("check_dist", ROOT / ".github/scripts/check_dist.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.problems("0.4.0", tmp_path)  # nothing built is a failure too

    # A pre-release tag is normalized by the build; a plugin's bare `auryn-core` carries no pin.
    _wheel(tmp_path, "auryn-core", "0.4.0rc1", "click>=8", 'auryn-python==0.4.0rc1; extra == "python"')
    _wheel(tmp_path, "auryn-python", "0.4.0rc1", "auryn-core")
    assert module.problems("0.4.0-rc.1", tmp_path) == []

    _wheel(tmp_path, "auryn-go", "0.0.0.dev0", "auryn-core")
    _wheel(tmp_path, "falkordb-auryn", "0.4.0rc1", "auryn-core==0.4.0rc1", "auryn-sql[all]==0.1.0")
    found = module.problems("0.4.0-rc.1", tmp_path)
    assert len(found) == 2
    assert "auryn_go" in found[0] and "0.0.0.dev0" in found[0]
    assert "falkordb_auryn" in found[1] and "auryn-sql[all]==0.1.0" in found[1]

    # As release.yml runs it: a process of its own, failing the job.
    script = ROOT / ".github/scripts/check_dist.py"
    run = subprocess.run([sys.executable, script, "0.4.0-rc.1", tmp_path], capture_output=True, text=True)
    assert run.returncode == 1
    assert run.stdout.splitlines() == [f"::error::{problem}" for problem in found], run.stderr
