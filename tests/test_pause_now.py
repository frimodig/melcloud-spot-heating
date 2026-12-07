"""The off switch: `--control pause on` (Set to default) and `--control pause now` (Go to the default now,
then the same). The PAUSE file holds the phase: `now <until>` -> `settle` -> a plain hold."""
import argparse
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import ilp_optimizer as o

ROOT = Path(__file__).resolve().parent.parent
CFG = o.load_config(ROOT / "config.toml", ROOT / "tests" / "house.toml")   # Unit A and B share an outdoor unit
TZ = ZoneInfo("Europe/Helsinki")
NOW = datetime(2026, 11, 10, 20, 0, tzinfo=TZ)        # Tuesday evening, plan 22 at 20:00 (weekday)


@pytest.fixture(autouse=True)
def base_21():
    """The base temperature set in the settings (the cog) to 21, under the test house's 22: the off
    switch goes to it, the plan doesn't."""
    o.set_base_temp("21", CFG)


class Unit:
    def __init__(self, name, mode="heat", target=22.0, room=22.0, power=True, fan="auto"):
        self.name, self.operation_mode, self.target_temperature = name, mode, target
        self.power, self.room_temperature, self.writes = power, room, []
        self.fan_speed, self.fan_speeds = fan, ["auto", "1", "2", "3", "4", "5"]
        self.unreadable = False

    async def update(self):
        if self.unreadable:
            raise OSError("read failed")

    async def set(self, props):
        self.writes.append(dict(props))
        self.power = props.get("power", self.power)
        self.operation_mode = props.get("operation_mode", self.operation_mode)
        self.target_temperature = props.get("target_temperature", self.target_temperature)
        self.fan_speed = props.get("fan_speed", self.fan_speed)


# ---- driving: one step at a time -------------------------------------------------------------

def drive(units, state, now=NOW, until=NOW + timedelta(hours=4), season=None, dry_run=False, names=None):
    read = [u for u in units if not u.unreadable]
    left = o.left_behind(state, [u.name for u in units])
    done = asyncio.run(o.drive_units(read, names or [u.name for u in units], now, until, CFG, season,
                                     dry_run, state, None, left))
    if not dry_run:
        o.keep_left_behind(state, left)
    return done


def test_a_hot_house_is_cooled_to_the_base_whatever_the_season(tmp_path):
    a, b = Unit("Unit A", room=25.0), Unit("Unit B", room=24.0)
    state = o.UnitState(tmp_path / "s.json")
    assert drive([a, b], state, season="heat") == (False, 0)
    assert a.writes == [{"operation_mode": "cool", "target_temperature": 21.0, "fan_speed": "5"}]
    assert state.data["drive"]["modes"] == {"Unit A": "cool", "Unit B": "cool"}
    assert state.data["to_return"] == ["Unit A", "Unit B"]                 # control back on returns them


def test_in_the_cool_season_the_aim_is_the_cooling_default_held_to_the_modes_limits(tmp_path):
    a, b = Unit("a", "cool", 25.0, room=25.0), Unit("b", "cool", 25.0, room=18.0)
    drive([a, b], o.UnitState(tmp_path / "s.json"), season="cool")
    assert (a.operation_mode, a.target_temperature) == ("cool", CFG["cool"]["temp"])   # 23
    assert (b.operation_mode, b.target_temperature) == ("heat", CFG["limits"]["max_temp"])   # 23 is above heating's 22


def test_one_mode_for_a_multi_split_from_its_rooms_average(tmp_path):
    a, b = Unit("Unit A", room=19.0), Unit("Unit B", room=24.0)          # mean 21.5: cool for both
    drive([a, b], o.UnitState(tmp_path / "s.json"))
    assert a.operation_mode == b.operation_mode == "cool"


def test_self_contained_units_each_go_by_their_own_room(tmp_path):
    a, b = Unit("a", room=19.0), Unit("b", room=24.0)
    drive([a, b], o.UnitState(tmp_path / "s.json"))
    assert (a.operation_mode, b.operation_mode) == ("heat", "cool")


def test_off_units_are_switched_on(tmp_path):
    a = Unit("a", room=24.0, power=False)
    drive([a], o.UnitState(tmp_path / "s.json"))
    assert a.power and a.writes[0]["power"] is True


def test_the_mode_is_kept_so_an_overshoot_is_not_cooled_back(tmp_path):
    a = Unit("a", room=19.0)
    state = o.UnitState(tmp_path / "s.json")
    drive([a], state)                                                   # heat
    a.room_temperature = 20.5
    assert drive([a], state, now=NOW + timedelta(minutes=15)) == (False, 0)
    a.room_temperature = 21.4                                           # past 21: done, not cool
    assert drive([a], state, now=NOW + timedelta(minutes=30)) == (True, 0)
    assert a.operation_mode == "heat"


