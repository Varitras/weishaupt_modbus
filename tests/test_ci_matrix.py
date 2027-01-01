"""The CI workflow must test the Home Assistant release it claims to test.

A job that installed pytest-homeassistant-custom-component unpinned read like
"newest Home Assistant" but was not: that plugin shipped a normal,
non-prerelease version for every Home Assistant BETA too, so pip resolved to
one pinning a beta. Nothing then covered the release people actually run, and
the job stayed green while saying "current HA". Home Assistant's own plugin,
which the current job runs now, still goes through the same check.

The "minimum" job is the other end: it pins the plugin release that ships
exactly the Home Assistant version hacs.json declares, so an API that does
not exist yet on that release is caught before a user meets it.

Only the selection logic is exercised - no PyPI access, so this stays a fast
unit test rather than a network-dependent one.
"""

import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from homeassistant import components

from . import deprecations

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / ".github" / "scripts" / "resolve_phcc.py"
WORKFLOW = REPO / ".github" / "workflows" / "test.yaml"
# The weekly look at the newest Home Assistant, beta included: a warning, not
# a gate, so it runs on a schedule rather than on every push to main.
NEXT_WORKFLOW = REPO / ".github" / "workflows" / "ha-next.yml"
TEST_REQUIREMENTS = REPO / "requirements_test.txt"
GATE_PINS = REPO / "requirements_gates.txt"
# The gates that must judge a change the same way on a laptop and in CI,
# and the version parser the CI resolver needs.
GATE_TOOLS = (
    "ruff",
    "mypy",
    "pip-audit",
    "packaging",
    # What the old test plugin pinned and Home Assistant's own leaves out.
    "pytest-cov",
    "pytest-timeout",
    "numpy",
)
# Installed by name on the minimum lane: the old test plugin pins it there, and
# a pin here would fight that one. The current lane takes the gate pin.
PINNED_BY_THE_PLUGIN = {"pytest-timeout"}


def _load():
    spec = importlib.util.spec_from_file_location("resolve_phcc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


resolve_phcc = _load()


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        ("homeassistant==2026.7.4", False),
        ("homeassistant==2026.8.0b3", True),
        ("homeassistant==2026.8.0rc1", True),
        ("homeassistant==2026.8.0a1", True),
        ("homeassistant==2026.8.0.dev0", True),
        # A range is not a pin: pip would pick, and it picks betas.
        ("homeassistant>=2026.8.0", True),
        ("not a requirement at all", True),
        # No pin at all: we cannot tell what would be installed, and the whole
        # point of the script is not having to guess.
        (None, True),
    ],
)
def test_a_prerelease_pin_is_recognised(pin, expected):
    assert resolve_phcc.is_prerelease(pin) is expected


def test_the_newest_final_release_wins_over_newer_betas():
    pins = {
        "0.13.351": "homeassistant==2026.8.0b3",
        "0.13.350": "homeassistant==2026.8.0b2",
        "0.13.348": "homeassistant==2026.7.4",
        "0.13.347": "homeassistant==2026.7.3",
    }

    assert resolve_phcc.newest_stable(pins) == "0.13.348"


def test_versions_are_compared_numerically_not_as_text():
    """ "0.13.9" must not outrank "0.13.348" - which it does as a string."""
    pins = {
        "0.13.9": "homeassistant==2026.1.0",
        "0.13.348": "homeassistant==2026.7.4",
    }

    assert resolve_phcc.newest_stable(pins) == "0.13.348"


def test_nothing_usable_fails_loudly():
    """Falling back to "install whatever" would put the beta straight back."""
    with pytest.raises(SystemExit):
        resolve_phcc.newest_stable({"0.13.351": "homeassistant==2026.8.0b3"})


def test_an_explicit_requirement_is_passed_through(capsys):
    """A pinned entry must reach pip unchanged - and must not trigger a PyPI
    lookup."""
    resolve_phcc.main(
        ["resolve_phcc.py", "pytest-homeassistant-custom-component==0.13.190"]
    )

    assert capsys.readouterr().out.strip() == (
        "PHCC_SPEC=pytest-homeassistant-custom-component==0.13.190"
    )


