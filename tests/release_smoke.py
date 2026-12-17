"""Verify locally built artifacts without installing anything into the caller's environment."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import venv


ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = Path("scripts/easy-datacheck.py")
SKILL_FILES = ("SKILL.md", "README.md", "README.zh-CN.md", "LICENSE", "CHANGELOG.md")


def artifact(directory, pattern):
    matches = sorted(directory.glob(pattern))
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one {pattern} in {directory}; found {len(matches)}.")
    return matches[0]


def unpack_skill(distribution, destination):
    skill_paths = [ENTRYPOINT, *map(Path, SKILL_FILES)]
    for folder, pattern in (("scripts/lib", "*.py"), ("references", "*.md")):
        skill_paths.extend(path.relative_to(ROOT) for path in (ROOT / folder).glob(pattern))
    with tarfile.open(distribution, "r:gz") as archive:
        roots = {member.name.partition("/")[0] for member in archive.getmembers()}
        if len(roots) != 1 or not next(iter(roots)):
            raise RuntimeError("Source distribution must have a single top-level directory.")
        prefix = next(iter(roots))
        for relative in skill_paths:
            member = archive.getmember(prefix + "/" + relative.as_posix())
            if not member.isfile():
                raise RuntimeError(f"Not a regular file in the source distribution: {relative}")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source:
                target.write_bytes(source.read())


def invoke(command, working_directory):
    env = {name: value for name, value in os.environ.items() if name not in {"PYTHONPATH", "PYTHONHOME"}}
    run = subprocess.run(command, cwd=working_directory, env=env, capture_output=True, encoding="utf-8", timeout=120)
    if run.returncode != 0:
        raise RuntimeError(f"Command exited {run.returncode}: {command}\n{run.stdout}\n{run.stderr}")
    return run.stdout


def smoke(entrypoint, working_directory):
    doctor = json.loads(invoke([*entrypoint, "doctor", "--json"], working_directory))
    if not doctor.get("ok") or doctor.get("skill") != "easy-datacheck":
        raise RuntimeError(f"Invalid doctor response: {doctor}")
    verdict = json.loads(invoke([*entrypoint, "check", "keys.csv", "--rule", "unique_raw:id",
                                 "--require-complete", "--max-chars", "256"], working_directory))
    if not verdict.get("passed") or not verdict.get("coverage_complete"):
        raise RuntimeError(f"Unexpected key validation verdict: {verdict}")
    return invoke([*entrypoint, "--version"], working_directory).strip()


def verify(directory):
    wheel = artifact(directory, "*.whl")
    distribution = artifact(directory, "*.tar.gz")
    with tempfile.TemporaryDirectory(prefix="easy-datacheck-release-") as temporary:
        root = Path(temporary)
        data = root / "data"
        data.mkdir()
        (data / "keys.csv").write_text("id\n001\n1\n", encoding="utf-8")
        source = root / "easy-datacheck"
        unpack_skill(distribution, source)
        source_version = smoke([sys.executable, "-I", "-B", str(source / ENTRYPOINT)], data)

        environment = root / "venv"
        venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(environment)
        if sys.platform == "win32":
            python = environment / "Scripts/python.exe"
            command = environment / "Scripts/easy-datacheck.exe"
        else:
            python = environment / "bin/python"
            command = environment / "bin/easy-datacheck"
        invoke([str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                "install", "--no-index", "--no-deps", str(wheel)], data)
        wheel_version = smoke([str(command)], data)
        metadata = invoke([str(python), "-I", "-c", "from importlib.metadata import version; "
                           "print(version('easy-datacheck'))"], data).strip()
        if source_version != wheel_version or wheel_version != "easy-datacheck " + metadata:
            raise RuntimeError(f"Inconsistent versions: source={source_version}, command={wheel_version}, metadata={metadata}")
    print(f"Release smoke passed: {wheel_version}; standalone source and offline wheel install.")


if __name__ == "__main__":
    verify(Path(sys.argv[1] if len(sys.argv) > 1 else "dist").resolve())
