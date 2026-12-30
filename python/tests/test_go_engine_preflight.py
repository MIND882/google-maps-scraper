"""P15: the engine preflight script and the deployment wiring around it.

Two layers, because the two ways this fails are different:

* the *script* must give a correct answer on an arbitrary host — no engine, half-installed
  engine, engine whose Chromium tree is wrong;
* the *deployment artefacts* (Dockerfile, .dockerignore, docker-compose) must keep agreeing with
  the code, since the only cheap way to catch "someone renamed GO_ENGINE_BINARY" is a test.

Nothing here builds an image. The Dockerfile assertions are textual drift guards on the single
repo copy of that file; `docker build` itself is not available in this sandbox and is not
claimed as verified.
"""

import importlib.util
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "go_engine_preflight.py"

sys.path.insert(0, str(ROOT / "tests"))
from support.fake_engine import write_fake_binary  # noqa: E402


def load_module() -> Any:
    spec = importlib.util.spec_from_file_location("go_engine_preflight", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pre = load_module()


@pytest.fixture(autouse=True)
def _clean_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The script reads the ambient environment; a developer's PATH must not decide the result."""
    for key in ("GO_ENGINE_BINARY", "go_engine_binary", "DISABLE_TELEMETRY",
                "PLAYWRIGHT_BROWSERS_PATH", "GO_ENGINE_BROWSERS_PATH"):
        monkeypatch.delenv(key, raising=False)
    # A google-maps-scraper installed system-wide would also satisfy the PATH fallback.
    monkeypatch.setenv("PATH", "/nonexistent")


def run_main(*argv: str) -> int:
    return pre.main(list(argv))


# --------------------------------------------------------------------------------------
# The three failure modes the script exists to detect
# --------------------------------------------------------------------------------------


def test_absent_engine_is_reported_as_missing_not_as_a_crash() -> None:
    code, report = pre.check()
    assert code == pre.EXIT_MISSING
    assert report["binary"] == ""
    # The message must say what to do, because "no binary" alone sends someone to the wrong doc.
    assert "build_go_engine.sh" in report["error"]
    assert "SCRAPE_ENGINE=python" in report["error"]


def test_configured_but_missing_binary_is_distinct_from_no_configuration() -> None:
    """GO_ENGINE_BINARY set to a dead path is a deployment bug, not "engine not installed"."""
    code, report = pre.check()
    assert code == pre.EXIT_MISSING  # nothing configured at all

    monkey_path = "/opt/go-engine/google-maps-scraper"
    os.environ["GO_ENGINE_BINARY"] = monkey_path
    code, report = pre.check()
    assert code == pre.EXIT_UNRUNNABLE
    assert monkey_path in report["error"]
    assert "does not exist" in report["error"]


def test_present_binary_reports_the_version_string(tmp_path) -> None:
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    code, report = pre.check(str(binary))
    assert code == pre.EXIT_OK
    assert report["version"] == "(devel)-deadbeef"
    assert report["found_via"] == "argument"
    assert not report["error"]


def test_binary_that_cannot_start_is_a_failure_not_a_version_of_empty_string(tmp_path) -> None:
    """Missing shared libraries look exactly like "the binary printed nothing"."""
    broken = tmp_path / "google-maps-scraper"
    broken.write_text("not an executable at all", encoding="utf-8")
    broken.chmod(0o755)
    code, report = pre.check(str(broken))
    assert code in (pre.EXIT_UNRUNNABLE, pre.EXIT_MISSING)
    assert report["error"]


# --------------------------------------------------------------------------------------
# Telemetry and the browser tree
# --------------------------------------------------------------------------------------


def test_telemetry_is_flagged_when_the_environment_would_let_the_engine_phone_home(
    tmp_path,
) -> None:
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    os.environ.pop("DISABLE_TELEMETRY", None)
    _, report = pre.check(str(binary))
    assert report["telemetry_disabled"] is False
    assert any("phone home" in w for w in report["warnings"])

    os.environ["DISABLE_TELEMETRY"] = "1"
    _, report = pre.check(str(binary))
    assert report["telemetry_disabled"] is True
    assert not any("phone home" in w for w in report["warnings"])


def test_missing_browser_tree_is_a_warning_because_the_engine_has_http_transports(
    tmp_path,
) -> None:
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    os.environ["DISABLE_TELEMETRY"] = "1"
    code, report = pre.check(str(binary))
    assert code == pre.EXIT_OK, "no Chromium must not be reported as an unusable engine"
    assert "browser" in " ".join(report["warnings"]).lower()

    trees = tmp_path / "browsers"
    (trees / "chromium-120.0.6099.28").mkdir(parents=True)
    os.environ["GO_ENGINE_BROWSERS_PATH"] = str(trees)
    code, report = pre.check(str(binary))
    assert code == pre.EXIT_OK
    assert report["browsers"]["chromium_builds"] == ["chromium-120.0.6099.28"]
    assert report["warnings"] == []


def test_empty_browsers_directory_is_called_out(tmp_path) -> None:
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    empty = tmp_path / "browsers"
    empty.mkdir()
    os.environ["GO_ENGINE_BROWSERS_PATH"] = str(empty)
    os.environ["DISABLE_TELEMETRY"] = "1"
    _, report = pre.check(str(binary))
    assert report["browsers"]["exists"] is True
    assert report["browsers"]["chromium_builds"] == []
    assert any("no chromium build" in w.lower() for w in report["warnings"])


# --------------------------------------------------------------------------------------
# Exit-code contract, including the build-time exception
# --------------------------------------------------------------------------------------


def test_image_mode_never_fails_the_build_for_an_absent_engine(capsys) -> None:
    """python/Dockerfile builds must succeed with or without a staged Go binary."""
    assert run_main("--image") == pre.EXIT_OK
    assert "UNUSABLE" in capsys.readouterr().out


def test_runtime_mode_does_signal_the_problem(capsys) -> None:
    assert run_main() == pre.EXIT_MISSING
    assert "exit code" in capsys.readouterr().out


def test_strict_mode_escalates_warnings_to_a_failure(tmp_path) -> None:
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    assert run_main("--binary", str(binary)) == pre.EXIT_OK
    assert run_main("--binary", str(binary), "--strict") == pre.EXIT_SKEW


def test_json_output_is_machine_readable(tmp_path, capsys) -> None:
    import json

    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    assert run_main("--binary", str(binary), "--json") == pre.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["binary"] == str(binary)
    assert payload["exit_code"] == pre.EXIT_OK
    assert set(payload) >= {"version", "telemetry_disabled", "browsers", "warnings", "error"}


def test_render_is_safe_when_nothing_was_found(capsys) -> None:
    """The report path is exercised in CI before any engine exists; it must not raise."""
    assert run_main() == pre.EXIT_MISSING
    out = capsys.readouterr().out
    assert "go engine binary" in out and "(none)" in out


def test_provenance_file_is_surfaced_when_the_image_carries_one(tmp_path, monkeypatch) -> None:
    """The build script stamps which commit the shipped binary came from."""
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    stamp = tmp_path / "provenance"
    stamp.write_text(
        textwrap.dedent("""\
            engine=google-maps-scraper
            built_at=2026-12-30T15:00:00Z
            git_sha=deadbeef
            playwright_go=v0.6100.0
        """),
        encoding="utf-8",
    )
    monkeypatch.setattr(pre, "PROVENANCE_PATH", str(stamp))
    _, report = pre.check(str(binary))
    assert report["provenance"] == {
        "engine": "google-maps-scraper",
        "built_at": "2026-12-30T15:00:00Z",
        "git_sha": "deadbeef",
        "playwright_go": "v0.6100.0",
    }
    assert "deadbeef" in pre.render(report, pre.EXIT_OK)


def test_unreadable_provenance_is_simply_absent(monkeypatch, tmp_path) -> None:
    binary = write_fake_binary(tmp_path / "bin", mode="ok", name="google-maps-scraper")
    monkeypatch.setattr(pre, "PROVENANCE_PATH", str(tmp_path / "missing-file"))
    _, report = pre.check(str(binary))
    assert report["provenance"] == {}


# --------------------------------------------------------------------------------------
# Drift guards on the deployment artefacts
# --------------------------------------------------------------------------------------


DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
GITIGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def test_dockerfile_stages_the_engine_layer_before_the_app_copy() -> None:
    assert "COPY docker/engine /opt/go-engine-in" in DOCKERFILE
    assert DOCKERFILE.index("COPY docker/engine") < DOCKERFILE.index("COPY app ./app")
    assert "/usr/local/bin/google-maps-scraper" in DOCKERFILE


def test_dockerfile_builds_successfully_without_the_binary() -> None:
    """The staged file is optional: the layer must branch on it, not COPY a fixed path."""
    assert "if [ -f /opt/go-engine-in/google-maps-scraper ]" in DOCKERFILE
    assert "go engine: not staged" in DOCKERFILE


def test_dockerfile_sets_the_runtime_contract_the_driver_relies_on() -> None:
    assert "ENV GO_ENGINE_BINARY=/usr/local/bin/google-maps-scraper" in DOCKERFILE
    # runner.engine_env forces it per child, but the image default stops manual runs leaking too.
    assert "DISABLE_TELEMETRY=1" in DOCKERFILE


def test_dockerfile_reports_engine_state_without_failing_the_build() -> None:
    assert "go_engine_preflight.py --image || true" in DOCKERFILE


def test_dockerignore_keeps_the_staged_engine_in_the_build_context() -> None:
    """A `*.txt`/`bin/`-style ignore rule silently drops the binary and the image builds fine
    without it — the worst possible failure, caught at scrape time."""
    active = [
        line.strip()
        for line in GITIGNORE.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(line.startswith("docker/") for line in active), active
    assert "docker/engine" not in active


def test_compose_passes_the_engine_knobs_through() -> None:
    for key in (
        "SCRAPE_ENGINE",
        "GO_ENGINE_BINARY",
        "GO_ENGINE_CONCURRENCY",
        "GO_ENGINE_TIMEOUT_SECONDS",
    ):
        assert key in COMPOSE, key
    # An empty browsers path means "inherit the image", which is what engine_env implements.
    assert "GO_ENGINE_BROWSERS_PATH: ${GO_ENGINE_BROWSERS_PATH:-}" in COMPOSE


def test_scripts_are_executable_in_git_or_invoked_through_bash() -> None:
    for name in ("build_go_engine.sh", "go_engine_preflight.py"):
        path = ROOT / "scripts" / name
        assert path.is_file(), name
        head = path.read_text(encoding="utf-8").splitlines()[0]
        assert head.startswith("#!"), f"{name} needs a shebang"
        assert os.access(path, os.X_OK) or path.suffix == ".py", name


def test_build_script_has_a_path_for_hosts_without_go() -> None:
    """This sandbox has no Go toolchain, so the Docker path is the only build some hosts have."""
    text = (ROOT / "scripts" / "build_go_engine.sh").read_text(encoding="utf-8")
    # Both build routes exist and neither reinvents the repository's own flags.
    assert "--target builder" in text and "docker cp" in text
    assert 'CGO_ENABLED=0 go build' in text
    assert "no Go toolchain and no Docker" in text
    assert "SCRAPE_ENGINE=python" in text  # the fallback is spelled out, not implied


# The autouse fixture wipes PATH to isolate the binary lookup; the subprocess tests below need a
# real one, so they pass it explicitly instead of loosening the fixture.
HOST_PATH = {"PATH": "/usr/local/bin:/usr/bin:/bin"}


def test_build_script_syntax_is_valid() -> None:
    subprocess.run(
        ["bash", "-n", str(ROOT / "scripts" / "build_go_engine.sh")], check=True, env=HOST_PATH
    )


def test_build_script_check_mode_exits_nonzero_when_nothing_is_staged(tmp_path) -> None:
    """--check is the command an operator runs; it must be scriptable, not just chatty."""
    result = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts" / "build_go_engine.sh"),
            "--check",
            "--out",
            str(tmp_path / "engine" / "google-maps-scraper"),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=HOST_PATH,
    )
    assert result.returncode == 4
    assert "MISSING" in result.stderr


ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")


def _env_keys(text: str) -> set[str]:
    return {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }


def test_every_engine_setting_in_the_example_file_is_a_real_field() -> None:
    """A renamed setting would otherwise be ignored silently and the default would apply.

    pydantic-settings drops unknown keys, so a typo in `.env.example` looks like "the operator
    set it and nothing happened" — the worst kind of config bug to debug from a dashboard.
    """
    from app.core.config import Settings

    fields = set(Settings.model_fields)
    engine_keys = {
        key for key in _env_keys(ENV_EXAMPLE) if key.startswith(("GO_ENGINE_", "SCRAPE_ENGINE"))
    }
    assert engine_keys, "the example file must document the engine"
    unknown = {k for k in engine_keys if k.lower() not in fields}
    assert not unknown, f".env.example sets keys that Settings does not have: {sorted(unknown)}"
    # Every knob the driver reads must be documented, or operators only find them in source.
    undocumented = {
        name for name in fields
        if name.startswith("go_engine_") and name.upper() not in engine_keys
    }
    assert not undocumented, sorted(undocumented)


def test_compose_and_example_file_agree_on_the_engine_defaults() -> None:
    """Two places name these variables; compose must not invent one the example file lacks."""
    # compose uses YAML `KEY: ${KEY:-default}` while .env.example uses KEY=value.
    pattern = r"^\s{6}(SCRAPE_ENGINE|GO_ENGINE_[A-Z_]+|DISABLE_TELEMETRY):"
    compose_engine_keys = {m.group(1) for m in re.finditer(pattern, COMPOSE, re.M)}
    assert compose_engine_keys, "compose must pass the engine configuration through"
    documented = _env_keys(ENV_EXAMPLE)
    missing = compose_engine_keys - documented
    assert not missing, f"compose sets variables .env.example does not document: {sorted(missing)}"


def test_compose_defaults_match_the_code_defaults() -> None:
    """`${GO_ENGINE_BATCH_SIZE:-25}` next to `go_engine_batch_size: int = 25` is a third default.

    All three (Settings, compose, .env.example) must say the same number, otherwise "unset"
    behaves differently in Docker than in a venv.
    """
    from app.core.config import Settings

    fields = Settings.model_fields
    for match in re.finditer(r"^\s{6}([A-Z][A-Z_]+): \$\{\1:-(\S+)\}$", COMPOSE, re.M):
        key, compose_default = match.group(1), match.group(2)
        if not key.startswith(("GO_ENGINE_", "SCRAPE_ENGINE")):
            continue
        field = key.lower()
        assert field in fields, f"compose sets {key}, which Settings does not have"
        actual = fields[field].default
        # YAML strings vs typed Python defaults: compare after coercion, not as text.
        if isinstance(actual, bool):
            assert compose_default.lower() == str(actual).lower(), key
        elif isinstance(actual, int) and not isinstance(actual, bool):
            assert int(compose_default) == actual, key
        elif isinstance(actual, float):
            assert float(compose_default) == actual, key
        else:
            assert compose_default == str(actual), key
