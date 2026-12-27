#!/usr/bin/env bash
# Install this node's monitoring. Run as root on the machine itself.
#
#   sudo deploy/install.sh <site> <node>
#   sudo deploy/install.sh garage garage
#   sudo deploy/install.sh blind1 upstairs
#
# Idempotent: safe to run again after a git pull, which is how updates happen.

set -euo pipefail

SITE="${1:-}"
NODE="${2:-}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NODE_FILE="$REPO/sites/$SITE/$NODE.yaml"

if [[ -z "$SITE" || -z "$NODE" ]]; then
    echo "usage: $0 <site> <node>" >&2
    echo "available:" >&2
    find "$REPO/sites" -name '*.yaml' | sed "s|$REPO/sites/|  |; s|/| |; s|\.yaml$||" >&2
    exit 2
fi
if [[ ! -f "$NODE_FILE" ]]; then
    echo "no such node file: $NODE_FILE" >&2
    exit 2
fi
if [[ "$(id -u)" != "0" ]]; then
    echo "run this as root" >&2
    exit 2
fi

# The record of the last install, written again at the end. Removed first, so
# an install that stops partway publishes no code fields rather than naming
# the commit before it.
rm -f /var/lib/monitoring/installed.json

# Telegraf is stopped for two reasons below, and must come back however this
# script ends. Without a trap it stays stopped after a hang that the owner
# interrupts and after a dropped connection delivers SIGHUP, both of which
# leave the node silent with no error anywhere, an hour from anyone.
#
# It does NOT cover the kernel killing this shell for memory. SIGKILL cannot
# be trapped by anything. That case is handled by not running the package
# work beside a live collector in the first place, which is what the helpers
# below are for.
TELEGRAF_WAS_RUNNING=0
TELEGRAF_STOPPED=0

stop_telegraf_once() {
    [[ "$TELEGRAF_STOPPED" == "1" ]] && return 0
    if systemctl is-active --quiet telegraf; then
        TELEGRAF_WAS_RUNNING=1
        systemctl stop telegraf || true
    fi
    TELEGRAF_STOPPED=1
}

restore_telegraf() {
    # Whether or not it was running when this started. The normal path
    # restarts it unconditionally, and an earlier run of an older version of
    # this script could have left it stopped, in which case refusing to
    # start it here keeps the node silent for the same reason twice.
    #
    # errexit is turned off for the whole function rather than trusted to be
    # guarded line by line. When the terminal this was started from goes
    # away, a write to stderr fails on its own account, with nothing wrong
    # with telegraf at all, and under set -e that failure would end the shell
    # right here, before systemctl start runs. A node left silent because a
    # diagnostic line could not be printed is the worst trade in this file,
    # so no write in this function is allowed to decide whether telegraf
    # comes back.
    set +e
    if [[ "$TELEGRAF_STOPPED" == "1" ]] \
       && ! systemctl is-active --quiet telegraf; then
        echo "==> putting telegraf back" >&2 || true
        systemctl start telegraf || true
    fi
    set -e
    return 0
}

# SIGPIPE is ignored for the life of this script, which is what lets the
# EXIT trap below run at all when the far end of the output has gone.
#
# A connection dropped without a pty leaves stdout a pipe whose reader has
# exited. The next progress line then raises SIGPIPE, whose default action
# kills the shell outright: no trap runs, and telegraf stays stopped on a
# machine nobody is standing next to. Ignored, the same write returns an
# error instead, errexit unwinds, and the EXIT trap puts telegraf back.
#
# Ignoring rather than trapping. A PIPE trap that exits fires again inside
# the EXIT trap, on its first write, and the shell leaves before the restart.
#
# An ignored signal is inherited across exec, so every child started from
# here runs with it ignored too. That is a property of the whole install
# rather than of this line alone, and it is harmless because nothing here
# relies on a child dying from the signal: python already ignores it, and
# the rest write only to this script's own output.
trap '' PIPE

trap 'rc=$?; restore_telegraf; exit $rc' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Memory the kernel thinks a new process could actually get. Free memory is
# not the number: most of it is page cache the kernel hands back on demand.
available_mb() {
    awk '/^MemAvailable:/ {printf "%d", $2 / 1024; found = 1}
         END {if (!found) print 0}' /proc/meminfo 2>/dev/null || echo 0
}

# Below this, pip is refused. Its resolver is far heavier than apt, and the
# one recorded lock-up on the 418 MB machine was package work overlapping a
# Bluetooth scan. Stopping telegraf first removes the overlap; this guards
# the rest.
PIP_MIN_AVAILABLE_MB=300

echo "==> installing from"
if git -C "$REPO" rev-parse --short HEAD >/dev/null 2>&1; then
    echo "    commit $(git -C "$REPO" rev-parse --short HEAD)"
    if [[ -n "$(git -C "$REPO" status --porcelain 2>/dev/null)" ]]; then
        echo "    WARNING: this checkout has uncommitted changes, so what is"
        echo "             about to run is not what is in the repository:" >&2
        git -C "$REPO" status --short 2>/dev/null | sed "s/^/             /" >&2
    fi
else
    echo "    not a git checkout"
fi

echo "==> packages"