def test_a_group_with_a_member_never_read_waits(tmp_path):
    a, b = Unit("Unit A", room=21.5), Unit("Unit B", room=25.0)
    b.unreadable = True
    state = o.UnitState(tmp_path / "s.json")
    assert drive([a, b], state) == (False, 0)                           # A alone says cool, but B may heat
    assert a.writes == [] and state.data["drive"]["modes"] == {"Unit A": "cool", "Unit B": "cool"}
    b.unreadable = False
    drive([a, b], state, now=NOW + timedelta(minutes=15))
    assert a.operation_mode == b.operation_mode == "cool"               # the mode chosen first is kept


def test_a_member_that_cant_be_read_counts_as_last_seen_and_not_for_the_end(tmp_path):
    a, b = Unit("Unit A", room=23.0), Unit("Unit B", room=25.0, mode="cool", power=False)
    state = o.UnitState(tmp_path / "s.json")
    o.remember_seen(state, b, NOW)                                      # B: off, blocks nothing
    b.unreadable = True
    assert drive([a, b], state) == (False, 0)
    assert a.operation_mode == "cool"
    a.room_temperature = 21.0                                           # A there; B's room unknown: done
    assert drive([a, b], state, now=NOW + timedelta(minutes=15)) == (True, 0)


def test_a_member_last_seen_heating_blocks_the_drive_to_cool(tmp_path):
    a, b = Unit("Unit A", room=24.0), Unit("Unit B", room=24.0, mode="heat")
    state = o.UnitState(tmp_path / "s.json")
    o.remember_seen(state, b, NOW)
    b.unreadable = True
    assert drive([a, b], state) == (False, 0) and a.writes == []


def test_done_at_the_time_limit_whatever_the_rooms(tmp_path):
    a = Unit("a", room=25.0)
    state = o.UnitState(tmp_path / "s.json")
    drive([a], state)
    a.writes.clear()
    assert drive([a], state, now=NOW + timedelta(hours=4)) == (True, 0) and a.writes == []


def test_a_base_temperature_changed_meanwhile_is_the_new_aim(tmp_path):
    a = Unit("a", room=19.0)
    state = o.UnitState(tmp_path / "s.json")
    drive([a], state)
    o.set_base_temp("20", CFG)
    a.room_temperature = 20.5
    assert drive([a], state, now=NOW + timedelta(minutes=15)) == (True, 0)


def test_the_fan_boost_can_be_switched_off(monkeypatch, tmp_path):
    monkeypatch.setitem(CFG["normal"], "fan_full", False)
    a = Unit("a", room=25.0)
    drive([a], o.UnitState(tmp_path / "s.json"))
    assert "fan_speed" not in a.writes[0]


def test_a_dry_run_writes_and_remembers_nothing(tmp_path):
    a = Unit("a", room=25.0)
    state = o.UnitState(tmp_path / "s.json")
    drive([a], state, dry_run=True)
    assert a.writes == [] and state.data == {}


# ---- the file and the commands ---------------------------------------------------------------

def test_read_pause_tells_the_forms_apart():
    assert o.read_pause(o.PAUSE_FILE, TZ) == (None, None)
    o.PAUSE_FILE.write_text("settle\n")
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("settle", None)
    o.PAUSE_FILE.write_text("")
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)
    o.PAUSE_FILE.write_text("now 2026-11-10T22:00\n")                   # no offset: local time
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("now", datetime(2026, 11, 10, 22, 0, tzinfo=TZ))


def test_unknown_text_holds_and_says_so(caplog):
    o.PAUSE_FILE.write_text("stop please\n")
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)
    assert "PAUSE file says 'stop please'" in caplog.text


def test_an_unreadable_file_holds_and_says_so(caplog):
    o.PAUSE_FILE.write_bytes(b"settle \xff\xfe\n")
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)
    assert o.read_pause_text() is not None          # there is a file: the run compares against it
    assert "PAUSE file is unreadable" in caplog.text


def test_a_live_run_with_an_unreadable_file_holds(monkeypatch):
    o.PAUSE_FILE.write_bytes(b"\xff\xfe")
    a = Unit("Unit A", target=19.0)
    assert live_run(monkeypatch, [a]) == 0 and a.writes == []


def test_a_now_with_an_unreadable_time_still_switches_control_off_at_the_default():
    o.PAUSE_FILE.write_text("now soon\n")
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("settle", None)


def test_control_pause_now():
    assert o.set_control("pause", "now", TZ, CFG) == 0
    kind, until = o.read_pause(o.PAUSE_FILE, TZ)
    assert kind == "now" and timedelta(hours=3.9) < until - datetime.now(TZ) <= timedelta(hours=4)
    assert o.set_control("pause", "off", TZ, CFG) == 0 and not o.PAUSE_FILE.exists()
    assert o.main(["--config", str(ROOT / "config.toml"), "--control", "normal", "on"]) == 2   # the off switch does it


def test_hold_while_going_there_sets_the_default_instead():
    o.set_control("pause", "now", TZ, CFG)
    assert o.set_control("pause", "hold", TZ, CFG) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("settle", None)
    assert o.set_control("pause", "hold", TZ, CFG) == 0                # the last write is still due ...
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("settle", None)          # ... and ends in a hold anyway


# ---- whole runs ------------------------------------------------------------------------------

