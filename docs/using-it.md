# Using it

Day to day the controller needs nothing. These controls are for days that differ from the schedule.
Each one writes a small file in the app directory that the next run reads, so the page, the command
line and a hand-written file all do the same thing.

| Control | Phone page | Command | File |
|---|---|---|---|
| Too cold / too hot for a few hours | Too cold, Too hot | `--control nudge warmer\|cooler\|longer\|reset` | `NUDGE` |
| Everyone out | Away (the switch) | `--control away on\|off\|<return time>` | `AWAY` |
| Someone home on a weekday | Home (the switch) | `--home today\|week\|<end time>\|off` | `HOME` |
| Holiday schedule | (use Home) | `--control holiday on\|off\|<end time>` | `HOLIDAY` |
| Heating or cooling | Season | `--season heat\|cool` | `SEASON` |
| Leave the units alone, at the base temperature or after getting the rooms there | Control | `--control pause on\|now\|hold\|off` | `PAUSE` |
| Every unit off (maintenance) | Settings (the cog), Maintenance mode | `--control maintenance on\|off` | `MAINTENANCE` |
| A warmer or cooler house for good | Settings (the cog), Base temperature | `--control base <C>\|default` | `BASE_TEMP` |

Commands run as `./run.sh <command>` in the app directory, so they also work over SSH from a phone.
Times are local and written like `2026-11-14T18:00`. A file holding anything the controller can't
read is ignored and the error logged, so a typo can't leave the house cold or stuck.

## The phone page

![The phone page with made-up prices and units](phone-page.png)

*Made-up data; `.venv/bin/python scripts/phone-screenshot.py` redraws it after a page change.*