# Every package install goes through one of these two, and both stop telegraf
# first. Routing them rather than trusting each call site is the point: apt
# running beside a Bluetooth scan is the one recorded way this script has
# locked up a machine, and a locked machine needs somebody to drive to it. A
# call added later cannot forget.
install_from_apt() {
    stop_telegraf_once
    apt-get install -y --no-install-recommends "$1" >/dev/null 2>&1
}

#: Returned when there is not enough memory to risk pip, as distinct from pip
#: running and failing.
PIP_REFUSED=3

install_from_pip() {
    stop_telegraf_once
    if [[ "$(available_mb)" -lt "$PIP_MIN_AVAILABLE_MB" ]]; then
        return "$PIP_REFUSED"
    fi
    pip3 install --quiet "$1" >/dev/null 2>&1
}

# python3-yaml is the only hard requirement, and it comes first because the
# steps after it read the node file. Drivers that need more pull their own
# packages in as they are written, so a sensors-only node stays small.
if python3 -c "import yaml" 2>/dev/null; then
    echo "    python3-yaml already present"
else
    # Deliberately not fatal: a site with no uplink today must still be able
    # to take a code update.
    install_from_apt python3-yaml \
        || echo "    WARNING: could not install python3-yaml. Nothing will run"
fi

# Bluetooth drivers need bleak. Only when this node declares an enabled
# Bluetooth device: a sensors-only machine should not carry a stack it never
# uses.
#
# The node file is loaded rather than searched, and each driver says for itself
# whether it needs a radio. Matching the text instead was wrong twice over: it
# skipped a Bluetooth driver not named after its transport, and it matched
# devices that were commented out.
bluetooth_needed() {
    ( cd "$REPO" && python3 - "$NODE_FILE" <<'PYEOF'
import sys
try:
    from monitoring import config, drivers
    node = config.load(sys.argv[1], drivers.names())
except Exception as exc:
    sys.stderr.write("%s\n" % exc)
    sys.exit(2)
sys.exit(0 if any(
    getattr(drivers.get(d.driver), "needs_bluetooth", False)
    for d in node.devices if d.enabled) else 1)
PYEOF
    )
}

# Three outcomes, not two. One status has to mean "not needed" and a
# different one "the check could not answer", or a broken node file skips
# bleak silently and shows up as "needs bleak" at the first read instead.
if bluetooth_needed; then
    NEED_BLUETOOTH=yes
elif [ $? -eq 1 ]; then
    NEED_BLUETOOTH=no
else
    NEED_BLUETOOTH=unknown
fi

case "$NEED_BLUETOOTH" in
yes)
    if python3 -c "import bleak" 2>/dev/null; then
        echo "    bleak already present"
    elif install_from_apt python3-bleak; then
        echo "    python3-bleak installed from apt"
    else
        # Not packaged before Debian 12, and one of these machines runs 11.
        # Both sites have an uplink, so pip is a real fallback, and Debian 11
        # has no externally-managed restriction to argue with.
        # Captured rather than tested directly. Under set -e a non-zero
        # return from a bare command ends the script, so the refusal this
        # reports could never be reported: the installer simply exited,
        # on exactly the low-memory machine the refusal exists for.
        pip_status=0
        install_from_pip bleak || pip_status=$?
        case "$pip_status" in
        0)
            echo "    bleak installed with pip, which this release needs"
            ;;
        "$PIP_REFUSED")
            echo "    WARNING: only $(available_mb) MB available, so pip was"
            echo "             not run. Its resolver is heavy and has locked"
            echo "             up a small machine before. Install"
            echo "             python3-bleak by hand when there is room."
            ;;
        *)
            echo "    WARNING: could not install bleak, so Bluetooth devices"
            echo "             will fail with 'needs bleak'. Try:"
            echo "             pip3 install bleak"
            ;;
        esac
    fi
    ;;
no)
    ;;
unknown)
    echo "    WARNING: could not read the node file to decide about Bluetooth."
    echo "             Skipping bleak. The reason is above. If a pack later"
    echo "             fails with 'needs bleak', run: pip3 install bleak"
    ;;
esac

echo "==> directories"
install -d -m 0755 /etc/monitoring
# State files are written by whatever runs the collectors. telegraf needs to be
# able to keep a rain total or a lockout counter across a restart.
#
# The final group and mode in one step. Setting a narrower mode first and
# widening it after leaves a moment, on every run, when a running collector
# or controller cannot write its state.
if getent group telegraf >/dev/null; then
    install -d -m 0775 -g telegraf /var/lib/monitoring
else
    install -d -m 0755 /var/lib/monitoring
fi

echo "==> desktop audio"
# The desktop image runs PipeWire and its session manager, wireplumber, in
# every login session. Nothing here plays sound. wireplumber watches BlueZ
# for audio devices, so every Bluetooth scan and connection a pack or shunt
# reader makes reaches it, and its memory grows with them until the kernel
# kills it or the machine stops answering. The services are masked for every
# user, and stopped in any session already running.
AUDIO_UNITS="pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service filter-chain.service"
# shellcheck disable=SC2086
systemctl --global mask $AUDIO_UNITS >/dev/null 2>&1 \
    || echo "WARNING: could not mask the desktop audio services"