def test_the_newest_plugin_comes_with_its_bluetooth_pins(monkeypatch, capsys):
    """Installed bare, the plugin left habluetooth to the day, and 10.0
    dropped a function the plugin patches at startup: every test errored in
    setup, with no change here."""
    monkeypatch.setattr(resolve_phcc, "resolve_from_pypi", lambda: "2026.12.3")

    resolve_phcc.main(["resolve_phcc.py", "latest-stable-ha"])

    assert capsys.readouterr().out.strip() == (
        "PHCC_SPEC=pytest-homeassistant[bluetooth]==2026.12.3"
    )


def test_the_minimum_job_pins_the_bluetooth_library_itself():
    """The old plugin patches the same function and has no such extra."""
    assert '"habluetooth==' in WORKFLOW.read_text(encoding="utf-8")


def _steps_of(job: str) -> list:
    """The lines of one workflow job that DO something - not the comments
    that talk about it. A comment explaining why a file is NOT used satisfies
    a plain substring search for that file."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    start = workflow.index(f"  {job}:")
    rest = workflow[start + 1 :]
    end = re.search(r"^  \w+:\s*$", rest, flags=re.MULTILINE)
    body = workflow[start : start + 1 + end.start()] if end else workflow[start:]
    return [line for line in body.splitlines() if not line.strip().startswith("#")]


def _minimum_job_label() -> str:
    labels = re.findall(
        r'- name: "(minimum[^"]*)"', WORKFLOW.read_text(encoding="utf-8")
    )
    assert len(labels) == 1, f"expected one minimum job, found {labels}"
    return labels[0]


def test_the_minimum_job_names_the_version_hacs_declares():
    """Three places say which Home Assistant is the oldest supported one -
    hacs.json, the pinned plugin release, and the job's own name. The pin can
    only be checked with PyPI (check_min_ha.py does that inside the job); the
    label can be checked here, and it is the half that lies to a reader."""
    declared = json.loads((REPO / "hacs.json").read_text(encoding="utf-8"))[
        "homeassistant"
    ]
    release = ".".join(declared.split(".")[:2])

    assert release in _minimum_job_label(), (
        f"hacs.json declares {declared} as the minimum, but the matrix job is "
        f'called "{_minimum_job_label()}". Raise the job name AND its pinned '
        "plugin release together - the pin is what decides what is tested."
    )


def test_the_minimum_job_actually_checks_the_version_it_installed():
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "check_min_ha.py" in workflow, (
        "the minimum job does not verify the Home Assistant it installed, so "
        "a wrong pin runs green under the right label"
    )
    assert re.search(r"if:\s*matrix\.check-declared-minimum", workflow)
    assert "check-declared-minimum: true" in workflow, (
        "no matrix entry opts into the check, so it never runs"
    )


def test_a_patch_release_still_counts_as_the_declared_minimum():
    """hacs.json names a patch; the plugin pins whichever patch of that
    feature release it ships. Comparing them literally would fail the job for
    being right."""
    namespace: dict = {}
    source = (REPO / ".github" / "scripts" / "check_min_ha.py").read_text(
        encoding="utf-8"
    )
    body = source[source.index("def feature_release") : source.index("def main")]
    exec(compile(body, "check_min_ha.py", "exec"), namespace)  # noqa: S102
    feature_release = namespace["feature_release"]

    assert feature_release("2026.9.4") == feature_release("2026.9.0")
    assert feature_release("2026.10.0") != feature_release("2026.9.0")


def test_the_test_job_resolves_a_final_home_assistant():
    steps = _steps_of("pytest")

    assert any("resolve_phcc.py" in line for line in steps), (
        "the test job installs the plugin some other way than through the "
        "resolver, so it can land on a Home Assistant beta"
    )
    assert any('phcc: "latest-stable-ha"' in line for line in steps), (
        "no matrix entry asks the resolver for the newest final release"
    )
    assert not [line for line in steps if "requirements_test.txt" in line], (
        "the unpinned requirements file is back in the test job"
    )


def test_the_test_job_runs_the_whole_suite_and_the_mutations():
    steps = _steps_of("pytest")

    assert any('pytest tests/ -q -m ""' in line for line in steps), (
        'the e2e tests are deselected by default; CI has to pass -m ""'
    )
    assert any("mutate.py .github/mutations" in line for line in steps), (
        "a green suite says the tests pass, not that they would catch anything"
    )


def test_the_mutations_run_on_a_job_that_opts_in_by_a_key_not_by_its_name():
    """The step ran where the matrix entry was called "current HA": renamed,
    the mutations were skipped on every job, and the run stayed green."""
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert re.search(r"if:\s*matrix\.run-mutations\s*$", workflow, re.MULTILINE)
    assert workflow.count("run-mutations: true") == 1, (
        "the mutations run on no job, or edit the workspace of two at once"
    )


def test_the_type_check_runs_the_same_home_assistant_as_the_test_job():
    """A checker that vouches for another release vouches for nothing."""
    steps = _steps_of("mypy")

    assert any("resolve_phcc.py latest-stable-ha" in line for line in steps), (
        "the type check resolves its Home Assistant some other way than the "
        "job whose type surface it is supposed to be checking"
    )
    assert not [line for line in steps if "requirements_test.txt" in line], (
        "the unpinned requirements file is back, so this job can install a "
        "Home Assistant beta the tests never run against"
    )


def test_the_workflow_still_runs_ruff_pinned():
    """Formatting that only one machine checks survives until the first
    commit written somewhere else; an unpinned Ruff enforces whatever it
    decided this week."""
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "run: ruff check ." in workflow
    assert "run: ruff format --check ." in workflow
    assert "pip install -c requirements_gates.txt ruff" in workflow


def test_the_test_job_installs_the_ruff_a_test_runs():
    """The capture tool's formatter test runs ruff, and these jobs skip
    requirements_test.txt, the one file that would have brought it."""
    steps = _steps_of("pytest")

    assert any("pip install -c requirements_gates.txt ruff" in line for line in steps)


def test_the_secret_scan_in_ci_uses_the_repositorys_own_rules():
    """The allowlist for the register table lives in .gitleaks.toml. The
    action does not read it unless told, and then flags the translation keys
    as credentials - a red job for a file with no secret in it."""
    steps = _steps_of("gitleaks")

    assert any("GITLEAKS_CONFIG:" in line for line in steps), (
        "the gitleaks job does not name .gitleaks.toml, so CI scans with "
        "different rules than check.sh and the pre-push hook"
    )
    assert any(".gitleaks.toml" in line for line in steps)


def _pins_of(text: str) -> dict[str, str]:
    """Every `tool==version` in a text, whatever quotes it sits in."""
    return {
        tool: version
        for tool, version in re.findall(r"([a-z-]+)==([\d.]+)", text)
        if tool in GATE_TOOLS
    }


def test_the_workflow_and_the_local_gates_pin_the_same_versions():
    """check.sh runs what requirements_test.txt installs, CI what the
    workflow installs. The pins stood in both, and Dependabot moved only
    the first: its pull request went red on a disagreement it made. One
    file holds them now, and both read it."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    test_requirements = TEST_REQUIREMENTS.read_text(encoding="utf-8")

    assert set(_pins_of(GATE_PINS.read_text(encoding="utf-8"))) == set(GATE_TOOLS)
    assert "-r requirements_gates.txt" in test_requirements.splitlines()
    assert not _pins_of(test_requirements), "a second pin in requirements_test.txt"
    assert not _pins_of(workflow), "a second pin in the workflow"


