# Bringing up a node

How to install this on a machine and confirm it is working. Written to be
followed on a machine you are standing next to, with no assumption about which
site it is or what is attached to it.

Everything here is parameterised. Where you see `<site>`, `<node>` or
`<pin>`, substitute your own.

---

## Before you start

You need, on the machine itself:

- A Raspberry Pi running a current Raspberry Pi OS, with ssh working.
- A user that can `sudo`.
- Network access, at least long enough to install packages.
- A write-only InfluxDB token for the bucket this site writes to.

You need, decided in advance:

- The site and node names, which become part of the data. They are hard to
  change later, because dashboards are built on them.
- Which sensors are attached and to which pins.

---

## 1. Remote access first

Install an overlay network before anything else, not after. If the rest of the
installation goes wrong, the difference between fixing it from a chair and
driving back is this step.

```
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --ssh
```

`tailscale up` prints a URL. Open it in a browser, on any device, and sign in.
Nothing works until you do, and it is the step people miss on a headless
machine.

Then, in the admin console, **turn off key expiry for this machine**. Node keys
expire by default, and an unattended machine will silently drop off the network
months later, at which point you cannot reach it to fix the fact that you
cannot reach it.

To reach devices that cannot run Tailscale themselves (cameras, routers,
serial converters) also advertise the local range from one machine per site:

```
printf 'net.ipv4.ip_forward = 1\nnet.ipv6.conf.all.forwarding = 1\n' | sudo tee /etc/sysctl.d/99-tailscale.conf
sudo sysctl -p /etc/sysctl.d/99-tailscale.conf
sudo tailscale up --ssh --advertise-routes=<your range>/24 --accept-routes
```

The route does nothing until you approve it in the admin console.

---

## 2. Kernel support for the sensors

Some sensors are read through the kernel rather than from Python. That is
deliberate: their protocols have microsecond timing, and a userspace program
has to win a race against the scheduler on every bit.

Add what your sensors need to `/boot/firmware/config.txt` (or `/boot/config.txt`
on older systems), then **reboot**. None of it takes effect until you do.

| Sensor | Line | Notes |
|---|---|---|
| DS18B20 one-wire temperature | `dtoverlay=w1-gpio` | Defaults to GPIO4. Add `,gpiopin=<pin>` to move it. Needs a 4.7k pull-up from data to 3V3. |
| DHT11, DHT22 or AM2302 | `dtoverlay=dht11,gpiopin=<pin>` | The overlay is called `dht11` whatever sensor you have. A DHT22 uses the same line. This is the commonest reason people think their sensor is unsupported. |
| PCF8591 or other I2C | `dtparam=i2c_arm=on` | Also add `i2c-dev` to `/etc/modules`. |

Bluetooth devices need no overlay, but they do need the stack:

```
apt-cache policy python3-bleak      # confirm it is available on this release
sudo apt install python3-bleak
```

It is not packaged before Debian 12. On an older release, where the candidate
above comes back as none, use pip instead:

```
sudo pip3 install bleak
```

Debian 11 and earlier have no externally-managed restriction, so this needs no
flags. The install script tries apt first and falls back to pip by itself.

The install script does this for you when the node file declares a Bluetooth
device, and skips it otherwise so a sensors-only machine stays small.

After the reboot, confirm the kernel found them:

```
ls /sys/bus/w1/devices/            # expect a 28-* entry per one-wire sensor
cat /sys/bus/iio/devices/iio:device0/name     # expect dht11
ls -l /dev/serial/by-id/           # expect your USB serial adapters
```

A sensor that does not appear here will not appear to this software either.
Fix it at this step rather than later: the error messages from the drivers all
point back here, but it is quicker to see it now.

---

## 3. Install

```
sudo git clone <repository> /opt/monitoring
sudo /opt/monitoring/deploy/install.sh <site> <node>
```

If the repository is private, a plain clone on the machine fails with an
authentication prompt and no checkout. Two ways round it.

A read-only token, stored once for root's git and used by every later fetch.
It is read from the terminal the same way the InfluxDB token is in step 4, so
it never reaches a command line, a process list or shell history, and the
clone URL carries no secret:

```
read -s -p "paste read-only git token: " T; echo
T="${T//[[:space:]]/}"
sudo git config --global credential.helper store
printf 'protocol=https\nhost=github.com\nusername=x-access-token\npassword=%s\n\n' "$T" \
    | sudo git credential approve
unset T
sudo chmod 600 /root/.git-credentials
sudo git clone https://github.com/<owner>/<repo> /opt/monitoring
```

