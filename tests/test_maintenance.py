"""Maintenance mode: every unit powered off until cancelled, then back on in the season's mode."""
import argparse
import asyncio
import csv
import json
from datetime import datetime
from pathlib import Path

import pytest

import ilp_optimizer as o
import web

ROOT = Path(__file__).resolve().parent.parent
CFG = o.load_config(ROOT / "config.toml", ROOT / "tests" / "house.toml")
TZ = o.ZoneInfo(CFG["timezone"])
TUE_19 = datetime(2026, 11, 10, 19, 0, tzinfo=TZ)   # weekday evening, base 22 in the test house


class Unit:
    def __init__(self, name, power=True, mode="heat", target=21.0, room=21.0, fail=False):
        self.name, self.power, self.operation_mode, self.target_temperature = name, power, mode, target
        self.room_temperature, self.fail, self.writes = room, fail, []

    async def update(self):
        pass

    async def set(self, props):
        if self.fail:
            raise OSError("MELCloud down")
        self.writes.append(props)
        self.power = props.get("power", self.power)
        self.operation_mode = props.get("operation_mode", self.operation_mode)
        self.target_temperature = props.get("target_temperature", self.target_temperature)


def args(dry_run=False):
    return argparse.Namespace(now=TUE_19.isoformat(), dry_run=dry_run, lock_wait=0.0, prices_file=None,
                              outdoor_temp=0.0, sun=0.0, away=False, away_until=None, holiday=False,
                              assume_home=False)


@pytest.fixture
def units(monkeypatch):
    """The units MELCloud returns; no prices, no heartbeat URL."""
    found = []

    async def login(session):
        return found
    monkeypatch.setattr(o, "melcloud_devices", login)
    monkeypatch.delenv("HEARTBEAT_URL", raising=False)

    async def no_prices(cfg, f):
        return None
    monkeypatch.setattr(o, "get_prices_or_none", no_prices)
    return found


def live(dry_run=False, cfg=CFG):
    return asyncio.run(o.run_live(args(dry_run), cfg, TZ))


def history():
    path = o.monthly_path(o.APP_DIR / CFG["history_file"], TUE_19, TZ)
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# ---- the command ---------------------------------------------------------------

def test_maintenance_on_replaces_the_off_switch_and_normal_now_and_off_asks_for_the_resume():
    o.PAUSE_FILE.write_text("")
    o.NORMAL_FILE.write_text("2026-11-10T21:00+02:00\n")
    assert o.set_control("maintenance", "on", TZ, CFG) == 0
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "switch-off"
    assert not o.PAUSE_FILE.exists() and not o.NORMAL_FILE.exists()
    assert o.set_control("maintenance", "off", TZ, CFG) == 0
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "resume"


def test_maintenance_off_without_maintenance_writes_nothing_and_a_bad_value_is_refused():
    assert o.set_control("maintenance", "off", TZ, CFG) == 0 and not o.MAINTENANCE_FILE.exists()
    assert o.set_control("maintenance", "2026-11-10T21:00", TZ, CFG) == 2 and not o.MAINTENANCE_FILE.exists()


def test_the_command_line_takes_maintenance(capsys):
    assert o.main(["--config", str(ROOT / "config.toml"), "--control", "maintenance", "on"]) == 0
    assert o.MAINTENANCE_FILE.exists()


def test_a_garbled_maintenance_file_leaves_the_units_alone(caplog):
    o.MAINTENANCE_FILE.write_text("of\n")
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "off"
    assert "MAINTENANCE file says 'of'" in caplog.text


# ---- switching off -------------------------------------------------------------

def test_the_next_run_switches_every_unit_off_then_hands_off(units):
    a, b, off = Unit("Unit A"), Unit("Unit B"), Unit("Unit C", power=False)
    units += [a, b, off]
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    state.unit("Unit A")["last_target"] = 21.0
    state.data["normal"] = {"id": "x", "temp": 21.0, "modes": {}}
    state.save()
    o.set_control("maintenance", "on", TZ, CFG)
    assert live() == 0
    assert a.writes == [{"power": False}] and b.writes == [{"power": False}] and off.writes == []
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "off"
    saved = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    assert "last_target" not in saved.unit("Unit A") and "normal" not in saved.data
    assert [(r["unit"], r["action"]) for r in history()] == [("Unit A", "maintenance-off"), ("Unit B", "maintenance-off")]


def test_while_maintenance_holds_the_run_touches_nothing(units, monkeypatch):
    async def must_not_login(session):
        raise AssertionError("MELCloud must not be contacted during maintenance")
    monkeypatch.setattr(o, "melcloud_devices", must_not_login)
    o.MAINTENANCE_FILE.write_text("off\n")
    assert live() == 0
    assert asyncio.run(o.run_live(argparse.Namespace(**{**vars(args()), "lock_wait": 180.0}), CFG, TZ)) == o.RUN_SKIPPED