for uid in $(loginctl list-users --no-legend 2>/dev/null | awk '{print $1}'); do
    user=$(id -nu "$uid" 2>/dev/null) || continue
    # shellcheck disable=SC2086
    systemctl --user -M "$user@" stop --no-block $AUDIO_UNITS >/dev/null 2>&1 || true
done

echo "==> where this machine is"
# A solar shed window needs a latitude, a longitude and a timezone. They are
# not in the node file on purpose: node files are committed and the
# repository is public, so coordinates in one would publish where the owner
# lives. See monitoring/control/location.py.
#
# A template is written, never values. Guessing a location produces a
# schedule that is wrong in a way nothing downstream can detect, which shows
# up months later as cameras keeping hours nobody asked for. location.py
# refuses to run against a file it cannot read as a real place, so the
# latitude and longitude lines are commented out of what lands here, even
# though the committed example carries numbers so its own comments still
# make sense read on their own. Installing it live would hand every machine
# that is never edited the same invented point, silently, which is exactly
# what the refusal in location.py exists to prevent.
#
# An existing file is left exactly as it is, because this script is run
# again on every update and overwriting it would undo the one thing a person
# had to type. But "left alone" has to mean something different for a file
# nobody has touched yet than for one somebody has actually filled in, or an
# operator reading install output can never tell an installed-but-unedited
# template from a real location -- so an unedited template is called out by
# name instead of folded into the same "left alone" line.
#
# Whether an existing file is usable is answered by the loader that will
# actually read it, not by searching the text for a marker. The same choice
# the Bluetooth probe above makes, for the same reason: a file where somebody
# uncommented one of the two lines matches any marker test you can write and
# is still refused at start, and the installer would have called it ready.
location_refusal() {
    ( cd "$REPO" && python3 - <<'PYEOF'
import sys
try:
    from monitoring.control import location
    location.read("/etc/monitoring/location.yaml")
except Exception as exc:
    sys.stderr.write("%s\n" % exc)
    sys.exit(1)
sys.exit(0)
PYEOF
    ) 2>&1
}

if [[ -e /etc/monitoring/location.yaml ]]; then
    if refusal="$(location_refusal)"; then
        echo "    /etc/monitoring/location.yaml exists, left alone"
    else
        echo "    /etc/monitoring/location.yaml will not load yet:"
        echo "    $refusal"
        echo "    Load control cannot start until that is fixed."
    fi
elif [[ -f "$REPO/location.yaml.example" ]]; then
    location_tmp="$(mktemp)"
    sed -E 's/^(latitude|longitude):/# \1:/' "$REPO/location.yaml.example" \
        > "$location_tmp"
    install -m 0644 "$location_tmp" /etc/monitoring/location.yaml
    rm -f "$location_tmp"
    echo "    wrote a TEMPLATE to /etc/monitoring/location.yaml"
    echo "    Edit it before enabling load control: uncomment latitude and"
    echo "    longitude and put in this machine's own numbers. Until then"
    echo "    location.read() refuses to run rather than use the commented-"
    echo "    out example point."
fi

echo "==> control block"
# Whether this node runs control at all comes from the node file, read
# with the same loader the controller uses rather than by grepping for a
# line: a commented-out block must not count, and neither must the word
# appearing in a comment.
CONTROL_WANTED=$(
    cd "$REPO" && python3 - "$NODE_FILE" <<'WANTS' 2>/dev/null
import sys
try:
    from monitoring import config, drivers
    node = config.load(sys.argv[1], drivers.names())
    print("yes" if node.control.get("enabled") else "no")
except Exception:
    print("unknown")
WANTS
)
CONTROL_WANTED="${CONTROL_WANTED:-unknown}"

# A control block the controller cannot use stops it at its next start.
# Every load then sits at its wired fail-safe: the cameras run, nothing sheds
# and the cell floor is gone. So where control runs, the block is read here by
# the controller's own code, a dry run, before any service is restarted. A
# refusal ends the install, and a controller that runs keeps the block it
# started with.
#
# The dry run reads the example location. The block's checks do not depend
# on it, and the step above reports this machine's own file, so a template
# not yet filled in does not stop an update. A dry run drives no pin and
# writes no file. No byte code is written, as root, into the checkout.
if [[ "$CONTROL_WANTED" == "yes" ]]; then
    control_status=0
    control_refusal=$(
        cd "$REPO" && PYTHONDONTWRITEBYTECODE=1 \
            MONITORING_LOCATION="$REPO/location.yaml.example" \
            python3 "$REPO/bin/control" dry-run --node "$NODE_FILE" \
            2>&1 >/dev/null
    ) || control_status=$?
    if [[ "$control_status" != "0" ]]; then
        echo "    ERROR: the controller refuses the control block in" >&2
        echo "    $NODE_FILE:" >&2
        printf '%s\n' "$control_refusal" | sed "s/^/    /" >&2
        echo "    No service was changed by this check. A controller that runs" >&2
        echo "    keeps the block it started with. Fix the node file and run this again." >&2
        exit 1
    fi
    echo "    the controller reads the control block"
elif [[ "$CONTROL_WANTED" == "no" ]]; then
    echo "    control is not enabled here, so the block is not checked"
