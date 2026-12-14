"""Shared pytest configuration.

Names the Home Assistant test plugin where it has to be named (the `hass`
fixture and a matching Home Assistant install), keeps every test off real hardware,
checks the texts of every repair notice a test creates, fails a test during
which Home Assistant reports the integration (deprecations.py), and holds the
runtime budget per test - see durations.py for why one exists.
"""

from collections.abc import Iterable
import importlib.util
import json
import pathlib
import re
import sys

from modbus_connection.mock import MockModbusConnection
import pytest

from custom_components.weishaupt_modbus.const import CONST
from homeassistant.helpers import issue_registry as ir

from .deprecations import REPORTS, assert_listening, import_every_module
from .durations import SLOW_TEST_SECONDS, over_budget
from .pump_refusals import band_addresses, refuse_registers, serve_registers

# Home Assistant's own plugin registers itself; the custom-component plugin it
# replaced (still the minimum lane's) has to be named, and the two must not load
# together.
OFFICIAL_PLUGIN = importlib.util.find_spec("pytest_homeassistant") is not None
if not OFFICIAL_PLUGIN:
    pytest_plugins = ("pytest_homeassistant_custom_component",)

# Summed per test across setup, call and teardown, and read at the end of the
# session. A dict at module level because that is what a pytest hook has: the
# hooks are functions, not a fixture with somewhere to keep state.
_durations: dict = {}


def pytest_addoption(parser):
    parser.addoption(
        "--slow-test-seconds",
        type=float,
        default=SLOW_TEST_SECONDS,
        help=(
            "fail the session if a single test takes longer than this "
            "(0 makes every test late, which is how the check is tested)"
        ),
    )


def pytest_runtest_logreport(report):
    """Add up what one test costs, fixtures included."""
    _durations[report.nodeid] = _durations.get(report.nodeid, 0.0) + report.duration


def check_after_the_last_test(session):
    """Fail the run on what no test was there to see.

    Reports after the last test's own check, such as from a session
    fixture torn down with it, and deprecated constants in modules the
    selected tests never imported, or that do not import at all. A run that
    already failed is only told: its exit status says more about what went
    wrong, and nothing is imported over a collection error. Under xdist,
    only the controller's own imports count here. Kept out of
    deprecations.py, which the import check also runs where pytest is not
    installed.
    """
    would_pass = session.exitstatus in (
        pytest.ExitCode.OK,
        pytest.ExitCode.NO_TESTS_COLLECTED,
    )
    problems = []
    if would_pass:
        try:
            import_every_module()
        except Exception as error:  # noqa: BLE001 -- any import failure fails the run
            problems.append(f"importing the integration failed: {error!r}")
    problems += [record.getMessage() for record in REPORTS.take()]
    for problem in problems:
        sys.stderr.write(f"Home Assistant reported after the last test: {problem}\n")
    if problems and would_pass:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_sessionfinish(session):
    """Turn a green run red on a late deprecation report, or when a test ran
    far longer than it should.

    The deprecation check goes first: the durations are only judged on a run
    that is still green, since a failing suite has more urgent news, and a
    test that is slow *because* it failed is not the subject here.
    """
    check_after_the_last_test(session)
    if session.exitstatus != pytest.ExitCode.OK:
        return

    late = over_budget(_durations, session.config.getoption("--slow-test-seconds"))
    if not late:
        return

    listed = "\n  ".join(f"{seconds:7.2f}s {node_id}" for node_id, seconds in late)
    print(
        f"\nSLOWER THAN THE BUDGET ALLOWS:\n  {listed}\n\n"
        "A test in the minutes is nearly always a wait that was meant to be "
        "shortened and no longer is - check what the test patches against "
        "where the production code now reads it. If the time is genuinely "
        "warranted, raise SLOW_TEST_SECONDS in tests/durations.py and say "
        "in the commit why."
    )
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


# Where Home Assistant's modbus integration builds the connection it shares;
# the mock goes in there, so the whole path from async_get_unit down is real.
CORE_CONNECTION = "homeassistant.components.modbus.connection.ModbusConnection"


@pytest.fixture(autouse=True)
def _no_real_heat_pump(monkeypatch):
    """Nothing in the suite may open a TCP connection to a heat pump.

    Global on purpose: a protection whose absence is silent belongs where every
    module gets it. A test that wants a pump asks for `mock_modbus`.
    """

    def _refuse(params, **_kwargs):
        raise AssertionError(
            "a test reached a real Modbus device - use the mock_modbus fixture"
        )

    monkeypatch.setattr(CORE_CONNECTION, _refuse)


PACKAGE = (
    pathlib.Path(__file__).resolve().parents[1] / "custom_components/weishaupt_modbus"
)
RAISED_NOTICES = pytest.StashKey[list]()


@pytest.fixture(autouse=True)
def _record_repair_notices(request, monkeypatch):
    """Every repair notice of this integration created while a test sets up
    and runs, with the placeholders the code gives it, for the check after.

    Taken from the call, not the source: the circuit notices hand their kind
    through a parameter, which no scan of the source follows. Taken at the
    registry, where every way to create a notice ends: the module helper alone
    missed one imported by name or created on the registry itself.
    """
    raised = request.node.stash[RAISED_NOTICES] = []
    create = ir.IssueRegistry.async_get_or_create

    def recording(registry, domain, issue_id, **kwargs):
        if domain == CONST.DOMAIN:
            given = set(kwargs.get("translation_placeholders") or {})
            raised.append((kwargs["translation_key"], given))
        return create(registry, domain, issue_id, **kwargs)

    monkeypatch.setattr(ir.IssueRegistry, "async_get_or_create", recording)