def test_a_failed_switch_off_is_retried_by_the_next_run(units):
    a, b = Unit("Unit A"), Unit("Unit B", fail=True)
    units += [a, b]
    o.set_control("maintenance", "on", TZ, CFG)
    assert live() == 1
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "switch-off"
    assert [r["action"] for r in history()] == ["maintenance-off", "maintenance-off-failed"]
    b.fail = False
    assert live() == 0
    assert a.writes == [{"power": False}] and b.writes == [{"power": False}]   # A is not written twice
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "off"


def test_a_dry_run_switches_nothing_off(units):
    a = Unit("Unit A")
    units.append(a)
    o.set_control("maintenance", "on", TZ, CFG)
    assert live(dry_run=True) == 0
    assert a.writes == [] and o.read_maintenance(o.MAINTENANCE_FILE) == "switch-off"


def test_maintenance_wins_over_a_pause_set_after_it(units):
    a = Unit("Unit A")
    units.append(a)
    o.set_control("maintenance", "on", TZ, CFG)
    o.PAUSE_FILE.write_text("settle\n")
    assert live() == 0
    assert a.writes == [{"power": False}]


# ---- resuming ------------------------------------------------------------------

def running_only(cfg=CFG):
    """season_enforce "running": a normal run leaves a switched-off unit off."""
    return {**cfg, "control": {**cfg["control"], "season_enforce": "running"}}


def test_resume_switches_every_unit_back_on_in_the_season_and_ends_maintenance(units):
    cfg = running_only()
    a, b = Unit("Unit A", power=False), Unit("Unit B", power=False, mode="cool")
    units += [a, b]
    o.MAINTENANCE_FILE.write_text("resume\n")
    assert live(cfg=cfg) == 0
    assert a.power and b.power and a.operation_mode == b.operation_mode == "heat"
    assert a.writes[0]["power"] is True and "target_temperature" in a.writes[0]
    assert not o.MAINTENANCE_FILE.exists()
    assert live(cfg=cfg) == 0   # a normal run again
    a.power = False             # someone switches A off: "running" leaves it off
    assert live(cfg=cfg) == 0 and not a.power


def test_a_failed_resume_keeps_trying(units):
    a = Unit("Unit A", power=False, fail=True)
    units.append(a)
    o.MAINTENANCE_FILE.write_text("resume\n")
    assert live(cfg=running_only()) == 1
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "resume"
    a.fail = False
    assert live(cfg=running_only()) == 0 and a.power and not o.MAINTENANCE_FILE.exists()


def test_a_resume_pressed_during_the_switch_off_run_is_kept(units):
    class Pressed(Unit):
        async def set(self, props):
            await super().set(props)
            o.set_control("maintenance", "off", TZ, CFG)   # the page, while the run is going
    units.append(Pressed("Unit A"))
    o.set_control("maintenance", "on", TZ, CFG)
    assert live() == 0
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "resume"


def test_maintenance_switched_on_during_the_resume_run_is_kept(units):
    class Pressed(Unit):
        async def set(self, props):
            await super().set(props)
            o.set_control("maintenance", "on", TZ, CFG)
    units.append(Pressed("Unit A", power=False))
    o.MAINTENANCE_FILE.write_text("resume\n")
    assert live(cfg=running_only()) == 0
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "switch-off"


def test_a_dry_run_resume_switches_nothing_on(units):
    a = Unit("Unit A", power=False)
    units.append(a)
    o.MAINTENANCE_FILE.write_text("resume\n")
    assert live(dry_run=True, cfg=running_only()) == 0
    assert a.writes == [] and o.read_maintenance(o.MAINTENANCE_FILE) == "resume"


def test_power_on_leaves_units_off_while_away_cools(units):
    """Away while cooling wants the units off: the resume does not switch them on to be switched off."""
    away = o.Away(until=None)
    off = Unit("Unit A", power=False, mode="cool")
    assert asyncio.run(o.apply_to_units([off], TUE_19, None, CFG, False, 25.0, None, away, None, "cool",
                                        power_on=True)) == 0
    assert off.writes == []


# ---- the page ------------------------------------------------------------------

def test_the_page_needs_a_confirmation_to_switch_maintenance_on():
    with pytest.raises(web.Refused):
        web.do_action("maintenance", "on", False, CFG, TUE_19)
    assert not o.MAINTENANCE_FILE.exists()
    assert web.do_action("maintenance", "on", True, CFG, TUE_19) == "Maintenance mode: switching all units off."
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "switch-off"
    assert web.do_action("maintenance", "off", False, CFG, TUE_19).startswith("Resuming normal operation")
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "resume"
    with pytest.raises(web.Refused):
        web.do_action("maintenance", "later", True, CFG, TUE_19)


@pytest.mark.parametrize("content, on, switching, mode", [
    (None, False, False, "heat"), ("switch-off", True, True, "maintenance"),
    ("off", True, False, "maintenance"), ("resume", False, False, "heat")])
def test_the_status_says_whether_maintenance_holds(tmp_path, content, on, switching, mode):
    if content:
        o.MAINTENANCE_FILE.write_text(content + "\n")
    s = web.build_status(CFG, TUE_19, tmp_path)
    assert s["maintenance"] == {"on": on, "switching": switching} and s["mode"] == mode
    json.dumps(s)
