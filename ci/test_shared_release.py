"""Consumer authority remains explicit around the pinned shared transaction."""

import json
import os
import re
import subprocess
import textwrap
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def test_release_workflow_preserves_identity_gates_and_same_run_artifacts() -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    job = workflow.split("\n  publish-release:\n", 1)[1]
    for required in (
        "needs: [plan, ci-passed]",
        "github.repository == 'LedFx/samplerate-ledfx'",
        "github.event_name == 'push'",
        "startsWith(github.ref, 'refs/tags/v')",
        "needs.ci-passed.result == 'success'",
        "!cancelled()",
        "needs.plan.result == 'success'",
        "needs.plan.outputs.release == 'true'",
        "name: pypi",
        "queue: max",
        "cancel-in-progress: false",
        "pattern: cibw-*",
        "permission-contents: write",
        "permission-attestations: write",
    ):
        assert required in job
    assert "run-id:" not in job
    assert workflow.count("id-token: write") == 1
    pins = re.findall(
        r"uses: LedFx/release-ci/actions/release@([0-9a-f]{40})(?:[ \t]+#.*)?[ \t]*$",
        job,
        re.MULTILINE,
    )
    assert len(pins) == 3 and len(set(pins)) == 1
    assert job.count("uses: LedFx/release-ci/actions/release@") == 3
    assert job.count("project: release-tools") == 3
    assert job.count("wheel-plan: ${{ needs.plan.outputs.wheel-plan }}") == 3
    planning = re.findall(
        r"uses: LedFx/release-ci/actions/plan@([0-9a-f]{40})(?:[ \t]+#.*)?[ \t]*$",
        workflow,
        re.MULTILINE,
    )
    assert planning == [pins[0]]
    assert "sparse-checkout-cone-mode: false" in job
    assert "pyproject.toml" in job
    assert "policy:" not in workflow
    assert (
        "uv run --frozen --only-group wheel-build python -m cibuildwheel ." in workflow
    )
    assert (
        '--config-file pyproject.toml --platform "$PLATFORM" --archs "$ARCH"'
        in workflow
    )
    assert "uses: pypa/cibuildwheel@" not in workflow
    assert (
        job.index("phase: prepare")
        < job.index("uses: actions/attest@")
        < job.index("phase: check-upload")
        < job.index("uses: pypa/gh-action-pypi-publish@")
        < job.index("phase: finalize")
    )
    assert "bundle-path" in job and "release-snapshot.json" in job
    assert "softprops" not in workflow and "--clobber" not in workflow


def test_pyproject_keeps_native_portable_matrix() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    rows = config["tool"]["release-ci"]["targets"]
    assert rows and len({(row["platform"], row["arch"]) for row in rows}) == len(rows)
    assert all({"runner", "platform", "arch"} <= set(row) for row in rows)
    dependencies = config["dependency-groups"]["wheel-build"]
    assert len(dependencies) == 1
    assert re.fullmatch(
        r"cibuildwheel(?:\[uv\])?==[0-9]+\.[0-9]+\.[0-9]+", dependencies[0]
    )
    assert config["project"]["name"] == "samplerate-ledfx"
    assert set(config["tool"]["release-ci"]) == {"targets"}
    assert not (ROOT / ".github/release-policy.json").exists()


def _job(workflow: str, name: str) -> str:
    body = workflow.split(f"\n  {name}:\n", 1)[1]
    return re.split(r"(?m)^  (?=\S)", body, maxsplit=1)[0]