PIP_INSTALL = re.compile(r"\bpip(?:x|3(?:\.\d+)?)?(?:\s+-\S+)*\s+install\b")
# An exact version, written out or resolved by an earlier step and handed on in
# a variable, as the next-release run does with the newest Home Assistant. The
# gate tools' versions still belong in requirements_gates.txt alone, which
# test_the_workflow_and_the_local_gates_pin_the_same_versions checks.
EXACT_PIN = re.compile(r"[a-z][\w.-]*(?:\[[\w,-]+\])?==(?:\$\w+|\d[\w.]*)")
# The runtime requirements carry lower bounds on purpose; any other file is
# a pin nobody here checks.
REQUIREMENT_FILES = {"requirements.txt", "requirements_gates.txt"}


def _commands(lines: list[str]) -> list[str]:
    """The lines with a continued one joined on, comments dropped."""
    commands, pending = [], ""
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        pending += line.split(" #", 1)[0].rstrip()
        if pending.endswith("\\"):
            pending = pending[:-1] + " "
            continue
        commands.append(pending)
        pending = ""
    return commands


def _unpinned(lines: list[str]) -> list[str]:
    """The pip installs among `lines` that leave a version to the day."""
    gate_pins = set(_pins_of(GATE_PINS.read_text(encoding="utf-8")))
    unpinned = []
    for command in _commands(lines):
        found = PIP_INSTALL.search(command)
        if not found:
            continue
        words = [word.strip("'\"").lower() for word in command[found.end() :].split()]
        constrained = "requirements_gates.txt" in words and (
            "-c" in words or "--constraint" in words
        )
        names = {
            re.match(r"[a-z][\w.-]*", word).group().replace("_", "-")
            for word in words
            if re.match(r"[a-z]", word)
            and not word.endswith(".txt")
            and not EXACT_PIN.fullmatch(word)
        }
        pinned = gate_pins if constrained else PINNED_BY_THE_PLUGIN
        unchecked_files = {
            word for word in words if word.endswith(".txt")
        } - REQUIREMENT_FILES
        if (
            "--upgrade" in words
            or "-e" in words
            or "--editable" in words
            or unchecked_files
            or any("://" in word for word in words)
            or names - pinned
        ):
            unpinned.append(command.strip())
    return unpinned


