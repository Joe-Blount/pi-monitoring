# Operating the system

For the person standing at a Pi who needs to change something and cannot ask
anyone first. Each heading is a question. Under it is the exact command.

`<file>` means the node file for the machine you are standing at. On an
installed machine that is always:

```
/etc/monitoring/node.yaml
```

`<load>` means a load's name from that machine's `control:` block, such as
`cameras_near`. Find the names for this machine with:

```
collect --node <file> --list
```

It also prints `control: enabled` or `control: disabled`. The commands below
that touch a relay only do anything on a machine where control is enabled.

Every `control` command below is shown with `sudo`, and needs it. The
overrides, the shedding switch and the readings the controller decides from
all live where only the service user can read and write them, so the same
command without `sudo` stops with a permission error rather than doing
nothing silently. `collect` needs no `sudo`.

---

## Two things that look like a fault and are not

**The system sits at its shallowest shed tier for weeks in winter, and does
nothing else.** A tier only releases once the battery clears that tier's own
recovery point, set well above where the tier first latched, so the relay
does not chatter at the boundary. A bank sitting in the forties percent all
winter never reaches a release point set at sixty-five percent, so the
system stays latched at that one tier, pass after pass, correctly. That is
not stuck. It is the design holding the same correct answer for as long as
the weather does.

**A DHT temperature sensor reads, then goes quiet, then reads again, with no
wiring change.** The kernel driver refuses a frame whose decimal digits it
cannot classify, and a sensor reporting tenths of a degree only passes that
check while the temperature happens to sit on a whole degree. Retrying gets
past it some of the time and not others, for no reason you can see at the
sensor. The full explanation, and the kernel version that fixes it, is in
[docs/bringup.md](bringup.md), under Troubleshooting.

---

## Force a load from a phone

A node that runs load control serves a page on port 8088. Open it from a
phone on the tailnet, or from a device on the site Wi-Fi:

```
http://<the node's tailnet address>:8088/
```

The page shows each load, whether it is powered and why, any force in effect,
and the readings the loads decide on. Each load has buttons to force it on or
off for 5 minutes up to 7 days, or until a local time. A force on lasts
at most 12 hours. A camera or recorder
load also has a list of the levels it can be held at, each named by what the
load does at that level, such as "Day only" or "Off to save battery". Every
force and every hold ends on its own. The page also turns shedding on and off.

The page changes the same file as the commands below, so the two always
agree. It answers only the tailnet and the site network. If the page warns that
the controller has not published, a force has no effect until the controller
runs again.

## Run the irrigation, or the inverter alone

The irrigation load has two rows on the page. **irrigation** runs the pump:
the controller turns on the inverter, waits for it to settle, then starts the
pump. **irrigation.inverter** turns on the inverter alone, for AC power, and
the pump stays off. From the command line:

```
sudo control override irrigation on --for 20m
sudo control override irrigation.inverter on --for 4h
```

A run stops at the first of these, whatever was asked:

- the time asked for, or the 45 minute run limit
- charge at or below 30 percent, or the battery at or below 12.6 V
- a pump that draws less than 30 A or more than 60 A, checked on the first
  shunt reading 15 s after it starts: dry, lost its prime, or stalled
- no fresh shunt reading
- 160 Ah used in the day

A pump that fails its check counts as a failed start. After three in one
day, irrigation locks out until the next day. Clear the lockout from the page
or with:

```
sudo control clear-lockout irrigation
```

The inverter alone stops at the same battery limits, and it comes back on
only when the charge is above 40 percent and the battery above 13.0 V.

## Force the cameras on right now

Each camera group is its own load: `cameras_near`, `cameras_far`, and the
recorder, `nvr`. Force each one you want:

```
sudo control override cameras_near on --for 8h
```

It runs for the time you gave and then returns to normal control on its own.
The controller then removes the expired force from the switches file, so it
no longer shows on the override page. It does that only while it trusts the
clock. Clear it sooner:

```
sudo control override clear cameras_near
```

## Force the cameras off

```
sudo control override cameras_far off --until "YYYY-MM-DD HH:MM"
```

Always give an end time. An override with no end time is treated as already
expired, so it does nothing at all: write one even if it is generous, rather
than none.

While the machine does not trust its clock (`clock_synced` is `0.0`), the page
and `control override` refuse every override except a force off, because an
end time read from a wrong clock can be hours or years out. A force off and
the shedding switch still work. A force off is taken whatever its end time
says, and the shedding switch has none.
Until the clock is trusted, the controller holds a force off whatever its end
time says.

## Pin, keep at least, or limit a shed level

A camera or recorder load sheds in levels, as the battery falls. The override
page and `control override` let you set a level in three ways:

- **Pin to** a level. The load does what it would do at that level, whatever
  the battery reads.
- **Keep at least** a level. The load gets at least that much running. The
  battery can give it more, never less.
- **Limit to** a level. The load gets no more than that much running. The
  battery can shed it further, never less than the limit.

Each level is named by what the load does at it. The scale on the page runs
from Always on, through the levels the load has, to Off. Always on and Off are
the two ends, so they work as forces: pin to Always on or keep at least Always
on is a force on, and pin to Off or limit to Off is a force off. A limit at
Always on or a minimum of Off changes nothing, and the page refuses them.