The page shows the price now (large), with the price of heat (or of cooling) under the average, the spot price times a factor for the outdoor temperature, when [`[cop]`](configuration.md#the-price-of-heat-cop) (or [`[cool.cop]`](configuration.md#the-price-of-cooling-coolcop)) is on, with the reason for the current setting, each unit's room and
target temperature, the outdoor temperature with a weather symbol, and a chart of the day: the price
(grey), the target (a line in the frame's colour) with the pre-heat and saving stretches shaded, the
measured room temperature so far (dashed), a "now" line, and a strip with the outdoor temperature and the weather. Once tomorrow's prices are out
a Today/Tomorrow switch appears. A frame around the screen shows the state: red for
heating, blue for cooling, grey when the controller is switched off, amber in maintenance mode. On a
tablet or a desktop the chart sits beside the controls. The cog in the header opens the settings.

- **The chart is the real plan.** A button redraws it at once with the change. Quarters already past
  show what the controller really set (a quarter without a run is a gap), so a change never redraws
  the past.
- **Overrides.** While a person's setting is in force, a "Manual" chip shows on the price card and a
  card lists each setting: what it does, when normal running resumes, a rough cost or saving, and
  its buttons ("+1 h" and "Cancel now", or cancel). The cost is estimated from the plan's targets
  with and without the setting, at about 2 Wh per degree per unit per quarter
  (`[estimate] wh_per_degree_quarter`; take yours from the [savings report](operations.md#the-savings-estimate)),
  over the quarters whose price is known.
- **Cheapest 3 hours** (for the laundry and the like) looks only in the hours someone is usually home
  (`[web] home_hours_weekday` 17-24, `home_hours_weekend` 07-24; the length is `cheapest_hours`),
  and compares today with tomorrow once tomorrow's prices are out.
- **After a button** the page says how the run went, once it has run (5 seconds or more after the
  press): units updated, delayed because another run was writing (the change then applies at the
  next run), or failed.

The page is in English, or Finnish with `[web] language = "fi"` as the server default. The button in the header
switches it for you only, and the choice sticks to your login on every device. It only writes the control files
and starts a run. Setting it up, and why it must stay behind its proxy: [hosting](hosting.md),
section 3.

## Too cold, too hot

Each press is one step (`[nudge] step`, 1 C) for 3 hours from the last press (`hours`).

- **Too cold** during a saving quarter first lifts the cut back toward the plan, leaving the rest of
  the day alone. Once nothing is cut, a press raises the whole plan, above the normal 22 C if need be
  and up to 24 C. Lift and raise together stay within 2 C (`max`); the page says when a press can do
  no more. While away it lifts the away temperature toward the plan.
- **Too hot** takes back a raise, then a lift, then lowers the plan, down to 2 C under it.
- **+1 h** adds an hour; **Cancel now** returns to the plan straight away.
- While control is off, the page refuses both: nothing would apply them.

## Away, Normal, Home

On the page these are one three-position switch: **Away**, **Normal** (the default, the plan as it is) and
**Home**. It shows where you are, and a press moves you:

- **Away** opens the return time. Already away, it opens the return time again, set to the next quarter
  hour, so changing it takes one press. Away replaces Home.
- **Home** asks for how long (today, the week or an end time).
- **Normal** from Home ends Home at once.
- **Leaving Away**, with Normal or Home, is "I am on my way": the return time is set 30 minutes ahead
  and the house starts warming up now, so it is warm when you arrive. Home then applies once away has
  ended. A return time that is already sooner stays.

## Away

For when everyone is out: trips and days out. The house runs at the [nobody-home
floors](how-it-works.md#while-nobody-is-home).

With a return time the rooms [warm up](how-it-works.md#while-people-are-home) before it, sized by how
long the house has been empty (the file records when away started; a new return time keeps it): two
hours out need a quarter of heating, a whole day before a 22 C return about 1 h 45 min, within the
2 hours before the return (`[away] preheat_hours`). After the return time away is over, and the next
run removes the file.

**While cooling, away switches the units off** instead, and on again 2 hours before the return (or
when away is cancelled), with the cooling target in the same write. It only switches on units it
switched off itself: a unit you had switched off stays off, and one someone turns on during the
trip is left on. A failed switch-on is retried every run.

`--plan --away` or `--plan --away-until 2026-11-14T18:00` previews it.

## Someone is home

For sick days, working from home or school holidays: `--home today`, `--home week` (to the end of
Sunday) or `--home <end time>`. Until then:
- weekdays use the weekend schedule;
- price cuts are capped at 0.5 C (no extreme cuts);
- in the daytime (07:00-22:00) heating stays at 20 C or above and cooling at 24.5 C or below,
  whatever the price, sun or unit offset says (`[home]`);
- boosts and pre-heats still apply, and away wins if both are set.

`--plan --assume-home` previews it.

**Holiday** (`--control holiday`, or `touch HOLIDAY`) only switches every day to the weekend
schedule, without the other changes; the page has no button for it, since Home covers a holiday at
home. Cooling has one flat setpoint, so Holiday changes nothing there; Home still keeps cooling at
24.5 C or below in the daytime.

## Season: heating or cooling

You choose, the controller applies it: `--season cool` switches every unit to cooling at the next
run, with the cooling target in the same write, and `--season heat` switches back. Without a
`SEASON` file it heats, so a lost or mistyped file never leaves the house cooling.

It can be changed any time, in either direction (the page asks for confirmation). How firmly the
season is kept is `[control] season_enforce`:

| Value | A unit someone switches off | A unit put in dry, fan-only or auto |
|---|---|---|
| `"always"` (default) | is switched back on at the next run | goes back to the season's mode at the next run |
| `"running"` | stays off | goes back to the season's mode at the next run |
| `"on_change"` | stays off until the season next changes | stays until the season next changes |

With `"on_change"` each unit is switched once when the season changes, heat to cool or back; setting
the season it already has changes nothing, and a unit that couldn't be reached then is switched when
it can be. Units away switched off for a cooling trip are always left to away. If a switch fails,
the next run retries it; until then the unit is controlled in the mode it is in (a multi-split's
group is left alone).

## Control off

The page's Control button asks how to leave the units. Both choices go to the season's default:
in the heating season the [base temperature](#base-temperature) (the one set in the cog; 21 C in
the examples below), in the cooling season `[cool] temp` (23 C). The buttons show it.

- **Set to default (21 C)** (`--control pause on`): every unit gets 21 C in the season's mode with an
  auto fan, then the controller leaves them alone. A unit that is off gets the setting too and stays
  off, so it starts that way when someone switches it on. Left as they are: a unit someone changed
  by hand since the controller last wrote to it, one on a manual hold (`manual_hold_minutes`), and
  one in a mode outside `[control] allowed_modes`. A unit the drive below put in its mode gets the
  write anyway. Hands off forgets what the controller wrote, so after Control off every running
  unit gets it.
- **Go to 21 C now** (`--control pause now`) is for a house gone too hot or too cold. Every unit goes
  to 21 C at once, whatever the season and the plan say, switched on and with the fans at full
  speed (`[normal] fan_full`). Units on one outdoor unit share one mode, from their rooms' average:
  heat below 21 C, cool otherwise (only modes in `[control] allowed_modes`); a self-contained unit
  goes by its own room. The target stays within that mode's limits. The mode stays until
  the end, so a room that overshoots is not turned back. When every room it can read has reached
  21 C, or after 4 hours (`[normal] timeout_hours`), it does what Set to default does; the units it
  switched on stay on. A unit it left in another mode (one on an outdoor unit that keeps its mode,
  below) returns to the season's mode when control is back on. The button reads "going to 21 °C"
  until then.
- `--control pause hold`, or an empty PAUSE file, leaves the units alone without any write. While
  going to 21 C, `--control pause hold` acts as Set to default, and while that last write is still
  due it changes nothing, so no unit is left in the other mode at full fan.
- The Control button again, `--control pause off` or `rm PAUSE`, resumes: the plan at once, with no
  manual hold for changes people made while it was off. Pressed while going to 21 C, the units
  return to the season's mode, the plan and auto fans.

The PAUSE file holds the phase: `now <until>` while going there, `settle …` while the last write is
due, empty when hands off. Any other text, or a file that can't be read, also means hands off,
with an error in the log. Each unit gets the last write once; a unit that can't be read gets it on
a later run, and the phase ends when every unit has had it. A unit that stays unreadable keeps the
phase open (every run then fails, which the heartbeat reports); `--control pause off`, or taking it
out of `[units] names`, ends it. Likewise when control comes back on: each unit returns to the plan
once, including one an earlier Go now left behind.

Units on one outdoor unit never heat and cool at once ([outdoor groups](configuration.md#units)).
When a mode change would clash with another unit on the same outdoor unit, the unit keeps its mode
and gets the default for that mode (the plan's target, when control comes back on) with an auto fan.
If the unit in the way is itself still due, because it couldn't be read or its write failed, both
get the last write together once it can be; if a person put it there, the last write is done and the
kept unit returns to the season's mode when control is back on. While the [circuit
breaker](operations.md#when-something-fails) is open, the off switch waits like every other run.

While paused nothing is written, a person's change on a unit stays, and the heartbeat still pings. To
remove the controller entirely, delete its cron line.

## Base temperature

The schedule's warmest setting, 22 C in a schedule that peaks at 22 C. Changing it moves the whole
schedule by the same amount: at 21 C a schedule of 19 / 22 / 21 C becomes 18 / 21 / 20 C, and the
price rules shift around that as before.

![The settings, with the base temperature a degree below the default](phone-settings.png)

*`.venv/bin/python scripts/phone-screenshot.py --settings` redraws it.*

- **On the page:** the cog, then − and + in steps of `[limits] step` (0.5 C) and Save; "Back to
  default" returns to the configured schedule. The choice stays until changed, for everyone.
- **On the command line:** `--control base 21`, or `--control base default`.
- **Bounds:** `[limits] min_temp` to `max_temp` (16-22 C by default). Every target is held to those
  limits anyway, so to allow a warmer base, raise `max_temp` in `config.local.toml` first.
- **What stays:** the floors and fixed temperatures (`[limits]`, the nobody-home and Away floors,
  the sleeping cap) and the `--report` baseline.
- **The off switch** sets the units to the base temperature ([control off](#control-off)).

The file holds the temperature, e.g. `21.0`. A number outside the limits, off the step, or
unreadable is ignored and logged, and the schedule runs as configured.

## Maintenance mode

For servicing the units, cleaning the filters and the like: every unit off until you say so.

![The phone page in maintenance mode, with made-up data](phone-maintenance.png)

*`.venv/bin/python scripts/phone-screenshot.py --maintenance` redraws it.*

- **On:** the cog in the page's header, then Maintenance mode (it asks for a confirmation), or
  `--control maintenance on`. The next run powers off every unit that is on and from then on leaves
  them alone; a failed switch-off is retried at the next run. It replaces the off switch (`PAUSE`),
  so resuming means normal control.
- **While on:** a veil covers the page, with one button: Resume normal operation. Nothing is written
  to the units, a unit someone switches on by hand stays on, and the heartbeat still pings.
- **Resume:** that button, or `--control maintenance off`. The next run switches every unit that is
  off back on, in the season's mode at the planned target, whatever `[control] season_enforce` says
  (except while away is cooling, which keeps the units off anyway); then maintenance is over. A
  failed switch-on is retried at the next run. If control is off (Control) when you resume, the
  units come back on the way it says: Set to default puts them on at the default, hands off switches
  the ones the maintenance switched off back on as they were (a unit that was off before stays off),
  and Go now drives them. A unit that would clash with another on its outdoor
  unit stays off, and the log says so.

The file says where it is: `switch-off`, `off` or `resume`. Anything else counts as `off`, so a typo
leaves the units as they are.

## How a change reaches the units

A button writes its file at once and starts a run 5 seconds after the last press (at most 15 seconds
after the first), so presses in a row, or a press and its undo, reach the units as one write. Presses
during a run add one more run after it.
A command (`--control`) only writes the file, and the next cron run applies it. A run takes an
exclusive lock, so two runs never write to the units at once: cron skips its run while another is
going, and a run started from the page waits up to 3 minutes (`--lock-wait 180`). A run that waited but wrote nothing (the lock
stayed taken, the controller is paused or in maintenance, or the circuit breaker is open after repeated failures) exits with code 75, which is how the
page knows the change will apply at the next run.