@pytest.mark.parametrize("workflow", [WORKFLOW, NEXT_WORKFLOW], ids=lambda p: p.name)
def test_every_pip_install_in_the_workflow_takes_its_version_from_a_pin(workflow):
    """CI installed packaging and the newest pip by name alone, whatever
    they were that day."""
    unpinned = _unpinned(workflow.read_text(encoding="utf-8").splitlines())

    assert not unpinned, f"pip install without a pinned version: {unpinned}"


@pytest.mark.parametrize(
    "line",
    [
        "pip install packaging",
        "pip install --upgrade pip",
        'pip install "packaging"',
        "pip install PyYAML",
        "pip install -c requirements_gates.txt pygal",
        'pip install "packaging>=24"',
        'pip install -c requirements_gates.txt "pygal>=3"',
        "pip3 install packaging",
        "pip  install packaging",
        "python -m pip install packaging",
        "pip install git+https://example.invalid/tool.git",
        "pip install -c requirements_gates.txt ruff@https://example.invalid/ruff.whl",
        "pip -q install packaging",
        "pip3.14 install packaging",
        "pipx install packaging",
        "pip install -r requirements_other.txt",
        "pip install -e .",
        'pip install "pytest-homeassistant>=$HOMEASSISTANT"',
        'pip install "habluetooth<10"',
        'pip install "pytest-homeassistant==$HOMEASSISTANT" pytest-cov',
    ],
)
def test_the_pin_check_sees_an_unpinned_install_however_it_is_written(line):
    """Quoted, capitalised, with a range, through pip3 or `python -m pip`, or
    constrained by a file that has no pin for it, a name went through: the
    check read the spelling, not the pin."""
    assert _unpinned([f"        run: {line}"])


def test_the_pin_check_skips_a_commented_out_install():
    assert not _unpinned(["# pip install packaging"])


def test_the_pin_check_reads_an_install_continued_on_the_next_line():
    assert _unpinned(["          pip install \\", "            packaging"])


@pytest.mark.parametrize(
    "line",
    [
        'pip install "$PHCC_SPEC" pytest-timeout -r requirements.txt',
        "pip install pytest_timeout",
        "pip install --constraint requirements_gates.txt ruff",
        "pip install -c requirements_gates.txt ruff  # the gates' pin",
        "pip install $(python .github/scripts/core_modbus_requirements.py)",
        'pip install "pytest-homeassistant==$HOMEASSISTANT" -r requirements.txt',
        'pip install "pytest-homeassistant[bluetooth]==$HOMEASSISTANT"',
        'pip install pytest-timeout "habluetooth==9.0.0"',
    ],
)
def test_the_pin_check_lets_a_pinned_install_through(line):
    assert not _unpinned([f"        run: {line}"])


def test_the_step_reader_skips_comments_and_stops_at_the_next_job():
    """Proof-of-red for the helper the checks above rely on."""
    steps = _steps_of("mypy")

    assert steps and steps[0].strip() == "mypy:"
    assert not any(line.strip().startswith("#") for line in steps)
    assert not any(line.strip() == "pytest:" for line in steps), (
        "the reader ran into the next job"
    )