`printf` is a shell builtin, so the token is not an argument of any process.
The store helper keeps it in plain text in `/root/.git-credentials`, mode 600,
readable by root alone. `/opt/monitoring/.git/config` then holds only the plain
URL. It is mode 644 and anyone on the machine can read it, so a token must
never be written into the remote URL there. Check with
`sudo git -C /opt/monitoring remote -v`, which must show no token. If it shows
one, store the token as above and then put the plain URL back:

```
sudo git -C /opt/monitoring remote set-url origin https://github.com/<owner>/<repo>
```

Or copy from a machine that already has it, needing no credentials and no
uplink:

```
rsync -a ~/path/to/repo/ <user>@<machine>:/tmp/monitoring/
```

A token scoped to one repository with read access to contents is enough. Keep
it read-only and scoped to one repository, because it sits on the card in
plain text.

The script does not care where the files are. If it runs from anywhere other
than `/opt/monitoring`, it symlinks its own location there, so a copy in a home
directory works as well as a clone.

Run with no arguments to list the site and node names available.

The script is idempotent, so updating later is `sudo git pull` and run it again.

A machine that cannot reach GitHub can update from a bundle made on a laptop
that has the repository. It needs only ssh from that laptop:

```
git bundle create /tmp/update.bundle <branch>
scp /tmp/update.bundle <user>@<machine>:/tmp/update.bundle
ssh <user>@<machine> 'cd /opt/monitoring &&
  sudo git fetch /tmp/update.bundle <branch> &&
  sudo git merge --ff-only FETCH_HEAD &&
  sudo deploy/install.sh <site> <node>'
```

This is for a checkout that `sudo git clone` made, which root owns. Run git
there as root; as any other user git refuses the checkout as not its own.

What it does:

- installs `python3-yaml`
- creates `/etc/monitoring` and `/var/lib/monitoring`
- links `/etc/monitoring/node.yaml` to the node file you named
- adds the telegraf user to the `gpio`, `i2c`, `dialout` and `bluetooth` groups
- installs telegraf **inputs** only, and never touches the output, so a machine
  that already writes to InfluxDB keeps its configuration and its credentials.
  It warns when the machine has no output at all
- gives telegraf the variables in `/etc/monitoring/influx.env`, when that file
  exists, through its systemd drop-in. A name that `/etc/default/telegraf` also
  sets keeps the value from `/etc/default/telegraf`
- removes its own previous fragments first, so a device you deleted from a node
  file does not leave a collector running for hardware that is gone
- checks each device, warns about failures, and does not refuse

It deliberately does not refuse to install when a sensor fails. A dead five
dollar sensor must never block a software update on a machine nobody can reach.

---

## 4. Credentials

If the machine does not already carry a token, install one. This keeps it off
every command line and out of shell history:

```
read -s -p "paste write token: " T; echo
T="${T//[[:space:]]/}"
{ printf 'INFLUX_HOST=%s\n'   '<your host>'
  printf 'INFLUX_ORG=%s\n'    '<your org>'
  printf 'INFLUX_BUCKET=%s\n' '<your bucket>'
  printf 'INFLUX_TOKEN=%s\n'  "$T"; } | sudo tee /etc/monitoring/influx.env >/dev/null
sudo chown root:telegraf /etc/monitoring/influx.env
sudo chmod 640 /etc/monitoring/influx.env
unset T
```

**The group matters.** A credentials file owned `root:root` with mode 600 is
unreadable by the telegraf user, and telegraf does not fail loudly when it
cannot read a configuration fragment: it logs a permission error, starts
anyway, and runs with no output at all. Every input works, nothing reaches the
database, and the only sign is one line in the journal. Mode 640 owned
`root:telegraf` keeps the token off every other account while letting the
service that needs it read it.

The same applies to any output fragment written into
`/etc/telegraf/telegraf.d/` by hand.

The variables reach telegraf through the drop-in the install script writes,
`/etc/systemd/system/telegraf.service.d/pi-monitoring.conf`. They are used only
by an output that names them. If the machine has no output yet, check first:

```
sudo grep -rn '^\s*\[\[outputs\.' /etc/telegraf/telegraf.conf /etc/telegraf/telegraf.d/
```