# live_run loads config.toml (no outdoor groups); group cases use off_switch_run or apply_to_units with CFG.
def live_run(monkeypatch, units, dry_run=False):
    async def login(session):
        return units
    monkeypatch.setattr(o, "melcloud_devices", login)

    async def no_prices(cfg, f):
        return None
    monkeypatch.setattr(o, "get_prices_or_none", no_prices)
    monkeypatch.setattr(o, "setup_logging", lambda cfg: None)
    monkeypatch.setitem(CFG["resilience"], "state_file", str(o.APP_DIR / "state.json"))
    args = argparse.Namespace(config=str(ROOT / "config.toml"), list=False, plan=False, plan_json=False,
                              report=None, control=None, lock_wait=0.0, prices_file=None, now=None,
                              outdoor_temp=5.0, sun=0.0, mode="heat", season=None, home=None,
                              assume_home=False, holiday=False, away=False, away_until=None, dry_run=dry_run)
    return asyncio.run(o.run(args))


def saved():
    return o.UnitState(o.APP_DIR / CFG["unit_state_file"]).data


def go_now():
    o.PAUSE_FILE.write_text(f"now {(datetime.now(TZ) + timedelta(hours=2)).isoformat()}\n")


def test_go_now_then_the_default_in_the_seasons_mode_then_hands_off(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    assert live_run(monkeypatch, [a, b]) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ)[0] == "now" and a.operation_mode == "cool" and a.fan_speed == "5"
    a.room_temperature = b.room_temperature = 21.0
    assert live_run(monkeypatch, [a, b]) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None) and "to_return" not in saved()
    assert (a.operation_mode, a.target_temperature, a.fan_speed) == ("heat", 21.0, "auto")
    a.writes.clear(); b.writes.clear()
    assert live_run(monkeypatch, [a, b]) == 0
    assert a.writes == b.writes == []                                   # hands off from now on


def test_set_to_default_sets_the_seasons_mode_and_an_auto_fan_on_units_on_and_off(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a, off = Unit("a", "cool", 24.0, fan="4"), Unit("b", "cool", 24.0, power=False, fan="4")
    assert live_run(monkeypatch, [a, off]) == 0
    assert a.writes == [{"operation_mode": "heat", "target_temperature": 21.0, "fan_speed": "auto"}]
    assert off.writes == a.writes and not off.power                     # set, but left off
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_in_the_cool_season_set_to_default_is_the_cooling_default(monkeypatch):
    o.set_season("cool")
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("a", "cool", 21.0)
    live_run(monkeypatch, [a])
    assert a.target_temperature == CFG["cool"]["temp"] and a.operation_mode == "cool"


def test_a_unit_that_cant_be_read_keeps_the_last_write_pending(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    live_run(monkeypatch, [a, b])
    a.room_temperature, b.unreadable = 21.0, True
    assert live_run(monkeypatch, [a, b]) == 1                            # a is there: its last write, b's later
    assert o.read_pause(o.PAUSE_FILE, TZ)[0] == "settle" and (a.operation_mode, a.fan_speed) == ("heat", "auto")
    b.unreadable, b.room_temperature = False, 21.0
    assert live_run(monkeypatch, [a, b]) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None) and (b.operation_mode, b.fan_speed) == ("heat", "auto")


def test_a_failed_last_write_is_retried_and_nothing_is_driven_again(monkeypatch):
    go_now()
    a, b = Unit("a", room=21.0), Unit("b", room=21.0)               # there already
    real_set = b.set

    async def boom(props):
        raise OSError("down")
    b.set = boom
    assert live_run(monkeypatch, [a, b]) == 1                            # done at once, b's last write failed
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("settle", None)
    b.set = real_set
    a.room_temperature = 22.5                                           # whatever the rooms do now
    assert live_run(monkeypatch, [a, b]) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None) and a.operation_mode == "heat"


def test_no_unit_read_at_first_then_a_hot_house_is_still_cooled(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    a.unreadable = b.unreadable = True
    assert live_run(monkeypatch, [a, b]) == 1 and o.read_pause(o.PAUSE_FILE, TZ)[0] == "now"
    a.unreadable = b.unreadable = False
    assert live_run(monkeypatch, [a, b]) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ)[0] == "now" and a.operation_mode == b.operation_mode == "cool"