def test_ci_scans_with_a_gitleaks_the_local_floor_would_accept():
    """The allowlist is anchored on the exact match a rule reports, and that
    spelling changed between 8.16 and 8.30. Left to the action's default, CI
    would decide which spelling it is."""
    check = (REPO / ".github" / "scripts" / "check.sh").read_text(encoding="utf-8")
    floor = re.search(r"GITLEAKS_MIN=([\d.]+)", check).group(1)
    workflow = WORKFLOW.read_text(encoding="utf-8")
    pinned = re.findall(r'GITLEAKS_VERSION:\s*"([\d.]+)"', workflow)

    assert len(pinned) == 1, f"one pin for the whole workflow, found {pinned}"
    version = tuple(int(part) for part in pinned[0].split("."))
    assert version >= tuple(int(part) for part in floor.split(".")), (
        f"CI scans with gitleaks {pinned[0]}, check.sh demands {floor}"
    )
    assert "Install gitleaks for the secret-scan controls" in workflow, (
        "without the binary the secret-scan controls skip, and a skipped "
        "control cannot fail"
    )


def test_ci_runs_only_the_gitleaks_archive_the_release_lists():
    """The archive was unpacked and run as it came, whatever the download
    gave; only the version was pinned."""
    workflow = WORKFLOW.read_text(encoding="utf-8")
    steps = _steps_of("pytest")

    assert re.findall(r'GITLEAKS_SHA256:\s*"[0-9a-f]{64}"', workflow)
    checked = next(i for i, line in enumerate(steps) if "sha256sum -c" in line)
    unpacked = next(i for i, line in enumerate(steps) if "tar -x" in line)
    assert checked < unpacked, "the archive is unpacked before it is checked"


def test_ci_and_check_sh_hold_coverage_to_the_same_floor():
    """The floor stood twice, and nothing noticed one of them moving alone."""
    check = (REPO / ".github" / "scripts" / "check.sh").read_text(encoding="utf-8")
    workflow = WORKFLOW.read_text(encoding="utf-8")
    floors = re.findall(r"--cov-fail-under=([\d.]+)", check + workflow)

    assert len(floors) == 2, f"one floor in check.sh, one in CI: {floors}"
    assert floors[0] == floors[1], f"check.sh and CI disagree: {floors}"


