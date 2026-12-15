"""Static and structural tests for .github/workflows/workflow.yaml."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[1] / "workflow.yaml"
CRON_5_FIELD_RE = re.compile(
    r"^(\*|[0-9*/,-]+)\s+(\*|[0-9*/,-]+)\s+(\*|[0-9*/,-]+)\s+(\*|[0-9*/,-]+)\s+(\*|[0-9*/,-]+)$"
)


def _load_workflow() -> dict:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _get_on_section(wf: dict) -> dict:
    # PyYAML 1.1 parses bare `on:` as boolean True
    on_section = wf.get("on", wf.get(True))
    assert isinstance(on_section, dict), "Missing 'on' trigger block"
    return on_section


def test_workflow_triggers_and_valid_cron():
    wf = _load_workflow()
    on_section = _get_on_section(wf)

    assert "workflow_dispatch" in on_section
    assert "schedule" in on_section
    schedules = on_section["schedule"]
    assert isinstance(schedules, list) and len(schedules) >= 1
    for entry in schedules:
        cron = entry["cron"]
        assert CRON_5_FIELD_RE.match(cron), f"Invalid cron syntax: {cron!r}"
        assert "," not in cron.replace(", ", "") or not re.search(r",\s", cron), (
            f"Malformed trailing comma in cron: {cron!r}"
        )


def test_workflow_permissions_concurrency_and_timeout():
    wf = _load_workflow()
    perms = wf.get("permissions", {})
    assert perms.get("contents") == "write"
    assert perms.get("issues") == "write"

    concurrency = wf.get("concurrency", {})
    assert concurrency.get("group")
    assert concurrency.get("cancel-in-progress") is False

    job = wf["jobs"]["Screenshotter"]
    assert job.get("runs-on") == "ubuntu-latest"
    assert isinstance(job.get("timeout-minutes"), int) and 5 <= job["timeout-minutes"] <= 60


def test_workflow_modern_actions_and_no_full_clone():
    wf = _load_workflow()
    steps = wf["jobs"]["Screenshotter"]["steps"]

    uses_list = [s.get("uses", "") for s in steps if "uses" in s]
    assert any(u.startswith("actions/checkout@v4") for u in uses_list)
    assert any(u.startswith("actions/setup-python@v5") for u in uses_list)
    assert not any("@v2" in u for u in uses_list), f"Deprecated @v2 action found: {uses_list}"
    assert not any("JasonEtco/create-an-issue" in u for u in uses_list)

    checkout_step = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout_step.get("with", {}).get("fetch-depth") == 1

    python_step = next(s for s in steps if s.get("uses", "").startswith("actions/setup-python@"))
    py_ver = str(python_step.get("with", {}).get("python-version", ""))
    assert py_ver.startswith("3.1"), f"Expected supported Python 3.1x, got {py_ver!r}"


def test_workflow_does_not_mask_generator_or_commit_failures():
    wf = _load_workflow()
    steps = wf["jobs"]["Screenshotter"]["steps"]
    for step in steps:
        name = step.get("name", "")
        if any(k in name.lower() for k in ("generator", "commit", "validate", "test")):
            assert step.get("continue-on-error") is not True, (
                f"Step {name!r} must not mask failures with continue-on-error: true"
            )
        run_script = step.get("run", "")
        assert "apt list --installed" not in run_script


def test_workflow_shell_steps_have_valid_bash_syntax():
    wf = _load_workflow()
    steps = wf["jobs"]["Screenshotter"]["steps"]
    for step in steps:
        script = step.get("run")
        if not script:
            continue
        # Replace GitHub Actions expressions (${{ ... }}) with dummy strings for bash -n check
        sanitized = re.sub(r"\$\{\{[^}]+\}\}", "DUMMY_EXPR", script)
        proc = subprocess.run(
            ["bash", "-n"],
            input=sanitized,
            text=True,
            capture_output=True,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Bash syntax error in step {step.get('name')!r}: {proc.stderr}"
        )
