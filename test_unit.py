import json
import pytest
from pydantic import ValidationError

from install_assistant import winget
from install_assistant.jobs import PLAN_TTL_SECONDS, PlanStore
from install_assistant.models import (CheckAppIn, PlanIn, PlanOut, StatusIn, StatusOut, clip)
from install_assistant.results import MAX_PAYLOAD_CHARS, ToolError, emit, error_result, parse_input

HERE = __file__.replace("test_unit.py", "fake_winget.py")
TABLE = open(HERE).read().split('SEARCH = """')[1].split('"""')[0]


def test_parse_table():
    rows = winget.parse_table(TABLE)
    assert [r["Id"] for r in rows] == ["7zip.7zip", "7zip.7zipAlpha"]
    assert rows[0]["Version"] == "24.09"


def test_parse_table_no_results():
    assert winget.parse_table("No package found matching input criteria.") == []


@pytest.mark.parametrize("bad", ["--source evil", "-h", "a; rm -rf /", "x" * 81, ""])
def test_rejects_bad_app(bad):
    with pytest.raises(ValidationError):
        CheckAppIn(app=bad)


def test_strict_types_reject_coercion():
    with pytest.raises(ValidationError):
        CheckAppIn(app="7zip", max_results="5")  # str is not an int in strict mode


def test_workload_shorthand_and_validation():
    p = PlanIn(app="Visual Studio", workloads=["ManagedDesktop", "Microsoft.VisualStudio.Workload.NetWeb"])
    assert p.workloads == ["Microsoft.VisualStudio.Workload.ManagedDesktop", "Microsoft.VisualStudio.Workload.NetWeb"]
    with pytest.raises(ValidationError):
        PlanIn(app="Visual Studio", workloads=["x --add evil"])


def test_job_id_format():
    with pytest.raises(ValidationError):
        StatusIn(job_id="../etc")


def test_parse_input_returns_structured_error():
    with pytest.raises(ToolError) as e:
        parse_input(CheckAppIn, app="--evil")
    assert e.value.code == "INVALID_INPUT" and e.value.hint


def test_error_result_always_has_hint():
    r = error_result("X", "boom")
    assert r["ok"] is False and r["error"]["hint"]


def test_install_argv_is_a_list_with_override(tmp_path, monkeypatch):
    fake = tmp_path / "winget"
    fake.write_text("x")
    monkeypatch.setenv("WINGET_PATH", str(fake))
    argv = winget.build_install_argv("Microsoft.VisualStudio.Community", "winget", None, "--passive --add X")
    assert isinstance(argv, list) and argv[argv.index("--override") + 1] == "--passive --add X"
    assert "--silent" not in argv


def test_winget_path_must_be_existing_absolute_file(monkeypatch):
    monkeypatch.setenv("WINGET_PATH", "relative/winget")
    with pytest.raises(ToolError) as e:
        winget.find_winget()
    assert e.value.code == "INVALID_WINGET_PATH"


def test_output_is_clipped_and_budgeted():
    assert len(clip("x" * 5000)) == 300
    big = StatusOut(job_id="job-00000000", state="running", package="p", elapsed_seconds=1,
                    recent_log=["y" * 5000] * 500, log_lines_total=500)
    data = emit(big)
    assert len(data["recent_log"]) <= 50 and all(len(x) <= 200 for x in data["recent_log"])
    assert len(json.dumps(data)) <= MAX_PAYLOAD_CHARS


def test_plan_expires(monkeypatch):
    store = PlanStore()
    plan = store.add(name="n", package_id="a.b", source="winget", version=None, argv=["x"], preview="p",
                     warnings=[], est_duration="1m", expected_workloads=[])
    plan.created -= PLAN_TTL_SECONDS + 1
    with pytest.raises(ToolError) as e:
        store.get(plan.plan_id)
    assert e.value.code == "PLAN_EXPIRED"


def test_nested_models_accept_dicts():
    out = PlanOut.model_validate({"status": "needs_user_decision", "next_step": "x", "questions": [
        {"param": "edition", "type": "single_select", "question": "q", "options": [{"value": "a", "label": "A"}]}]})
    assert out.questions[0].options[0].value == "a"