If that prints nothing, install the example output, which reads these
variables, and restart telegraf:

```
sudo install -m 0644 /opt/monitoring/deploy/telegraf.d/influxdb-output.conf.example \
    /etc/telegraf/telegraf.d/influxdb-output.conf
sudo systemctl restart telegraf
```

If it prints a line, the machine already has an output. Leave it as it is.
Keep the name `influxdb-output.conf`: the install script removes
`pi-monitoring*.conf`, `monitoring.conf` and `monitoring-*.conf` from that
directory on every run.

The token needs **write** permission and nothing else. Nothing in this project
reads from InfluxDB.

Grant it on the **bucket**, by name. A token granted on something that is
actually a measurement name fails with a 403 that does not say so.

---

## 5. Confirm it works

In order. Each step tells you something the next one assumes.

**What does this node think it has?**

```
collect --node /etc/monitoring/node.yaml --list
```

Every device should appear with the mode you expect, and anything disabled
should say so. A device you expect to see and do not is declared in a node
file this machine is not running.

**Is each device actually there?**

```
collect --node /etc/monitoring/node.yaml --check
```

Probes without taking a reading. A failure here names the device and the
reason. Common ones:

| Message | Cause |
|---|---|
| `no sensor 28-… under /sys/bus/w1/devices` | Overlay missing, no reboot yet, or a mistyped id. It lists the ids actually present. |
| `no DHT sensor found` | The `dht11` overlay is missing. It prints the exact line to add. |
| `cannot open /dev/serial/by-id/…` | The adapter is unplugged, or the path contains a different cable's serial number. |
| `needs pyserial` | `sudo apt install python3-serial` |
| `needs bleak` | `sudo apt install python3-bleak`, or `sudo pip3 install bleak` on a release that does not package it |
| `did not identify itself` | A Bluetooth pack out of range, asleep, or already connected to a phone. Most packs accept one connection at a time. Close the vendor application and try again. |

**Does it produce data?**

```
collect --node /etc/monitoring/node.yaml --poll
```

One line of InfluxDB line protocol per device. Nothing is written anywhere;
this only prints.

**Is telegraf shipping it?**

```
systemctl is-active telegraf
journalctl -u telegraf -f
```

Watch for a minute. Write failures are logged, never discarded, so a `401` or
a `403` appears here rather than silently stopping the data.

An active telegraf proves only that it started. It runs with no output at all
when it has none or cannot read one, so confirm the output exists:

```
sudo grep -rn '^\s*\[\[outputs\.' /etc/telegraf/telegraf.conf /etc/telegraf/telegraf.d/
```

Expect one line. None means nothing is sent anywhere; see step 4.

**Is it arriving?** This is the step that proves the node works. Run this in
the InfluxDB Data Explorer, from any machine, with your own bucket,
measurement and node, after telegraf has run for five minutes:

```
from(bucket: "<your bucket>")
    |> range(start: -10m)
    |> filter(fn: (r) => r._measurement == "<measurement>" and r.node == "<node>")
    |> group(columns: ["device"])
    |> last()
    |> keep(columns: ["device", "_time"])
```

Expect one row per device in `collect --list`, each with a recent time. That
includes any you marked `enabled: false`, which publish `enabled=0.0` so that
an absence always means failure rather than a decision somebody made months
ago. No rows at all means no point reached the database: go back to the
telegraf log above.

---

## 6. If control is going to run here

Only for a node that switches loads. Everything else works without any of this.

Before wiring a relay, measure what a pin actually does when software lets go.
The fail-safe design depends on a killed process releasing the line, and that
is a property of the installed GPIO library and the kernel rather than of any
relay.

Some Raspberry Pi kernels keep an output driven after the line is freed. The
kernel that ships with Debian 13 does. Check it first:

```
cat /sys/module/pinctrl_bcm2835/parameters/persist_gpio_outputs
```

If it answers `Y`, add `pinctrl_bcm2835.persist_gpio_outputs=n` to the end of
the single line in `/boot/firmware/cmdline.txt` and reboot. It must then answer
`N`. If the file does not exist, the kernel has no such setting and frees an
output as an input. The controller refuses to drive any pin while it answers
`Y`, and the install script warns about it.

```
sudo /opt/monitoring/bin/gpio-probe --pin <unused pin> --node /etc/monitoring/node.yaml
```