else
    echo "    the node file did not load, so the block is not checked here."
    echo "    The collector listing below stops the install and says why."
fi

echo "==> node file"
ln -sfn "$NODE_FILE" /etc/monitoring/node.yaml
echo "    /etc/monitoring/node.yaml -> $NODE_FILE"

echo "==> code"
if [[ "$REPO" != "/opt/monitoring" ]]; then
    if [[ -e /opt/monitoring && ! -L /opt/monitoring ]]; then
        echo "    /opt/monitoring exists and is not a link. Refusing: linking" >&2
        echo "    into it would put the link inside the directory." >&2
        exit 2
    fi
    ln -sfn "$REPO" /opt/monitoring
    echo "    /opt/monitoring -> $REPO"
fi

# On the command search path, because that is how the field guide tells
# somebody to type them: `sudo control shedding off`, not a path they have to
# remember while standing at a machine with a dead battery. /opt/monitoring
# is not on anybody's PATH, and it is not on the one sudo substitutes either.
#
# /usr/local/bin rather than /usr/bin: it is for locally installed software,
# it is in the secure_path this distribution gives sudo, and nothing a
# package upgrade does will touch it.
#
# Links rather than copies, pointing through /opt/monitoring rather than at
# $REPO, so that a later install from a different directory needs only the
# one link above repointed and these keep working.
# A name already taken by something else is left alone and reported, the
# same way /opt/monitoring itself is above. Nothing in this distribution
# ships either name, so this is unlikely rather than impossible, and the
# cost of being wrong is taking somebody else's command without saying so.
# A link this installer already made is replaced without comment, which is
# what makes a reinstall from a different directory work.
for tool in collect control; do
    target="/usr/local/bin/$tool"
    if [[ -e "$target" || -L "$target" ]] \
       && [[ "$(readlink "$target" 2>/dev/null)" != "/opt/monitoring/bin/$tool" ]]; then
        echo "    WARNING: $target already exists and is not this project's" >&2
        echo "    link, so it is left alone. The field guide's bare" >&2
        echo "    '$tool' commands will run whatever that is." >&2
        continue
    fi
    ln -sfn "/opt/monitoring/bin/$tool" "$target"
done
echo "    collect and control on the path in /usr/local/bin"

echo "==> credentials"
if [[ -f /etc/monitoring/influx.env ]]; then
    echo "    /etc/monitoring/influx.env already exists, left untouched"
else
    echo "    no /etc/monitoring/influx.env yet."
    echo "    This machine may already carry its token elsewhere, such as"
    echo "    /etc/default/telegraf. If so, nothing to do. Otherwise see"
    echo "    influx.env.example for how to install one without it reaching"
    echo "    a command line or shell history."
fi

echo "==> service environment"
# Three settings telegraf needs before it can drive a GPIO, all found the
# hard way on a real machine.
#
# A writable working directory, a home to match it, and the pin backend
# named rather than discovered. lgpio takes the
# directory for its notification file from LG_WD or the working directory,
# never from HOME, and a service started in a directory it cannot write
# cannot create that file. gpiozero then works down its list of backends to
# whichever is installed and carries on.
#
# That fallback matters more than it sounds. Only the character device
# backend drops its claim on a pin when the process dies, which is what frees
# the line for whatever runs next and what the whole load-shedding fail-safe
# rests on: a dead controller has to leave its relay wherever the wiring
# decides. So the backend is pinned here rather than left to a fallback
# nobody would notice, and HOME is set so a driver that does read it sees the
# same value the checks use.
#
# The credentials file reaches telegraf's environment here, so an output
# that names ${INFLUX_TOKEN} and its neighbours can use it. See
# deploy/telegraf.d/influxdb-output.conf.example. systemd reads the file
# itself, as root, before telegraf starts.
#
# The leading dash makes a missing file no error. A machine whose token is
# in /etc/default/telegraf, or written into its output file, starts as it
# did: that file is named again after this one, and the later file wins for a
# name both define. A token set with Environment= loses to an influx.env
# that defines the same name, because systemd ranks an environment file above
# a setting. A token in an EnvironmentFile= of another drop-in wins or loses
# by the order of the drop-in names. Remove or correct a stale influx.env on
# such a machine.
install -d -m 0755 /etc/systemd/system/telegraf.service.d
cat > /etc/systemd/system/telegraf.service.d/pi-monitoring.conf <<'UNIT'
# Written by pi-monitoring's install script.
[Service]
Environment=HOME=/var/lib/monitoring
WorkingDirectory=/var/lib/monitoring
Environment=GPIOZERO_PIN_FACTORY=lgpio
EnvironmentFile=-/etc/monitoring/influx.env
EnvironmentFile=-/etc/default/telegraf
UNIT
systemctl daemon-reload
echo "    telegraf given a writable working directory and home, the lgpio"
echo "    pin backend, and /etc/monitoring/influx.env if it exists"

echo "==> group membership"
# Reading a GPIO, an I2C bus or a serial port needs the group, and the failure
# without it is a permission error that reads like a missing device. Some
# releases give a USB serial adapter to plugdev rather than dialout.
for group in gpio i2c dialout plugdev bluetooth; do
    if getent group "$group" >/dev/null; then
        usermod -aG "$group" telegraf 2>/dev/null && echo "    telegraf added to $group" || true
    fi