@pytest.mark.parametrize("path", [WORKFLOW, NEXT_WORKFLOW], ids=lambda p: p.name)
def test_no_step_hides_a_failure_behind_a_pipe(path):
    """A pipeline reports the last command's status. A resolver that died
    still left tee returning 0, so the job ran on without the version it had
    just failed to fetch and failed two steps later on something else."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    piped = []
    for name, job in workflow["jobs"].items():
        for step in job["steps"]:
            script = step.get("run", "")
            pipes = re.search(r"(?<!\|)\|(?!\|)", script)
            if pipes and "pipefail" not in script:
                piped.append(f"{name}: {step.get('name', 'unnamed step')}")

    assert not piped, f"these steps pipe without pipefail: {piped}"


def test_each_test_lane_installs_the_modbus_stack_its_home_assistant_pins():
    """requirements.txt bounds modbus-connection from below on purpose, so a
    plain install resolved a newer release than the tested Home Assistant
    pins and the lane tested a combination no installation has."""
    steps = _steps_of("pytest")
    joined = "\n".join(steps)
    install = joined.index('pip install "$PHCC_SPEC"')
    pinned = joined.index("core_modbus_requirements.py")
    tests_run = joined.index("Run test suite")

    assert install < pinned < tests_run, (
        "core's Modbus pins must go on after the plugin install and before the tests"
    )
    assert "core_modbus_requirements.py --verify" in joined, (
        "installing is not enough: the versions have to be checked afterwards"
    )


def test_the_modbus_pins_are_read_before_core_modbus_can_be_imported(tmp_path):
    """Core's modbus imports the very libraries the script is asked for: on
    Home Assistant 2027.1.0b0 the older pymodbus in place failed that import,
    and the lane ended before its first test."""
    modbus = tmp_path / "homeassistant" / "components" / "modbus"
    modbus.mkdir(parents=True)
    for package in (modbus.parent.parent, modbus.parent):
        (package / "__init__.py").touch()
    (modbus / "__init__.py").write_text(
        "raise ImportError('its libraries are not installed yet')", encoding="utf-8"
    )
    (modbus / "manifest.json").write_text(
        json.dumps({"requirements": ["pymodbus==3.17.0", "tmodbus==1.1.0"]}),
        encoding="utf-8",
    )

    ran = subprocess.run(
        [sys.executable, str(SCRIPT.with_name("core_modbus_requirements.py"))],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.split() == ["pymodbus==3.17.0", "tmodbus==1.1.0"]


def _core_requirements_behind(dependencies: list[str]) -> dict[str, list[str]]:
    """Each core integration the manifest depends on, directly or through
    another, with the requirements its own manifest names."""
    core = Path(components.__path__[0])
    pending, found = list(dependencies), {}
    while pending:
        domain = pending.pop()
        manifest = core / domain / "manifest.json"
        if domain in found or not manifest.exists():
            continue
        data = json.loads(manifest.read_text(encoding="utf-8"))
        found[domain] = data.get("requirements", [])
        pending += data.get("dependencies", [])
    return found


def test_the_modbus_pins_are_all_a_home_assistant_dependency_needs():
    """Neither Home Assistant nor its test plugin installs what a core
    integration this one depends on requires; every lane installs only core
    modbus's pins (core_modbus_requirements.py). A further dependency with
    requirements of its own would leave the integration failing to import."""
    manifest = json.loads(
        (REPO / "custom_components/weishaupt_modbus/manifest.json").read_text(
            encoding="utf-8"
        )
    )
    behind = _core_requirements_behind(manifest["dependencies"])

    assert {domain for domain, needs in behind.items() if needs} == {"modbus"}, behind


def test_every_workflow_runs_on_pull_requests_and_pushes_to_main_only():
    """An unfiltered push ran every job twice per branch (push and pull
    request) and once more per tag, on a commit that was already green.
    And `branches` next to `branches-ignore` on one event makes GitHub reject
    the whole file silently: no red cross, nothing runs at all. The
    next-release run is the one without a push: it judges a Home Assistant
    release, not the commit, and runs weekly instead."""
    for path in sorted(WORKFLOW.parent.glob("*.y*ml")):
        triggers = yaml.safe_load(path.read_text(encoding="utf-8"))[True]
        push = triggers.get("push") or {}

        assert "pull_request" in triggers, f"{path.name}: no pull_request trigger"
        if path == NEXT_WORKFLOW:
            assert "push" not in triggers, f"{path.name}: runs on every push"
            continue
        assert push.get("branches") == ["main"], (
            f"{path.name}: push must be filtered to main, got {push}"
        )
        assert "branches-ignore" not in push, (
            f"{path.name}: branches and branches-ignore together invalidate the file"
        )


def _runs_for(lane: dict, steps: list[dict]) -> str:
    """The run scripts of the steps a matrix lane executes, as far as the
    workflow's `if:` on `matrix.official-plugin` decides."""
    official = bool(lane.get("official-plugin"))
    taken = []
    for step in steps:
        condition = str(step.get("if", "")).replace(" ", "")
        if condition == "matrix.official-plugin" and not official:
            continue
        if condition == "${{!matrix.official-plugin}}" and official:
            continue
        taken.append(step.get("run", ""))
    return "\n".join(taken)


def test_each_test_lane_installs_what_its_plugin_does_not_bring():
    """The old plugin pinned pytest-timeout, pytest-cov and numpy and brought
    them along; Home Assistant's own brings none. Without pytest-timeout the
    300 s cut-off is an unknown option and a hung run waits for the job's
    limit; without the other two the coverage gate and the power map
    compiler's tests fail."""
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["pytest"]
    missing = []
    for lane in job["strategy"]["matrix"]["include"]:
        runs = _runs_for(lane, job["steps"])
        needed = ["pytest-timeout"]
        if lane.get("official-plugin"):
            needed += ["pytest-cov", "numpy"]
        missing += [f"{lane['name']}: {tool}" for tool in needed if tool not in runs]

    assert not missing, f"not installed: {missing}"