It drives the pin, kills the process holding it, and reads the pin back without
claiming the line. It refuses any pin a node file declares, that the board
reserves, or that a device tree overlay has taken.

A **PASS** means energize-to-connect is real on this machine. A **FAIL** means
a crashed controller would leave loads energized, and says how to fix it.
Unreadable is reported as unreadable, because not knowing must not look like a
pass.

Say how the relay board triggers, in `control.relay_trigger`: `high` for a
board that energizes a coil on a high input, `low` for one that energizes on a
low input. The controller refuses to start without it, because the two drive
every load in opposite directions.

A board with a high and low jumper is simplest: set it to high. A low trigger
board works if it is wired so an undriven pin leaves every coil off:

- remove the JD-VCC jumper and feed JD-VCC and its ground from the 5 V supply,
- feed the input side's VCC from the Pi's 3.3 V, not 5 V. A pin driven high then
  carries no current through the input, and a dead Pi takes the inputs down
  with it.

A board whose input side needs about 5 V does not work that way. With 3.3 V on
VCC its coils do not pull in. Feeding VCC from 5 V instead leaves a pin that the
Pi does not drive, such as at boot, after a crash or with the Pi off, able to
pull its coil in. For such a board put a buffer between the Pi and the board,
for example a ULN2803A with a pull-down resistor of 10 k on each input, and
leave VCC and JD-VCC on the 5 V supply. A pin the Pi leaves floating then
leaves every coil off. The buffer inverts the drive, so set `control.relay_trigger`
to `high`. Check that every relay pulls in when its pin is driven.

Either way, watch the indicator LEDs through a complete boot, and through a
controller killed with `kill -9`, with the loads disconnected. No LED may
light. At boot the Pi holds an undriven pin low only weakly, and after a
controller dies the pin floats with no bias at all, so in both cases the
board's own input decides, and only watching it settles that.

### lgpio on Debian 11

The controller drives pins through lgpio. Debian 11 has no package for it, and
its gpiozero is too old for the current lgpio. Build both from source once. The
machine needs gcc, make and swig.

```
sudo apt-get install -y --no-install-recommends swig
curl -fsSL -o lg.tar.gz https://github.com/joan2937/lg/archive/refs/tags/v0.2.2.tar.gz
tar xzf lg.tar.gz && cd lg-* && make && sudo make install && sudo ldconfig
sudo pip3 install --no-deps --no-binary :all: lgpio
sudo pip3 install --no-deps "gpiozero>=2,<3"
```

Check it with `python3 -c "import lgpio"`. Then pulse one relay with the
loads disconnected and watch that it releases when the command ends.

### Protecting the machine

A Pi that runs from a shared 12 V bus is exposed to what that bus does. The
bus can spike when a battery leaves it while a charger makes power.

- Feed the Pi from a regulated converter that takes the bus voltage range with
  margin and limits its output voltage if it fails.
- Fuse the converter's input. Put a transient suppressor across the input
  after the fuse, and one across the 5 V output behind its own small fuse.
- Measure the 5 V output at the Pi's connector with the bank connected and
  with the charger running, before the Pi is plugged in. It must read between
  5.0 V and 5.25 V under load.
- Switch the solar input off before any work on the battery side, and never
  remove the last battery from the bus while a charger makes power.
- Unplug the relay harness from the Pi before any wiring change on the supply
  or the board.

---

## 7. Adding a device later

1. Add it to the node file under `sites/<site>/<node>.yaml`.
2. If its mode is `resident`, add an `execd` stanza under
   `sites/<site>/telegraf.d/`. A test enforces that these agree, so forgetting
   it fails in CI rather than by the device quietly never reporting.
3. `sudo git pull` on the machine and run the install script again.

To take a device out of service, set `enabled: false` rather than deleting it.
It keeps its pins and calibration, so restoring it is one word, and it keeps
publishing `enabled=0.0` so the dashboard shows it is off on purpose. Delete it
only when the hardware is genuinely gone.

---

## 8. Troubleshooting

**Data stopped and nothing says why.** Check telegraf's log first; write
failures are logged. Then run `collect --poll` by hand, which prints device
errors to standard error.

**A serial device works once and then not at all.** Only one process can hold a
serial port. If telegraf has it through a resident stanza, a manual run fails
with a confusing read error. Stop the service first.

**A device path changed by itself.** A `by-id` path contains the *cable's*
serial number, not the device's. A replacement cable changes the path.

