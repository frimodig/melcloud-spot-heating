"""Units on one outdoor unit never heat and cool at once (docs: using-it, outdoor groups). A unit that
can't be read counts as it was when last read; one never read blocks every mode change in its group.
Off, fan and dry never block; auto works only with auto."""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import ilp_optimizer as o

ROOT = Path(__file__).resolve().parent.parent
CFG = o.load_config(ROOT / "config.toml", ROOT / "tests" / "house.toml")   # Unit A and B share an outdoor unit
TZ = ZoneInfo("Europe/Helsinki")
NOW = datetime(2026, 11, 10, 20, 0, tzinfo=TZ)


class Unit:
    def __init__(self, name, mode="heat", power=True, target=21.0, room=21.0, fan="auto"):
        self.name, self.operation_mode, self.power = name, mode, power
        self.target_temperature, self.room_temperature, self.fan_speed = target, room, fan


def state_with(tmp_path, **seen):
    """A unit state where each keyword unit was last read in the given (power, mode)."""
    state = o.UnitState(tmp_path / "s.json")
    for key, (power, mode) in seen.items():
        o.remember_seen(state, Unit(key.replace("_", " "), mode=mode, power=power), NOW)
    return state


def blocked(state, read, wanted, cfg=CFG):
    return o.blocked_mode_changes(cfg, state, {u.name: u for u in read}, wanted)


def test_reading_a_unit_remembers_how_it_was(tmp_path):
    state = o.UnitState(tmp_path / "s.json")
    o.remember_seen(state, Unit("Unit A", mode="cool", power=False, target=24.0, room=25.5, fan="3"), NOW)
    assert state.unit("Unit A")["seen"] == {"power": False, "mode": "cool", "target": 24.0, "room": 25.5,
                                           "fan": "3", "at": NOW.isoformat()}


def test_both_members_switching_together_is_fine(tmp_path):
    a, b = Unit("Unit A", mode="cool"), Unit("Unit B", mode="cool")
    assert blocked(state_with(tmp_path), [a, b], {"Unit A": (True, "heat"), "Unit B": (True, "heat")}) == set()


def test_a_member_heating_blocks_the_other_from_cooling(tmp_path):
    a, b = Unit("Unit A", mode="heat"), Unit("Unit B", mode="heat", power=False)
    assert blocked(state_with(tmp_path), [a, b], {"Unit B": (True, "cool")}) == {"Unit B"}
    assert blocked(state_with(tmp_path), [a, b], {"Unit B": (True, "heat")}) == set()


@pytest.mark.parametrize("power, mode, ok", [
    (True, "cool", False),
    (True, "heat_cool", False),       # auto may cool
    (True, "heat", True),
    (True, "fan_only", True),
    (True, "dry", False),             # dry runs the cooling cycle
    (False, "cool", True),            # off: blocks nothing
])
def test_a_member_that_cant_be_read_counts_as_last_seen(tmp_path, power, mode, ok):
    state = state_with(tmp_path, Unit_A=(power, mode))
    b = Unit("Unit B", mode="cool")
    assert blocked(state, [b], {"Unit B": (True, "heat")}) == (set() if ok else {"Unit B"})


def test_auto_works_only_with_auto(tmp_path):
    state = state_with(tmp_path, Unit_A=(True, "heat_cool"))
    b = Unit("Unit B", mode="heat", power=False)
    assert blocked(state, [b], {"Unit B": (True, "heat_cool")}) == set()
    assert blocked(state_with(tmp_path, Unit_A=(True, "heat")), [b], {"Unit B": (True, "heat_cool")}) == {"Unit B"}


def test_a_member_never_read_blocks_every_mode_change(tmp_path):
    b = Unit("Unit B", mode="cool")
    assert blocked(state_with(tmp_path), [b], {"Unit B": (True, "heat")}) == {"Unit B"}
    assert blocked(None, [b], {"Unit B": (True, "heat")}) == {"Unit B"}


def test_a_mode_written_to_a_unit_that_stays_off_must_not_clash_either(tmp_path):
    b = Unit("Unit B", mode="cool", power=False)
    assert blocked(state_with(tmp_path, Unit_A=(True, "cool")), [b], {"Unit B": (False, "heat")}) == {"Unit B"}
    assert blocked(state_with(tmp_path), [b], {"Unit B": (False, "heat")}) == {"Unit B"}   # A never read
    assert blocked(state_with(tmp_path, Unit_A=(False, "cool")), [b], {"Unit B": (False, "heat")}) == set()


