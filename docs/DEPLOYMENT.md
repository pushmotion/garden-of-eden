# Deployment notes — PushMotion Gardyn tower

Context for anyone (human or agent) picking up this fork. It covers what differs
from upstream, how the water sensor was calibrated, how to verify the unit
safely, and what is still open.

Host-specific access details (addresses, accounts, the firewall rule that lets
the Pi reach its broker across two networks) are deliberately **not** in this
file — this fork is public. They live in the operator's private notes.

## What this deployment is

A Gardyn 1.0 tower driven by a Raspberry Pi Zero W (`armv6l`), reporting to a
Home Assistant instance via HA's Mosquitto add-on. HA is on a *different*
network segment from the Pi, so MQTT crosses a routed boundary — if the device
silently drops out of HA, suspect that route before suspecting the Pi.

Hardware matches the stock Gardyn 1.0 layout: AM2320 temp/humidity, PCT2075 PCB
temp (`0x48`), INA219 pump power monitor (`0x40`), an ultrasonic water sensor
(echo GPIO19 / trigger GPIO26), grow light on GPIO18, pump on GPIO24, physical
button on GPIO13, and two USB cameras (even-numbered `/dev/video*` nodes; the
odd ones are metadata).

## Why this fork exists

Upstream `iot-root/garden-of-eden` at 2.0.0 ships three defects that make the
pump effectively unusable from Home Assistant:

1. `pump/speed/set` never publishes `pump/state`, so HA shows the pump OFF while
   it runs — and once HA believes it is off, the brightness slider stops
   responding until the service restarts.
2. `pump/command` ON runs a water-low guard that returns early without
   publishing state, so the power button looks completely inert.
3. `pump/speed/set` has **no** water guard, so the speed slider bypasses the
   dry-run protection the power button enforces. Because (1) and (2) make the
   button appear broken, the slider is exactly what a user reaches for.