@pytest.fixture(autouse=True)
def no_deprecation_reported():
    """Fail a test during which Home Assistant reported the integration.

    What arrived before it fails it too: a deprecated constant reports while
    the tests are collected, and the first test of a run - or of each xdist
    worker - is where that can still fail something. Autouse here, above the
    test modules, so pytest sets it up before their fixtures and hass: it
    outlasts Home Assistant and also sees what it reports while stopping.
    That holds while no other autouse fixture beside it requests hass,
    directly or through enable_custom_integrations: in one file pytest orders
    autouse fixtures by name.
    """
    REPORTS.check("before this test, outside any test")
    yield
    REPORTS.check("during this test")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    """Fail the test that raised a notice without its texts, or that stopped
    the deprecation check hearing reports.

    A notice with a misspelt placeholder or no text at all passed every other
    check. Failed here rather than in the fixture's teardown: a fixture error
    says nothing to the mutation runs. The logging is checked here too, while
    the test's fixtures still hold: caplog puts the levels back at its own
    teardown.
    """
    result = yield
    problems = _notice_text_problems(item.stash.get(RAISED_NOTICES, []))
    assert not problems, "\n".join(problems)
    assert_listening()
    return result


def _notice_text_problems(raised: list[tuple[str, set[str]]]) -> list[str]:
    """Title and description in every language, with exactly the placeholders
    the code gives."""
    problems: list[str] = []
    if not raised:
        return problems
    files = [PACKAGE / "strings.json", *sorted(PACKAGE.glob("translations/*.json"))]
    for path in files:
        issues = json.loads(path.read_text(encoding="utf-8")).get("issues", {})
        for key, given in raised:
            texts = issues.get(key)
            if texts is None:
                problems.append(f"{path.name}: no text for the {key} notice")
                continue
            if not _placeholders(texts["title"]) <= given:
                problems.append(f"{path.name}: the {key} title wants more than {given}")
            if _placeholders(texts["description"]) != given:
                problems.append(f"{path.name}: the {key} description is not {given}")
    return problems


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


class SharedMockModbus:
    """Stands in for the core modbus integration's connection factory.

    The hub closes the shared connection when the last entry lets go of it
    and builds a new one on the next load, so every call hands out a fresh
    in-memory connection - seeded with the same registers and failures, the
    way the real pump is still the same pump after a reload.
    """

    def __init__(self) -> None:
        self.params_seen: list = []
        self.connections: list[MockModbusConnection] = []
        self._raw: dict = {"input": {}, "holding": {}}
        self._request_failure: Exception | None = None
        self._read_failures: list = []
        self._refused: dict[str, set[int]] = {"input": set(), "holding": set()}

    def __call__(self, params, **_kwargs) -> MockModbusConnection:
        self.params_seen.append(params)
        connection = MockModbusConnection()
        unit = connection.for_unit(1)
        unit.load_raw(self._raw)
        unit.fail_requests(self._request_failure)
        for address, error, register_type in self._read_failures:
            unit.fail_read(address, error, register_type=register_type)
        for space, addresses in self._refused.items():
            refuse_registers(unit, space, addresses)
        self.connections.append(connection)
        return connection

    @property
    def unit(self):
        """The unit of the connection currently handed out."""
        return self.connections[-1].for_unit(1)

    @property
    def connected(self) -> bool:
        return bool(self.connections) and self.connections[-1].connected

    def load_raw(self, raw: dict) -> None:
        for space, values in raw.items():
            self._raw[space].update(values)
        for connection in self.connections:
            connection.for_unit(1).load_raw(raw)

    def refuse_registers(self, space: str, addresses: Iterable[int]) -> None:
        """The controller lacks these registers, also after a reload."""
        self._refused[space].update(addresses)
        for connection in self.connections:
            refuse_registers(connection.for_unit(1), space, addresses)

    def serve_registers(self, space: str, addresses: Iterable[int]) -> None:
        """The controller serves these registers again."""
        self._refused[space].difference_update(addresses)
        for connection in self.connections:
            serve_registers(connection.for_unit(1), space, addresses)

    def fail_read_band(self, address: int, register_type: str = "input") -> None:
        """The controller refuses every register of the band holding ``address``."""
        space, addresses = band_addresses(address)
        assert space == register_type, f"{address} is a {space} register"
        self.refuse_registers(space, addresses)

    def serve_band_again(self, address: int, register_type: str = "input") -> None:
        """The controller answers the band holding ``address`` again."""
        space, addresses = band_addresses(address)
        assert space == register_type, f"{address} is a {space} register"
        self.serve_registers(space, addresses)

    def fail_requests(self, error: Exception | None) -> None:
        self._request_failure = error
        for connection in self.connections:
            connection.for_unit(1).fail_requests(error)


if OFFICIAL_PLUGIN:

    @pytest.fixture
    def hass_config_dir(hass_tmp_config_dir):
        """A config folder of the test's own: Home Assistant's own plugin
        defaults to tests/testing_config, and the power map preview landed
        there, in the repository. The old plugin keeps its default: its
        temporary folder is a copy of its shared one, previews of earlier
        runs included."""
        return hass_tmp_config_dir


@pytest.fixture
def mock_modbus(monkeypatch):
    """The connection the core modbus integration hands out, in memory.

    `params_seen` records every connection the integration asked for - one
    per (re)load, since the last unit released closes the shared one.
    """
    shared = SharedMockModbus()
    monkeypatch.setattr(CORE_CONNECTION, shared)
    return shared
