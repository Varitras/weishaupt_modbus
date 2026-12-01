# The gates and the guards

What protects this integration, what each guard holds, and what to do when
one of them turns red. Written for whoever changes this code next - which is
usually somebody with no memory of why any of it is here.

## Run everything

```sh
.github/scripts/check.sh
```

Ruff, formatting, mypy, pip-audit over the runtime requirements, gitleaks
over the commits this fork added, the test suite in both environments and
the mutation run, in that order, stopping at the first failure. CI runs the same set; a guard in
`tests/test_guards.py` fails if the two ever drift apart. Anything
machine-local arrives through the environment:

```sh
PYTHON=/path/to/venv/bin/python .github/scripts/check.sh
```

The suite is also run against the **minimum** supported Home Assistant (the
version `hacs.json` declares), which needs a second interpreter:

```sh
MIN_HA_PYTHON=/path/to/min-ha-venv/bin/python .github/scripts/check.sh
```

That run first checks which Home Assistant the interpreter actually holds
against `hacs.json` - a hand-pinned local venv ages quietly. Without the
variable the minimum run is skipped **and says so**.

The two runs use different test plugins. Home Assistant ships its own,
`pytest-homeassistant`, from 2026.11 on; the minimum release needs the
`pytest-homeassistant-custom-component` it replaced. The two must not be
installed together. The tests import Home Assistant's helpers through
`tests/ha_common.py`, which takes them from whichever is installed; drop its
fallback once the minimum reaches 2026.11.

A fresh clone runs none of this on its own: no hook comes with the
repository, so nothing checks a push before it leaves. CI is what runs the
same set for every pull request and every push to `main`.

The everyday run is shorter. The end-to-end tests boot a real Home Assistant
instance each and are deselected by default:

```sh
pytest tests/ -q            # fast: everything but e2e
pytest tests/ -q -m e2e     # only the slow ones
pytest tests/ -q -m ""      # all - what CI and check.sh run
pytest tests/ -q -m "" -n auto   # the same, spread over the cores
```

## Why a mutation run