done

# Every check below runs as telegraf, in the environment the service itself
# gets, through this one helper.
#
# As telegraf, because root can read a repository under a 0700 home directory
# that telegraf cannot, so checking as root would pass and every collection
# afterwards would fail.
#
# In a working directory telegraf can write, because that is the one lgpio
# needs: it takes its notification directory from LG_WD or the working
# directory, never from HOME. `runuser` sets HOME to the target user's own
# passwd entry but keeps the caller's working directory, and the caller is
# whoever typed sudo. From a home directory telegraf cannot enter, lgpio
# cannot create its notification file, and gpiozero works down its own list of
# backends to whichever is installed. The check then reports on a backend the
# service does not use, and none of the alternatives gives the property the
# pins here depend on: the character device backend holds a kernel claim that
# is dropped when the process dies, so a line is free for whatever runs next
# and a dead process leaves its relay at the state its wiring decides. A check
# on any of the others can leave the line driven or claimed behind it.
#
# HOME and the pin backend are set for the same reason: the drop-in the
# service runs under sets all three, so a check that sets fewer is not
# checking the same thing. The backend matters most of the three after the
# working directory, because only the relay module pins it in code; the rain
# gauge takes whatever the environment offers, so without it here a GPIO
# check can succeed on a backend the service would never use.
as_telegraf() {
    ( cd /var/lib/monitoring \
      && runuser -u telegraf -- env HOME=/var/lib/monitoring \
         GPIOZERO_PIN_FACTORY=lgpio "$@" )
}

# The node file is the authority on what should be running. Saying so here
# turns a mismatch into something visible at install rather than into data
# that silently never arrives.
echo "==> what this node expects to collect"
# Captured, then printed. Piped straight into sed under pipefail, a listing
# that fails ends the script with no word of why. It runs before anything
# under telegraf.d is touched, so a node file the collector refuses stops the
# install with the files under telegraf.d exactly as they were.
list_status=0
EXPECTED=$(as_telegraf /opt/monitoring/bin/collect \
    --node /etc/monitoring/node.yaml --list) || list_status=$?
if [[ "$list_status" != "0" ]]; then
    echo "    ERROR: collect --list failed with status $list_status for" >&2
    echo "    $NODE_FILE. The reason is above. Nothing under" >&2
    echo "    /etc/telegraf/telegraf.d was changed. Fix that and run this again." >&2
    exit 1
fi
printf '%s\n' "$EXPECTED" | sed "s/^/    /"


echo "==> telegraf inputs"
install -d -m 0755 /etc/telegraf/telegraf.d

# What the slow collector needs, read before any fragment is removed. A
# second collector serves devices whose single read can take tens of seconds,
# installed only when this node declares one: sharing the fast input would
# let one unreachable battery silence the whole node every cycle. A node can
# also read its slow devices more often than the default, at the cost of the
# phone applications finding them busy more often. The blind does, because
# its irrigation load checks the pump on the shunt.
#
# One probe, captured with its status. A failing command substitution under
# set -e ends the script with no word of why, and here that would leave the
# fragments removed, none put back in their place and telegraf not restarted. A
# node file the loader refuses, a slow_poll_interval it cannot use included,
# stops the install here with the loader's reason and telegraf's inputs
# exactly as they were.
slow_status=0
SLOW_PLAN=$(
    cd "$REPO" && python3 - "$NODE_FILE" <<'SLOWEOF'
import sys
try:
    from monitoring import config, drivers, duration, runner
    node = config.load(sys.argv[1], drivers.names())
    interval = ""
    value = node.raw.get("slow_poll_interval")
    if value is not None:
        interval = "%ds" % duration.seconds(value, "slow_poll_interval")
    slow = bool(runner.poll_devices(node, "slow"))
except Exception as exc:
    sys.stderr.write("%s\n" % exc)
    sys.exit(2)
print("%s %s" % ("yes" if slow else "no", interval))
SLOWEOF
) || slow_status=$?
if [[ "$slow_status" != "0" ]]; then
    echo "    ERROR: could not read $NODE_FILE to plan the collectors." >&2
    echo "    The reason is above; slow_poll_interval is read here too." >&2
    echo "    Nothing under /etc/telegraf/telegraf.d was changed. Fix the" >&2
    echo "    node file and run this again." >&2
    exit 1
fi
read -r HAS_SLOW SLOW_INTERVAL <<<"$SLOW_PLAN"

# Remove this project's previous fragments first. Without that, a device
# deleted from a node file would leave its stanza behind and telegraf would
# keep running a collector for hardware that is no longer declared.
rm -f /etc/telegraf/telegraf.d/pi-monitoring.conf
rm -f /etc/telegraf/telegraf.d/pi-monitoring-*.conf
# Every fragment spelling this project has ever written, removed so that an
# installation carrying an older one is tidied. Both spellings matter: a
# monitoring-<node>-*.conf left behind beside its pi-monitoring counterpart
# starts two execd children for one device. They then fight over the serial
# port and the GPIO and restart every ten seconds for ever.
rm -f /etc/telegraf/telegraf.d/monitoring.conf
rm -f /etc/telegraf/telegraf.d/monitoring-*.conf

