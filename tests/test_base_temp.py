"""The base temperature: the schedule moved as a whole so its warmest entry is the chosen one."""
import json
from datetime import datetime
from pathlib import Path

import pytest

import ilp_optimizer as o
import web

ROOT = Path(__file__).resolve().parent.parent
CFG = o.load_config(ROOT / "config.toml", ROOT / "tests" / "house.toml")
TZ = o.ZoneInfo(CFG["timezone"])
TUE_19 = datetime(2026, 11, 10, 19, 0, tzinfo=TZ)   # weekday evening: the test house's 22 C
TUE_03 = datetime(2026, 11, 10, 3, 0, tzinfo=TZ)    # its night: 19 C


def test_without_a_base_temperature_the_schedule_is_as_configured():
    assert o.with_base_temp(CFG) is CFG
    assert o.schedule_top(CFG) == 22.0


def test_the_whole_schedule_moves_with_the_base_temperature():
    o.set_base_temp("21", CFG)
    moved = o.with_base_temp(CFG)
    assert [t for _, t in moved["schedule"]["weekday"]] == [18.0, 21.0, 18.0, 19.0, 21.0, 20.0]
    assert [t for _, t in moved["schedule"]["weekend"]] == [18.0, 21.0, 20.0]
    assert o.desired_setpoint(TUE_19, None, CFG)[2] == 22.0
    assert o.desired_setpoint(TUE_19, None, moved)[2] == 21.0
    assert o.desired_setpoint(TUE_03, None, moved)[0] == 18.0
    assert CFG["schedule"]["weekday"][1][1] == 22.0   # the loaded config itself is untouched


def test_floors_and_fixed_temperatures_stay():
    o.set_base_temp("16", CFG)
    moved = o.with_base_temp(CFG)
    assert min(t for _, t in moved["schedule"]["weekday"]) == 13.0             # moved, unclamped ...
    assert o.desired_setpoint(TUE_03, None, moved)[2] == CFG["limits"]["min_temp"]   # ... the floor holds
    for key in ("limits", "nobody_home", "normal", "pause", "baseline"):
        assert moved[key] == CFG[key]


@pytest.mark.parametrize("value", ["22.5", "15.5", "21.3", "warm", ""])
def test_a_base_temperature_outside_the_limits_or_off_the_step_is_refused(value):
    assert o.set_base_temp(value, CFG) == 2 and not o.BASE_TEMP_FILE.exists()


def test_the_default_or_the_configured_value_removes_the_file():
    assert o.set_base_temp("20.5", CFG) == 0 and o.BASE_TEMP_FILE.read_text() == "20.5\n"
    assert o.set_base_temp("22", CFG) == 0 and not o.BASE_TEMP_FILE.exists()
    o.set_base_temp("20.5", CFG)
    assert o.set_base_temp("default", CFG) == 0 and not o.BASE_TEMP_FILE.exists()


@pytest.mark.parametrize("content", ["15\n", "23\n", "21,5\n", "cold\n"])
def test_a_bad_file_is_ignored_with_an_error(content, caplog):
    o.BASE_TEMP_FILE.write_text(content)
    assert o.with_base_temp(CFG) is CFG
    assert "BASE_TEMP file says" in caplog.text


def test_every_run_but_a_control_command_uses_it(monkeypatch):
    """The live run (and so --plan, which the page draws) gets the moved schedule; --control base
    measures against the configured one."""
    seen = []

    async def fake_live(args, cfg, tz):
        seen.append(o.schedule_top(cfg))
        return 0
    monkeypatch.setattr(o, "run_live", fake_live)
    monkeypatch.setattr(o, "setup_logging", lambda cfg: None)
    config = str(ROOT / "config.toml")
    o.BASE_TEMP_FILE.write_text("19.5\n")
    assert o.main(["--config", config, "--dry-run"]) == 0 and seen == [19.5]
    assert o.main(["--config", config, "--control", "base", "default"]) == 0
    assert not o.BASE_TEMP_FILE.exists()


def test_the_plan_reads_it(capsys):
    o.BASE_TEMP_FILE.write_text("20.0\n")
    config = str(ROOT / "config.toml")   # its flat 21 C: 20 C everywhere
    assert o.main(["--config", config, "--plan-json", "--prices-file", str(ROOT / "sample_prices.json"),
                   "--now", "2026-11-09T12:00", "--outdoor-temp", "5", "--sun", "0"]) == 0
    rows = json.loads(capsys.readouterr().out)["rows"]
    assert {r["base"] for r in rows} == {20.0}


# ---- the page ------------------------------------------------------------------

def test_the_page_sets_and_resets_the_base_temperature():
    assert web.do_action("base", "21.0", False, CFG, TUE_19) == "Base temperature 21 °C."
    assert o.read_base_temp(o.BASE_TEMP_FILE, CFG) == 21.0
    assert web.do_action("base", "default", False, CFG, TUE_19) == "Base temperature back to the default 22 °C."
    assert not o.BASE_TEMP_FILE.exists()


@pytest.mark.parametrize("value", ["22.5", "21.25", "1e1", "-20", " 21"])
def test_the_page_refuses_a_base_temperature_outside_the_limits(value):
    with pytest.raises(web.Refused, match="16–22 °C in steps of 0.5 °C"):
        web.do_action("base", value, False, CFG, TUE_19)
    assert not o.BASE_TEMP_FILE.exists()


def test_the_status_carries_the_base_temperature_and_its_bounds(tmp_path):
    s = web.build_status(CFG, TUE_19, tmp_path)
    assert s["base"] == {"temp": 22.0, "default": 22.0, "min": 16.0, "max": 22.0, "step": 0.5}
    o.BASE_TEMP_FILE.write_text("20.5\n")
    assert web.build_status(CFG, TUE_19, tmp_path)["base"]["temp"] == 20.5


def test_a_new_base_temperature_draws_a_new_plan(tmp_path):
    app = web.make_app(CFG, {"me@example.com": "Anna"}, tmp_path, None)
    before = web.plan_facts(app, 0)
    o.BASE_TEMP_FILE.write_text("21.0\n")
    assert web.plan_facts(app, 0) != before