def _next_steps() -> list[dict]:
    return yaml.safe_load(NEXT_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["next"][
        "steps"
    ]


def test_the_next_release_run_runs_weekly_and_by_hand():
    """A look ahead that only runs when someone changes the check would
    never see a new Home Assistant arrive."""
    triggers = yaml.safe_load(NEXT_WORKFLOW.read_text(encoding="utf-8"))[True]
    schedules = [entry["cron"] for entry in triggers.get("schedule", [])]

    assert len(schedules) == 1, schedules
    assert schedules[0].split()[2:] == ["*", "*", "1"], (
        f"not once a week: {schedules[0]}"
    )
    assert "workflow_dispatch" in triggers


def test_the_next_release_run_tests_the_release_it_found():
    """pip takes a beta only when it is named with its version: the plugin
    has to be installed at the version the first step found, or the run
    tests the last final release and says nothing new."""
    steps = _next_steps()
    runs = "\n".join(step.get("run", "") for step in steps)

    assert steps[2]["id"] == "versions", "the release is not looked up first"
    assert '"pytest-homeassistant[bluetooth]==$HOMEASSISTANT"' in runs
    assert '"homeassistant==$HOMEASSISTANT"' in runs
    assert "requirements_test.txt" not in runs


def test_the_next_release_run_runs_the_whole_suite_and_the_import_check():
    """The import check is all that runs while no test plugin exists for a
    beta; the suite, the expensive tests included, once one does."""
    runs = [step.get("run", "") for step in _next_steps()]

    assert "python .github/scripts/import_check.py" in runs
    assert 'pytest tests/ -q -m ""' in runs


def test_exactly_one_of_suite_and_notice_runs():
    """With the suite and the closing notice deciding by two conditions, a
    typo in one skipped both, and the run stayed green on the import check."""
    steps = {step.get("name"): step for step in _next_steps()}
    found = "steps.versions.outputs.harness"

    assert steps["Run the tests"]["if"] == f"{found} == 'true'"
    assert steps["Say what did not run"]["if"] == f"{found} != 'true'"


def test_the_next_release_run_installs_the_modbus_stack_its_release_pins():
    """The same mistake the test lanes guard against: requirements.txt's
    lower bound leaves a newer modbus-connection than the release pins."""
    runs = [step.get("run", "") for step in _next_steps()]
    pinned = next(
        i for i, run in enumerate(runs) if "core_modbus_requirements.py" in run
    )
    tests_run = runs.index('pytest tests/ -q -m ""')

    assert "core_modbus_requirements.py --verify" in runs[pinned]
    assert pinned < tests_run
    for tool in ("pytest-timeout", "pytest-cov", "numpy", "ruff"):
        assert tool in "\n".join(runs[:pinned]), f"{tool} is not installed"


def test_the_next_release_run_fails_a_final_release_without_test_plugin():
    """A test plugin that stopped coming would leave the run green on the
    import check alone, against an ever older release."""
    step = next(s for s in _next_steps() if s.get("name") == "Say what did not run")

    assert step["env"]["FINAL"] == "${{ steps.versions.outputs.final }}"
    assert 'if [[ "$FINAL" == true' in step["run"]
    assert "exit 1" in step["run"]


def test_the_next_release_run_can_be_made_red_on_purpose():
    """The proof that the run can fail, without a commit made red on
    purpose: a dispatch input plants a report. Its wording has to be one the
    check recognises, or the proof stays green."""
    workflow = yaml.safe_load(NEXT_WORKFLOW.read_text(encoding="utf-8"))
    prove_red = workflow[True]["workflow_dispatch"]["inputs"]["prove_red"]
    steps = workflow["jobs"]["next"]["steps"]
    names = [step.get("name") for step in steps]
    plant = steps[names.index("Plant a deprecation report")]
    planted = re.search(r'"(Detected that custom integration [^"]+)"', plant["run"])

    assert prove_red["type"] == "boolean"
    assert prove_red["default"] is False
    assert plant["if"] == "inputs.prove_red"
    assert names.index("Plant a deprecation report") < names.index("Run the tests")
    assert "tests/test_planted_report.py" in plant["run"]
    unrun = steps[names.index("Say what did not run")]
    assert unrun["env"]["PROVE_RED"] == "${{ inputs.prove_red }}"
    assert '"$PROVE_RED" == true' in unrun["run"], (
        "without a test plugin the planted test never runs, and the proof ends green"
    )
    message = planted.group(1).replace("$domain", deprecations.INTEGRATION)
    record = logging.LogRecord(
        "homeassistant.helpers.frame", logging.WARNING, __file__, 1, message, None, None
    )
    assert deprecations.is_report(record), message