# Poll devices: one exec input for the whole node, common to every machine.
install -m 0644 "$REPO/deploy/telegraf.d/monitoring.conf" \
    /etc/telegraf/telegraf.d/pi-monitoring.conf

if [[ "$HAS_SLOW" == "yes" ]]; then
    install -m 0644 "$REPO/deploy/telegraf.d/monitoring-slow.conf" \
        /etc/telegraf/telegraf.d/pi-monitoring-slow.conf
    if [[ -n "$SLOW_INTERVAL" ]]; then
        sed -i "s/^  interval = \"180s\"/  interval = \"$SLOW_INTERVAL\"/" \
            /etc/telegraf/telegraf.d/pi-monitoring-slow.conf
    fi
    echo "    installed the slow-device collector${SLOW_INTERVAL:+, every $SLOW_INTERVAL}"
fi

# Resident devices: one execd stanza each, committed per node. A node with
# none is normal and the loop simply finds nothing.
# Per NODE, not per site. A site's nodes have different devices: installing
# the whole site's fragments on one node would start collectors for hardware
# attached to a different machine.
resident=0
if [[ -d "$REPO/sites/$SITE/telegraf.d" ]]; then
    for fragment in "$REPO/sites/$SITE/telegraf.d/$NODE"-*.conf; do
        [[ -e "$fragment" ]] || continue
        install -m 0644 "$fragment" \
            "/etc/telegraf/telegraf.d/pi-monitoring-$(basename "$fragment")"
        resident=$((resident + 1))
    done
