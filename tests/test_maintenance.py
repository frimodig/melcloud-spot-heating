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

def test_maintenance_on_replaces_the_off_switch_and_off_asks_for_the_resume():
    o.PAUSE_FILE.write_text("now 2026-11-10T21:00+02:00\n")
    assert o.set_control("maintenance", "on", TZ, CFG) == 0
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "switch-off"
    assert not o.PAUSE_FILE.exists()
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


# ---- maintenance ending while control is off ------------------------------------------------

def test_resume_with_set_to_default_switches_the_units_on_at_the_default(units):
    o.MAINTENANCE_FILE.write_text("resume\n")
    o.set_control("pause", "on", TZ, CFG)
    units += [Unit("Unit A", power=False, mode="cool"), Unit("Unit B", power=False, mode="cool")]
    assert live() == 0
    temp = o.off_switch_temp(CFG, None)
    assert all((u.power, u.operation_mode, u.target_temperature) == (True, "heat", temp) for u in units)
    assert not o.MAINTENANCE_FILE.exists() and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_resume_while_hands_off_switches_the_units_on_as_they_were(units):
    units += [Unit("Unit A", target=19.0), Unit("Unit B", target=23.0), Unit("Unit C", power=False)]
    o.set_maintenance("on")
    live()                                                              # A and B off; C was off already
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")
    for u in units:
        u.writes.clear()
    assert live() == 0
    assert [u.writes for u in units] == [[{"power": True}], [{"power": True}], []]
    assert not o.MAINTENANCE_FILE.exists() and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_resume_while_hands_off_leaves_a_clash_people_made_off_and_ends(units):
    units += [Unit("Unit A", mode="heat"), Unit("Unit B", mode="cool")]   # heating and cooling by hand
    o.set_maintenance("on")
    live()
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")
    for u in units:
        u.writes.clear()
    assert live() == 0
    assert [u.writes for u in units] == [[], []] and not o.MAINTENANCE_FILE.exists()


def test_resume_while_hands_off_doesnt_let_a_unit_off_before_hold_back_its_partner(units):
    units += [Unit("Unit A", mode="heat"), Unit("Unit B", power=False, mode="cool")]   # B off since summer
    o.set_maintenance("on")
    live()
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")
    assert live() == 0
    assert (units[0].power, units[1].power) == (True, False) and not o.MAINTENANCE_FILE.exists()


def test_resume_with_go_now_drives_the_units_on(units):
    o.MAINTENANCE_FILE.write_text("resume\n")
    o.set_control("pause", "now", TZ, CFG)
    temp = o.off_switch_temp(CFG, None)
    units += [Unit("Unit A", power=False, room=temp - 3), Unit("Unit B", power=False, room=temp - 3)]
    live()
    assert all(u.power and u.operation_mode == "heat" for u in units)
    for u in units:
        u.room_temperature = temp
    assert live() == 0
    assert not o.MAINTENANCE_FILE.exists() and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_the_switch_off_remembers_how_each_unit_was(units):
    o.set_maintenance("on")
    units += [Unit("Unit A", mode="cool")]
    live()
    seen = o.UnitState(o.APP_DIR / CFG["unit_state_file"]).unit("Unit A")["seen"]
    assert (seen["power"], seen["mode"]) == (False, "cool")


# ---- review findings 7.12.: maintenance sequences ----------------------------------------

class Flaky(Unit):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.unreadable = False

    async def update(self):
        if self.unreadable:
            raise OSError("MELCloud down")


def test_a_unit_off_before_the_next_maintenance_stays_off_at_its_resume(units):
    units += [Unit("Unit A"), Unit("Unit B")]
    o.set_maintenance("on")
    live()                                              # maintenance 1: both off, listed
    o.set_maintenance("off")
    live()                                              # control on: the plan run switches both back on
    assert units[0].power and units[1].power and not o.MAINTENANCE_FILE.exists()
    units[0].power = False                              # a person switches A off afterwards
    o.set_maintenance("on")
    live()                                              # maintenance 2: A already off, B switched off
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")                         # control off, hands off
    for u in units:
        u.writes.clear()
    assert live() == 0
    assert units[0].writes == [] and units[0].power is False   # A was off before maintenance 2


def test_a_unit_held_back_by_a_clash_is_switched_on_once_the_clash_is_gone(units):
    units += [Unit("Unit A", mode="heat"), Unit("Unit B", power=False, mode="cool"), Flaky("Unit C")]
    o.set_maintenance("on")
    live()                                              # A and C off, listed; B was off already
    units[1].power = True                               # a person runs B in cool during maintenance
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")
    units[2].unreadable = True
    live()                                              # A held back by B; C unread: maintenance goes on
    assert o.read_maintenance(o.MAINTENANCE_FILE) == "resume"
    units[1].power = False                              # B is switched off: nothing holds A back now
    units[2].unreadable = False
    live()
    assert units[0].power is True, "A was switched off by the maintenance and nothing blocks it"


def test_a_maintenance_an_older_version_began_switches_every_unit_back_on(units):
    o.MAINTENANCE_FILE.write_text("resume\n")           # switched off by the code at 4947c0d: no flags
    o.PAUSE_FILE.write_text("")
    units += [Unit("Unit A", power=False), Unit("Unit B", power=False)]
    assert live() == 0
    assert units[0].power and units[1].power


def test_units_all_off_before_maintenance_stay_off_at_a_held_resume(units):
    units += [Unit("Unit A", power=False), Unit("Unit B", power=False)]
    o.set_maintenance("on")
    assert live() == 0                                  # switches nothing off: both were off already
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")                         # control off, hands off
    assert live() == 0
    assert units[0].writes == units[1].writes == []


def test_a_list_left_by_a_maintenance_removed_by_hand_doesnt_reach_the_next(units):
    units += [Unit("Unit A"), Unit("Unit B")]
    o.set_maintenance("on")
    live()                                              # A and B off, listed
    o.PAUSE_FILE.write_text("")                         # control off
    o.MAINTENANCE_FILE.unlink()                         # maintenance removed by hand
    live()                                              # hands off
    units[0].power = True                               # a person switches A on; B stays off
    o.set_maintenance("on")
    live()                                              # A switched off; B was off already
    o.set_maintenance("off")
    o.PAUSE_FILE.write_text("")
    for u in units:
        u.writes.clear()
    assert live() == 0
    assert units[1].writes == [] and units[1].power is False