A passing test proves nothing on its own. `.github/mutations/plan.json`
describes deliberate breakages ("delete this guard clause", "swap these two
values"), and `.github/scripts/mutate.py` checks that a test actually fails
for each one.

A mutation that **survives** means the code was broken and the suite stayed
green: either the test is worthless, or a guard has gone blind and no longer
looks where the code moved.

When you add a behaviour worth keeping, add a mutation for it. When you move
code, the `path` and `old` fields move with it - `test_mutation_harness.py`
fails as soon as a snippet no longer matches.

A case's `tests` field is a pytest `-k` expression: the tests expected to
catch it. `test_mutation_harness.py` checks every clause names a real test
and no test of the harness itself, reading a clause as part of a test
function's name. pytest matches more than that - module and directory names,
parametrize ids and markers, regardless of case: `-k harness` alone selects
every test in `test_mutation_harness.py`. So write each clause as part of a
test function's name, never as a word that also names a module, an id or a
marker; then the two readings select the same tests.

## The guards

Structural tests that fail on a shape rather than on a value. Each one exists
because the thing it prevents happened, here or in a sibling project.

| Guard | Holds |
|---|---|
| `test_budgets.py` | No module or function grows past its frozen budget |
| `test_flow_messages.py` | Every abort reason and error key the config flow can show has a text in `strings.json` and all three translations, and none outlives its use; every dialog field has a help beside its label, the same in every form that asks for it (the plain-HTTP note on the password was once in one form only) |
| `test_ci_matrix.py` | The CI matrix tests the Home Assistant releases it claims to: the declared minimum, and the newest final release (never a beta); the weekly next-release run installs the release it looked up, runs the import check and the whole suite, fails on a final release without a test plugin, and can be made red on purpose by hand (input `prove_red` plants a report the check recognises); every `pip install` takes its version from a pin, the gate tools from the one file `requirements_gates.txt`, CI and `check.sh` hold coverage to the same floor, and the test jobs install the ruff a test runs and run only the gitleaks archive the release's checksum lists; each test job installs what its test plugin does not bring (pytest-timeout, and on Home Assistant's own plugin pytest-cov and numpy) |
| `test_comment_narration.py` | No comment merely restates the code it sits on (heuristic; a genuine why-comment passes) |
| `test_deprecations.py` | A test during which Home Assistant reports a deprecated or wrong use by the integration fails, and so does a run with such a report at import or after the last test (check in `deprecations.py`, hooked up in `conftest.py`); a deprecation warning from the integration's own code is an error; the check is proven against reports Home Assistant itself produces, and a test that stops it hearing the logs fails. Spread over workers (`-n auto`, as `check.sh` runs it), a report after a worker's last test is only printed; CI runs without workers and fails on it. `.github/workflows/ha-next.yml` runs the suite weekly against the newest Home Assistant on PyPI, beta included; red there is an early warning about that release, not a merge gate |
| `test_controller_access.py` | Every request to the controller - each Modbus read and write, each web request, also one wrapped in `wait_for` or `gather` - takes the host lock in the function that sends it (the pump dialog's probe once did not), and the function that sends a web request refuses anything off the positive list first, in its own body and about the method and address it sends, so only approved GET requests, the login POST and the setting POST to `/pro_save.html` go out. A request not awaited where it is made - bound to a name, gathered from a list, handed to a task (also inside an await: `shield`, `create_task`, `ensure_future`, `wait`), taken as an alias - is refused, since no lexical check can tell when it goes out; `diagnostics` counts as the coordinators' own only on a coordinator, and every web request has to be in sight of that scan. The lock tests check the other half at run time: every request arrives while the lock is held |
| `test_durations.py` | No single test quietly starts taking minutes (budget in `durations.py`, enforced from `conftest.py`), and a run that stops making progress is cut off rather than only measured |
| `test_entity_id_change.py` | Every entity class of ours that defines an add or remove method also defines `async_entity_id_changed`, so Home Assistant 2026.11 and later rename it in place instead of removing and adding it again (that fallback goes in 2027.11) |
| `test_guards.py` | No guard binds itself to one source file; every guard is listed; `check.sh` matches CI; every `.gitattributes` rule names files the repository has; the README's development section names the programs the tests need; Home Assistant keeps its test config folder out of the repository |
| `test_imports.py` | Every module imports outside the author's own tree - the `from config.custom_components...` line that shipped on main cannot ship again; nothing in `webif/` imports Home Assistant, by name or through the integration around it |
| `test_item_register.py` | Every register definition is complete (a name in every translation file, result list, address range, unique key), no translation outlives its item, and every item keeps the name its unique id is built from (`legacy_unique_ids.json`); every `params` key a row sets or the code reads is listed in the table's doc block, and the block lists no other; names are the same in every place they show, without double spaces and without a word left in another language, and the heating circuit copies sit on their own circuit's device; `strings.json` says what `en.json` says, and an error code reads the same as error and as warning |
| `test_kennfeld.py` | The power map: interpolation, the per-entry preview, static SVGs, a broken custom grid disables only the heat power; and no module in the package imports numpy, scipy or pygal at import time |
| `test_mutation_harness.py` | The mutation run fails loudly rather than printing "all caught" without having checked |
| `test_mypy_scope.py` | Every module is in the mypy scope or carries a written reason why not yet |
| `test_platform_entities.py` | Every platform builds its entities through the one shared helper, with the config entry's own add-entities callback |
| `test_requirements.py` | every requirement in `manifest.json` is in `requirements.txt` (a subset), the manifest pins nothing Home Assistant's own modbus integration owns, and every logger the manifest names exists |
| `test_capture_starter.py` | `tools/webif_capture.bat`, run against a stand-in download on the loopback address, runs the capture only with a Python whose SHA-256 matches the pinned one, leaves nothing of a refused download, downloads once, hands the address over as data and keeps the CRLF, ASCII bytes cmd needs (needs `pwsh`; fails without it) |
| `test_scan_tool.py` | `tools/weishaupt_scan.bat`, run against a stand-in heat pump on the loopback address, sends only read requests (function codes 0x03, 0x04, 0x2B), keeps what it read when the link dies, reads every identification page, notes a malformed answer on its row and goes on, and takes path and host as data; it keeps the CRLF, ASCII bytes cmd and Windows PowerShell 5.1 need (needs PowerShell 7, `pwsh`; fails without it) |
| `test_capture_tool.py` | `tools/webif_capture.py`, run against the web interface stand-in on the loopback address, opens the six pages it names, and the seven only some pumps show where they are shown, and nothing else (Reset stays shut; those seven are found by their German titles and never offered to pick), keeps of the modulation's form only what it offers and of those seven pages' values only numbers with their units, leaves out one that never fits, answers 404 or offers nothing to open (and still logs out), ends the run when a page it needs answers 404 twice, takes no entry sharing its link, asks only what the client's positive list allows, finds a German controller's pages by title and lets the user pick them by number in another language, rests a minute after a page served half or no answer and then asks only for what is missing, sends no logout after no answer, never retries refused credentials, and writes a file without address, credentials, session or page addresses; its copies of the client's protocol and of the titles are held equal to the integration's, and ruff formats it for the Python it promises (needs ruff, which the CI test jobs install) |
| `test_secret_scan.py` | The gitleaks allowlist for translation keys does not hide a token on the same line (needs the gitleaks binary, 8.30 or newer; skips without it and fails, saying so, with an older one) |

## When a budget turns red

`tests/test_budgets.py` freezes size and complexity so nothing grows back.
Two different rules, on purpose:

**Lines are a ceiling.** They move on almost every change, so the test only
asks that a module not grow past its entry. Modules under `LINE_LIMIT` (900)
need no entry at all.

**Complexity is a ratchet - an exact match.** It changes rarely, and when a
function does get simpler that progress is written down rather than left as
headroom for the next person to spend.

| Message | What it means | What to do |
|---|---|---|
| module over budget | a file grew past its entry (or past 900 lines without one) | Split it. If the growth is genuinely warranted, raise the entry **in the same commit** - the point is that the decision is visible in the diff. |
| budget far above the real size | a module shrank; the ceiling is now meaningless | Lower the entry to today's count. |
| function over budget | new complexity, undeclared | Read the function. Cognitive complexity counts **nesting**, so an early return or a guard clause usually helps more than extracting a helper. If it is warranted, add the entry. |
| budget out of step | a function got simpler, was renamed, or is gone | Set the entry to the current value, or drop it. |

The measure is Cognitive Complexity (Campbell / SonarSource), implemented in
`tests/complexity.py`. It counts nesting rather than paths: a flat ten-case
dispatch is cheap, three loops inside each other are not. `COMPLEXITY_LIMIT`
is 15, SonarSource's default.

## The register table

`weishaupt_modbus_api/hpconst.py` is the integration's data: every register the
controller serves, read in one block per address band (`BANDS` in `device.py`,
checked against `documented_registers.json`). `test_item_register.py`
holds it complete and lists, by name, what was already wrong when the guard
was adopted - so the **next** gap fails, not the ones that were there.

## Adding a guard

Two rules, both learned the hard way:

1. **Scan the package, never a single file.** `PACKAGE.rglob("*.py")`, not
   `Path(some_module.__file__).read_text()`. A scan pinned to one file goes
   blind the moment code moves to a new module - and a blind guard is worse
   than none, because the suite stays green. The guard against it is in
   `test_guards.py`.
2. **Prove the guard can fail.** A test that passes proves nothing. Add a
   case that feeds the detector the exact shape it exists to catch - see
   `test_the_scan_catches_the_line_that_shipped` in `test_imports.py`, which
   uses the verbatim line from the incident.

Then add the file to `GUARD_FILES` in `test_guards.py` with one line saying
what it holds, and a row to [the guard table](#the-guards) above.

## Layout

Tests move with their subject: `test_device.py` covers the device library
(one block per address band, sentinels, absent bands, writes) against the
library's in-memory mock unit, `test_coordinator.py` the coordinator,
`test_entities.py` the entity layer, `test_config_flow.py` and `test_e2e.py`
the parts that only exist once Home Assistant is driving the integration (both
marked `e2e`). The `mock_modbus` fixture in `conftest.py` stands in for the
connection Home Assistant's `modbus` integration shares - a fresh in-memory
connection per (re)load, the way the hub rebuilds the real one.

The web interface has its tests by layer too: `test_webif_pages.py` reads
synthetic pages, `test_webif_client.py` and `test_webif_discovery.py` talk
to the stand-in in `webif_stand_in.py` on the loopback address,
`test_webif_coordinator.py` drives the polling with a fake client, and
`test_webif_sensor.py` and `test_webif_setup.py` cover the sensors and the
entry (the latter marked `e2e`). No recorded page is in the repository: those
carry a serial number, an access code and addresses. `test_webif_recordings.py`
checks the sensor catalogue against recordings of a real controller that stay
on the machine that made them; it is skipped unless pointed at them:

```
WEISHAUPT_WEBIF_RECORDINGS=<capture folder of the probe tool> pytest tests/test_webif_recordings.py -m ""
```

`test_webif_titles.py` runs in CI: `webif_titles.json` lists the titles of
the pages and menus the integration reads, German and English side by side
as one controller showed them, with each row's unit and no value; every
value's titles and unit and every English menu title must match it.
`test_webif_captures.py` does the same with the files `tools/webif_capture.py`
writes, in German and in English: every value read is on its page in the
unit its sensor expects, and `webif_titles.json` lists each captured page
row by row. It fails when pointed at a folder without captures:

```
WEISHAUPT_WEBIF_CAPTURES=<folder of webif_titles_*.json files> pytest tests/test_webif_captures.py -m ""
```