def test_a_member_melcloud_doesnt_list_blocks_nothing(tmp_path):
    b = Unit("Unit B", mode="cool")
    assert o.blocked_mode_changes(CFG, state_with(tmp_path), {"Unit B": b}, {"Unit B": (True, "heat")},
                                  present={"Unit B"}) == set()


def test_a_self_contained_unit_is_never_blocked(tmp_path):
    c = Unit("Unit C", mode="cool")
    assert blocked(state_with(tmp_path), [c], {"Unit C": (True, "heat")}) == set()


def test_one_conflict_blocks_every_change_in_the_group(tmp_path):
    cfg = {**CFG, "units": {**CFG["units"], "outdoor_groups": [["Unit A", "Unit B", "Unit C"]]}}
    state = state_with(tmp_path, Unit_B=(True, "cool"))
    a, c = Unit("Unit A", mode="cool"), Unit("Unit C", mode="cool")
    assert blocked(state, [a, c], {"Unit A": (True, "heat"), "Unit C": (True, "heat")}, cfg) == {"Unit A", "Unit C"}


# ---- the plan run ------------------------------------------------------------------------------

class Live(Unit):
    def __init__(self, *a, readable=True, **kw):
        super().__init__(*a, **kw)
        self.readable, self.writes, self.fan_speeds = readable, [], ["auto", "1", "2", "3", "4", "5"]

    async def update(self):
        if not self.readable:
            raise OSError("read failed")

    async def set(self, props):
        self.writes.append(dict(props))
        for key, attr in (("power", "power"), ("operation_mode", "operation_mode"),
                          ("target_temperature", "target_temperature"), ("fan_speed", "fan_speed")):
            setattr(self, attr, props.get(key, getattr(self, attr)))


def plan_run(units, state, season="heat", cfg=CFG):
    import asyncio
    return asyncio.run(o.apply_to_units(units, NOW, None, cfg, False, unit_state=state, season=season))


def test_the_season_switch_waits_for_a_member_last_seen_in_the_other_mode(tmp_path):
    state = state_with(tmp_path, Unit_A=(True, "cool"))
    a, b = Live("Unit A", mode="cool", readable=False), Live("Unit B", mode="cool")
    plan_run([a, b], state)
    assert b.operation_mode == "cool" and all("operation_mode" not in w for w in b.writes)
    a.readable = True
    plan_run([a, b], state)
    assert a.operation_mode == b.operation_mode == "heat"                # read: both switch together


def test_the_season_switch_waits_for_a_member_never_read(tmp_path):
    a, b = Live("Unit A", mode="cool", readable=False), Live("Unit B", mode="cool")
    plan_run([a, b], o.UnitState(tmp_path / "s.json"))
    assert b.operation_mode == "cool"


def test_an_uncontrolled_member_counts(tmp_path):
    cfg = {**CFG, "units": {**CFG["units"], "names": ["Unit B"]}}
    a, b = Live("Unit A", mode="cool"), Live("Unit B", mode="cool")
    plan_run([a, b], o.UnitState(tmp_path / "s.json"), cfg=cfg)
    assert a.writes == [] and b.operation_mode == "cool"


def test_a_run_remembers_each_unit_as_it_left_it(tmp_path):
    state = o.UnitState(tmp_path / "s.json")
    a, b = Live("Unit A", mode="cool"), Live("Unit B", mode="cool")
    plan_run([a, b], state)
    assert state.unit("Unit A")["seen"]["mode"] == "heat"                # after the switch, not before


def test_the_end_of_away_doesnt_switch_a_unit_on_beside_the_other_mode(tmp_path):
    cfg = {**CFG, "control": {**CFG["control"], "season_enforce": "on_change"}}
    state = o.UnitState(tmp_path / "s.json")
    state.unit("Unit A")["season"] = state.unit("Unit B")["season"] = "cool"
    state.unit("Unit B")["off_by_us"] = True                             # away while cooling switched it off
    a, b = Live("Unit A", mode="heat"), Live("Unit B", mode="cool", power=False)   # A put to heat meanwhile
    plan_run([a, b], state, season="cool", cfg=cfg)
    assert not b.power and state.unit("Unit B")["off_by_us"]             # tried again on the next run