def test_control_back_on_while_going_there_returns_to_the_plan(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    live_run(monkeypatch, [a, b])                                       # cooling at full fan
    o.PAUSE_FILE.unlink()
    assert live_run(monkeypatch, [a, b]) == 0
    assert (a.operation_mode, a.target_temperature, a.fan_speed) == ("heat", 21.0, "auto")   # config.toml's flat plan
    assert "to_return" not in saved()


def test_control_back_on_with_a_unit_unread_returns_the_others_and_keeps_the_mark(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    live_run(monkeypatch, [a, b])
    o.PAUSE_FILE.unlink()
    b.unreadable = True
    live_run(monkeypatch, [a, b])
    assert a.operation_mode == "heat" and saved()["to_return"] == ["b"]   # a returned, once
    a.target_temperature = 24.0                                         # someone's change on a ...
    a.writes.clear()
    live_run(monkeypatch, [a, b])
    assert a.writes == []                                               # ... is held as usual, not returned again
    b.unreadable = False
    live_run(monkeypatch, [a, b])
    assert b.operation_mode == "heat" and "to_return" not in saved()


def test_a_drive_an_older_version_left_ends_with_the_plan(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["normal"] = {"id": "2026-11-10T22:00:00+02:00", "mode": "cool", "temp": 21.0}
    s.data["normal_end"] = True
    s.save()
    a = Unit("a", "cool", 21.0, room=24.0)
    live_run(monkeypatch, [a])
    assert a.operation_mode == "heat" and "normal" not in saved() and "to_return" not in saved()


def test_a_change_of_the_off_switch_during_the_run_is_not_overwritten(monkeypatch):
    go_now()
    a = Unit("a", room=21.0)
    real_set = a.set

    async def meanwhile(props):                                         # control switched on during the run
        o.PAUSE_FILE.unlink(missing_ok=True)
        await real_set(props)
    a.set = meanwhile
    pings = []

    async def ping(cfg):
        pings.append(1)
    monkeypatch.setattr(o, "send_heartbeat", ping)
    assert live_run(monkeypatch, [a]) == 0
    assert not o.PAUSE_FILE.exists() and pings == [1]                   # not dead: the next run follows the change


def test_a_dry_run_moves_no_phase(monkeypatch):
    go_now()
    a = Unit("a", room=21.0)
    assert live_run(monkeypatch, [a], dry_run=True) == 0
    assert o.read_pause(o.PAUSE_FILE, TZ)[0] == "now" and a.writes == [] and "to_return" not in saved()


def test_set_to_default_writes_each_unit_once_while_another_cant_be_read(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("a", target=17.0), Unit("b", target=17.0)
    b.unreadable = True
    assert live_run(monkeypatch, [a, b]) == 1
    assert a.writes == [{"target_temperature": 21.0}] and o.read_pause(o.PAUSE_FILE, TZ)[0] == "settle"
    a.target_temperature = 19.0                                         # someone's change on a meanwhile
    live_run(monkeypatch, [a, b])
    assert a.target_temperature == 19.0 and len(a.writes) == 1          # a is done: not written again
    b.unreadable = False
    assert live_run(monkeypatch, [a, b]) == 0
    assert b.target_temperature == 21.0 and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)
    assert "settled" not in saved()


def test_set_to_default_leaves_a_unit_on_a_manual_hold(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("a")["hold_until"] = (datetime.now(TZ) + timedelta(hours=1)).isoformat(timespec="seconds")
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("a", target=19.0)
    assert live_run(monkeypatch, [a]) == 0
    assert a.writes == [] and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_a_new_set_to_default_writes_every_unit_again(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("a", target=17.0), Unit("b", target=17.0)
    b.unreadable = True
    live_run(monkeypatch, [a, b])                                       # a done, b pending
    o.PAUSE_FILE.unlink()                                               # control on ...
    o.set_control("pause", "on", TZ, CFG)                               # ... and off again later
    b.unreadable = False
    o.set_base_temp("20", CFG)                                          # a new default in the cog meanwhile
    live_run(monkeypatch, [a, b])
    assert a.target_temperature == 20.0                                 # a new phase: a is not "done" from before


def test_only_allowed_modes_are_driven(monkeypatch, tmp_path):
    monkeypatch.setitem(CFG["control"], "allowed_modes", ["heat"])
    a = Unit("a", room=25.0)                                            # would be cooled
    drive([a], o.UnitState(tmp_path / "s.json"), season="heat")
    assert a.operation_mode == "heat"


def test_control_on_pressed_during_a_run_is_not_undone(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("a", target=17.0)
    real_update = a.update

    async def meanwhile():                                              # pressed while the run reads the units
        o.PAUSE_FILE.unlink(missing_ok=True)
        await real_update()
    a.update = meanwhile
    assert live_run(monkeypatch, [a]) == 0
    assert not o.PAUSE_FILE.exists() and a.writes == []


def test_a_drive_overrides_a_manual_hold_so_the_last_write_still_reaches_the_unit(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("a")["hold_until"] = (datetime.now(TZ) + timedelta(hours=1)).isoformat(timespec="seconds")
    s.save()
    go_now()
    a = Unit("a", room=25.0)
    live_run(monkeypatch, [a])                                          # cooled at full fan, hold or not
    a.room_temperature = 21.0
    live_run(monkeypatch, [a])
    assert (a.operation_mode, a.fan_speed) == ("heat", "auto") and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_the_drive_keeps_the_page_s_room_temperatures_current(monkeypatch):
    go_now()
    live_run(monkeypatch, [Unit("a", room=25.0)])
    rows = list(o.APP_DIR.glob("telemetry-*.csv"))
    assert rows and "25.0" in rows[0].read_text()


def test_the_drive_waits_while_the_circuit_breaker_is_open(monkeypatch):
    go_now()

    async def down(session):
        raise OSError("MELCloud down")
    monkeypatch.setattr(o, "melcloud_devices", down)
    monkeypatch.setattr(o, "setup_logging", lambda cfg: None)
    monkeypatch.setitem(CFG["resilience"], "state_file", str(o.APP_DIR / "state.json"))
    args = argparse.Namespace(config=str(ROOT / "config.toml"), list=False, plan=False, plan_json=False,
                              report=None, control=None, lock_wait=0.0, prices_file=None, now=None,
                              outdoor_temp=5.0, sun=0.0, mode="heat", season=None, home=None,
                              assume_home=False, holiday=False, away=False, away_until=None, dry_run=False)
    cfg = o.load_config(ROOT / "config.toml")
    for _ in range(cfg["resilience"]["breaker_failure_threshold"]):
        assert asyncio.run(o.run(args)) == 1
    assert o.make_breaker(cfg).open_until(datetime.now(TZ)) is not None


def test_set_to_default_leaves_a_unit_someone_changed_since_the_last_run(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("a")["last_target"] = 19.0                                   # what the last run wrote
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("a", target=23.0), Unit("b", target=17.0)               # a raised on the remote since
    assert live_run(monkeypatch, [a, b]) == 0
    assert a.writes == [] and b.target_temperature == 21.0 and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_a_driven_unit_changed_by_hand_still_gets_the_last_write(monkeypatch):
    go_now()
    a = Unit("a", room=25.0)
    live_run(monkeypatch, [a])                                          # cooling at full fan
    a.target_temperature = 23.0                                         # someone's change, still cooling
    o.PAUSE_FILE.write_text(f"now {(datetime.now(TZ) - timedelta(minutes=1)).isoformat()}\n")   # time's up
    assert live_run(monkeypatch, [a]) == 0
    assert (a.operation_mode, a.target_temperature, a.fan_speed) == ("heat", 21.0, "auto")


def off_switch_run(units, monkeypatch, pause="settle", until=None):
    async def login(session):
        return units
    monkeypatch.setattr(o, "melcloud_devices", login)
    args = argparse.Namespace(now=None, dry_run=False)
    return asyncio.run(o.off_switch(args, CFG, TZ, pause, until, o.read_pause_text(), o.make_breaker(CFG)))


def test_an_outdoor_unit_with_a_member_unread_keeps_its_mode(monkeypatch):
    until = datetime.now(TZ) + timedelta(hours=2)
    o.PAUSE_FILE.write_text(f"now {until.isoformat()}\n")
    a, b = Unit("Unit A", room=25.0), Unit("Unit B", room=25.0)         # one outdoor unit (tests/house.toml)
    off_switch_run([a, b], monkeypatch, "now", until)
    assert a.operation_mode == b.operation_mode == "cool"
    a.room_temperature, b.unreadable = 21.0, True
    o.PAUSE_FILE.write_text(f"now {(datetime.now(TZ) - timedelta(minutes=1)).isoformat()}\n")   # time's up
    assert off_switch_run([a, b], monkeypatch, "now", datetime.now(TZ) - timedelta(minutes=1)) == 1
    assert (a.operation_mode, a.target_temperature, a.fan_speed) == ("cool", CFG["cool"]["temp"], "auto")   # not heat beside cool: cooling's default
    assert o.read_pause(o.PAUSE_FILE, TZ)[0] == "settle"
    b.unreadable = False
    assert off_switch_run([a, b], monkeypatch) == 0                    # B read: the group goes to heat together
    assert (a.operation_mode, b.operation_mode, b.fan_speed) == ("heat", "heat", "auto")
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None) and "to_return" not in saved()


def test_a_second_go_now_still_returns_a_unit_the_first_drive_left(monkeypatch):
    go_now()
    a, b = Unit("a", room=19.0), Unit("b", room=19.0)
    live_run(monkeypatch, [a, b])                                       # both heating at full fan
    o.PAUSE_FILE.unlink()
    b.unreadable = True
    live_run(monkeypatch, [a, b])                                       # control on: a returned, b still marked
    go_now()                                                            # Go now again while b can't be read
    live_run(monkeypatch, [a, b])
    o.PAUSE_FILE.unlink()                                               # control on again
    live_run(monkeypatch, [a, b])
    b.unreadable = False
    live_run(monkeypatch, [a, b])
    assert b.fan_speed == "auto" and "to_return" not in saved()


def test_a_unit_already_set_does_not_hold_its_partner_back(monkeypatch):
    until = datetime.now(TZ) + timedelta(hours=2)
    o.PAUSE_FILE.write_text(f"now {until.isoformat()}\n")
    a, b = Unit("Unit A", room=25.0), Unit("Unit B", room=25.0)
    off_switch_run([a, b], monkeypatch, "now", until)                   # both cooling
    real_set = a.set

    async def boom(props):
        raise OSError("down")
    a.set = boom
    a.room_temperature = b.room_temperature = 21.0
    assert off_switch_run([a, b], monkeypatch, "now", until) == 1       # b set, a's write failed
    a.set, b.unreadable = real_set, True
    off_switch_run([a, b], monkeypatch)
    assert (a.operation_mode, b.operation_mode) == ("heat", "heat")     # b had its write: a needn't wait


def test_a_drive_overrides_a_hold_even_on_a_unit_it_needn_t_write(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("a")["hold_until"] = (datetime.now(TZ) + timedelta(hours=1)).isoformat(timespec="seconds")
    s.save()
    go_now()
    a = Unit("a", target=21.0, room=19.0, fan="5")                      # set so by hand already
    live_run(monkeypatch, [a])
    assert a.writes == []
    a.room_temperature = 21.0
    live_run(monkeypatch, [a])
    assert a.fan_speed == "auto" and o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None)


def test_after_a_hold_set_to_default_sets_units_people_changed_meanwhile(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("a", target=17.0)
    live_run(monkeypatch, [a])                                          # set to 21, then hands off
    live_run(monkeypatch, [a])                                          # a run while hands off
    a.target_temperature = 24.0                                         # people's days
    o.set_control("pause", "on", TZ, CFG)
    live_run(monkeypatch, [a])
    assert a.target_temperature == 21.0


def test_control_back_on_after_a_hold_resumes_the_plan_at_once(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("a", target=17.0)
    live_run(monkeypatch, [a])
    live_run(monkeypatch, [a])
    a.target_temperature = 24.0
    o.PAUSE_FILE.unlink()
    live_run(monkeypatch, [a])
    assert a.target_temperature == 21.0 and "hold_until" not in saved()["units"]["a"]   # no manual hold


def test_set_to_default_keeps_one_mode_on_an_outdoor_unit(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("Unit A")["last_target"] = 23.0
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("Unit A", "cool", 25.0, fan="3")                           # put to 25 by hand: left as it is
    b = Unit("Unit B", "cool", 23.0, fan="4")
    assert off_switch_run([a, b], monkeypatch) == 0
    assert a.writes == [] and (b.operation_mode, b.target_temperature, b.fan_speed) == ("cool", CFG["cool"]["temp"], "auto")


def test_control_back_on_waits_for_the_whole_outdoor_unit(monkeypatch):
    until = datetime.now(TZ) + timedelta(hours=2)
    o.PAUSE_FILE.write_text(f"now {until.isoformat()}\n")
    a, b = Unit("Unit A", room=25.0), Unit("Unit B", room=25.0)
    off_switch_run([a, b], monkeypatch, "now", until)                   # both cooling
    o.PAUSE_FILE.unlink()
    b.unreadable = True
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    asyncio.run(o.apply_to_units([a, b], NOW, None, CFG, False, unit_state=state, season="heat"))
    assert (a.operation_mode, a.fan_speed) == ("cool", "auto")          # not heat beside b's cool, fan down
    a.writes.clear()
    asyncio.run(o.apply_to_units([a, b], NOW, None, CFG, False, unit_state=state, season="heat"))
    assert a.writes == []                                               # kept, not written every run
    b.unreadable = False
    asyncio.run(o.apply_to_units([a, b], NOW, None, CFG, False, unit_state=state, season="heat"))
    assert a.operation_mode == b.operation_mode == "heat" and "to_return" not in state.data


def test_a_unit_left_in_the_other_mode_still_holds_its_partner_when_it_can_t_be_read(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("Unit A")["last_target"] = 23.0
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("Unit A", "cool", 25.0), Unit("Unit B", "cool", 23.0, fan="4")   # a changed by hand: left in cool
    real_set = b.set

    async def boom(props):
        raise OSError("down")
    b.set = boom
    assert off_switch_run([a, b], monkeypatch) == 1                     # a done, b's write failed
    b.set, a.unreadable = real_set, True
    off_switch_run([a, b], monkeypatch)
    assert b.operation_mode == "cool"                                   # a's cool is remembered


def test_the_drive_ends_for_the_units_it_can_read(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    live_run(monkeypatch, [a, b])
    a.room_temperature = b.room_temperature = 21.0
    b.unreadable = True                                                 # offline for hours
    live_run(monkeypatch, [a, b])
    assert (a.operation_mode, a.fan_speed) == ("heat", "auto")          # not at full fan until the time limit


def test_set_to_default_then_control_on_resumes_the_plan_at_once(monkeypatch):
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("a", target=17.0)
    live_run(monkeypatch, [a])                                          # set, hands off, no run since
    a.target_temperature = 24.0
    o.PAUSE_FILE.unlink()
    live_run(monkeypatch, [a])
    assert a.target_temperature == 21.0


def test_a_driven_unit_switched_off_meanwhile_gets_the_last_write_and_stays_off(monkeypatch):
    go_now()
    a, b = Unit("a", room=25.0), Unit("b", room=25.0)
    live_run(monkeypatch, [a, b])                                       # both cooling at full fan
    a.power = False                                                     # too loud: off at the remote
    a.room_temperature = b.room_temperature = 21.0
    live_run(monkeypatch, [a, b])
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None) and "to_return" not in saved()
    assert (a.power, a.operation_mode, a.fan_speed) == (False, "heat", "auto")


def test_a_drive_the_running_version_left_is_returned_by_control_on(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["normal"] = {"id": "x", "modes": {"a": "cool", "b": "cool"}, "temp": 21.0}   # as b449ccb writes it
    s.save()
    a, b = Unit("a", "cool", fan="5"), Unit("b", "cool", fan="5")
    live_run(monkeypatch, [a, b])
    assert all((u.operation_mode, u.fan_speed) == ("heat", "auto") for u in (a, b))
    assert "normal" not in saved() and "to_return" not in saved()


def test_go_now_takes_over_a_unit_away_switched_off(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("a")["off_by_us"] = True
    s.save()
    go_now()
    a = Unit("a", "cool", room=19.0, power=False)
    live_run(monkeypatch, [a])
    assert a.power and "off_by_us" not in saved()["units"]["a"]


def test_an_off_unit_beside_a_held_unit_in_the_other_mode_keeps_its_mode(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("Unit A")["last_target"] = 23.0
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a = Unit("Unit A", "cool", 25.0)                                    # changed by hand: left in cool
    b = Unit("Unit B", "cool", 23.0, power=False, fan="4")
    assert off_switch_run([a, b], monkeypatch) == 0                    # the test house: one outdoor unit
    assert (b.power, b.operation_mode, b.fan_speed) == (False, "cool", "auto")   # not set to heat beside cool
    assert o.read_pause(o.PAUSE_FILE, TZ) == ("hold", None) and saved()["to_return"] == ["Unit B"]


# ---- review findings 7.12.: sequences across runs ---------------------------------------------

def test_control_on_after_a_blocked_last_write_returns_the_group_together(monkeypatch):
    o.set_season("cool")
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.unit("Unit B")["last_target"] = 22.0
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("Unit A", "heat", 21.0), Unit("Unit B", "heat", 20.0)   # B turned down by hand: left in heat
    off_switch_run([a, b], monkeypatch)
    assert a.operation_mode == "heat" and saved()["to_return"] == ["Unit A"]   # not cool beside heat
    o.PAUSE_FILE.unlink()                                               # control on: the season moves both
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    asyncio.run(o.apply_to_units([a, b], NOW, None, CFG, False, unit_state=state, season="cool"))
    assert a.operation_mode == b.operation_mode == "cool" and "to_return" not in state.data


def test_a_hand_change_on_a_unit_waiting_for_its_partner_is_kept(monkeypatch):
    o.set_season("cool")
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    o.remember_seen(s, Unit("Unit B", "heat"), NOW)                     # B last seen heating
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("Unit A", "heat", 20.0, fan="3"), Unit("Unit B", "heat")
    b.unreadable = True
    off_switch_run([a, b], monkeypatch)                                 # A kept in heat, waits for B
    a.writes.clear()
    a.target_temperature = 25.0                                         # someone's change meanwhile
    off_switch_run([a, b], monkeypatch)
    assert a.writes == [] and a.target_temperature == 25.0


def test_a_unit_returning_but_held_back_keeps_a_hand_change_and_loses_the_full_fan(monkeypatch):
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["to_return"] = ["Unit B"]
    s.unit("Unit B")["last_target"] = 21.0
    s.save()
    cfg = {**CFG, "units": {**CFG["units"], "names": ["Unit B"]}}       # A isn't controlled, and cools
    a, b = Unit("Unit A", "cool", 23.0), Unit("Unit B", "cool", 25.0, fan="5")   # B set to 25 by hand
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    asyncio.run(o.apply_to_units([a, b], NOW, None, cfg, False, unit_state=state, season="heat"))
    assert (b.operation_mode, b.target_temperature, b.fan_speed) == ("cool", 25.0, "auto")
    assert state.data["to_return"] == ["Unit B"]


def test_a_group_member_melcloud_no_longer_lists_doesnt_hold_back_the_return(monkeypatch):
    cfg = {**CFG, "units": {**CFG["units"], "outdoor_groups": [["Unit A", "Unit B", "Gone"]]}}
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["to_return"] = ["Unit A"]
    s.save()
    a, b = Unit("Unit A", "cool"), Unit("Unit B", "heat")
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    asyncio.run(o.apply_to_units([a, b], NOW, None, cfg, False, unit_state=state, season="heat"))
    assert a.operation_mode == "heat" and "to_return" not in state.data


def test_go_now_then_maintenance_then_resume_while_hands_off_ends_the_full_fan(monkeypatch):
    go_now()
    a = Unit("a", room=25.0)
    live_run(monkeypatch, [a])                                          # cooling at full fan
    o.set_maintenance("on")
    live_run(monkeypatch, [a])                                          # off
    o.set_maintenance("off")
    o.set_control("pause", "hold", TZ, CFG)
    live_run(monkeypatch, [a])
    assert (a.power, a.fan_speed) == (True, "auto") and not o.MAINTENANCE_FILE.exists()
    o.PAUSE_FILE.unlink()                                               # control on: back to the season
    live_run(monkeypatch, [a])
    assert a.operation_mode == "heat" and "to_return" not in saved()


# ---- re-check findings 7.12. ------------------------------------------------------------------

def test_maintenance_resume_while_away_cools_leaves_a_returning_unit_off(monkeypatch):
    """Go now left Unit A heating at full fan in the cooling season (to_return); maintenance switches it
    off; away while cooling is set; the resume must not switch it on (apply_to_units' docstring: power_on
    switches on every unit that is off, except while that away is active)."""
    o.set_season("cool")
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["to_return"] = ["Unit A"]
    s.save()
    a = Unit("Unit A", "heat", 21.0, fan="5")

    async def login(session):
        return [a]
    monkeypatch.setattr(o, "melcloud_devices", login)
    o.MAINTENANCE_FILE.write_text("switch-off\n")
    assert asyncio.run(o.switch_off_for_maintenance(argparse.Namespace(now=None, dry_run=False), CFG, TZ)) == 0
    assert not a.power
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    asyncio.run(o.apply_to_units([a], NOW, None, CFG, False, 25.0, None, o.Away(until=None), state, "cool",
                                 power_on=True))
    assert not a.power, a.writes


def test_a_unit_left_marked_from_an_earlier_episode_keeps_a_hand_change_at_set_to_default(monkeypatch):
    """Claim 3: only units the drive wrote (and that haven't had the last write) skip the hand-change
    check. Unit B is marked from an earlier episode (held back at control on, then run by the plan,
    last_target 21); someone sets it to 25; Set to default must keep it, as for any other unit."""
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["to_return"] = ["Unit B"]
    s.unit("Unit B")["last_target"] = 21.0
    s.unit("Unit A")["last_target"] = 21.0
    s.save()
    o.set_control("pause", "on", TZ, CFG)
    a, b = Unit("Unit A", "heat", 21.0), Unit("Unit B", "heat", 25.0)
    off_switch_run([a, b], monkeypatch)
    assert b.target_temperature == 25.0, b.writes


def test_go_now_then_a_waiting_unit_keeps_a_hand_change(monkeypatch):
    """Claim 3 on the Go now path: the transition run writes 'written', the next settle run respects it."""
    o.set_season("cool")
    until = datetime.now(TZ) + timedelta(hours=2)
    o.PAUSE_FILE.write_text(f"now {until.isoformat()}\n")
    a, b = Unit("Unit A", room=18.0), Unit("Unit B", room=18.0)
    off_switch_run([a, b], monkeypatch, "now", until)
    assert a.operation_mode == "heat" and a.fan_speed == "5"
    b.unreadable = True
    past = datetime.now(TZ) - timedelta(minutes=1)
    o.PAUSE_FILE.write_text(f"now {past.isoformat()}\n")
    assert off_switch_run([a, b], monkeypatch, "now", past) == 1
    assert a.operation_mode == "heat" and a.fan_speed == "auto"        # kept beside B's last-seen heat
    a.writes.clear()
    a.target_temperature = 25.0 if a.target_temperature != 25.0 else 24.0
    want = a.target_temperature
    off_switch_run([a, b], monkeypatch)
    assert a.writes == [] and a.target_temperature == want


def test_held_back_return_then_the_blocker_moves_returns_in_one_run(monkeypatch):
    """Claim 2: held back, run by the plan in its mode, then returned once the partner moves."""
    s = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    s.data["to_return"] = ["Unit B"]
    s.save()
    cfg = {**CFG, "units": {**CFG["units"], "names": ["Unit B"]}}
    a, b = Unit("Unit A", "cool", 23.0), Unit("Unit B", "cool", 25.0, fan="5")
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    assert asyncio.run(o.apply_to_units([a, b], NOW, None, cfg, False, unit_state=state, season="heat")) == 0
    assert b.operation_mode == "cool" and b.fan_speed == "auto" and saved()["to_return"] == ["Unit B"]
    a.operation_mode = "heat"
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    assert asyncio.run(o.apply_to_units([a, b], NOW, None, cfg, False, unit_state=state, season="heat")) == 0
    assert b.operation_mode == "heat" and "to_return" not in saved()


def test_go_now_ends_at_once_when_a_unit_it_read_holds_every_group_back(monkeypatch):
    cfg_names = {**CFG, "units": {**CFG["units"], "names": ["Unit A"]}}   # B isn't controlled, and heats
    until = datetime.now(TZ) + timedelta(hours=2)
    a, b = Unit("Unit A", room=25.0), Unit("Unit B", "heat", room=25.0)
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    done = asyncio.run(o.drive_units([a], ["Unit A"], NOW, until, cfg_names, "heat", False, state, None, set(),
                                     {"Unit A": a, "Unit B": b}, {"Unit A", "Unit B"}))
    assert done == (True, 0) and a.writes == []                         # cool can't be had: Set to default's turn


def test_go_now_waits_while_a_member_never_read_holds_the_group_back(monkeypatch):
    cfg_names = {**CFG, "units": {**CFG["units"], "names": ["Unit A"]}}
    until = datetime.now(TZ) + timedelta(hours=2)
    a = Unit("Unit A", room=15.0)
    state = o.UnitState(o.APP_DIR / CFG["unit_state_file"])
    done = asyncio.run(o.drive_units([a], ["Unit A"], NOW, until, cfg_names, "heat", False, state, None, set(),
                                     {"Unit A": a}, {"Unit A", "Unit B"}))
    assert done == (False, 0)
    none = asyncio.run(o.drive_units([], ["Unit A"], NOW, until, cfg_names, "heat", False, state, None, set(),
                                     {}, {"Unit A", "Unit B"}))
    assert none == (False, 0)