The fix is on `feat/gardyn-tower-local`, this fork's build branch (see
[Branch model](#branch-model)). The same work is proposed upstream as
`iot-root/garden-of-eden#95`; if that merges, this branch can rebase onto it
with no divergence.

**The Pi must not track `iot-root` `main` directly** — doing so silently
reintroduces all three defects.

## Branch model

Two branches, with deliberately different jobs. Getting these confused is the
single easiest way to break a running tower.

| Branch | Role |
|---|---|
| `feat/gardyn-tower-local` | **The build.** Everything the towers actually run. The Pi deploys from here and nothing else. |
| `main` | **A mirror of upstream `iot-root/main`.** Never carries fork work, so it always answers "what does upstream have?" |

Remotes follow the standard convention: `origin` is this fork, `upstream` is
`iot-root`. They were once reversed, which made a reflexive `git push` aim at
upstream.

Keeping `main` a pure mirror is what makes comparison possible. Fork work is
never merged into it — that is why the tower branch is a long-lived branch rather
than something that lands on `main`.

```bash
# Refresh the mirror. --ff-only guarantees main can never diverge; if this
# refuses to fast-forward, something has been committed to main by mistake.
git fetch upstream
git checkout main && git merge --ff-only upstream/main && git push origin main

# What is ours that upstream does not have:
git log --oneline main..feat/gardyn-tower-local

# What upstream has that the build does not:
git log --oneline feat/gardyn-tower-local..main

# Take upstream's changes into the build (review the diff above first):
git checkout feat/gardyn-tower-local && git merge main
```

Upstream merging one of this fork's PRs will bring the same content back under
different commit hashes, so expect the occasional trivial conflict where content
matches but history does not. Resolve in favour of the build branch and move on.

## Water sensor: what the numbers mean

The ultrasonic sensor measures the **airgap** from the sensor face down to the
water surface. That number *grows as the tank drains*, which is why the stock
"Water Level" entity reads backwards. Depth is its complement:

```
depth = WATER_EMPTY_CM - airgap
```

`WATER_EMPTY_CM` is the airgap with the reservoir empty (sensor face to tank
floor); `WATER_FULL_CM` is the airgap at the fill line. Both live in `.env` and
are **unit-specific** — the shipped defaults will not match a given tower's
sensor mounting.

Calibrated values for this unit:

| Variable | Value | Meaning |
|---|---|---|
| `WATER_EMPTY_CM` | 23.05 | sensor face to tank floor (per unit: towers 2 and 3 read 23.08 and 23.17) |
| `WATER_FULL_CM` | 4.51 | airgap at the fill line (`empty − 18.54`) |
| `WATER_LOW_CM` | 9.08 | **alert** ≈ 13.97 cm depth ≈ 5.5" ≈ 75% remaining |
| `PUMP_CUTOFF_CM` | 12.89 | **interlock** ≈ 10.16 cm depth ≈ **4.0"** ≈ 55% remaining |
| `CLEANING_CUTOFF_CM` | 17.97 | cleaning-run cutoff ≈ 5.08 cm depth ≈ 2.0" |
| `TANK_CAPACITY_GALLONS` | 6.0 | measured 2026-09-21 (5.8 for the 2nd-generation tank on tower 2), see [RESERVOIR-STANDARD.md](RESERVOIR-STANDARD.md) |

Usable depth is therefore 18.54 cm (7.3"). These are the values applied to all
three towers on 2026-09-21; the paragraphs below round them to 12.9 and 9.1.

### Where the 4-inch cutoff comes from

`PUMP_CUTOFF_CM=12.9` is **4 inches of water above the tank floor**, and that
number is about the pump, not the percentage it happens to correspond to:

- Gardyn units vary in intake design — some pumps draw from the bottom, others
  from the side. 4" clears both.
- It carries roughly 1.5" of margin for the tower sitting tilted, which is the
  realistic failure case: a level reading says there is water, and the intake is
  on the high side of a sloped surface with none over it.

Two consequences worth knowing before changing it:

**Only ~44% of the tank is usable.** Total usable depth is 18.24 cm (7.18"), so
a 4" floor leaves 3.18" of working range. That is a property of a shallow
reservoir and a pump that needs head, not something to tune away — expect to
refill at what looks like a half-full tank.

**The alert had to move with it.** 4" is 55.6% remaining, and the previous alert
sat at 55.1% — the cutoff would have tripped essentially before you were ever
warned. `WATER_LOW_CM=9.1` (5.5", 76%) puts the warning 1.5" of water ahead of
the stop, mirroring the tilt margin. If you raise the cutoff, raise the alert
too. An inverted pair (a cutoff that would trip before the alert) resolves to
the *earlier* of the two, so the pump stops before you are warned; and a
threshold at or past the tank floor is pulled back to
`WATER_EMPTY_CM − CLEANING_MIN_DEPTH_CM` instead of switching the interlock off.
That last rule exists because a 25 cm alert persisted from Home Assistant once
became the effective cutoff on this tower -- past the 23.05 cm floor, so no
reading could ever exceed it -- and the interlock was silently gone. The HA
threshold control and the persisted value are now both bounded by the floor.

### Why two thresholds

They answer different questions, and one number could not serve both. The alert
wants to be early enough to be a useful "top me up"; the interlock wants to be
late enough that it does not withhold water from a tank that still has plenty.
While `WATER_LOW_CM` was doing both jobs at 20.0 (17% remaining) the alert was
almost useless — by the time it fired there was very little left.

Between 55% and 30% the tower now warns and keeps watering. Below 30% it stops.

`PUMP_CUTOFF_CM` unset falls back to `WATER_LOW_CM`, which is exactly the old
single-threshold behaviour, so this is safe to leave unconfigured.

**Both are airgaps, so both are meaningless without the geometry above.**
Upstream's shipped `WATER_LOW_CM=11` is 60% on *its* nominal 5/20 tank — but 66%
on this one, which is why copying a threshold between towers does not work.
Under the old single-threshold scheme that was merely a noisy alert; now that
the value also gates the pump, an imported number would refuse to water a
two-thirds-full tank.

### How to recalibrate

Take **both** measurements at the same moment — the tank level changes, and a
mismatched pair silently corrupts the constant:

1. Read the current airgap *via the service* (see below).
2. Dip a ruler to the tank floor and read the actual water depth.
3. `WATER_EMPTY_CM = airgap + depth`.
4. To set `WATER_FULL_CM`, fill to the line and read the airgap again.

The current values were validated against two independent observations: at a
14.16 cm airgap a ruler read 3.5" and the model predicted 49% ("about half");
after filling, it predicted 100% ("nearly full"). Both matched.

### One calibration, every surface

`config.py` holds the calibration; **nothing else may keep a copy of it.** Every
derived figure — depth, percent, gallons — comes from `tank_readings()` in
`app/lib/water.py`, and both surfaces read that same result:

| surface | how it gets the numbers |
|---|---|
| Home Assistant | `mqtt.py` publishes `water/depth`, `water/percent`, `water/gallons` |
| Web UI | `GET /distance` returns `depth`, `percent`, `gallons` alongside the airgap |
| Either, for labels | `GET /system` returns `water_full_cm`, `water_empty_cm`, `tank_capacity_gallons`, `water_low_cm`, `pump_cutoff_cm` |

This is not tidiness. The web page used to derive its fill bar in JavaScript from
a hardcoded 5→20 cm tank, which is exactly `config.py`'s default — so it agreed
with Home Assistant on an uncalibrated tower and silently diverged on a
calibrated one. On this unit (4.81→23.05) the bar read **47%** where HA read
**56%** at the cutoff, and showed a flat **0%** with roughly 0.8 gal left.
`tests/test_tank_parity.py` pins the real thresholds against the measured
geometry and fails if any client starts deriving its own again.

The pump cap travels the same way: `MAX_PUMP_RUN_SECONDS` is read by the pump
routes, the schedule compiler, `bin/water.sh`, the HA duration control and the
web UI's inputs. Raising it in `.env` now raises all of them.

### Inches or centimetres

The tower **measures, stores, publishes and calibrates in metric, always.** Every
threshold in `.env` is centimetres, every MQTT payload is centimetres, every
constant in `config.py` is centimetres. That is not negotiable: a unit preference
that could move a threshold would be a safety bug, and `tests/test_display_units.py`
asserts that switching it moves none of them.

Units are a *display* choice, made in three independent places:

| surface | how to change it | scope |
|---|---|---|
| Web UI | Settings → Units → Metric / Imperial | that browser, remembered |
| Web UI default | `DISPLAY_UNITS=imperial` in `.env` | any browser that has not chosen |
| Home Assistant | HA's own unit system, or per-entity override | that HA instance |

This mirrors temperature exactly, which has worked this way all along: the tower
publishes Celsius and this HA instance displays Fahrenheit because HA converts.
Every distance entity is `device_class: distance`, so HA can show inches the same
way — the tower never sends them.

`DISPLAY_UNITS` accepts `imperial`, `us` or `customary`; anything else, including
a typo, falls back to metric rather than guessing. Imperial covers all three
kinds of reading — °F, inches and gallons — while metric shows °C, cm and litres.

Note the asymmetry in the tank: capacity is configured as
`TANK_CAPACITY_GALLONS` because that is how the manufacturer specifies it, so
metric mode converts gallons *to* litres for display while imperial passes them
through untouched.

### Two traps

**Do not run `app/sensors/distance/distance.py` standalone while `mqtt.service`
is running.** Two processes triggering one ultrasonic sensor cross-talk, and the
readings are wrong — this produced a bogus 14.16 cm reading that nearly became a
calibration constant. Read through the service instead:

```bash
mosquitto_pub -h "$MQTT_BROKER" -u "$MQTT_USERNAME" -P "$MQTT_PASSWORD" \
  -t gardyn_01/water/level/get -m 1
mosquitto_sub -h "$MQTT_BROKER" -u "$MQTT_USERNAME" -P "$MQTT_PASSWORD" \
  -t 'gardyn_01/water/#' -v
```

**Mind the sensor's minimum range** (~2 cm for HC-SR04-class parts). At the fill
line the airgap is only ~4.8 cm, so filling much higher degrades accuracy rather
than improving it. That is effectively the ceiling for this mounting.

## Testing

Run the suite in **WSL or any non-Pi Linux** — never on the Pi. `tests/_hwstub.py`
injects fake GPIO modules *only when the real libraries are absent*, so on the Pi
the tests import real `gpiozero` and seize live hardware.

```bash
python3 -m venv ~/gedev && ~/gedev/bin/pip install -r requirements-dev.txt
~/gedev/bin/python -m unittest discover -t . -s tests -p 'test_*.py'
~/gedev/bin/ruff check . && ~/gedev/bin/black --check .
```

CI gates on all three. Expect **at least 400 tests** on this branch; a branch
cut from upstream `main` carries far fewer. The difference is this fork's own
coverage, so a materially lower count is a hint that something did not merge,
not that tests vanished.

Deliberately a floor, not an exact figure. The number moves with almost every
PR, it was written down in four places, and correcting it by hand is how
DEPLOYMENT.md ended up claiming 177 while the README said 185. If you do want
the live count, take it from the runner rather than from `grep -c 'def test_'`
— that undercounts, because `tests/test_api.py` loads 17 tests from 16
definitions.

Do not put the venv in `/tmp`: WSL clears it between sessions.

**The route modules construct their GPIO drivers at import**, and `mqtt.py`
builds its own distance sensor the same way. (The blueprint imports themselves
now live inside `create_app()`, so `import app.lib.grow` no longer builds them,
but the test suite imports the routes and `mqtt.py` directly.) That is why the
suite must not run on the Pi — it is not a theoretical hazard, it seizes the
live pins on a tower with plants in it.

## Updating the Pi

`.env` is gitignored and survives branch switches. The systemd unit at
`/etc/systemd/system/mqtt.service` is a **copy**, not a symlink into the repo, so
switching branches does not change the running service definition — but it also
means edits to `services/etc/systemd/system/mqtt.service` in the repo have no
effect until copied into place.

```bash
cd ~/garden-of-eden
tar czf ~/gardyn-backup-$(date +%Y%m%d-%H%M%S).tar.gz --exclude=venv --exclude=.git .
git fetch origin && git reset --hard origin/feat/gardyn-tower-local
venv/bin/pip install -r requirements.txt
sudo systemctl restart mqtt.service garden-api.service
```

Two services run, not one: `mqtt.service` (Home Assistant) and
`garden-api.service` (REST API + built-in web UI on `:5000`, served by waitress).
Restart both — a stale API process keeps serving the previous UI.

Then confirm: `systemctl is-active mqtt.service garden-api.service`, and check the
journal for `Connected with result code Success` plus the absence of tracebacks.

**Towers 2 and 3 pull `origin/feat/gardyn-tower-local` on their own every night**
(`garden-autoupdate.timer`, about 03:30–03:50, fast-forward only, and only to a
commit whose CI run is green — `bin/check-update.py`). Tower 1 has no timer and
is deployed by hand as above. A push to the build branch is therefore a deploy
to two live towers the following night.

Restarting is now safe for the actuators. It was not before: constructing a
driver used to write 0 to its pin, so every API restart switched the lights and
pump off mid-photoperiod, silently overriding cron. The MQTT service's shutdown
handler then still `close()`d the light, which writes 0 as well; it now leaves
the duty cycle to pigpiod, and its startup recovery (restore, schedule replay,
pump cap) runs before the broker connection rather than inside `on_connect`, so
a restart with Home Assistant's network down no longer leaves the tower dark
until the next cron edge. Verify with
`pigs gdc 18` (light) and `pigs gdc 24` (pump) — those read the true duty cycle
straight from pigpiod, in units of 1/10000, so `6500` is 65%. They are the only
trustworthy source when the dashboard and HA disagree.

## Verifying the unit

All of these are passive and safe:

```bash
mosquitto_pub ... -t gardyn_01/refresh/all -m PRESS   # force-poll everything
sudo i2cdetect -y 1                                # expect 0x40, 0x48, 0x5c
journalctl -u mqtt.service --no-pager -n 50
```

The **Refresh All** button re-reads every sensor and both cameras on demand and
*reports* the light and pump duty cycle without changing either. `Refresh Status`
reads `OK` or `PARTIAL: <what failed>`; `Last Refresh` carries the timestamp.

**`bin/api-test.sh` spins the pump motor** (`control_pump 30`). Do not run it
unless the pump is submerged.

## Home Assistant dashboard

**[`docs/homeassistant/pm-example.yaml`](homeassistant/pm-example.yaml) is the
dashboard these towers use.** It is a Sections layout (HA 2024.3+) grouped by
function — status first, then lighting, pump, one-time runs, environment,
cameras, diagnostics, and it is the only example covering all 51 discovered
entities. `lovelace-example.yaml` alongside it is the older plain card list and
a **subset** — 25 entities, with one-time pump runs, the derived water readings
(depth/gallons), the refresh controls and the diagnostic log all absent. Keep it
as a minimal starting point, not as an equivalent layout.

`automations/lights.yml` and `automations/pump.yml` are an **alternative** to
the built-in scheduler, not an addition to it. Cron already drives the light and
pump from the saved schedule; importing these puts HA on the same actuators with
no coordination between them. Use one or the other, never both.

Apply it via Settings → Dashboards → ⋮ → Edit → **Raw configuration editor**.
That editor *replaces* the whole dashboard, so if the target dashboard already
holds cards for anything else, paste the `views:` entry into your existing config
instead of overwriting the file wholesale.

### Suggested initial entity IDs

Every discovery payload sets `default_entity_id` to its domain plus `unique_id`,
suggesting `<domain>.<MQTT_IDENTIFIER>_<suffix>` — `sensor.gardyn_01_water_depth`.
Existing registry IDs and explicit entity-ID renames take precedence.

Left to itself, HA derives the id from the *display name* under rules that vary
by release and by whether the device name collides with another device. This
tower demonstrated the failure: it ended up with both `sensor.gardyn_temperature`
and `sensor.gardyn_1_gardyn_water_depth`, depending on when each entity was first
seen. Supplying an initial ID avoids depending on display-name generation.
Dashboard references must still match the actual registry IDs.

The suffix is the `unique_id`, which is not always the display-name slug —
"Water Remaining" is `sensor.<id>_water_percent`, "PCB Temperature" is
`sensor.<id>_pcb_temp`, "Add Plant Food" is `binary_sensor.<id>_food`. Generate
the definitive list on a development machine only (never on a Pi) with:

```bash
python - <<'PY'
import json, tests, mqtt          # tests/ loads the hardware stubs
class C:
    def __init__(self): self.pub = []
    def publish(self, topic, payload=None, **kw): self.pub.append((topic, payload))
c = C(); mqtt.send_discovery_messages(c)
for t, p in sorted(c.pub):
    d = json.loads(p); print(f'{d["default_entity_id"]:55} {d["name"]}')
PY
```

### Migrating a tower that HA already discovered

`default_entity_id` only applies when an entity is **first created**. HA matches on
`unique_id`, which is unchanged, so an already-registered entity keeps its old
ID. Review `bin/ha-align-entity-ids.py` in its default dry-run mode to identify
mismatches. Prefer adapting dashboard references or deliberately renaming registry
entries over deleting devices. Review affected automation and dashboard references
before applying renames, and back up HA first.

### Running more than one tower

**Set one line per tower:**

```ini
MQTT_IDENTIFIER=gardyn_02
```

That is the whole configuration. `MQTT_BASETOPIC` defaults to `MQTT_IDENTIFIER`,
so the identifier namespaces the state/command topics, the HA device name, and
every entity id together.

This used to require setting both, and getting it wrong was silent and bad:
`mqtt.py` subscribes to `BASE_TOPIC + "/#"` and every state/command topic hangs
off `BASE_TOPIC`, so two units left on a shared base topic receive each other's
commands — one tower's light switch drives both. Since `.env-dist` also
hardcoded `MQTT_BASETOPIC=gardyn`, following the documented setup produced
exactly that collision. Both are fixed; override `MQTT_BASETOPIC` only to keep
an existing single-tower deployment on its old topics.

The discovery *topic* keeps its `gardyn` node_id segment
(`homeassistant/sensor/gardyn/<object_id>/config`) on purpose. HA identifies
entities by their component and `unique_id`, already per-tower, so the segment
is only a grouping label — and moving it would strand the old retained configs
at their old topics, leaving HA showing every entity twice.

The dashboard then ports by find/replacing `gardyn_01` with `gardyn_02`. Lovelace
is static YAML and does not auto-populate for a new device — one view per tower
is the straightforward approach. For dashboards that genuinely adapt on their
own, the HACS cards `auto-entities` (match `sensor.gardyn_*` and let cards fill
themselves) and `decluttering-card` (define the tower layout once, instantiate it
per identifier) are the usual answers; both are third-party.

## Scheduling

2.0.0's schedule entities compile into the **Pi's crontab**, shelling out to
`/usr/local/bin/light` and `/usr/local/bin/water`. Edit in Home Assistant; the Pi
executes it, so schedules survive HA downtime. There is no need to choose between
HA automations and Pi cron — this is both.

Set the times/brightness, then flip the enable switches; verify with
`crontab -l`. Pump duration is in **minutes**, and `MAX_PUMP_RUN_SECONDS` (300)
hard-caps any single run at 5 minutes regardless of how it was started.

Vacation mode overrides the schedule with lights 10:00–16:00 at 50% and a 3-minute
pump run at 12:00.

### Current schedule

| | |
|---|---|
| Lights | 05:00–21:00 daily at 65% (16 h photoperiod) |
| Pump | 01:00, 06:00, 09:00, 12:00, 15:00, 18:00, 21:00 — 3 min each, 21 min/day |
| Default on-duty | `DEFAULT_BRIGHTNESS=50`, `DEFAULT_PUMP_SPEED=50` |

That compiles to 63 marked crontab lines (14 light + 49 pump). The 01:00 run is
for overnight root-zone oxygen rather than moisture. `bin/water.sh` hardcodes
`SPEED=50`, so scheduled pump runs are at 50% regardless of `DEFAULT_PUMP_SPEED`;
the light schedule's 65% is a per-window value and is unrelated to
`DEFAULT_BRIGHTNESS`, which only seeds the manual slider.

**Timezone:** cron fires in the Pi's local zone, which is `America/New_York`
(a region zone, not a fixed offset), with NTP active. Schedules therefore track
daylight saving automatically and stay at 05:00/21:00 local year-round. Verify
with `timedatectl` after any OS reinstall.

### What HA's scalar schedule controls can and cannot do

The MQTT entities describe **one** window/run per day, so HA's "pump time" shows
`01:00` — the first of the seven. The rest are real and in cron, but invisible to
HA. All four setters therefore edit the saved schedule in place rather than
replacing it:

| Control | Effect |
|---|---|
| Brightness, Pump minutes | Applied to **every** existing window/run; count and times untouched |
| Lights on/off, Pump run at | Moves only the **first** window/run of each day; later ones survive |

Adding, removing or retiming the later windows/runs still needs
`apply_schedule()`, `POST /schedule`, or the web UI heatmap, then a
`mqtt.service` restart so HA re-reads it.

Both pairs used to collapse the whole week down to their single value, silently
discarding a multi-cycle schedule — the pump pair was fixed in `b05497e`, the
light pair after it. Four regression tests in `tests/test_mqtt_control.py` build
a two-window, two-run Monday and assert the second of each survives; keep them
green if you touch these setters.

## Grow cycle

State lives in `~/.garden_grow.json`, which **does not exist until the "Grow
Start" button is pressed** — until then HA shows in-memory defaults (stage
`germination`, food `Ok`). Press it when planting; it resets stage, start date and
acknowledgements, so press it per planting rather than casually.

Reminder thresholds (all configurable): food every 14 days
(`NUTRIENT_REMINDER_DAYS`), thinning at day 14,
root check at day 21, harvest at day 35. Grow Stage is a manual select — nothing
advances it automatically.

The `button` event entity reads `unknown` until the physical button is pressed
once; after that it reports `single` / `double` / `long` and works as an
automation trigger.

## How watering is guarded

Every path that can energize the pump now refuses below `PUMP_CUTOFF_CM`, not
just the Home Assistant buttons. That includes cron, which is how the tower
actually waters — it previously had no check at all.

The cron path cannot read the sensor itself: a second process triggering the
ultrasonic sensor cross-talks with `mqtt.service`'s polling and both come back
wrong (the same trap described above). So the service records its
median-filtered verdict to `~/.garden_state.json` on every check, and
`bin/water.sh` consults that:

```bash
# what the guard would decide right now, without running the pump
cd ~/garden-of-eden && PYTHONPATH=. venv/bin/python -m app.lib.water_guard
#   exit 0 = would water, exit 1 = would refuse

# water anyway, below the cutoff (the escape hatch from iot-root#83)
water 180 --override-low-water-level
```

A verdict older than `WATER_READING_MAX_AGE_SECONDS` (default 3 × the poll
interval, so 540s) is ignored — that is what stops a stopped service from
withholding water forever.

**Verified on this tower** across aware/naive timestamps × fresh/stale, a
garbage timestamp and a corrupt state file: it refuses only on a fresh reading
genuinely below the cutoff. Worth re-running after any change to
`app/lib/water.py` or `water_guard.py`, because the failure that matters is
silent — a guard that refuses when it should allow looks identical to a guard
working correctly until the plants dry out.

The verdict's timestamp (and the cleaning deadline) is written as offset-aware
UTC and judged in UTC. It used to be naive local time, which repeats an hour on
the DST fall-back night: every reading taken in that hour looked like the
future, so the guard called it stale for the whole hour — watering failed open
and cleaning failed closed — and a cleaning run gained an hour on its budget. A
naive stamp left by an older build is still read as local time.

### Seeing a refused run

A refusal used to be silent. cron emails a job's output and the Pi has no
MTA, so `water.sh`'s "refusing to water" was discarded. On 2026-09-30 tower 1
skipped six runs in a row (about 22 hours dry) with nothing in `mqtt.log`
and nothing new in Home Assistant. A refused run now shows up in three places:

- **The journal.** `water.sh` logs every run, verdict and refusal under the tag
  `garden-water`: `journalctl -t garden-water --since today`.
- **`mqtt.log`**: a `WARNING Watering run refused at …` line, written once per
  refusal. The guard records `watering_refused_at` in the state file and the
  reconcile loop picks it up.
- **Home Assistant**, through two entities:
  - **Watering Blocked** (`binary_sensor.<id>_watering_blocked`, `problem`)
    is ON while the guard *would* refuse a run. It reads the same verdict
    `water.sh` acts on and is not debounced. It holds its value while the pump
    runs, because a run pulls the level past the cutoff on a tank that will be
    fine once the water drains back.
  - **Last Skipped Watering** (`sensor.<id>_watering_skipped`, `timestamp`,
    with a `reason` attribute) changes on every refusal. Trigger an automation
    on its state change to get "a scheduled watering was skipped".

"Water Low" is not the same signal. It is the early warning, and it can stay
on for days while watering continues normally.

## Cleaning mode

Cleaning Mode is for an **empty tower with no plants**, before or between grows.
It temporarily overrides normal watering and lighting schedules while circulating
the operator's cleaning solution. Manual lighting remains available. The saved
schedules are preserved; normal lighting resumes at its current scheduled setting
when cleaning stops or expires, and watering resumes at its next scheduled run.
Missed watering runs are not replayed. A lighting fade interrupted by cleaning
is cancelled, even if the cleaning cycle finishes before the fade's next step.
If lighting has no enabled schedule, its manual setting is left alone.

Flushing the tower with a cleaning solution needs the pump circulating for an
hour or two. Every ordinary path is capped at `MAX_PUMP_RUN_SECONDS` (5 min),
and **that cap is not raised** — cleaning spends a separate budget
(`CLEANING_MAX_SECONDS`, default 2 h) that only the deliberate cleaning path can
reach. cron, `/pump/run`, `water.sh` and the HA pump switch all still stop after
five minutes.

Start it from **Home Assistant** (`Cleaning Mode` switch + `Cleaning Duration`
select) or the **web UI** (Pump card → *Cleaning mode*). Also:

```bash
curl -XPOST localhost:5000/pump/clean -H 'Content-Type: application/json' -d '{"minutes":60}'
curl -XPOST localhost:5000/pump/clean/stop
curl localhost:5000/pump/clean            # status, remaining, cutoff, last result

# bookkeeping only -- never touches the pump
cd ~/garden-of-eden && PYTHONPATH=. venv/bin/python -m app.lib.cleaning --status
```

### Why it needs its own water cutoff

`PUMP_CUTOFF_CM` (12.9 on this tower) is 4" of water, about **56% remaining**.
Cleaning is done on a *drained* tower with a shallow pool of solution, so the
watering cutoff would refuse a cleaning run before it ever started.
`CLEANING_CUTOFF_CM` is the same kind of number tuned for that job:

```
CLEANING_CUTOFF_CM = WATER_EMPTY_CM - (desired_depth_inches * 2.54)
```

Unset, it falls back to `PUMP_CUTOFF_CM` — exactly today's behaviour, so a tower
that ignores this feature is no less protected. `CLEANING_MIN_DEPTH_CM`
(default 5 cm ≈ 2") is the hard floor underneath it: whatever cutoff is
configured, a cleaning run always leaves that much water, so a mistyped cutoff
cannot come to mean "run until dry".

> **Verify `CLEANING_MIN_DEPTH_CM` against your own pump before trusting a long
> run to it.** 5 cm is half the head `PUMP_CUTOFF_CM` reserves, chosen by
> arithmetic, not measurement — and intake designs differ across Gardyn units
> (see the calibration section above). A two-hour run has far more time to
> strand an intake than a three-minute one.

The cutoff is re-checked **for the whole run**, every `CLEANING_TICK_SECONDS`
(15), not just at the start. A start-only check is adequate for five minutes and
reckless for two hours.

Unlike `water_guard`, this **fails closed**: a stale or missing water reading
refuses the run. The asymmetry is deliberate — refusing a watering run kills
plants, so that one fails open; refusing a cleaning run costs a retry by someone
standing at the tower, while allowing one means two hours of pumping with
nothing watching the tank.

### What it suspends

| Path | During a cleaning run |
|---|---|
| scheduled lighting / scheduled sunrise and sunset ramps | skipped or cancelled; manual lighting remains available |
| cron / `water <secs>` | skipped, exit 0 (`app.lib.cleaning_guard`) |
| `water.sh` EXIT trap | leaves the pump alone |
| `POST /pump/on`, `/run`, `/speed` (>0) | **409** |
| `POST /pump/off`, `/speed 0`, `water off` | allowed — ends the run |
| HA pump OFF / physical pump button | ends the run; ordinary pump ON and positive speed commands are refused |
| MQTT 5-minute safety cap | not armed over the run |

The schedule is suspended at the point of execution rather than by rewriting
crontab. Rewriting it would mean a crash mid-clean could leave the recurring
schedule wiped — and a silently emptied watering schedule is a much worse
failure than a cleaning run somebody has to restart.

Deploying this version requires refreshing the saved cron entries once to add
the scheduled-light flag. See [fleet readiness](FLEET-READINESS.md). Both the
lighting and watering settings remain saved while cleaning is active.

### How it cannot outlive its deadline

The deadline is persisted to `~/.garden_state.json`, not held in a timer, and
**three** independent things enforce it:

1. a watchdog thread in the Flask process,
2. the same watchdog in `mqtt.service`,
3. the MQTT reconcile loop, which polls regardless of whether any thread lives.

A `systemctl restart` mid-clean resumes the run (`restore_actuator_state` brings
the pump back at the cleaning duty cycle and re-arms the watchdog). An outage
long enough to pass the deadline does not: an elapsed run reads as *no* run, and
startup stops the pump instead of resuming it.

Check what stopped a run with the `Last Cleaning Result` sensor in HA, or
`last_result` from `GET /pump/clean`: `completed`, `stopped`,
`stopped: low water`, or `stopped: no water reading`.

## Over-temperature alert

The PCT2075 that reports PCB temperature also drives a comparator output wired
to GPIO 25. **The chip trips that pin itself**, so the alert fires even if
`mqtt.service` is wedged -- which is the only reason it beats watching the
published reading. It surfaces as the HA `PCB Over Temperature` problem sensor,
**notify-only**: nothing cuts the lights or the pump.

Thresholds are `OVER_TEMP_HIGH` / `OVER_TEMP_HYSTERESIS`, currently **65 / 58 C**,
and they are measured rather than guessed. Three days of 2-minute samples, room
air 22.3-26.4 C:

| state | mean | max |
|---|---|---|
| lights off, pump off | 33.07 | 42.88 * |
| lights on, pump off | 41.64 | 44.75 |
| lights on, pump on | 43.39 | 43.62 |

\* thermal lag at the 21:00 lights-off transition, not steady state.

The lights are the heat source (+8.6 C between dark and lit); the pump adds ~2 C.
Worst rise above room air was 18.9 C, which projects to ~56 C in a 35 C room --
so 65 C cannot false-alarm in a hot week, and 58 C sits above that projection so
it cannot chatter either.

**This chip measures the carrier board, not the SoC.** Across 2046 paired
samples the CPU ran 8.0-13.9 C hotter (mean 10.9). So 65 C here is roughly
73-79 C at the processor, under Raspberry Pi's documented 85 C throttle point --
the alert fires *before* the Pi protects itself, which is what makes it worth
having. Treat it as "something is wrong in the enclosure", not as a CPU guard.

For reference, the tower is nowhere near trouble: SoC peaked at 57.8 C over
three days, `vcgencmd get_throttled` reads `0x0` (never, sticky since boot), and
the ARM clock stays at its full 1000 MHz.

**These figures are from a Raspberry Pi Zero W** (`9000c1`, BCM2835). Raspberry
Pi publishes no ambient range for that board -- its product page lists none, and
staff give 0-50 C as the consumer-indoor design spec; the Zero 2 W product brief
states -20 C to +70 C. The one documented hard number is the **85 C** SoC
throttle, which Raspberry Pi's cooling whitepaper pairs with "no harm can come to
the device if it throttles".

> **Re-measure after a Zero 2 W swap.** See [pizero2-upgrade.md](pizero2-upgrade.md).
> The 8-14 C SoC-to-PCB offset above is specific to this board; a quad-core Zero 2
> runs hotter and will shift both that offset and the enclosure's steady state, so
> 65/58 stops being a measured number and becomes an inherited guess.

### Where the numbers came from

The raw survey is still on the tower at `~/pcb-thermal-survey/` -- `survey.csv`
(2060 samples at 2-minute intervals, 1-4 September 2026), `sample.sh` which
collected it through the REST API, and `analyze.py` which produced the table
above. Re-run the analysis with:

```bash
ssh -i ~/.ssh/gardyn_pi firothical@192.168.2.238 'python3 ~/pcb-thermal-survey/analyze.py'
```

To take a fresh survey -- after a Pi swap, an enclosure change, or a hot
season -- re-add the sampler to cron. **Do not mark it `# garden-of-eden`**:
`apply_schedule()` rewrites every line carrying that marker, so a marked line
vanishes on the next schedule edit. Foreign lines are preserved.

```bash
( crontab -l; echo "*/2 * * * * $HOME/pcb-thermal-survey/sample.sh >/dev/null 2>&1" ) | crontab -
```

### Do not use 36 / 34

Those were the shipped defaults, and they fall *between* the lights-off idle and
the lights-on normal -- the alert would have tripped every morning with the
lights and cleared every night, alarming 16 hours a day while still looking like
a working sensor. Nothing read them, so nothing broke.
`tests/test_over_temp.py` now fails if either value drifts back into the normal
operating envelope.

### Checking it

```bash
# Read-only apart from applying the configured thresholds. Safe alongside
# mqtt.service -- unlike the ultrasonic sensor, a second I2C reader is harmless.
cd ~/garden-of-eden && venv/bin/python -m app.sensors.pcb_temp.over_temp
```

Polarity is the chip's active-low default and stays that way. The bench script
this replaced inverted it, which is worse twice over: a half-configured process
leaves the pin reading the opposite of what any other reader assumes, and an
unpowered or disconnected chip reads as "fine" rather than failing loud.

## Known quirks

- **AM2320 intermittent I2C failures.** The sensor NAKs its first wake-up probe,
  so humidity occasionally goes unavailable in HA. Sensor behaviour, not wiring.
  Surfaced by the `Last Log` sensor, and `Refresh All` reports `PARTIAL` rather
  than aborting the whole run.
- **Camera freshness.** `IMAGE_INTERVAL_SECONDS` defaults to 3600, so dashboard
  images look stale between captures. Use Refresh All for an immediate frame.
- **Tower 3's camera hub resets when the light starts at a partial duty.** The
  whole USB hub (not just a camera) drops off the bus within seconds of the
  light going from off to any partial level, 5% included, and only re-enumerates
  when the light is off. It is not load: the Pi reports no under-voltage, and
  the hub stays up when the light goes to 100% first and then steps down to the
  setpoint, at any PWM frequency. Tower 1 has the same Genesys hub and never
  does this. `LIGHT_ON_VIA_FULL_SECONDS=5` on tower 3 makes every off-to-partial
  transition (schedule, API, MQTT restore after a restart) pass through 100%
  for five seconds. Both cameras on every tower are the same Alcorlink part
  with no serial, so `/dev/videoN` follows enumeration order; the `.env`
  camera devices on towers 2 and 3 are `/dev/v4l/by-path/...` names, which
  `capture()` resolves before calling fswebcam (it parses the colons in a
  by-path name as `source:device`).
- **A written image is not proof of a good frame.** fswebcam decodes and
  re-encodes every frame and libjpeg repairs damage silently, so a frame cut
  short or spliced by a marginal USB link is saved as a valid JPEG of a torn
  picture. `capture()` therefore asks fswebcam for the raw frame too
  (`--dumpframe`), walks its JPEG structure, and rejects a torn one, keeping it
  as `<image>.torn` for diagnosis. It also forces `-p MJPEG`, because a UVC
  camera keeps whatever format it last used and two identical cameras can come
  up one MJPEG and one YUYV. `CAMERA_CHECK_FRAMES=false` turns the check off if
  a tower ever rejects good frames. The walk is structural only: a frame whose
  payload was swapped mid-scan without any marker damage still passes.
- **A dead camera shows as "Disconnected" in HA, and its old frame is cleared.**
  Image topics are retained, so for six weeks tower 2's lower camera entity
  showed a Nov 12 picture as current. Each capture now publishes
  `<base>/image/<cam>_camera/availability` (`online`/`offline`, retained), read
  by a `connectivity` binary sensor per camera ("Upper Camera Connected"), and a
  failed capture also clears the retained image with an empty payload. The image
  entities themselves carry **no** availability, not even the device LWT: on HA
  2026.9.4 an MQTT image entity with any availability setting is permanently
  unavailable, while a sensor with the identical setting is fine. Verified on
  2026-12-24 with the device LWT alone, a camera topic alone, and a list of both;
  each entity went unavailable the moment its config changed. Upstream's old
  "the image platform mishandles availability" note was right.
- **Towers 2 and 3 each lost a camera around the 2026-10-16 fleet reboot, and the
  archive lied about when.** Before 60f9acd (Nov 29) a failed fswebcam left the
  old `/tmp` frame in place and the hourly archiver copied it, so a dead camera's
  `timelapse/<cam>/` is hundreds of byte-identical files. Hash an archive
  (`md5sum | uniq -c`) before dating anything from it: the "last frame" of both
  dead cameras was 2026-11-12, which is only the reboot that wiped `/tmp`. Tower 3
  lost its *lower* camera (hub port 1.2): last real frame 16:03 on Oct 16, torn,
  after the camera enumerated fully at 14:02 and 15:03 that day; since then dmesg
  shows only full-speed enumeration attempts (Oct 18, Dec 20) and now nothing, the
  signature of a damaged high-speed pair in the lead or connector. Tower 2 lost its
  *upper* camera (port 1.3; the Sept 12 mapping was 1.3 upper, 1.4 lower); the
  survivor on 1.4 shows the tank base, so a `.env` that calls 1.4 "upper" is
  backwards. Asked directly (USB GetPortStatus to the hub chip over usbfs, services
  stopped, 2026-12-24) each dead port answers POWER=1 CONNECTION=0, and a
  PORT_RESET or power clear/set sent to the chip changes nothing; a fresh kernel
  boot enumerates only the surviving camera at t+6 s, before any project code
  runs. Both hubs are ganged-power, so no software can cut one port. The deciding
  test is physical: swap the two camera leads at the hub daughterboard's white
  connectors. Caution: an ffmpeg/v4l2-ctl 640x480 MJPEG stream on tower 2's camera
  hung the USB stack and the hardware watchdog rebooted the Pi, twice. Do not
  raw-stream the cameras there; fswebcam through the service is fine.
- **The dry-run guard fails open, deliberately and everywhere.** A failed
  distance read, a stale verdict, a corrupt state file, an unparseable timestamp
  — all let the pump run. Withholding water indefinitely is a worse failure than
  the dry run this guards against, so every branch errs that way and says so in
  the log. `main()` in `app/lib/water_guard.py` carries a catch-all for the same
  reason: an unhandled exception was once the only path that could refuse, and
  it did (see below).
- **A reading of 100.00 cm is "no echo", not a depth.** `gpiozero.DistanceSensor`
  saturates at 1 m, so a dead echo line, a bad header joint or a reservoir
  pulled out all read exactly 100.00. The service drops such readings (anything
  at the sensor's full scale, or more than 10 cm below the tank floor) with a
  warning instead of recording them, so the verdict goes stale and watering
  fails open as above while cleaning fails closed. Before this a saturated
  sensor was recorded as a *dry tank* and refused every run. The flip side: a
  tower whose tank is out *with a schedule enabled* would now run its pump dry
  on the schedule, so set `PUMP_MAINTENANCE=true` on a dry tower.

## Open items

- [x] ~~**`state_lib.save_state()` is never called from the MQTT handlers**~~ —
      fixed. The MQTT command paths now go through `commit_light_state()` /
      `commit_pump_state()`, which publish the real duty cycle, sync the toggle
      flag the physical button switches against, and persist for power-loss
      recovery. `publish_*_state()` stays read-only for `on_connect` and Refresh
      All. This also fixed a second symptom: because the MQTT handlers never
      updated `light_state`/`pump_state`, turning the light on from HA left the
      next button press turning it *on again* rather than off.
- [x] ~~**`TANK_CAPACITY_GALLONS=5` is unverified**~~ — measured 2026-09-21:
      the reservoir holds **6.0 gallons** to the moulded fill line, so the
      shipped 5 understates it by 20%. Applied to all three towers 2026-09-21. See
      [RESERVOIR-STANDARD.md](RESERVOIR-STANDARD.md).
- [ ] **The pump ON path has never been exercised under test.** Every other path
      is verified; this one energizes the motor and was left for a physical check.
      The *refusal* path is verified — see "How watering is guarded" — but that
      only proves the pump stays off, not that it runs correctly when allowed.
- [x] ~~**The cutoff depth has not been checked against the pump intake.**~~ —
      resolved 2026-09-01. Set to 4" of water, which clears both bottom- and
      side-draw intakes and carries ~1.5" of tilt margin. See "Where the 4-inch
      cutoff comes from". The number is now grounded in the hardware rather
      than in a percentage that felt about right.
- [ ] **GPIO header bridge scan not run.** A `pinctrl`-based script exists at
      `~/gpio-bridge-test.sh` to check the resoldered 40-pin header. Requires the
      harness unplugged with `mqtt.service` and `pigpiod` stopped. A multimeter
      continuity check with the Pi powered off remains the definitive test for
      GPIO-to-5V shorts, which software cannot detect.
- [x] ~~**No schedule is configured.**~~ — configured 2026-08-30, see
      "Current schedule" above.
- [ ] **The Pi still permits password SSH.** Key auth is set up; consider
      `PasswordAuthentication no` in `/etc/ssh/sshd_config`.
- [ ] **AI plant-health monitoring** — planned, not built. The service already
      publishes camera JPEGs to `gardyn_01/image/{upper,lower}_camera`, so an HA
      automation could pass a frame plus sensor readings to a vision model. Gate
      it on a time condition rather than every image publish, and decide where
      assessments are stored if growth trends are to be tracked over time.