A node that is switched between two cables can list both paths under `port`, as a list. The first listed path that exists is opened, so either cable works and the Victron one wins when both are plugged in. A cable swapped while the controller runs is picked up when the collector next restarts, which is within seconds.

**A sensor reads 85 C exactly.** That is a DS18B20's power-on reset value, not
a temperature. It usually means a missing or wrong pull-up resistor.

**A DS18B20 fails with "all zero bytes".** Nine zero bytes pass the sensor's
checksum and would read as 32 F, so the driver refuses them. The data line is
held low: look for a short, a sensor wired backwards, or a dead sensor on the
same bus.

**A reading is occasionally missing.** Normal for DHT sensors, whose protocol
has no error correction beyond a checksum. The driver retries, spaced by the
sensor's own minimum sampling interval.

**A DHT stops reading and the kernel log fills with `Don't know how to decode
data`.** The kernel got a frame whose checksum passed and could not tell
which sensor sent it. It picks the type from the frame: a humidity whole part
below 4 means a DHT22, and failing that the two decimal bytes have to look
like a DHT11.

Read the four numbers in the log line before deciding what this is. They are
humidity whole, humidity decimal, temperature whole, temperature decimal, and
the temperature is in Celsius, unlike everything this project publishes.

If they suit the room, whether they hold still or move by a tenth, the sensor
is answering and the kernel is refusing a decimal it will not accept. Retrying
gets past that only when the reading happens to land on a decimal the kernel
takes, so the sensor reads sometimes and not others for no reason you can see.
The fix is below.

If they suit nothing, treat it as corruption instead: the checksum is an 8-bit
sum of the four data bytes, so a damaged frame can pass it and then be refused
for the same reason a good one is. A later clean frame decodes, so this shows
up as occasional rather than constant, and it sends you back to the wiring, the
cable length and the pull-up.

How much decimal a DHT11 is allowed depends on the kernel:

| Kernel | DHT11 accepted when | Keeps the decimal |
|---|---|---|
| Raspberry Pi 6.1 | both decimal bytes are 0 | no |
| Raspberry Pi 6.6 | both decimals are below 10 | yes |

A DHT11 variant that reports tenths of a degree therefore reads normally on
6.6 and, on 6.1, only while the temperature sits on a whole degree. So
`64 0 22 6` is 64.0 % and 22.6 C, which 6.1 refuses and 6.6 reads exactly.
The remedy is the newer kernel. Check which one is running with `uname -r`.

The driver does not wait for the newer kernel. When a read fails and the
kernel log holds a refused frame from that read, the driver decodes the four
numbers itself: a whole part, a tenth and a sign bit for each channel. This
reads a DHT11 variant that reports tenths on either kernel, and it reads a
temperature below zero, which sets the sign bit (`61 0 3 128` is 61 % and
-3.0 C) and which every kernel refuses. It uses only a frame logged during
that read, and only when the numbers can be a whole part and a tenth. The
service's user must be able to read `/dev/kmsg`. Where it cannot, the driver
reads only what the kernel accepts.

Watch for the matching trap while diagnosing one of these. The kernel decodes
both values from one frame and then answers either file from that stored pair
for two seconds without touching the sensor, and it marks the pair fresh
before deciding whether it understands the payload. So after a failed read,
reading the other file returns the last pair that decoded, with no error,
however old it is. Reading temperature and humidity in quick succession will
show one failing and the other returning a value that never changes. That
value is the cache. Leave more than two seconds between reads when checking
by hand, and expect the driver to refuse the whole reading rather than
publish the half that looks healthy.

**A Bluetooth device reads once and then stops.** Most battery modules accept
one connection at a time. The vendor's phone application takes that connection
and holds it, which locks this software out, and the reverse is also true. Poll
Bluetooth devices slowly for that reason, and expect a gap in the data whenever
you use the application.

**A Bluetooth pack reports fewer cells than it has, or none.** Cell voltages
arrive in several parts, and the reader checks that the cell numbers it decoded
form a complete run from one. If they do not, it publishes no cell data at all
rather than voltages that are shifted by a byte. The pack voltage, current and
state of charge are unaffected and keep reporting. Run `collect --raw` against
the pack and compare the frames against the field table in the driver.

**The clock is wrong after a power cut.** A Pi has no real-time clock and boots
with whatever was last saved, which can be days out. Points written before time
synchronisation lands in the past.