fi
echo "    1 poll fragment and $resident resident fragment(s) installed"
echo "    (inputs only; the output on this machine is left exactly as it was)"
# Read only. The output is never written here. A machine with none has
# nothing to send to, and telegraf may refuse to start. This reads only the
# main file and the *.conf fragments, so an output kept in another place is
# not seen and the warning is then wrong; it is a hint and not a check.
if ! grep -Eqs '^[[:space:]]*\[\[outputs\.' /etc/telegraf/telegraf.conf \
        /etc/telegraf/telegraf.d/*.conf; then
    echo "    WARNING: telegraf has no output on this machine, so nothing it" >&2
    echo "    collects reaches a database. To add one, see" >&2
    echo "    deploy/telegraf.d/influxdb-output.conf.example." >&2
fi

echo "==> checking devices"
# telegraf's resident children hold the GPIO pins and serial ports. Probing
# while they run gives false failures and steals bytes from a live stream.
stop_telegraf_once
# A warning, never a refusal. A dead five dollar sensor must not block a
# software update at a site nobody can reach; it fails loudly at runtime.
# Bounded, because this runs with telegraf stopped. Most drivers here have no
# deadline of their own, and a device that accepts a connection and then stops
# answering would otherwise hold the whole node silent until somebody noticed.
CHECK_TIMEOUT=240
# Captured, not read after a negation. After `if ! cmd`, $? holds the result
# of the negation and is always 0, so the branch below that explains a
# timeout could never be reached and a killed check reported itself as a
# dead sensor. --foreground so the timeout stays in this process group and
# an operator's Ctrl-C reaches what is actually stuck.
check_status=0
# `exec`, so the timeout's direct child is runuser rather than this shell.
# timeout signals only its direct child, and runuser forwards the signal to
# the collector. Without exec the chain happens to work, because bash replaces
# itself when the last command of an and-list ends the -c string, but any
# later edit that adds a command after it silently breaks the guarantee: the
# installer would report the timeout and restart telegraf while the check
# still holds the device, which is the whole reason the device check runs with
# telegraf stopped.
timeout --foreground "$CHECK_TIMEOUT" \
    bash -c 'cd /var/lib/monitoring \
             && exec runuser -u telegraf -- env HOME=/var/lib/monitoring \
                GPIOZERO_PIN_FACTORY=lgpio \
                /opt/monitoring/bin/collect \
                --node /etc/monitoring/node.yaml --check' \
    || check_status=$?
if [[ "$check_status" != "0" ]]; then
    status="$check_status"
    if [[ "$status" == "124" ]]; then
        echo "    the device check did not finish within ${CHECK_TIMEOUT}s and was" >&2
        echo "    stopped. Continuing, so telegraf comes back either way." >&2
    else
        echo "    some devices failed. Continuing: this is a warning, because a"
        echo "    dead sensor must not block an update at a site nobody can reach."
    fi
fi

echo "==> load controller"
# Installed on every node, started only where the node file asks for it. The
# files cost nothing idle, and having them already in place is what makes
# enabling control later a one line edit rather than another visit.
#
# The unit is installed before the decision about starting it, so that a node
# which turns control on tomorrow needs no deploy of its own.
if [[ -f "$REPO/deploy/monitoring-control.service" ]]; then
    install -m 0644 "$REPO/deploy/monitoring-control.service" \
        /etc/systemd/system/monitoring-control.service
    # The override page, started by its socket on the first visit.
    for unit in monitoring-control-page.socket monitoring-control-page.service; do
        install -m 0644 "$REPO/deploy/$unit" "/etc/systemd/system/$unit"
    done
    install -d -m 0755 /etc/tmpfiles.d
    install -m 0644 "$REPO/deploy/tmpfiles-monitoring.conf" \
        /etc/tmpfiles.d/monitoring.conf
    # Applied now rather than at the next boot. The unit's writable paths
    # must exist before it starts, and this script may be the thing starting
    # it a few lines below.
    #
    # Not fatal, for the same reason nothing else here is: a software update
    # must never be blocked on a machine nobody can reach. But it is reported,
    # because every collector on this node writes the reading cache under that
    # path, and a path telegraf cannot create turns into one complaint per
    # poll process with load control deciding from nothing. Silently carrying
    # on would leave somebody reading those lines later with no idea the
    # install had already seen the cause.
    if ! systemd-tmpfiles --create /etc/tmpfiles.d/monitoring.conf; then
        echo "    WARNING: could not create /run/monitoring. The collectors"
        echo "    will log that they cannot write the reading cache, and load"
        echo "    control cannot start. Readings still reach the database."
        echo "    Try: sudo systemd-tmpfiles --create" \
             "/etc/tmpfiles.d/monitoring.conf"
    fi
    systemctl daemon-reload

    # CONTROL_WANTED is read from the node file before any service is
    # touched, in the control block step above.

    # Some kernels keep an output driven after the process holding it dies,
    # and then a crashed controller leaves every relay where it was. The
    # controller refuses to start on such a kernel, so a node that runs
    # control is told here, where it can be fixed, rather than first finding
    # a controller that will not start. A node that runs no controller has
    # nothing to fix.
    warn_if_outputs_persist() {
        local persist=/sys/module/pinctrl_bcm2835/parameters/persist_gpio_outputs
        if [[ -r "$persist" ]] && [[ "$(cat "$persist")" == Y* ]]; then
            echo "    WARNING: this kernel keeps a freed GPIO output driven, so" >&2
            echo "    the controller refuses to start. Add" >&2
            echo "    pinctrl_bcm2835.persist_gpio_outputs=n to the end of the" >&2
            echo "    line in /boot/firmware/cmdline.txt and reboot." >&2
        fi
    }

    # The controller drives pins through lgpio. Debian 11 has no package for
    # it, and a machine without it cannot switch a relay.
    warn_if_no_lgpio() {
        if ! python3 -c "import lgpio" >/dev/null 2>&1; then
            echo "    WARNING: python3 cannot import lgpio, so the controller" >&2
            echo "    cannot drive a relay on this machine. See the lgpio" >&2
            echo "    section of docs/bringup.md." >&2
        fi
    }
    warn_if_no_lgpio

    case "$CONTROL_WANTED" in
    yes)
        warn_if_outputs_persist
        systemctl enable monitoring-control >/dev/null 2>&1 || true
        # Guarded, because errexit makes a bare failing command end the
        # script. A restart that fails would otherwise exit here, before the
        # check below that exists to report it as non-fatal, so the one
        # outcome this whole block is written to handle could never be
        # reached.
        # A unit waiting to restart after a crash keeps its restart count
        # through an explicit restart. Clearing it first lets the check below
        # tell a controller that runs from one that is still crashing.
        systemctl reset-failed monitoring-control >/dev/null 2>&1 || true
        systemctl restart monitoring-control || true
        # Running means active at the last of ten checks a second apart, and
        # the same run as at the first check that found it active: the same
        # restart count and the same moment it became active. A single look
        # after a short pause calls a controller that fails a few seconds in,
        # or one caught between two restarts, running.
        controller_settled() {
            local first="" state="" active=no _
            for _ in 1 2 3 4 5 6 7 8 9 10; do
                sleep 1
                if systemctl is-active --quiet monitoring-control; then
                    active=yes
                    state=$(systemctl show monitoring-control \
                        -p NRestarts -p ActiveEnterTimestamp 2>/dev/null) \
                        || state=""
                    if [[ -z "$first" ]]; then
                        first="$state"
                    fi
                else
                    active=no
                fi
            done
            # After an explicit restart the count is zero. Any automatic
            # restart since then means the controller died at least once.
            [[ "$active" == "yes" && "$state" == "$first" \
                && "$state" == *NRestarts=0* ]]
        }
        if controller_settled; then
            echo "    monitoring-control is running"
        else
            # Not fatal. A controller that will not start must not block a
            # software update on a machine nobody can reach, and every load
            # is sitting at its wired fail-safe while it is down.
            echo "    monitoring-control did NOT start. Loads are at their" >&2
            echo "    fail-safe. Check: journalctl -u monitoring-control -n 30" >&2
        fi
        # Restarted, not only enabled, so a page process left from the last
        # install exits and the next visit runs the code just installed.
        systemctl stop monitoring-control-page.service >/dev/null 2>&1 || true
        systemctl enable monitoring-control-page.socket >/dev/null 2>&1 || true
        systemctl restart monitoring-control-page.socket || true
        echo "    override page on port 8088"
        ;;
    no)
        # Stopped as well as left disabled. A node whose control block was
        # switched off while the service was running would otherwise keep
        # driving relays from the block it started with.
        systemctl disable monitoring-control >/dev/null 2>&1 || true
        systemctl stop monitoring-control >/dev/null 2>&1 || true
        # No controller, so no page: a force would change nothing.
        systemctl disable --now monitoring-control-page.socket >/dev/null 2>&1 || true
        systemctl stop monitoring-control-page.service >/dev/null 2>&1 || true
        echo "    installed, not started: this node file has control disabled"
        ;;
    *)
        warn_if_outputs_persist
        echo "    installed, not started: could not read the node file to" >&2
        echo "    tell whether this node runs control" >&2
        ;;
    esac
fi

echo "==> wavlink repair"
# Only a node given the configuration file repairs anything: it names one
# particular unit and holds that unit's password, so most nodes never have it.
install -m 0644 "$REPO/deploy/monitoring-wavlink-recover.service" \
    /etc/systemd/system/monitoring-wavlink-recover.service
install -m 0644 "$REPO/deploy/monitoring-wavlink-recover.timer" \
    /etc/systemd/system/monitoring-wavlink-recover.timer
systemctl daemon-reload
if [[ -f /etc/monitoring/wavlink-recover.yaml ]] && ! command -v nmcli >/dev/null; then
    systemctl disable --now monitoring-wavlink-recover.timer >/dev/null 2>&1 || true
    echo "    timer off: /etc/monitoring/wavlink-recover.yaml exists, but this" >&2
    echo "    node has no NetworkManager to do a repair with" >&2
elif [[ -f /etc/monitoring/wavlink-recover.yaml ]]; then
    systemctl enable --now monitoring-wavlink-recover.timer >/dev/null 2>&1 || true
    echo "    timer on: a check runs every five minutes"
else
    systemctl disable --now monitoring-wavlink-recover.timer >/dev/null 2>&1 || true
    echo "    timer off: this node has no /etc/monitoring/wavlink-recover.yaml"
fi

echo "==> uplink"
# Only a node given the configuration file moves its routes. It needs two ways
# out, so most nodes never have it.
install -m 0644 "$REPO/deploy/monitoring-uplink.service" \
    /etc/systemd/system/monitoring-uplink.service
install -m 0644 "$REPO/deploy/monitoring-uplink.timer" \
    /etc/systemd/system/monitoring-uplink.timer
systemctl daemon-reload
if [[ -f /etc/monitoring/uplink.yaml ]]; then
    systemctl enable --now monitoring-uplink.timer >/dev/null 2>&1 || true
    echo "    timer on: a check runs every minute"
else
    systemctl disable --now monitoring-uplink.timer >/dev/null 2>&1 || true
    echo "    timer off: this node has no /etc/monitoring/uplink.yaml"
fi

echo "==> what is installed"
# The host device publishes this record, so a dashboard can say which commit
# each machine last installed and when. Written after every step that puts
# code or services in place; the record of any earlier install was removed at
# the start, so an install that stops partway leaves no record rather than
# the previous one. A failure to write it is a warning, not a failed install:
# nothing else depends on it.
write_record() {
    local tmp commit="" branch="" commit_time="" dirty="" changes
    tmp=$(mktemp) || return 1
    if git -C "$REPO" rev-parse HEAD >/dev/null 2>&1; then
        commit=$(git -C "$REPO" rev-parse --short=8 HEAD 2>/dev/null)
        branch=$(git -C "$REPO" rev-parse --abbrev-ref HEAD 2>/dev/null)
        commit_time=$(git -C "$REPO" log -1 --format=%ct HEAD 2>/dev/null)
        # Only a status that succeeded says clean. A failed one, such as a
        # damaged index, prints nothing, and leaves the flag unknown.
        if changes=$(git -C "$REPO" status --porcelain 2>/dev/null); then
            if [[ -n "$changes" ]]; then
                dirty=true
            else
                dirty=false
            fi
        fi
    fi
    if ! python3 - "$tmp" "$commit" "$branch" "$commit_time" "$dirty" \
            "$(date +%s)" <<'PY'
import json
import sys

path, commit, branch, commit_time, dirty, now = sys.argv[1:]
record = {"installed_time": int(now)}
if commit:
    record["commit"] = commit
if branch:
    record["branch"] = branch
if commit_time.isdigit():
    record["commit_time"] = int(commit_time)
if dirty:
    record["dirty"] = dirty == "true"
with open(path, "w") as handle:
    json.dump(record, handle)
PY
    then
        rm -f "$tmp"
        return 1
    fi
    if ! install -m 0644 "$tmp" /var/lib/monitoring/installed.json; then
        rm -f "$tmp"
        return 1
    fi
    rm -f "$tmp"
    echo "    $(cat /var/lib/monitoring/installed.json)"
}
write_record || echo "    WARNING: no install record written; the host device" \
    "will publish no code fields" >&2

echo "==> restarting telegraf"
systemctl restart telegraf
sleep 3
systemctl is-active --quiet telegraf && echo "    telegraf is running" || {
    echo "    telegraf did NOT start. Check: journalctl -u telegraf -n 30" >&2
    exit 1
}

echo
echo "Installed $SITE/$NODE."
echo "Watch it with:  journalctl -u telegraf -f"
echo "Test by hand:   /opt/monitoring/bin/collect --node /etc/monitoring/node.yaml --poll"
echo "                 (a hand run carries out a pending request to change the shunt's count)"