The page shows what the choice comes to before you apply it. It also offers
"until the bank reads full" as a length, which ends the override when the
shunt reset check has seen the bank full. This is the way to hold the cameras
back so the bank reaches 100 percent for a shunt reset. If the bank does not
read full first, the override ends at the longest its kind may last: 7 days
for one that only reduces load, 12 hours for one that can add load (see "Low
battery: overrides that add load stop").

On the command line, give the same words, or the start of them when the start
names one level only, such as "day only":

```
sudo control override cameras_near level --mode "Day only" --bound at-least --for 2h
sudo control override cameras_near level --mode "Dawn and dusk" --bound at-most --for 4h
```

`--bound` is `exactly` (the default), `at-least` or `at-most`. The words are
not case sensitive. If they match no level, or more than one, the command lists
the ones the load has.

An override ends at its end time like any force. `control override clear
cameras_near` ends one sooner, and `control override clear --all` ends every
one. The battery floor still wins over every override. The published shed level
keeps saying what the battery decided, and the reason reads "forced to"
followed by the level's words. While the clock is untrusted, only a level that
turns the load off is held, as for a force off, and a minimum is not held at
all, because it adds load.

## Auto off for the recorder

The recorder has a box on the override page named Auto off. The command line
does the same: control auto-off nvr on, or off. The setting is kept in the
switches file, so it survives a restart. It is off until someone ticks it.

While the box is ticked, the recorder goes off when the two camera branches
will stay off for more than two hours. It goes off 2 minutes after the last
camera goes off. It comes back 2 minutes before the first camera is due back.
The node file sets the loads it follows, the gap and the lead, in the auto_off
block of the load.

The controller reads the hours the cameras hold now. That includes the steps
the battery has latched, and any cap or force an operator has set, for as long
as it lasts. It does not forecast the battery. If a step changes and a camera
comes back early, the recorder comes back with it. Two minimum times still
apply to the relay: the minimum run and the minimum off time of the recorder.

A camera override that the low-battery guard drops does not count. With
shedding off, the cameras run every hour except where an operator's pin or
cap holds them back, and the controller reads their hours the same way.

An operator's force on keeps the recorder up whatever the box says, and so
does a minimum on the recorder that binds. Shedding off does not: auto off
holds the recorder off with shedding off too. A pin or a cap on the recorder
never brings it back while auto off holds it off, so neither adds load. A
force off keeps it off as before. The battery floor and the low-battery guard work
as they do for any load. The reason code is 13 while auto off holds the
recorder off, and the reason names the time it comes back.

## Top balance for the Chins pack

The Chins pack's BMS bleeds its high cells only while the pack sits at the top
of its charge. The cells come back together only on a charge that holds the
pack there. The controller watches for that charge and records it.

Top balance is reached when two things hold for 2 hours without a break:

- The highest cell is at 3.50 V or more.
- The spread between the highest and the lowest cell is under 10 mV.

A fresh reading that fails either test starts the 2 hours again. A missing or
stale reading neither counts nor starts the hours again. A gap of more than 10
minutes since the last passing reading starts them again. The hours are
measured between the readings themselves, so a reading the controller sees on
many passes counts once.

When the 2 hours complete, the controller records the time as the last top
balance. It keeps the time on the card, in /var/lib/monitoring/top-balance.json,
and writes the file only when a balance completes. A missing or damaged file
reads as none recorded. A reboot keeps the record. A reboot does not keep a
hold under way: the 2 hours start again after it.

A top balance is due when the last one is more than 15 days ago, or when none
is recorded. Exactly 15 days is not yet due.

While the clock is not trusted, the controller times nothing and records
nothing. The record is a wall time, and a time read from a clock nobody trusts
cannot be placed.

The figures are in the balance block of the node file. The 15 days are set
in monitoring/control/balance.py. The downstairs node has this block:

```yaml
balance:
  sources:
    cell_max: {device: bms, field: cell_max_volts}
    cell_spread: {device: bms, field: cell_spread_volts}
  top_volts: 3.50
  spread_below: 0.010
  hold: 2h
  stale_after: 10m
  push:
    longest: 5d
    limit:
      cameras_near: dawn and dusk only
      cameras_far: "off"
    auto_off: [nvr]
```

### The push to top balance

The push holds load back so that the pack charges to the top and stays there.
Start it by hand, on the override page or on the command line:

```
sudo control balance start
sudo control balance stop
sudo control balance status
```

The page shows a Top balance box. It gives the last top balance, whether one
is due, the highest cell and the spread, and the time left in a hold. Its
button starts or stops the push. When no balance is due, the box says so
beside the start button. Each load the push holds back says so.

While the push runs:

- The near cameras run at dawn and dusk only.
- The far cameras stay off.
- The recorder goes off while both camera groups are off, as auto off does.

The push ends at the first of these:

- Top balance is recorded.
- 5 days pass. If the 5 days end while the controller is down, the push
  ends when the controller starts again.
- An operator stops it.

A push started while the cells still hold at the top after a completed hold
ends on the next pass. The controller records that time as the last top
balance again. This also ends a push when the clock stepped back between its
start and the hold.

When a trusted clock steps back to before the push's start, the controller
counts the push as started at the first pass that finds the clock there. The
push then ends 5 days after that pass, not 5 days after its stored start. The
page and `control balance status` still show the stored end. The
`push_ends_at` field shows the end the controller uses. The controller keeps
that start in memory only. After a restart the count begins again from the
next pass that finds the clock behind the start, and the stored end still
bounds the push.

The push only reduces load. The controller decides each load as it does
without the push. The floor, the tiers, the low-battery guard, the overrides
and the minimum times all apply. Then the push turns off a load that its limit
does not let run at that time. A load the push turns off gets past its minimum
run time, as a force off does. A load the push lets run does not get past its
minimum off time.

That rule holds on each pass: a pass with the push never turns on a load that
the same pass without it keeps off. Over hours the minimum times carry the
push's effect from pass to pass. A load that the push let come on can stay on
for up to its minimum run time. A load that the push turned off early can come
back up to its minimum off time sooner than it would without the push.

The push turns off only a load that the rest of the decision runs. A camera
that the tiers shed while its minimum run time still holds it on is not
taken off by the push. It stays on until that time ends, up to 10 minutes.
Auto off reads the hours, not the timers, so the recorder can be off for
those minutes while that camera is still on.

Overrides during the push:

- A force on of the recorder still runs it. A force on gets past auto off,
  and the push limits only the cameras.
- For the cameras that the push limits, the push's limit applies after a
  force on, a minimum, or a pin at a level that runs them more than the
  push's level. The far cameras stay off. The near cameras run only at dawn
  and dusk. Inside those hours the override still counts: a force on runs
  the near cameras at dawn even when the battery has shed all their tiers.
  The page shows a notice when it saves such an override, and beside the
  override while the push runs. A force on of 5 minutes or less is the
  exception, as the next point says.
- A force on of 5 minutes or less runs any load the push limits, the far
  cameras included, for its length. The page and `control override` mark
  such a force when they save it. The floor and the low-battery guard still
  apply. When it ends, the push's limit holds the load again.
- A force off, a limit, or a pin at the push's level or deeper applies as it
  does without the push.
- For the recorder's auto off, a camera runs at a time only when its own
  rules, its override among them, run it then and the push's limit lets it.
  When an override on the cameras ends during the push, the push's limit
  still holds them, so the recorder does not come back at that end.

The push does not change the overrides or the auto off box. When the push
ends, the switches file applies as it stands:

- An override still in force binds again.
- An override that reached its end during the push has gone. It does not come
  back.
- An override set during the push stands.
- Auto off is as its box says.

A load the push turned off can wait out its minimum off time before it comes
back.

The push is kept in the switches file, with its start and its end. The
controller works out on every pass whether it still runs, so a restart or a
reboot does not lose it or leave it half applied. A push is started only on a
trusted clock, because its end is a wall time. While the clock is not trusted
a running push holds: the far cameras stay off, as a force off does. The
dawn and dusk hours of the near cameras need the clock, so they are not
applied then. Stopping a push is always allowed.

The end time cannot be judged on a clock that is not trusted. So the
controller also counts how long the clock has been untrusted without a break
since the controller started. When that reaches 5 days, the push ends and
holds nothing back. No top balance is recorded then. A trusted pass starts
the count again, and so does a restart of the controller.

The record of a top balance goes to the card before the controller's state.

- If the card refuses the record, a restart does not take the hold as
  completed. The hold starts again, and the next one records the balance.
- If the controller stops after the record and before the state, the record
  is on the card. The state from the pass before comes back, with the hold
  not yet completed. That hold completes again on the next passing reading,
  and the controller records that time.

The Chins dashboard shows the last top balance, the days since, whether one
is due, the push with its end and its hours left, the time left in the hold,
and the highest cell and the spread against 3.50 V and 10 mV.

The push does not write to the charge controller. To reach the top, the
charge controller's absorption must hold the pack at the top long enough. See
"The charger's absorption time".

## A reboot keeps the floor and tier latches

The voltage floor and each charge tier hold a load off until the battery
clears a restoring bound. The controller keeps these latches on the card, in
/var/lib/monitoring/control-latches.json, and writes the file only when a
latch changes. After a reboot the latches come back with the controller. A
brownout that restarts the machine does not reconnect the loads onto a cell
that has not recovered. Each latch then releases as it always does, on a
reading above its bound.

To clear a latch by hand, for example when the source that latched a floor is
no longer in the node file, stop the controller, delete the file, delete
/run/monitoring/control-state.json, and start the controller:

```
sudo systemctl stop monitoring-control
sudo rm -f /var/lib/monitoring/control-latches.json /run/monitoring/control-state.json
sudo systemctl start monitoring-control
```

Counts and dwell times are not kept. After a reboot a tier needs its readings
and its release dwell again.

## Low battery: overrides that add load stop

An override that adds load is a force on, a minimum, or a pin to a level that
runs more than the battery gives. A misclick or a stranger on the network could
use one to run the bank flat. The controller's low-battery guard stops this. It
is set in the control block of the node file, under `guard`, and it is enforced
in the controller, so the page, the command line and a hand-edited switches file
all meet the same rule. Switching shedding off counts as an override that adds
load: while the guard blocks, the controller reads shedding as on, and writes it
back on once a fresh reading is at or under 15 percent. The page refuses the
switch.

An override has a longest time it may last. An override that can add load
lasts at most 12 hours (`max_duration`). One that only reduces load lasts at
most 7 days (`max_shed_duration`). The page and the command line do not refuse
a longer request. They cut it to the longest and say so: the page shows a
notice, and the command prints a line on its error output. A level held
exactly adds no load at the level the battery gives, but it adds load once
the battery sheds deeper, so the page and the command treat it as one that can
add load for its length. The page options 1d and 7d are for overrides that
reduce load. An override that adds load is cut to 12 hours whatever the page
option. On a node with no guard, the page and the command still cut a force
on, a minimum and a level held exactly to 12 hours, and the controller does not
check the length.

The guard reads the monitored pack's state of charge when it is fresh, and the
shunt's only when it is not. It never compares the two. The shunt drifts, and a
known drift is not trusted over a good reading.

| Charge | What is allowed |
|--------|-----------------|
| Above 15 percent | Every override, once the limit is not being held (see below). |
| 10 to 15 percent, 15 included | Overrides that shed. One brief override that adds load, of 5 minutes, once an hour. The 5 minutes is one window for the node, not one per load. Ask for it on the page: the command line cannot. After a reboot it waits an hour. |
| Under 10 percent | Overrides that shed only. |
| No fresh reading, or a figure outside 0 to 100 | The same as under 10 percent for the page. The controller leaves every override in the file, because a gap in the readings is not a low battery. A load that is running keeps an override that adds load as it was, so a gap alone does not cycle it. A load that is off is not started by one. |

An override that adds load, set before the charge fell, is dropped and removed
from the switches file when a fresh reading is at or under 15 percent. It does
not come back when the charge does. Between 15 and 20 percent, once the limit
is set, an override is ignored but left in the file. The limit stays in force
until the charge reaches 20 percent. A gap in the readings neither sets the
limit nor lifts it. A restart keeps it, and a guard with no history starts
limited. The controller does not read an override whose end is further off than its
longest, and removes it from the file. A level held exactly counts as one that
reduces load here, so a hand-edited file can hold it for the longer time. After a reboot the hour
between brief overrides counts from the start.
A fan or heater whose force on is dropped is left to its own temperature rule, as it is when a force ends at its expiry. The cell voltage floor is
separate and always wins. The settings are `limit_below_pct`, `block_below_pct`,
`rearm_pct`, `brief`, `brief_cooldown`, `max_duration`, `max_shed_duration` and
`stale_after`. The
controller publishes `guard_zone` (0 open, 1 limited, 2 closed),
`guard_charge_pct` and `guard_charge_source` (`pack_soc` or `shunt_soc`), and
the seconds left in a brief override and until the next one can start.

## Look ahead over the days of sun

On a node with a `runway` block the controller works out, each pass, the lowest
the bank reaches at each coming sunrise through today and the next two days. It
does this at every shed level. The inputs are the bank's charge, the forecast's
radiation for each day, and what a day costs at each level, which the day
estimate already works out. The lightest level that keeps the charge at or above
`floor_pct` plus `margin_pct` is published as `runway_pick`. When none does,
`runway_shortfall` is `1.0`.

This reports only. No load changes because of it. Read the figures against what
happens over a week or two before anything acts on them.

The model has two stretches a day, daylight and night. Daylight adds the
forecast radiation times `panel_wh_per_wh_m2`, less `panel_loss_wh_per_day`
(never below zero), divided by the bank voltage, and subtracts the level's load
for those hours. A bank that reaches full wastes the
rest. The figures are only as good as the panel factor and the forecast. Check
the factor by comparing `runway_solar_ah_` for a day with that day's yield from
the Victron.

The forecast is asked for once an hour. A forecast older than `stale_after`
(3 hours), or one about another day, gives `runway_ok` of `0.0` and no plan. A
charge reading older than `charge_stale_after` (3 minutes) does the same. The
day estimate has to have a figure for every camera branch, including the
recorder, before there is anything to look ahead with.

## Stop the controller shedding anything, without stopping the controller

```
sudo control shedding off
```

Every load currently shed by a tier is handed back immediately. A CPU fan is
never shed by a tier, so this switch does not change it: it still follows its
temperature. Check the state with:

```
sudo control shedding status
```

Turn it back on the same way:

```
sudo control shedding on
```

This switch cannot save a battery from itself. A cell under its own voltage
floor still sheds regardless of this switch, an override, the schedule, or
any minimum run time. That one rule has nothing above it.

It also does not shorten the wait after a floor shed. Once the cell has
recovered, the load comes back on the minimum off time like any other, and
neither this switch nor an override hurries it. The reason the controller
reports says so, with the seconds left. A cell weak enough to sag under this
load and recover without it would otherwise cycle the recorder as fast as it
crosses its own bounds, and this is the switch most likely to be left off for
weeks.

## Stop the controller entirely

```
sudo systemctl stop monitoring-control
sudo systemctl disable monitoring-control
```

Stop alone lasts until the next reboot, because the service is enabled.
Disable as well if you want it to stay down.

If you started it by hand rather than through the service:

```
pkill -f "control run"
```

Either way, every load drops to whatever its wiring does with no signal at
all, which is the fail-safe state, not a guess: see the table below for what
that is per load. Cameras keep running. Irrigation and heating stay off.

## See what the controller would do, without letting it touch a relay

```
sudo control dry-run --node <file>
```

It reads the same inputs and reaches the same decision as a real pass, and
prints it. No pin moves.

## Turn load control on for this machine

Two switches, both in the node file, and both have to move on the same
visit.

```
control:
  enabled: true
```

and the device that reports what the controller decided:

```
  - name: control
    driver: control
    enabled: true
```

Then:

```
sudo systemctl enable --now monitoring-control
```

Each switch alone is wrong in its own direction. The controller on with the
reporting device off is a machine that sheds loads and tells nobody: the
shed level and the reason code reach no dashboard, and a controller that has
died looks exactly like one with nothing to do. The reporting device on with
the controller off is a collector that fails every interval saying the
controller has published nothing, which is true, and is noise.

The suite refuses a node file where the two disagree, so a mistake here
shows up before the machine does.

## Why are the cameras off, and which number turned them off

Read the controller's own last decision straight from the file it writes,
which needs nothing else running:

```
sudo cat /run/monitoring/control.json
```

Inside, under `loads` and then the load's name, look for three fields:

```
reason          text: which rule fired, and the number it compared
reason_code     the same rule, as a number (table below)
decided_on      the bare number the rule compared, by itself
```

`reason` reads something like `state_of_charge_pct=9.4 below 12%`. That
number is the one that turned the load off. `shed_level` says how many tiers
are currently latched; `0` means none and the load should be running unless
something else is holding it off.

Do not read `level` as whether the cameras have power. It is whether the
relay's coil is energized, not the load's state, and for a normally-closed
branch the two are opposite: `level=0.0` next to `powered=1.0` means the relay
is de-energized and the cameras are running, which is correct. Use `powered`
for whether the load has power. Nor is `level` the voltage on the pin: on a
board that triggers low, an energized coil is a pin driven low.

In the database the same fields carry the same names, on a point tagged
`load=cameras_near`. See the table of published fields below.

## Read one sensor by hand

```
collect <device> --node <file>
```

For example:

```
collect host --node <file>
```

To see the device's own unparsed output instead of the parsed reading:

```
collect <device> --node <file> --raw
```

Not every driver has a raw mode; host has none. A resident device such as
the charge controller is held by its collector, so stop telegraf first.

## Tell whether data is reaching the database

```
collect --node <file> --poll
```

This only prints; nothing it does writes to the database. If lines print
here with no error, the collector side is fine and the question is telegraf:

```
systemctl is-active telegraf
journalctl -u telegraf -f
```

Watch it for a minute. A failed write is always logged, never silently
dropped, so a `401` or `403` shows up here rather than as a gap nobody can
explain. Full walk-through: [docs/bringup.md](bringup.md), section 5.

If the controller is enabled on this machine and nothing it decides ever
changes, check that its reading cache is writable:

```
ls -ld /run/monitoring/readings
```

If that directory is owned by root because someone ran `collect` by hand
with `sudo`, the service user can no longer write to it, and the controller
is deciding from nothing.

## Readings taken before the clock is trusted

A Pi with no clock hardware comes up with the time it saved last, or with a
reset time, and keeps it until the time synchronisation daemon reaches a time
server. Every line a collector writes carries the time it was taken, and
telegraf stamps a line that carries no time from the same clock, so nothing
on the machine can place such a reading at its true time.

The collectors use the controller's own test of the clock: the clock is
trusted once the daemon has synchronised, or when the clock hardware reads no
earlier than the latest time the controller has trusted. While it is not
trusted, every line still goes out, stamped as before, and carries
`clock_untrusted=1.0`. A trusted line does not carry the field. The field is
the only sign: the collector writes a note to standard error, but telegraf
discards standard error from a collector that exits cleanly, so the journal
does not hold it. A node with no clock hardware needs the time synchronisation
daemon's marker file, `/run/systemd/timesync/synchronized`, or every line it
writes carries the field. Check it on each node after an install.

A point that carries `clock_untrusted` can sit at the wrong time, often in
the outage before the boot or over real readings from before it. Leave such
points out of any figure that depends on when a reading was taken. To find
them:

```
from(bucket: "<bucket>")
  |> range(start: -30d)
  |> filter(fn: (r) => r._field == "clock_untrusted")
```

The readings cache that load control reads is unaffected. It is stamped on
the machine's monotonic clock, which a wrong wall clock does not move.

## Dashboards

[docs/dashboards/cloud](dashboards/cloud) holds the dashboards made by hand
in InfluxDB Cloud, as Cloud exports them. They are a record to compare and
edit against; Cloud is where they are changed until one moves to the
builder.

Cloud's export leaves out which column colours a Mosaic cell. After
importing [load-controller.json](dashboards/cloud/load-controller.json), the
"Load power" cell says its data cannot be shown until that is set: edit the
cell and pick _value as the fill column. Every cell reads the dashboard
variable "pi", which the export does not carry either: create it before the
import, as a query variable listing the node tag's values.

Seven dashboards are kept as files and built by
[docs/dashboards/build.py](dashboards/build.py). Import each in the InfluxDB
web interface: Dashboards, Create Dashboard, Import Dashboard. Each import
makes a dashboard of its own, so delete the old one first. To put all of
them into Cloud with one command, see "Deploy the built dashboards" below.

- [blind1-energy.json](dashboards/blind1-energy.json): the blind's energy,
  described below.
- [pi-health.json](dashboards/pi-health.json): every machine's health and
  the code it last installed, described under "Which code each machine last
  installed".
- [blind1-generator.json](dashboards/blind1-generator.json): the generator
  at the blind. No meter sits on its output, so its charge is what comes
  into the bank through the shunt beyond what the charge controller made, in
  watts and amps, averaged over five minutes. That is a floor. The graphs
  also show the bank's voltage, which steps down when the generator stops,
  the two boxes' and the outdoor temperature and the boxes' humidity, the
  current by pack, the Chins pack's switches, charge, cell spread and
  highest and lowest cell. The top row shows the charge now, the bank volts,
  the hours and energy in the dashboard's range, how long since the
  generator last ran and how long since the Chins pack was balanced at the
  top (its highest cell at 3.45 V or more with every cell within 30 mV, in a
  ten-minute average, looked up over the last year). The table lists each
  run and splits its hours into charging with the cells under 3.45 V,
  balancing at the top and after the balance. The voltage graph also shows
  the charge controller's reading. A five-minute window counts as running
  with 150 W or more of charge beyond solar. It also counts with the
  controller making under 50 W and the bank at 13.8 V or more, which is a
  charger holding a full bank, but only while some charge comes into the
  bank beyond what the controller made. The controller holding a full bank
  in float under a small load makes under 50 W at that voltage too, and then
  all of the bank's charge is its own, so it is not counted. The energy in
  range sums the charge beyond solar of the running windows only.
- [blind1-chins.json](dashboards/blind1-chins.json): the Chins pack from its
  own battery management system. The top row is the newest reading in the
  last hour, so a pack that has stopped answering shows empty rather than an
  old number. The status row shows the pack's charge and discharge switches,
  each alarm its protection word holds (cell or pack over or under volts,
  too hot or too cold to charge or discharge, over current, short circuit,
  a front end chip error, switches locked), the cells it is balancing, and
  how long ago it last answered. A switch reading OFF while an alarm shows
  is the pack protecting itself. The rows below it are top balance, as the
  downstairs controller judges it: the last top balance and the end of the
  push in the browser's time, whether one is due, the push to top balance and
  its hours left, the time left in the hold, and the highest cell and the
  spread against 3.50 V and 10 mV. These read the controller's newest figures
  in the last ten minutes, so they are empty while it is not publishing. The
  Top balance table takes every column from the same publish. Its "hold
  left" says "done" once a hold has completed and still stands. See "Top
  balance for the Chins pack".
- [blind1-victron.json](dashboards/blind1-victron.json): the blind's charge
  controller. The top row is the newest reading in the last ten minutes. The
  controller reports every thirty seconds, so an empty cell means it
  stopped. The status row gives the charge state, the tracker, the error and
  the off reason in words. The "Charge settings" table gives the settings
  the controller reports about itself, and the last absorption time request
  its reader handled, as described under "The charger's absorption time".
  The yield by day comes from the lifetime total, as the daily energy query
  works it out.
- [garage-sok.json](dashboards/garage-sok.json): the garage's packs, one row
  each in the status table, with how long ago each last answered. Every
  device on the rack is a pack, so a pack added there appears with no edit.
- [garage-charge-inverter.json](dashboards/garage-charge-inverter.json): the
  garage's inverter, with whether its newest poll got a reading and its
  newest error, with how long ago that was.

### Deploy the built dashboards

[docs/dashboards/deploy.py](dashboards/deploy.py) puts the built dashboards
into InfluxDB Cloud. It never deploys a dashboard in docs/dashboards/cloud.
It also skips a built dashboard that has the same name as a dashboard in
docs/dashboards/cloud. A deploy overwrites any edit made in Cloud to a built
dashboard.

The command reads `INFLUX_HOST` and `INFLUX_WRITE_TOKEN` from the
environment. It reads no file, and it takes no token from the command line.
Two files on the Pi hold the values. Each file is owned by root, with mode
600:

- `/etc/monitoring/dashboards.env` holds `INFLUX_HOST`, `INFLUX_ORG` and
  `INFLUX_TOKEN`. `INFLUX_TOKEN` is a read token. The deploy does not use
  `INFLUX_ORG` or `INFLUX_TOKEN`.
- `/etc/monitoring/dashboards-write.env` holds `INFLUX_WRITE_TOKEN` only.
  This token can change and delete dashboards.

Do a dry run first. It reads Cloud and asks Cloud what would change. It
changes nothing:

```
cd /opt/monitoring
sudo sh -c 'set -a; . /etc/monitoring/dashboards.env; . /etc/monitoring/dashboards-write.env; exec python3 docs/dashboards/deploy.py --dry-run'
```

Then deploy, and name a directory for the backups:

```
cd /opt/monitoring
sudo sh -c 'set -a; . /etc/monitoring/dashboards.env; . /etc/monitoring/dashboards-write.env; exec python3 docs/dashboards/deploy.py --backup-dir /root/dashboard-backups'
```

To deploy only some of the dashboards, put their file names at the end, for
example `pi-health blind1-chins`.

The command writes one line for each dashboard. The line tells what the
command did, or why it skipped the dashboard. A line that starts with
"applied, but" means that the change is in Cloud and a check after it
failed. A line that starts with "failed to apply" means that the change can
be in Cloud. These lines name the dashboards and the backup file. Look at
the dashboard in Cloud before you deploy again. The exit status is 1 if the
command skipped a dashboard or a step failed. It is 2 if the command line or
the environment is wrong.

For each dashboard, the command does these steps:

- It finds the dashboard in Cloud by its name. If Cloud has no dashboard
  with that name, or more than one, it skips the dashboard. Import a
  dashboard by hand the first time, as above.
- It asks Cloud for a dry run. The dry run must show this one dashboard and
  no other change. If not, the command skips the dashboard.
- Before it changes a dashboard, it exports the live dashboard to a backup
  file. The export must hold this one dashboard, with one chart for each
  cell of the live dashboard. It can also hold the labels on the dashboard,
  and nothing else. If not, the command changes nothing.
- It updates a dashboard in a stack in place. The address of the dashboard
  does not change. The stack must hold only this dashboard, and it must know
  the dashboard by the `metadata.name` in the file. If not, the command
  skips the dashboard.
- It replaces a dashboard in no stack. It applies the file as a second
  dashboard, in a stack of its own. It deletes the first dashboard only when
  the second holds every cell. If the cells do not agree, it keeps the first
  dashboard. The address changes this one time. Later deploys update the
  dashboard in place.

The import by hand in the web interface also works. Delete the earlier copy
first. If the import puts the dashboard in no stack, the next deploy
replaces it once, as above.

**Backups.** The backup files go in the directory that `--backup-dir` names.
The command makes the directory if it does not exist. Without
`--backup-dir`, the files go in a directory under /tmp, and the command
prints a warning. A reboot can clear /tmp, so name a directory to keep the
backups. Only the owner of a backup file can read it. The command prints the
directory, and the line for each dashboard names its file.

To restore a dashboard, import its backup file in the web interface:
Dashboards, Create Dashboard, Import Dashboard. The file holds that one
dashboard, with the labels on it. The import makes a separate dashboard.
Then delete the dashboard that the backup replaces.

A dashboard restored through the web import can carry the metadata name of
the export, not the metadata name of the built file. The next deploy can
then skip it with one of two lines:

- "skipped: Cloud has 2 dashboards named ...". Two dashboards have the same
  name. Delete one copy by hand, then run the deploy again.
- "skipped: stack ... knows dashboard ... as ..., the file as ...". The
  dashboard is in a stack under the metadata name of the export. Delete that
  dashboard by hand. Then import the built file by hand, as for the first
  deploy, and run the deploy again.

**The two files.** To make the write token, open Load Data, API Tokens in
InfluxDB Cloud, and make a custom API token. The token needs read and write
on the dashboards, stacks and templates resources, and read on the raw
bucket and on organizations, as the Cloud token dialog names them. The command gets the
organization's id from the raw bucket. Without the read on organizations, Cloud refuses a change with "read:orgs
... unauthorized".

The deploy command reads both files with sh. Put a value that holds spaces
in single quotes, for example:

```
INFLUX_ORG='My Org'
```

A value must not hold a single quote. Make each file with mode 600 before a
token goes in. This keeps each token off every command line and out of the
shell history:

```
sudo install -m 600 -o root -g root /dev/null /etc/monitoring/dashboards.env
read -s -p "paste dashboard read token: " T; echo
T="${T//[[:space:]]/}"
{ printf 'INFLUX_HOST=%s\n'  '<your host>'
  printf "INFLUX_ORG='%s'\n" '<your org>'
  printf 'INFLUX_TOKEN=%s\n' "$T"; } | sudo tee /etc/monitoring/dashboards.env >/dev/null
sudo install -m 600 -o root -g root /dev/null /etc/monitoring/dashboards-write.env
read -s -p "paste dashboard write token: " T; echo
T="${T//[[:space:]]/}"
printf 'INFLUX_WRITE_TOKEN=%s\n' "$T" | sudo tee /etc/monitoring/dashboards-write.env >/dev/null
unset T
```

## How much energy went into and out of the battery each day

Import [docs/dashboards/blind1-energy.json](dashboards/blind1-energy.json) in
the InfluxDB web interface: Dashboards, Create Dashboard, Import Dashboard.
It shows:

- where the load's power comes from, stacked: loads from the battery, loads
  from solar, and the surplus going into the bank. The lower two add up to
  the load. A window with no reading from either the shunt or the charge
  controller is left out, and the lines run straight across it.
- the state of charge underneath, on the same time axis, so a shed shows
  against the charge that caused it. The Chins's own figure is the one the
  shedding ladder follows. The shunt's is beside it; it counts amp-hours for
  the whole bank and drifts from the packs between full charges.
- the bank's average draw in the dark over the last 24 hours.
- daily energy for the bank (in and out) and for the system (solar and
  load), one flat step per day, and the full daily table.
- the current through each pack: the whole bank from the shunt, the Chins
  from its own reading, and the Weize pair as the difference, since it has
  no meter of its own.
- the **Weize pair** cell. The controller watches the share of the bank's
  current that the packs with no meter carry. While the bank carries 4 A or
  more, it keeps the share over the last 20 minutes. The cell reads NOT
  CARRYING LOAD once the share over the last 20 minutes is under 12%, and at
  least three quarters of them were at 4 A or more. It reads "carrying load"
  again once the share over the last 5 minutes is 20% or more, and at least
  three quarters of them were at 4 A or more. A pack's protection
  can open and leave the bank's voltage normal, so this cell is the one
  place it shows. It holds its last state through hours when the bank carries
  less, and it is empty after a restart until the bank has carried 4 A or
  more long enough to decide. The fields are `pair_share_pct` and
  `pair_quiet`. The node file's `pair_watch` block sets the limits. See
  [monitoring/control/pairwatch.py](../monitoring/control/pairwatch.py).

**Phone alerts.** The controller can send a message to the ntfy app on your
phone when a flag changes. The node file's `alerts` block lists the flags.
Today the only flag is `pair_quiet`: one message when the Weize pair stops
carrying load, and one when it carries load again. To set it up:

1. Install the ntfy app and subscribe to a topic that nobody can guess. The
   topic is the channel's password.
2. On the Pi, write the topic into `/etc/monitoring/ntfy-topic` with
   `sudo install -m 0640 -o root -g telegraf /dev/stdin /etc/monitoring/ntfy-topic`,
   type the topic, and end with Ctrl-D.
3. Nothing is sent until the file holds a topic of letters, digits, `-` or
   `_`, 64 characters at most. A restart or an install does not repeat a
   message that was sent. A flag first seen as clear sends nothing.

A post that fails is tried again after 10 minutes. The post runs on its own
thread, so a dead network does not slow the controller. To add a flag, add a
rule to [monitoring/control/alerts.py](../monitoring/control/alerts.py) and
name the flag in the node file. The messages are the ones the rule holds.
- each pack's share of the bank's current, in percent, left out while the
  bank carries under two amps, and the Chins's share of each day's
  throughput as a flat step. A share above 100 or below 0 means one pack is
  charging the other. The share moves with state of charge, so a fixed
  share is not a sign of trouble by itself.
- what each load draws, as the controller last measured it. The controller
  measures a load as the step in the bank's current when it switches the
  load, with the charge controller reading fresh and showing no charge
  coming in and no other relay switching, and keeps
  the latest figure for each on its card, in the meter's state file. It
  publishes every figure on every pass, so the table reads only the last
  week and a figure stays until a newer one replaces it. A load the node
  file disables still has its figures published, since what it draws does
  not change. A load renamed or taken out of the node file keeps its old
  row until its entry is deleted from the state file and the controller
  restarted, and for up to a week after that, while its last point is
  still in the table's range. Day and night are
  kept apart for the cameras, whose infrared lights draw at night, and a
  switch in twilight is not measured. The far cameras open each window
  five minutes after the near ones, so each group's start is a step of its
  own. The base load is the bank's mean draw over the ten minutes after
  every relay load has been off for ten: the Pi, the network gear and the radios. It is not read while a load
  the node file disables sits at a fail-safe that runs it, as a camera
  branch energized to shed does. The pump is measured as it starts,
  with the inverter that starts just before it. The meter block in the node file names the
  shunt, the charge sources and any load wired around its relay.
  The note beside the table holds values from tests made by hand. Add a row
  to `LOADS_NOTE` in [docs/dashboards/build.py](dashboards/build.py) after
  such a test, since an edit made in Cloud is lost when the dashboard is
  imported again. The query is
  [docs/queries/blind1-loads.flux](queries/blind1-loads.flux), and the
  meter is [monitoring/control/meter.py](../monitoring/control/meter.py).

- **The shunt's reset check.** The shunt counts amp-hours and drifts, so
  its state of charge needs setting to 100% when the bank is full. The
  controller decides when, from readings it already has. The bank reads full
  when the shunt's voltage is above `volts_above`, its current is within
  `amps_within` of zero, and the pack's charge is at `pack_soc_at_least`, all
  on readings no older than `stale_after`. With a `cell_spread` source and a
  `spread_below` limit, the pack's cell voltage spread must also be at or under
  the limit. A pack declares itself full when its highest cell reaches its
  limit and cuts the charge, which can happen while the lowest cells are
  short, so the spread keeps an unbalanced pack from counting as full. After
  it has read full for `hold`, a reset is due whenever the shunt still reads
  under `shunt_soc_below`. The cell "Time the bank has read full" graphs that
  time in minutes. With a `sync` block the controller asks for the reset to be
  made, as described below. Without one the check only reports it, and the
  reset is made by hand in the shunt's app. Pick
  `volts_above` from the voltage the bank holds at the end of a full charge.
  The check also publishes a ceiling for the shunt. The bank cannot hold more
  than the monitored pack's own charge plus every other pack full. The
  battery block's packs give those capacities. `resync_ceiling_pct` is that
  figure. `resync_over_ceiling` is `1.0` when the shunt reads more than
  `ceiling_margin_pct` above it, 2 points by default, for the whole `hold`.
  The ceiling is a limit, not the true charge. The shunt can still read
  high when the other packs are not full. The limit assumes that the monitored
  pack reports its own charge correctly. A pack that reads too low draws the
  ceiling too low, by the pack's share of the bank for each point of error.
  The ceiling reads the pack's percent as published, so a `capacity_ah` on the
  pack's device changes it. The shunt's own capacity must equal the sum of the
  packs' capacities, or its percent and the ceiling are of different totals. The check follows one
  monitored pack only. It draws no
  ceiling when the battery block names none or more than one.

  Two blocks under `resync` let the controller ask for a change to the
  shunt's count. Both leave the request file named by `request_file`, holding
  the percent, the time and the reason. The controller touches no device. The
  shunt's collector reads the file on its next poll and carries the request
  out. The shunt device's `soc_request_file` is the same path, and its
  `soc_record_file` is where the collector keeps what it did. The write is
  the one write the driver can make: the battery state of charge, command
  `E6`. The two blocks must name the same file, and one request waits at a
  time.

  A `sync` block asks for 100 once `resync_due` is set: the bank has read
  full for the whole `hold` and the shunt reads under `shunt_soc_below`. The
  collector refuses a sync unless the shunt reads under 100, reads at least
  13.6 volts, can be cross-checked, and would be raised by no more than 40
  points. A `clamp` block asks for the whole percent at or under the ceiling
  when the shunt has read above it for the whole `hold`. The collector
  refuses a clamp that does not lower the count it just read, one for a
  percent outside 1 to 99, and one that lowers the count by more than 40
  points. A sync wins when both are due.

  For both kinds, the collector refuses a request that is more than ten
  minutes old, one made when the shunt's reading cannot be cross-checked, and
  one made less than twenty hours after the last write of the same kind. A
  sync does not wait for a clamp, and a clamp does not wait for a sync. A
  refused request is removed and the reason published. A write that never
  reaches the shunt is tried again on later polls until the request is ten
  minutes old. A write that was sent counts as made, even if the echo was
  lost. The driver keeps its record before it sends, and sends nothing if the
  record cannot be kept. A damaged record cannot vouch for the twenty hours,
  so requests are refused until it is repaired. The controller withdraws a
  request when its reason has gone, and does not leave a second request of the
  same kind until `retry` (one hour by default) has passed. Take both blocks
  out to report only. The shunt's own field `soc_write_at` is the time of the
  last write, `soc_write_percent` its percent, and `soc_write_refused` the
  reason for the last refusal, published only while it is newer than the last
  write. The shunt's display shows one point under a written percent, as the
  vendor's application does. `resync_clamp_requested_at` is the time of the
  last request of either kind, and `resync_clamp_percent` its percent, which
  is 100 for a sync.
  The check keeps nothing across a restart of the controller, so the bank
  has to read full for the whole `hold` again afterward. A node file with no
  `resync` block does no check. The check is
  [monitoring/control/resync.py](../monitoring/control/resync.py).

- **What a day would use at each shed level.** The cell "Estimated energy
  for a day this long" gives kilowatt-hours for a day as long as today's.
  The rows have names in words. The first is "Normal: nothing shed, no
  irrigation". Then comes each level of the shed ladder, as the override page
  describes it. The controller works the figures out from the load estimates
  and the hours each level allows. It puts each camera group at the level.
  A group with fewer levels stays at its deepest. The levels line up by
  position, not by battery charge. When the node has a push to top balance,
  the last row is "Push to top balance" with the loads it limits. It is
  nothing shed with the push's limits laid over it. A load the push limits
  runs only where the push's level lets it. A load named for auto off with
  the push, such as the recorder, is off in each gap of at least its minimum
  gap in which every load it follows is off. A gap is counted inside the
  day, so one that goes on past midnight counts from midnight.

  The base load runs all day. A camera branch draws its night figure between
  sunset and sunrise. The pump, the fans and the heaters are not counted.
  A load wired around its relay is part of the base load. A camera branch
  that the node file turns off, but that its wiring leaves running, counts
  at every level. A branch with only a day figure, or only a night figure,
  uses that figure for the whole day. The estimate then reads low or high
  until both are measured.

  Amp-hours become kilowatt-hours at 13.2 V, as in the load estimates table.
  The controller publishes nothing until the base load and every camera
  branch have a measured figure. It also publishes nothing while the clock
  is not trusted. The dashboard reads only the last half hour. So the table
  and the cell "Day length" go empty about half an hour after the controller
  starts to withhold the estimate.

  The table and the cell are also empty when `published_age_seconds` is more
  than ten minutes. The collector keeps republishing the last document of a
  stopped controller with a fresh stamp. That age is what shows the stop. The
  cell "Day length" gives the hours between sunrise and sunset that the
  figures assume.

  The cell "Load, last 24 hours" is what the loads actually used: the charge
  controller's yield less what the bank kept. You can set it against the
  rows. It shows nothing unless the shunt and the charge controller both
  have readings with no gap of more than 15 minutes between two of them.
  The check covers the same steps that the cell adds up, including the step
  that crosses the start of the 24 hours. Each meter also needs a first and
  a last reading within 15 minutes of the ends of the 24 hours.

  A gap that spans a change of direction files energy on the wrong side.
  A partial day of yield set against a whole day of bank energy gives a wrong
  figure.

  The cell also shows nothing when the bank took in more charge than the
  charge controller made, within 50 Wh. Another charger ran in that case, such
  as a generator, and the sum would read low or negative. A shorter run that
  stays under the yield is not caught. The cell then reads low by that
  charger's energy.

  The query for the table is
  [docs/queries/blind1-estimates.flux](queries/blind1-estimates.flux), and the
  estimate is
  [monitoring/control/estimate.py](../monitoring/control/estimate.py).

The supply and state of charge graphs follow the dashboard's time range. The
daily cells start at the midnight on or before the range's start and run
through today. The
night draw and the load over the last 24 hours always cover those 24 hours,
and the load estimates the last 7 days. Pick 24 hours for the supply graph
and 7 days for the daily ones. A range reaching back past the bucket's oldest
data makes the first day a part day.

The daily cells are
[docs/queries/blind1-daily-energy.flux](queries/blind1-daily-energy.flux),
started from the dashboard's range. After changing that query, rebuild the
dashboard, delete the old one, and import it again; each import makes a
dashboard of its own:

```
python3 docs/dashboards/build.py
```

The daily table gives one row per local day, in watt-hours unless the name
says otherwise. The last row is today so far.

The shunt sits where the battery bank joins the rest of the system. Solar
that feeds a load directly never crosses it. So the shunt tells what the bank
did, and the charge controller is needed to tell what the loads used.

| Column | Meaning |
|---|---|
| `bank_in_wh` | Energy into the bank through the shunt, heater draw included. |
| `bank_out_wh` | Energy out of the bank through the shunt. |
| `bank_net_wh` | `bank_in_wh` less `bank_out_wh`. Heater energy is in it but is not stored, so on a cold day it reads high. |
| `ah_net` | The change in the shunt's remaining capacity. A cross-check on the sign of `bank_net_wh`. It flattens while the shunt is clamped at full or empty. A sync or a clamp of the shunt's count sets the remaining capacity in one step, and that step is in the day's `ah_net` as if the bank had taken or given that charge. A day with a sync or a clamp reads off from `bank_net_wh` by the size of the change. |
| `solar_wh` | The charge controller's production, from its lifetime yield. |
| `load_wh` | Everything the loads used: `solar_wh` less `bank_net_wh`. Includes the wiring loss between the controller and the shunt. Leaves out heater energy. Blank on a generator day: the generator charges the bank through the shunt and not through the controller, so its energy would count as load. |
| `direct_solar_wh` | Solar the loads used without it crossing the shunt: `solar_wh` less `bank_in_wh`, held at zero. |
| `other_charge_wh` | `bank_in_wh` less `solar_wh`, held at zero. At least what came into the bank from something other than the controller, which is the generator on a day it ran. It is a floor, because charge the loads took directly from the generator is in no meter. A day with more than 500 Wh of it is a generator day. A short run on a sunny day can stay under that, because the solar the loads took directly hides it. Only a watt-hour meter on the generator's output gives the generator's figure itself. |
| `est_load_wh` | `load_wh` on an ordinary day. On a generator day, the mean `load_wh` of the ordinary days in the table, as an estimate. Today and any day with under 90% shunt coverage are left out of the mean. `NaN` when the table has no ordinary day. |
| `night_load_wh` | Energy out of the bank while the controller produced nothing. A stretch with no shunt readings is left out, since it could hold daylight. |
| `night_hours` | How long the controller produced nothing. An overcast day is not night. |
| `night_avg_w` | `night_load_wh` over the time its readings cover: the load's average draw in the dark. A gap leaves out its energy and its time together, so it does not pull the average down. A step the shunt reads as charging, such as a charger running at night, is left out of both in the same way. |
| `solar_wh_check` | The controller's output power, summed from its snapshots. It should land close to `solar_wh`. A large gap means missing controller readings. A controller outage across midnight puts its yield on the later day. |
| `shunt_coverage_pct` | Shunt readings received, of one a minute in the day so far. The day is the real local day, 23 or 25 hours long when the clocks change. Well under 100 means the day had a gap. The energy across a gap is kept, but all of it is filed in the direction of the reading that ends the gap, and on that reading's day. |

A day's `load_wh` is what the loads drew at that day's state of charge. The
shedding ladder cuts the cameras and the recorder as the charge falls, and a
scheduled irrigation start needs the charge controller to have been in
absorption or float within the last six hours. A start that fails the check
is skipped, so a sunny day's load overstates what a dark spell draws. A run
started by hand skips the check.

## Which code each machine last installed

Every install leaves a record in `/var/lib/monitoring/installed.json`, and
the host device publishes it with each reading:

| Field | Meaning |
|---|---|
| `code_commit` | The commit installed, abbreviated. `unknown` when git could not read the checkout. |
| `code_branch` | Its branch. `HEAD` when the checkout was not on a branch, `unknown` when git could not read it. |
| `code_commit_time` | When that commit was made, in epoch seconds. |
| `code_dirty` | `1.0` when the checkout had local changes at install, so what was installed is not exactly that commit. `0.0` when it had none, `-1.0` when git could not read it. |
| `code_installed_time` | When the install ran, in epoch seconds. |

A machine with no record publishes none of these until an install writes
one, and an install that stops partway removes the record, so
none are published until an install finishes. A dashboard showing the latest
value of each still shows the previous install's for as long as it looks
back: a week in the health table, an hour in the query below. When the
commit reads `unknown`, a commit time beside it is from an earlier install.

The record says what was last installed, which is not always what runs. The
collectors telegraf runs on a schedule, the override page and the Wavlink
repair start fresh from the checkout each time, so after a pull they run the
pulled code at once, before any install. The controller and the collectors
that stay running keep the code they started with until something restarts
them, which an install does. So after an install every process runs the
installed commit, and a pull without one leaves the record behind the disk.

[docs/dashboards/pi-health.json](dashboards/pi-health.json) shows every
machine at once: a table of each one's latest readings, how long ago it last
reported, and the code it last installed, with graphs of temperature, load, memory,
swap, disk and uptime under it. It finds machines by their host readings, so
a machine added later appears on it by itself. Import it the same way as
the energy dashboard. A machine that has not reported for a week drops off
the table.

The code columns as a query of their own:

```
host = from(bucket: "raw")
    |> range(start: -1h)
    |> filter(fn: (r) => r.device == "host" and r._field =~ /^code_/)
    |> last()

text = host |> filter(fn: (r) => r._field == "code_commit" or r._field == "code_branch")

times = host
    |> filter(fn: (r) => r._field == "code_commit_time" or r._field == "code_installed_time")
    |> map(fn: (r) => ({r with _value: string(v: time(v: int(v: r._value) * 1000000000))}))

dirty = host
    |> filter(fn: (r) => r._field == "code_dirty")
    |> map(
        fn: (r) =>
            ({r with _value: if r._value > 0.5 then "yes" else if r._value < -0.5 then "unknown" else "no"}),
    )

union(tables: [text, times, dirty])
    |> group(columns: ["_measurement", "node"])
    |> pivot(rowKey: ["_measurement", "node"], columnKey: ["_field"], valueColumn: "_value")
    |> group()
    |> keep(
        columns: [
            "_measurement",
            "node",
            "code_commit",
            "code_branch",
            "code_commit_time",
            "code_dirty",
            "code_installed_time",
        ],
    )
```

## Sound is off on every node

The install masks PipeWire and its session manager, wireplumber, for every
user. wireplumber follows every Bluetooth scan and connection the pack and
shunt readers make, and its memory grows with them until the kernel kills it
or the machine stops answering. Nothing here plays sound.

To have sound back on a node:

```
sudo systemctl --global unmask pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service filter-chain.service
```

Then reboot, so every session starts them. The next install masks them
again.

## What to do when telegraf is down

```
systemctl status telegraf
journalctl -u telegraf -n 50
sudo systemctl restart telegraf
```

If it restarts and then stops again, or runs with nothing reaching the
database, check the credentials file's ownership. Telegraf fails silently
on the wrong one:

```
ls -l /etc/monitoring/influx.env
```

Expect `root:telegraf`, mode `640`. The telegraf unit reads the file as
root, so a file that is `root:root` with mode `600` also works for the
environment path. Another reader of the file needs the group and the mode.
A telegraf that reads a configuration file it cannot open logs one
permission line and sends nothing.

## When the blind's Wavlink has lost its settings

The blind's Wavlink can return to factory settings when its power fails. It then
broadcasts WAVLINK-N instead of blind1, and everything behind it drops off the
network. The downstairs Pi checks for this every five minutes and repairs it by
uploading a saved copy of the settings.

It acts only when blind1 is absent and WAVLINK-N is present on that unit's radio
address, at two checks in a row. It makes at most three attempts a day, at least
30 minutes apart.

```
sudo /opt/monitoring/bin/wavlink-recover status          # what it has tried
sudo /opt/monitoring/bin/wavlink-recover check --dry-run # what it would do
sudo /opt/monitoring/bin/wavlink-recover reset-attempts  # allow more attempts
journalctl -u monitoring-wavlink-recover -n 50
```

Before working on the Wavlink by hand, stop both the timer and any check already
running, or a repair can run while you are in the middle of it. Stopping a repair
this way records it as one failed attempt. Start the timer again when you finish.

```
sudo systemctl stop monitoring-wavlink-recover.timer monitoring-wavlink-recover.service
sudo systemctl start monitoring-wavlink-recover.timer
```

The configuration is /etc/monitoring/wavlink-recover.yaml, and the settings file
it names came from this unit. Both are root-only and neither is in this
repository. Take a fresh export after any change to the Wavlink. Never upgrade
this unit's firmware: it runs a custom build.

## A node with two ways out

A node can have a cable to one router and a wireless link to another. The kernel
prefers the cable while it has a link, even when the router behind it passes
nothing. A node with /etc/monitoring/uplink.yaml checks both ways out every
minute. It pings through each one on its own. After three dead checks in a row on
the preferred way, it raises that route's metric by 1000, so the other way wins.
It keeps the route and keeps testing it. After three live checks in a row it
takes the 1000 off again. If both ways are dead it changes nothing.

The wireless side needs its network saved on the node first. Add it with
wpa_supplicant, or with NetworkManager on a node that has it. The password is
entered on the node and is not kept in this repository. deploy/uplink.yaml.example
lists the keys. Every key is optional.

```
sudo /opt/monitoring/bin/uplink status          # counters and default routes
sudo /opt/monitoring/bin/uplink check --dry-run # what a check would do
journalctl -u monitoring-uplink -n 50
```

This helps only when the preferred router is the fault. When the internet itself
is down, both ways are dead.

## What to do when a Pi will not boot

Check power first: a brownout that drops a Pi mid-write is a far more common
cause than a dead card. If the card itself is suspect, move to a spare card,
image it, and bring the machine back up with the install script, which is
safe to run again:

```
sudo /opt/monitoring/deploy/install.sh <site> <node>
```

It relinks `/etc/monitoring/node.yaml`, reinstalls telegraf's inputs, and
leaves any credentials already on the card untouched. It does not refuse to
finish because one sensor failed its check; a dead five-dollar sensor must
never be the reason a site stays dark.

---

## Irrigation draw

Measured at the shunt as the change in battery current, with the inverter on
and everything else steady. The shunt sees the whole bank, so each figure is
the step from the reading just before, not a reading of its own.

| State | Step in battery current | About |
|---|---|---|
| Inverter on, idle | 0.8 A | 10 W |
| Pump moving water | 44.7 A, steady | 600 W |
| Pump start | 56 A for one reading | |
| Pump running dry | 16.1 A, steady | 215 W |

Dry is about a third of wet, so a step under 30 A once the pump has started
means a dry pump or a lost prime. The pump drew nothing for its first few
seconds on one run, so a check waits for that before it judges.

## Which GPIO pin drives which load

| Machine | Load | GPIO | Physical pin | With no signal at all |
|---|---|---|---|---|
| blind1 / downstairs | cameras near | 27 | 13 | running (normally closed) |
| blind1 / downstairs | cameras far | 23 | 16 | running (normally closed) |
| blind1 / downstairs | nvr | 10 | 19 | running (normally closed) |
| blind1 / downstairs | irrigation: inverter | 25 | 22 | off (normally open) |
| blind1 / downstairs | irrigation: pump | 22 | 15 | off (normally open) |
| blind1 / downstairs | cpu fan | 24 | 18 | off (normally open) |
| blind1 / upstairs | cpu fan | 24 | 18 | off (normally open) |
| blind1 / upstairs | vent fan | 26 | 37 | off (normally open) |
| garage | cpu fan | 18 | 12 | off (normally open) |
| garage | battery heating | 22 | 15 | off (normally open) |

Of these, the two camera groups, the recorder, the CPU fans, the vent fan
and battery heating are load types the controller drives. Irrigation is declared
and deliberately held back, disabled in the node file. The garage's fan and battery heating are
disabled in the node file too, because their relays are not wired.

## Battery heating

The heater is decided by these rules, in this order. The `reason` field says
which one applied and, when it stayed off, which gate stopped it.

1. **Hard stop.** Any fresh sensor at or above `any_sensor_above_f` turns it off
   at once, past every timer. It holds until that sensor reads below the limit,
   so a sensor that goes quiet while hot keeps the heat off until a reboot. A
   `control override` to on does not get past this.
2. **Ordinary heat.** The coldest fresh sensor at or below `coldest_below_f`, with
   panel voltage above `above_volts`. With no fresh panel voltage reading, it
   heats on temperature alone. It stops at or above `coldest_above_f`, or when
   a fresh panel voltage reading falls to `above_volts` or less. Between the two bounds it does
   what it was last commanded to do. Each change waits out `heat_dwell` or
   `stop_dwell`.
3. **Preheat.** Within `lead` before sunrise, a cold pack heats with no
   production, if the clock is trusted, every charge reading is fresh with the
   lowest above `soc_above_pct`, and the forecast is fresh and above its
   threshold.
4. **No temperature to trust.** With every sensor stale, or two further apart
   than `max_disagreement_f`, it heats on production alone as the plain heater
   did, bounded by the snap-disc cutout. With every sensor stale and production
   unread too, it heats by default. With sensors that disagree and production
   unread, it is off.
5. **Charge floor.** Optional. While the lowest fresh charge reading is below
   `below_pct`, none of the rules above heat unless the heat is confirmed:
   fresh temperatures that agree, cold enough to heat, and panel voltage above
   `above_volts`. A charge reading that is stale or missing does not hold the
   heat back.

`max_run_per_day` caps all of that together, per local day, or per rolling 24
hours while the clock is untrusted. `cooldown` is the off time after a run ends,
and `min_off` still applies. An operator's force on gets past the cap and the
cooldown, and the time it runs still counts. The count is kept in tmpfs, so a
reboot starts it again from zero. The shedding switch does not touch this load.

The tape probably has a thermostat of its own, so `powered` at `1.0` says what
was commanded, and the tape drawing nothing then is normal, not a fault. Nothing
reads the draw back.

The forecast comes from the `open_meteo` device, which needs the internet and
calls the service at most once an hour. If it fails it publishes `ok=0.0` with
the reason, and its last good reading goes on aging in the cache, so a forecast
past its `stale_after` stops preheat and nothing else.

## The charger's absorption time

The charger holds its absorption voltage for up to its absorption time
limit. Then it drops to float. The absorption time manager sets that limit.
It asks for a long hold, 8 hours, while the pack is not full or a top balance
is due. It asks for a short hold, 2 hours, when the pack is full and no top
balance is due. A long hold gives the cells time to reach the top and to
balance there. A short hold keeps a full pack off the absorption voltage.
The manager runs only when the control block of the node file configures
it.

**Where it is set.** The `absorption` block goes under `control` in the
node file, beside the `balance` block it needs. The blind's is:

```
absorption:
  source: {device: bms, field: state_of_charge_pct}
  stale_after: 10m
  charger: mppt
  request_file: /var/lib/monitoring/absorption-request.json
  switch_file: /var/lib/monitoring/absorption-switch.json
  state_file: /var/lib/monitoring/absorption-state.json
  long_hours: 8
  short_hours: 2
  long_below_pct: 95
  short_at_pct: 98
```

- `source` is the state of charge. It must be the one a shed ladder reads,
  so the manager and the ladders act on one figure. `stale_after` is how old
  a reading may be and still count. It defaults to 10 minutes.
- `charger` names the charger's device. Its driver must be `vedirect` and
  its mode `resident`, because only the resident collector carries out a
  request. Its `request_file` must be the same file as this block's. The
  device must also name a `record_file`. That file is the device's
  parameter, and it has no default.
- `switch_file` holds the off switch. `state_file` holds the target, when it
  last changed, the last request id and the count of failed requests, so a
  restart keeps them.
- `request_file`, `switch_file` and `state_file` default to the paths above.
  With the device's `record_file`, they must be four different files. None
  of them may be the overrides file, `/var/lib/monitoring/switches.json`, or
  the top balance record, `/var/lib/monitoring/top-balance.json`. Paths are
  compared once normalised, so `/var/lib//monitoring/x.json` and
  `/var/lib/./monitoring/x.json` are the same file as
  `/var/lib/monitoring/x.json`.
- `long_hours`, `short_hours`, `long_below_pct` and `short_at_pct` default to
  the values above.
- The controller does not start with a block it cannot use. It says why,
  as for any other fault in the node file. The install reads the block with
  a dry run of the controller before it restarts any service. If the
  controller refuses the block, the install stops and says why, and a
  controller that runs keeps the block it started with.

**What it writes.** The controller touches no device. It writes a request
file that holds an id, the hours, the boot id and the monotonic clock:

```
{"id": 12, "absorption_time_hours": 8.0,
 "boot_id": "3f2a...", "monotonic": 81234.5}
```

The boot id and the monotonic clock say when the request was written. The
charger's collector holds the serial port. It reads the file about once a
second and carries out the request. On the blind, the `mppt` device's
`request_file` names the file,
`/var/lib/monitoring/absorption-request.json`. Its `record_file`,
`/var/lib/monitoring/absorption-write.json`, is where the collector keeps the
id it last handled and the result.

**The rules.** The manager decides the target from the pack's state of
charge and from whether a top balance is due.

- Long when the pack reads under 98% or a top balance is due. A push to top
  balance that runs counts as a top balance due.
- Short only when the pack reads 98% or more, no top balance is due and no
  push runs.
- A target that is set goes long only under 95%. Between 95% and 98% it
  stays as it is, so a charge that hovers near 98% does not flip it.
- The target changes at most once in six hours.
- With no reading of the charge or of the balance, nothing changes.

**Each pass.** The controller runs the manager once in each pass. It does
nothing, and keeps the target as it was, in these cases:

- The manager is off.
- The clock is not trusted.
- The charger reads a battery type other than 255, user defined.
- No reading of the charge is fresh, or it is not from 0 to 100.
- The top balance tracker gives no answer.
- The controller makes a dry run.

Otherwise it decides the target by the rules above. It leaves a request in
these cases:

- The target changes. A request is left whatever time the charger reads.
  The collector skips a time the charger already holds.
- There is no target yet, on the first pass with no state file, and the
  charger does not read the target's time. When a charger reading from the
  last 10 minutes already holds the time, within 0.02 hours, the target is
  kept with no request, and its six hours start.
- The charger reads another time than the target, and no request for the
  target stands that is younger than the wait. The wait is one hour. So a
  request that the collector skipped or never saw is asked again once an
  hour.
- While the collector reports the requests for the target failed, the wait
  doubles with each failure in a row: 2 hours after the first, then 4, 8
  and 16, and 24 hours at most. So a charger that keeps refusing a write is
  asked about 6 times in three days, not 73. The count starts again when a
  request is not reported failed, when the target changes, and when the
  manager is turned off and on, which withdraws the request.

A charger reading older than 10 minutes counts as none. The controller then
does not ask again for the same target, and it still asks for a changed
target. With no charger reading, the battery type is not known either. A
request is then left on a change even under a preset, and the collector
skips it, because it reads the battery type from the charger itself.

After the first pass, the "Absorption manager" table shows the target. If
the charger already held it, "in step" is yes and "request" is empty, since
no request was left. If a request was left, "request" counts from 0
minutes and "in step" is no until the collector writes the time and reads
it back.

Each request id is one above every id known: the request file, the
collector's record, the charger's `cfg_write_id` and the state file. So
ids keep going up across a restart. The target is kept only once its
request stands. A request that cannot be written is reported once in the
controller log, and the next pass tries again. A restart keeps the target
and the time of the last change, so the six hours still hold. A reboot
keeps the target. The time of the last change is on a clock that starts
again at each boot, so after a reboot the next change is not held.

**The off switch.** The override page has a box, "Set the absorption time".
Untick it to turn the manager off. Tick it to turn it on. From a shell:

```
sudo control absorption off
sudo control absorption on
sudo control absorption status
```

Status shows whether the switch is on, the target in the state file, and,
from what the controller published in this boot, the time the charger
reads, the last result, the reason and the age of the last request. The
page writes one line to its log for each change of the switch, such as
`control-page: 192.168.1.20 /absorption state=on`:

```
journalctl -u monitoring-control-page -n 50
```

A missing switch file reads as on. A damaged switch file reads as off, and
so does a switch file whose `enabled` is not `true` or `false`.
Turning the manager off writes the switch first. Then it removes the
request file, so a request that waits is not carried out. Each time the
controller writes a request, it reads the switch again, also when the
write fails. If the switch went off, the controller removes the request.
Each pass that reads the switch off removes a request that is still on the
card, whatever else the pass can judge, so a removal that failed is tried
again. A removal that keeps failing is reported once in the controller log.
So once the manager is off and a controller pass in progress has ended, no
request stands. Off does not undo
a Set. Off leaves the charger at the last time written, until it is changed
by hand or the manager is on again and asks for another.

**The limits in the collector.** The collector enforces these limits,
whatever the request says.

- It writes the absorption time and nothing else. The only Set frame the
  driver can build names that one register. A request that names anything
  else is refused.
- The time must be from 1 to 10 hours. Any other time is refused.
- It sends at most one Set in ten minutes. It sends none in the first ten
  minutes after the collector starts. A request that comes in that time
  waits. A later request replaces one that waits. A request is withdrawn
  when its file is removed.
- When a request is due, the collector asks the charger for the battery
  type and the absorption time, and decides only on those answers. The
  settings it reads every ten minutes are not used for this, because they
  can be up to half an hour old. While an answer to an earlier Get of
  either could still come, the check waits, for up to 30 seconds, so the
  answers it takes are to its own Gets.
- It sends the Set only for battery type 255, which is user defined, and an
  absorption time at least 0.02 hours from the request. If not, it skips the
  request. Under a preset the charger echoes a Set but does not apply it.
- If the charger does not answer within two seconds, the request is
  skipped.
- Just before the Set, it reads the request file again. If the file holds
  another request, the first is not sent, and the other is handled next. If
  the request was written more than an hour before, or in another boot, it
  is skipped. A request does not outlive the controller that wrote it.
- The age of a request is measured on the monotonic clock. That clock does
  not step when the wall clock is set, so a fresh request stays fresh after
  the clock syncs. It starts again at each boot, so a request from another
  boot has no age that can be told. A request without a boot id or a
  monotonic stamp is refused.
- After the Set, it checks the charger's echo and reads the register back.
  Each has two seconds from the Set. A write that is not confirmed is
  failed. It is not sent again for the same id.
- It handles each id once, and only an id above the last one it handled. A
  request with a lower or equal id is ignored, and the log says so once. A
  refused request does not use up its id, so a corrected request can carry
  the same one. The highest id is 2^53, which is 9007199254740992. Once that
  id is handled, no request is taken until the record is removed.
- The record keeps the last id across a restart. If the record cannot be
  kept, no Set is sent. For refused and skipped requests, the record is
  written at most once in ten seconds, with the last outcome.
- A record is damaged when it cannot be read, or when it lacks one of its
  keys: `handled`, `id` and `result`. The collector then takes the first
  request it reads with a usable id as handled, whether it is there when
  the collector starts or comes later. It skips that request without a Set
  and records it. It takes a request with a higher id after that as usual.
  So while the controller's ids rise, a request whose write failed is not
  sent a second time. A request in that window with a usable id and a time
  the collector would refuse is also recorded as skipped, not refused, so
  it uses up its id.
- A request file that cannot be read is read again about once a second,
  until it can be. The log says so once for each version of the file.

**See the result.** On the Victron dashboard, the "Charge settings" table
shows "absorption h", which is `cfg_absorption_time_h` as the charger reads it
back. "write id" is `cfg_write_id`, the id of the last request handled, or
-1 for a request that named no usable id. "write result" is
`cfg_write_result`: 1 written, 0 failed, -1 refused, -2 skipped. The
collector reads every setting every ten minutes, and again just after a
write. It also writes one line for each request it handles to the telegraf
log:

```
journalctl -u telegraf -n 50
```

The "Absorption manager" table, on the same dashboard, shows what the load
controller published about the manager in its newest pass: whether it is
on, the target, the time the charger reads, whether they are in step, the
last result in words, the reason, and how long ago the request on file was
left. The reason says why the target is what it is, such as "long: top
balance due", or why the manager does nothing, such as "clock untrusted".
The table is empty when the controller has not published for 10 minutes.

**Clear the channel.** The collector reads its record when it starts. To
clear the last id it handled, remove the record file and restart telegraf.
The collector then takes any id again. The controller's ids do not start
again: they continue above the last id in its state file and in the request
file. The collector takes the request in the file, if there is one, as not
handled. It judges that request again under every rule above: it waits for
the first ten minutes, it is skipped if it was written more than an hour
before or in another boot, and it is skipped if the charger already holds
its time.

```
sudo rm /var/lib/monitoring/absorption-write.json
sudo systemctl restart telegraf
```

To start the ids again from 1, which is the way on after id 2^53, remove
the state file as well, with the manager off and the controller stopped.
Off removes the request file. The controller keeps its state in memory, so
it must be stopped before the file goes. The collector keeps the last id it
handled in memory too, so removing the request and record files starts the
ids again only once telegraf restarts. While the controller is stopped,
every load is at its wired fail-safe. The first pass after this decides the
target again.

```
sudo control absorption off
sudo systemctl stop monitoring-control
sudo rm /var/lib/monitoring/absorption-state.json
sudo rm /var/lib/monitoring/absorption-write.json
sudo systemctl restart telegraf
sudo systemctl start monitoring-control
sudo control absorption on
```

**Put the charger back on its preset.** Open the charger in VictronConnect.
In its battery settings, choose the lithium preset in place of user
defined. The "Charge settings" table then shows battery type 8. The
collector then skips every request, because the charger is not user defined.
The manager also leaves no request while the charger reads battery type 8.
Turn the manager off as well, so that it leaves none when the charger's
reading is missing:

```
sudo control absorption off
```

**Why only the absorption time.** The voltages, the charge current and the
battery type stay as they were set by hand. A wrong voltage can overcharge
the pack. A wrong absorption time from 1 to 10 hours does not raise the
voltage. The charger holds the same voltage, only for longer or shorter. One
register and one range keep small what a fault in the controller can do to
the charger.

## Published fields, per load

Every load the controller drives is its own point, carrying the device's
tags and a `load` tag naming the load, such as `load=cameras_near`. The field
names are the same for every load, so one chart over `powered` repeats over
loads and a table over all loads needs no column per load. A load added to
the node file needs no panel edited.

| Field | Meaning |
|---|---|
| `powered` | `1.0` if the load has power right now, `0.0` if not. Read this, not `level`, to know the load's actual state. |
| `level` | Whether the relay's coil is energized: `1.0` energized, `0.0` not, whichever voltage on the pin does it. Opposite of `powered` on a normally-closed load such as the cameras. |
| `shed_level` | How many tiers are currently latched. `0` is nothing latched. |
| `reason_code` | Which kind of rule decided this pass, as a number. Table below. |
| `reason` | The same decision in words, with the number it compared. |
| `decided_on` | That number by itself, for a quick look or a graph. Absent, not zero, when no value informed the decision, so a query must allow for it being missing. |
| `schedule_suspended` | `1.0` if a latched tier's schedule could not be judged because the clock is not trusted. |
| `floor_latched` | `1.0` while a voltage floor holds this load off. It stays `1.0` after the reading has climbed back above the shedding bound, until it clears the restoring bound. `0.0` otherwise, including on a load with no floor. |
| `floor_latched_by` | Which source holds the floor, as `device.field`, such as `bms.cell_min_volts`. Only that source can release it, so this is the number to watch. The one exception: a source marked `fallback` speaks only while the primary sources cannot be read, and once a primary reads again it judges a shed a fallback took. Absent while `floor_latched` is `0.0`. |
| `level_changes` | How many times the level on this load's pin has changed since the machine booted. A counter, not a state: two changes are one cycle of the load, so "how many times did the recorder cycle today" is half the difference between its values at the two ends of the day. It is kept in tmpfs with the rest of the controller's state, so it survives a restart of the service and starts again at zero on every boot; a reboot inside the day shows as the count dropping back to zero. A drive that energizes the relay counts, and so does one that releases it. A restart of the service while the relay was energized counts twice, because the relay drops when the service stops and is energized again when it starts. A decision that never reached the pin does not count. A force off set and cleared before any reading reached the controller counts, because it was driven. Not to be confused with a battery's `cycles`, which counts charge cycles. |

An irrigation load is two points: `load=irrigation` for the pump and the run,
and `load=irrigation.inverter` for the inverter. The first also carries:

| Field | Meaning |
|---|---|
| `phase` | `0` idle, `1` starting, `2` running, `3` stopping. |
| `amp_hours_today` | The pump's draw today, counted from the shunt. |
| `failed_starts_today` | Failed starts today. Three lock it out until the next day. |
| `locked_out` | `1.0` while it is locked out. |

A few fields describe the controller itself, not any one load. They are on
the point with no `load` tag:

| Field | Meaning |
|---|---|
| `clock_synced` | `1.0` if the clock is trusted this pass. |
| `clock_reason` | Why it is, or is not. |
| `passes` | How many decision passes the controller has made since it started. |
| `loop_monotonic` | Its own uptime clock, in seconds. Not a wall time. |
| `resync_readings_fresh` | `1.0` when every reading the shunt reset check needs is fresh: the four named under `sources`, and the cell spread when one is named. `0.0` means the check cannot see the bank, which reads the same in the full and due fields as a bank that is not full. Only on a node with a `resync` block. |
| `resync_full_seconds` | How long the bank has read full, in seconds. `0.0` when it does not. |
| `resync_due` | `1.0` while the bank has read full for the hold and the shunt still reads under its limit. |
| `state_of_charge_pct`, `bms_state_of_charge_pct`, `capacity_offset_ah` (the pack) | With `capacity_ah` and `rated_ah` set on the pack's device, `state_of_charge_pct` is worked out from the pack's remaining amp-hours less the excess of `rated_ah`, or of the pack's reported rating if that is larger, over `capacity_ah`, as a fraction of `capacity_ah`, held from 0 to 100. The pack's own percent is `bms_state_of_charge_pct`, and the amount taken off is `capacity_offset_ah`. Absent when the pack gave up its amp-hours or its rating. `capacity_rating_changed` is 1 when the pack reports a rating other than `rated_ah`, and the larger of the two ratings is then taken off, because what the pack did with its count is not known. The figure can read low but not high until the node file is corrected. That holds for one change of rating between full charges. Two changes with no full charge between them can read high. The figure also reads high by the shortfall when the pack declares itself full early, on a high cell, while its low cells are short, since the pack then restarts its count at the rating. The figure is worked out from one fixed capacity, `capacity_ah`. It reads low after the pack counts up from its low cutoff, until the pack next declares itself full. It can read high when the pack is cold, because cold cells deliver fewer amp-hours than that fixed capacity. |
| `resync_ceiling_pct` | The most the bank can hold, in percent, from the monitored pack's charge and the capacity of the other packs. Absent without a fresh pack and shunt reading, or when the battery block does not name exactly one monitored pack and a capacity for every pack. |
| `resync_clamp_percent`, `resync_clamp_requested_at` | The percent in the last request to change the shunt's count, 100 for a sync, and when it was left. Absent without a `sync` or `clamp` block, or before the first request since the controller started. |
| `resync_over_ceiling` | `1.0` while the shunt has read above the ceiling by more than the margin for the whole hold. Absent when the ceiling is absent, so read it with `resync_ceiling_pct`. |
| `resync_due_at` | The epoch seconds at which a reset last became due, stamped once the clock is trusted, counted back to the pass the reset became due on. Absent until a reset has been due since the controller started. |
| `guard_zone` | The low-battery guard's zone: `0` open, `1` limited, `2` closed. Absent on a node with no guard. |
| `guard_charge_pct`, `guard_charge_source` | The charge the guard read, and whether it came from `pack_soc` or `shunt_soc`. Absent when no reading is fresh. |
| `guard_brief_left_seconds`, `guard_brief_wait_seconds` | Seconds left in a brief override, and seconds until the next one can start. |
| `est_ah_normal` | The amp-hours a day as long as today's would use with nothing shed and no irrigation. Only on a node with a load meter, only with a trusted clock, and only once the base load and every camera branch have a measured figure. |
| `est_ah_1`, `est_ah_2`, and so on | The same day with every camera group at the first, second, and later level of its shed ladder. |
| `est_text_1`, `est_text_2`, and so on | What each of those levels does, in words, as the override page says it. |
| `est_day_hours` | The hours between sunrise and sunset that the estimates assume. |
| `runway_ok` | `1.0` when the look-ahead has a plan, `0.0` when it has none: the forecast is stale or about another day, no charge reading is fresh, or the day estimate has no figures yet. Absent on a node with no `runway` block. The other `runway_` fields are present only when this is `1.0`. |
| `runway_charge_pct` | The bank charge the look-ahead started from. |
| `runway_low_pct_normal`, `runway_low_pct_1`, and so on | The lowest charge the bank reaches at a coming sunrise over today and the next two days, with nothing shed and at each shed level. |
| `runway_pick`, `runway_pick_text` | The lightest level whose lowest charge stays at or above the floor plus the margin, and what it does in words. `0` is nothing shed. |
| `runway_shortfall` | `1.0` when no level keeps the floor and the margin. Then `runway_pick` is the deepest level, and its lowest charge says how far short it falls. |
| `runway_solar_ah_0`, `runway_solar_ah_1`, `runway_solar_ah_2` | The amp-hours the forecast gives the bank: what is left of today, tomorrow and the day after. Compare each with the Victron's yield for the day to check the panel factor. |
| `last_balance_time` | The epoch seconds of the last top balance. Absent while none is recorded. Only on a node with a `balance` block, like every field to `push_hours_left` below. |
| `balance_days_since` | The days since the last top balance. Absent while none is recorded or the clock is not trusted. |
| `balance_due` | `1.0` when a top balance is due: the last one is more than 15 days ago, or none is recorded. Absent while the clock is not trusted, unless none is recorded. |
| `balance_target_met` | `1.0` when the newest fresh reading has the highest cell at the target or above and the spread under its limit. `0.0` otherwise. |
| `hold_remaining_s` | The seconds the cells still have to hold at the target. `0.0` when no hold runs, and once the running one has completed. `balance_hold_done` tells the two apart. |
| `balance_hold_done` | `1.0` while a completed hold still stands: no failing reading, no gap and no untrusted pass since it completed. `0.0` otherwise. |
| `balance_cell_max_volts`, `balance_cell_spread_volts` | The highest cell and the spread, in volts, as the controller read them. Absent without a fresh reading. |
| `push_active` | `1.0` while the push to top balance runs. |
| `push_ends_at` | The epoch seconds at which the push ends on its own. Absent while no push runs. |
| `push_hours_left` | The hours until then. Absent while no push runs or the clock is not trusted. |
| `absorption_enabled` | `1.0` while the absorption time manager is on, `0.0` while it is off. Only on a node with an `absorption` block, like every field to `absorption_last_request_age_s` below. |
| `absorption_target_hours` | The absorption time the manager wants, in hours. Absent until it has a target. |
| `absorption_charger_hours` | The absorption time the charger reads, in hours. Absent without a charger reading from the last 10 minutes. |
| `absorption_in_sync` | `1.0` when the charger reads the target, within 0.02 hours. `0.0` otherwise, including when either is not known. |
| `absorption_last_result` | What came of the last request the charger's collector handled: `1` written, `0` failed, `-1` refused, `-2` skipped. Absent when the charger reading does not say. |
| `absorption_reason` | Why the target is what it is, or why the manager does nothing, in words. |
| `absorption_last_request_age_s` | How long ago the request on file was left, in seconds. Absent when no request stands, or it was left in another boot. |
| `published_age_seconds` | How long ago the controller wrote what the collector just read, measured by the collector. A loop that has wedged shows here as an age that keeps growing while every other field holds still. |

When the controller has published nothing, or what it published is from a
previous boot, the collector writes one point with `ok=0.0` and the reason
in `error_message`, on the series with no `load` tag, and every load's
series stops. A gap in a load's series is therefore always that failure or
a collector fault, never a load with nothing to say.

## Reason codes

| Code | Name | Meaning |
|---|---|---|
| 0 | none | Nothing is shedding this load. |
| 1 | state of charge | A tier's percentage threshold is in effect. |
| 2 | floor | A voltage floor tripped. This overrides every other rule, including an override and the shedding switch. |
| 3 | holding stale | No reading can be trusted; holding the last known state rather than guessing. |
| 4 | override | An operator forced this with `control override`, or the push to top balance holds it back. `reason` says which. |
| 5 | shedding disabled | `control shedding off` is holding this load on despite its tiers. |
| 6 | schedule suspended | A latched tier has a schedule, and the clock cannot be trusted to judge it. |
| 7 | no reading | A fan or heater lacks a reading it needs. A CPU fan runs if it has had a reading since the machine booted, and stays off if it has not. A vent fan stops. A heater with no temperature to trust heats on production alone, and a heater with no fresh production reading heats on temperature alone. A heater below its charge floor stays off unless good temperatures and panel voltage confirm the heat. |
| 8 | thermal | A fan or heater decided on its temperatures: at or above its upper bound, at or below its lower bound, or between them and keeping its last state. A heater's hard stop and its preheat are in here too; `reason` tells them apart. |
| 9 | refused | The node file declares a load type this controller does not drive. |
| 10 | held by timer | The decision is correct, but a minimum run or minimum off time has not elapsed, so it has not taken effect yet. Also a heater that wants heat with its daily cap used up or its cooldown still running. |
| 11 | run refused | An irrigation run cannot start: a start condition fails, the day's amp-hours are used, or it is locked out. `reason` says which. |
| 12 | failed start | An irrigation run stopped because the pump drew outside its range, or no shunt reading came in time to check it. It counts toward the lockout. |
| 13 | auto off | A load that goes off with others is off because they will stay off for long. `reason` says when it comes back. |