def test_armv7l_gets_qemu_only_where_the_runner_needs_it(tmp_path: Path) -> None:
    """Registered QEMU takes precedence over a processor that runs 32-bit Arm."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    (runner,) = (
        row["runner"]
        for row in config["tool"]["release-ci"]["targets"]
        if row["arch"] == "armv7l"
    )
    assert runner == "ubuntu-24.04-arm"
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    jobs = [_job(workflow, name) for name in ("build_wheels", "test_armv7l")]
    assert f"\n    runs-on: {runner}\n" in jobs[1]
    # The tests take the artifact that the wheel job names after its runner.
    assert "name: cibw-wheels-${{ matrix.runner }}-${{ matrix.arch }}" in jobs[0]
    assert f"name: cibw-wheels-{runner}-armv7l" in jobs[1]

    docker = tmp_path / "docker"
    outputs = tmp_path / "outputs"
    needed = "steps.aarch32.outputs.native != 'true'"
    # The wheel job also builds for other processors, the test job does not.
    for job, armv7l in zip(jobs, (["matrix.arch == 'armv7l'"], []), strict=True):
        steps = job.split("\n    steps:\n", 1)[1].split("\n      - ")
        (check,) = (n for n, step in enumerate(steps) if "id: aarch32" in step)
        (qemu,) = (n for n, step in enumerate(steps) if "setup-qemu-action@" in step)
        condition = re.compile(r"(?m)^        if: (.+)$")
        assert condition.findall(steps[check]) == armv7l
        assert condition.findall(steps[qemu]) == [" && ".join([*armv7l, needed])]
        used = next(
            n
            for n, step in enumerate(steps)
            if "cibuildwheel" in step or ("docker run" in step and n != check)
        )
        assert check < qemu < used
        script = textwrap.dedent(steps[check].split("run: |\n", 1)[1])
        assert "docker run --rm --platform linux/arm/v7 " in script
        for status, native in ((0, "true"), (1, "false")):
            docker.write_text(f"#!/bin/sh\nexit {status}\n")
            docker.chmod(0o755)
            outputs.write_text("")
            subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                env={
                    **os.environ,
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "GITHUB_OUTPUT": str(outputs),
                },
                check=True,
            )
            assert outputs.read_text() == f"native={native}\n"


def test_upload_sidecars_leave_frozen_inputs_unchanged(tmp_path: Path) -> None:
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    match = re.search(
        r"(?m)^      - name: Stage verified distributions for PyPI\n"
        r"(?:(?:^        .*\n)|(?:^\n))*?^        run: \|\n"
        r"((?:^          .*\n|^\n)+)",
        workflow,
    )
    assert match is not None, "The uploader needs a separate verified input copy"
    stage = workflow.split("      - name: Stage verified distributions for PyPI\n", 1)[
        1
    ].split("\n      - ", 1)[0]
    assert "if: steps.upload.outputs.pypi_upload == 'true'" in stage
    assert "working-directory: ${{ github.workspace }}" in stage
    assert workflow.index("phase: check-upload") < workflow.index(
        "Stage verified distributions for PyPI"
    )
    uploader = workflow.split("uses: pypa/gh-action-pypi-publish@", 1)[1].split(
        "\n      - ", 1
    )[0]
    assert "packages-dir: pypi-dist/" in uploader
    script = textwrap.dedent(match.group(1))
    original = tmp_path / "dist"
    original.mkdir()
    frozen = {
        "example-1.0-py3-none-any.whl": b"tested wheel",
        "example-1.0.tar.gz": b"tested sdist",
    }
    for name, data in frozen.items():
        (original / name).write_bytes(data)
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_WORKSPACE": str(tmp_path)},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    staging = tmp_path / "pypi-dist"
    assert {p.name: p.read_bytes() for p in staging.iterdir()} == frozen
    for name in frozen:
        (staging / (name + ".publish.attestation")).write_bytes(
            b"generated PyPI sidecar"
        )
    assert {p.name: p.read_bytes() for p in original.iterdir()} == frozen
    before_retry = {p.name: p.read_bytes() for p in staging.iterdir()}
    retry = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_WORKSPACE": str(tmp_path)},
        capture_output=True,
        check=False,
    )
    assert retry.returncode != 0
    assert {p.name: p.read_bytes() for p in staging.iterdir()} == before_retry
    assert {p.name: p.read_bytes() for p in original.iterdir()} == frozen


def _ci_passed(plan: dict[str, str], results: dict[str, str]) -> tuple[bool, str]:
    """Run the CI passed step on the given job results."""
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    job = workflow.split("\n  ci-passed:\n", 1)[1].split("\n  publish-release:\n", 1)[0]
    match = re.search(r"(?m)^        run: \|\n((?:^          .*\n|^\n)+)", job)
    assert match is not None, "CI passed needs a script"
    listed = re.search(r"(?m)^    needs: \[(.+)\]$", job)
    assert listed is not None
    needs = {
        name: {"result": results[name], "outputs": plan if name == "plan" else {}}
        for name in listed.group(1).split(", ")
    }
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", textwrap.dedent(match.group(1))],
        env={**os.environ, "NEEDS": json.dumps(needs)},
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode == 0, done.stdout + done.stderr


def test_ci_passed_needs_every_planned_job_to_succeed() -> None:
    wheels = ("build_wheels", "build_sdist", "test_armv7l")
    jobs = ("lint", *wheels, "test_linux", "numpy_oldest")

    def planned(*names: str) -> tuple[dict[str, str], dict[str, str]]:
        plan = {job: "true" if job in names else "false" for job in jobs}
        results = {job: "success" if job in names else "skipped" for job in jobs}
        return plan, {"plan": "success", **results}

    everything, full = planned("lint", *wheels, "numpy_oldest")
    prose = planned()[1]
    for plan, results in (
        (everything, full),
        planned("lint", "test_linux", "numpy_oldest"),  # tests only
        planned("lint", "build_wheels", "test_linux"),  # the merge queue
        planned(*wheels, "numpy_oldest"),  # main after the queue
        planned(),  # prose
    ):
        passed, output = _ci_passed(plan, results)
        assert passed, output

    # No hosted runner took the macOS arm64 wheels: the armv7l test, which needs
    # every wheel, was skipped, and CI passed went green (2026-12-22).
    for result in ("skipped", "", "success"):
        results = {**full, "build_wheels": result, "test_armv7l": "skipped"}
        passed, output = _ci_passed(everything, results)
        assert not passed, output
    for name in full:
        for result in ("failure", "cancelled"):
            passed, output = _ci_passed(everything, {**full, name: result})
            assert not passed, output
    # A failed plan has no outputs, so nothing looks planned.
    passed, output = _ci_passed({}, {**prose, "plan": "failure"})
    assert not passed, output


if __name__ == "__main__":
    test_release_workflow_preserves_identity_gates_and_same_run_artifacts()
    test_pyproject_keeps_native_portable_matrix()
    with TemporaryDirectory() as directory:
        test_upload_sidecars_leave_frozen_inputs_unchanged(Path(directory))
    with TemporaryDirectory() as directory:
        test_armv7l_gets_qemu_only_where_the_runner_needs_it(Path(directory))
    test_ci_passed_needs_every_planned_job_to_succeed()
    print("5 shared publication contracts passed")
