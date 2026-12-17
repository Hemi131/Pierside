#!/bin/sh
# pierside-engine: runs Pierside's dockerd in this WSL2 distro and keeps its network rules.
#
# All WSL2 distros share one network namespace, so Docker's own iptables rules are off
# (dockerd_flags): a second dockerd there flushes the first one's fixed-name chains. These rules do
# that job for our address pool only, in chains of our own that Docker never touches:
#   - containers on one network reach each other, two of our networks don't reach each other;
#   - out only through the default-route interface (the internet, Windows), never into another
#     engine's networks in the shared namespace, and nothing from elsewhere reaches ours;
#   - masquerade out through that interface.
# The keeper puts them back when something else removes them (iptables -F in another distro, ufw).
#
#   start [--pool <a.b.0.0/16>]   bridge, rules, dockerd, keeper; the pool is kept from the first start
#   stop                          dockerd gets SIGTERM (containers stop cleanly), the keeper ends
#   rules [--check]               set the rules again / exit 1 when one is missing
#   status                        one line of key=value
#   apply-update                  a new rootfs (tar.gz) on stdin, unpacked over this one, data kept
#   config get|set|revert         the user's daemon settings: print / new file on stdin, checked by
#                                 dockerd --validate first / the settings before the last set
#   networks                      the engine's networks besides bridge, host and none (dockerd runs)
#   set-pool <a.b.0.0/16>         another address pool (dockerd stopped; the app checks networks first)
#   info                          one line of key=value: disk used, memory, swap, CPUs (WSL's limits)
#   trim                          fstrim, before the app compacts the disk
#
# Pierside's own dockerd settings are flags (dockerd_flags), the user's are /etc/pierside/daemon.json:
# dockerd refuses a key given both ways, so the user can't change what the network rules rely on,
# and an update (which replaces /etc/docker) never touches the user's file.
#
# Exit codes: 2 usage, 3 address pool, 4 start, 5 update, 6 settings refused.
set -u
set -f
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

ME=/usr/local/sbin/pierside-engine
ETC=/etc/pierside
CONF=$ETC/network.conf
USER_CONF=$ETC/daemon.json
RUN=/run/pierside-engine
LOG=/var/log/pierside-engine.log
BR=pierside0
SOCK=/var/run/docker.sock
DOCKERD_PID=$RUN/dockerd.pid
KEEPER_PID=$RUN/keeper.pid
FWD=PIERSIDE-FWD
NAT=PIERSIDE-NAT
KEEP_EVERY=30
UPDATE=/var/lib/pierside-update

say() { echo "pierside-engine: $*" >&2; }
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >>"$LOG"; }
die() { say "$2"; log "error: $2"; exit "$1"; }

# alive <pidfile> <comm>: the process named in the file runs and is the program we think it is
# (after a distro restart the number may belong to another one).
alive() {
	p=$(cat "$1" 2>/dev/null) || return 1
	[ -n "$p" ] && [ "$(cat "/proc/$p/comm" 2>/dev/null)" = "$2" ]
}

# Only a /16 whose last two bytes are 0: user networks get /24s out of it, the first is ours.
valid_pool() {
	echo "$1" | grep -Eq '^(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])\.0\.0/16$'
}

load_pool() {
	POOL=$(sed -n 's/^POOL=//p' "$CONF" 2>/dev/null | head -n 1)
	[ -n "$POOL" ] && valid_pool "$POOL"
}

# Pierside's own dockerd settings, one word each (no spaces in them). Given as flags so that the
# user's file (--config-file) can't set them: dockerd refuses a key set both ways.
dockerd_flags() {
	echo "--iptables=false --ip6tables=false --bridge $BR --label com.pierside.engine=1 --shutdown-timeout 15 --default-address-pool base=$POOL,size=24 --config-file $USER_CONF"
}

ensure_user_conf() {
	[ -s "$USER_CONF" ] || echo '{}' >"$USER_CONF"
}

# The interface of the default route (eth0 in NAT mode; mirrored mode names them otherwise).
uplink() {
	ip -4 route show default 2>/dev/null |
		awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }'
}

# The rules, one per line, for our filter chain and our nat chain.
fwd_rules() {
	echo "-s $POOL -d $POOL -m physdev --physdev-is-bridged -j ACCEPT"
	echo "-s $POOL -d $POOL -j DROP"
	if [ -n "$UP" ]; then
		echo "-s $POOL -o $UP -j ACCEPT"
		echo "-d $POOL -i $UP -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT"
	fi
	echo "-s $POOL -j DROP"
	echo "-d $POOL -j DROP"
}
nat_rules() {
	if [ -n "$UP" ]; then echo "-s $POOL -o $UP -j MASQUERADE"; fi
}

# chain_ok <table> <chain> <rules>: every rule is there and nothing else.
chain_ok() {
	n=0
	while read -r r; do
		[ -n "$r" ] || continue
		n=$((n + 1))
		# shellcheck disable=SC2086 # one word per argument, globbing is off
		iptables -w -t "$1" -C "$2" $r 2>/dev/null || return 1
	done <<EOF
$3
EOF
	[ "$(iptables -w -t "$1" -S "$2" 2>/dev/null | grep -c '^-A ')" -eq "$n" ]
}

fill_chain() {
	iptables -w -t "$1" -n -L "$2" >/dev/null 2>&1 || iptables -w -t "$1" -N "$2" || return 1
	iptables -w -t "$1" -F "$2" || return 1
	while read -r r; do
		[ -n "$r" ] || continue
		# shellcheck disable=SC2086
		iptables -w -t "$1" -A "$2" $r || return 1
	done <<EOF
$3
EOF
}

# jump <table> <from> <to>: first in <from> when it isn't there at all.
jump() {
	iptables -w -t "$1" -C "$2" -j "$3" 2>/dev/null || iptables -w -t "$1" -I "$2" 1 -j "$3"
}

# DOCKER-USER: another dockerd in the namespace jumps there before its own rules (which accept its
# containers' traffic to anywhere) and keeps what's in it. Created here when missing, so a dockerd
# starting later finds our jump already in it.
rules_ok() {
	chain_ok filter "$FWD" "$(fwd_rules)" &&
		chain_ok nat "$NAT" "$(nat_rules)" &&
		iptables -w -C FORWARD -j "$FWD" 2>/dev/null &&
		iptables -w -C DOCKER-USER -j "$FWD" 2>/dev/null &&
		iptables -w -t nat -C POSTROUTING -j "$NAT" 2>/dev/null
}

apply_rules() {
	fill_chain filter "$FWD" "$(fwd_rules)" &&
		fill_chain nat "$NAT" "$(nat_rules)" &&
		{ iptables -w -n -L DOCKER-USER >/dev/null 2>&1 || iptables -w -N DOCKER-USER; } &&
		jump filter DOCKER-USER "$FWD" &&
		jump filter FORWARD "$FWD" &&
		jump nat POSTROUTING "$NAT" &&
		echo "$UP" >"$RUN/uplink"
}

cmd_rules() {
	load_pool || die 3 "no address pool yet (start the engine first)"
	mkdir -p "$RUN"
	UP=$(uplink)
	if rules_ok; then return 0; fi
	[ "${1:-}" = "--check" ] && return 1
	apply_rules || die 4 "couldn't set the network rules"
}

cmd_keeper() {
	load_pool || die 3 "no address pool yet (start the engine first)"
	echo $$ >"$KEEPER_PID"
	while sleep "$KEEP_EVERY"; do
		alive "$DOCKERD_PID" dockerd || break
		UP=$(uplink)
		rules_ok && continue
		if [ "$UP" = "$(cat "$RUN/uplink" 2>/dev/null)" ]; then
			date -u +%Y-%m-%dT%H:%M:%SZ >"$RUN/restored-at"
			log "network rules were changed by something else; set again"
		else
			log "default route now through ${UP:-nothing}; rules set again"
		fi
		apply_rules || log "error: couldn't set the network rules"
	done
	rm -f "$KEEPER_PID"
}

# Waits for the keeper's pid file: when this command ends, WSL ends what is still in its session,
# and a child that hasn't got to setsid yet goes with it (seen: the keeper never ran).
start_keeper() {
	alive "$KEEPER_PID" pierside-engine && return 0
	rm -f "$KEEPER_PID"
	setsid "$ME" keeper </dev/null >>"$LOG" 2>&1 &
	i=0
	until alive "$KEEPER_PID" pierside-engine; do
		i=$((i + 1))
		[ "$i" -gt 50 ] && die 4 "the network rules' keeper didn't start"
		sleep 0.1
	done
}

cmd_start() {
	pool=
	while [ $# -gt 0 ]; do
		case $1 in
		--pool)
			pool=${2:-}
			[ $# -ge 2 ] && shift
			shift
			;;
		*) die 2 "unknown argument: $1" ;;
		esac
	done
	mkdir -p "$RUN" "$ETC"
	if ! load_pool; then
		[ -n "$pool" ] || die 3 "the first start needs --pool"
		valid_pool "$pool" || die 3 "not an address pool: $pool"
		echo "POOL=$pool" >"$CONF.part" && mv -f "$CONF.part" "$CONF" || die 3 "couldn't write $CONF"
		load_pool || die 3 "$CONF is broken"
		log "address pool $POOL"
	fi
	if alive "$DOCKERD_PID" dockerd && [ -S "$SOCK" ]; then
		start_keeper
		echo "running"
		return 0
	fi

	gw=${POOL%.0.0/16}.0.1/24
	ip link show "$BR" >/dev/null 2>&1 || ip link add "$BR" type bridge || die 4 "couldn't create the bridge $BR"
	# Another address there: the pool was changed (set-pool). Only the new gateway stays.
	if ip -4 -o addr show dev "$BR" | grep -v " $gw " | grep -q ' inet '; then
		ip -4 addr flush dev "$BR" || die 4 "couldn't take the old address off $BR"
	fi
	ip -4 addr show dev "$BR" | grep -q " $gw " || ip addr add "$gw" dev "$BR" || die 4 "couldn't give $BR the address $gw"
	ip link set "$BR" up || die 4 "couldn't bring $BR up"
	sysctl -qw net.ipv4.ip_forward=1 || die 4 "couldn't switch on IPv4 forwarding"
	UP=$(uplink)
	apply_rules || die 4 "couldn't set the network rules"

	rm -f "$DOCKERD_PID" /var/run/docker.pid
	ensure_user_conf
	log "starting dockerd (pool $POOL, uplink ${UP:-none})"
	# shellcheck disable=SC2046 # one word per flag, globbing is off
	setsid dockerd $(dockerd_flags) --pidfile "$DOCKERD_PID" \
		</dev/null >>"$LOG" 2>&1 &
	i=0
	while :; do
		if [ -S "$SOCK" ] && docker version >/dev/null 2>&1; then break; fi
		i=$((i + 1))
		if [ "$i" -gt 120 ]; then die 4 "dockerd didn't answer within a minute; $LOG: $(tail -n 3 "$LOG" | tr '\n' ' ')"; fi
		if [ "$i" -gt 4 ] && ! alive "$DOCKERD_PID" dockerd; then
			die 4 "dockerd stopped while starting; $LOG: $(tail -n 3 "$LOG" | tr '\n' ' ')"
		fi
		sleep 0.5
	done
	start_keeper
	echo "started"
}

cmd_stop() {
	if alive "$KEEPER_PID" pierside-engine; then kill "$(cat "$KEEPER_PID")" 2>/dev/null; fi
	rm -f "$KEEPER_PID"
	if ! alive "$DOCKERD_PID" dockerd; then
		echo "not running"
		return 0
	fi
	p=$(cat "$DOCKERD_PID")
	log "stopping dockerd"
	kill -TERM "$p"
	i=0
	while [ -d "/proc/$p" ] && [ "$i" -lt 60 ]; do
		sleep 0.5
		i=$((i + 1))
	done
	if [ -d "/proc/$p" ]; then
		log "dockerd didn't stop within 30 s; killed"
		kill -KILL "$p"
	fi
	echo "stopped"
}

cmd_status() {
	v=$(cat "$ETC/engine-version" 2>/dev/null)
	running=no
	alive "$DOCKERD_PID" dockerd && running=yes
	rules=none
	UP=
	if load_pool; then
		UP=$(uplink)
		if rules_ok; then rules=ok; else rules=missing; fi
	else
		POOL=
	fi
	config=default
	if [ -s "$USER_CONF" ] && [ "$(tr -d ' \t\r\n' <"$USER_CONF")" != "{}" ]; then config=custom; fi
	echo "version=$v running=$running pool=$POOL uplink=$UP rules=$rules config=$config restored=$(cat "$RUN/restored-at" 2>/dev/null)"
}

# config set: the whole file on stdin; dockerd checks it with Pierside's flags (a key also set as a
# flag, an unknown key, a bad value) before it replaces the current one, which is kept for revert.
cmd_config() {
	mkdir -p "$ETC"
	case ${1:-} in
	get)
		if [ -s "$USER_CONF" ]; then cat "$USER_CONF"; else echo '{}'; fi
		;;
	set)
		cat >"$USER_CONF.part" || die 6 "couldn't write $USER_CONF.part"
		# Never started yet: any valid pool does for the check.
		load_pool || POOL=10.213.0.0/16
		# shellcheck disable=SC2046
		if ! out=$(dockerd --validate $(dockerd_flags | sed "s#--config-file $USER_CONF#--config-file $USER_CONF.part#") 2>&1); then
			rm -f "$USER_CONF.part"
			die 6 "$out"
		fi
		if [ -s "$USER_CONF" ]; then cp -f "$USER_CONF" "$USER_CONF.previous"; else echo '{}' >"$USER_CONF.previous"; fi
		mv -f "$USER_CONF.part" "$USER_CONF" || die 6 "couldn't write $USER_CONF"
		log "daemon settings changed"
		echo "saved"
		;;
	revert)
		[ -s "$USER_CONF.previous" ] || die 6 "there are no earlier settings"
		mv -f "$USER_CONF.previous" "$USER_CONF" || die 6 "couldn't write $USER_CONF"
		log "daemon settings put back"
		echo "reverted"
		;;
	*) die 2 "usage: pierside-engine config get | set | revert" ;;
	esac
}

cmd_networks() {
	alive "$DOCKERD_PID" dockerd || die 4 "the engine isn't running"
	docker network ls --format '{{.Name}}' | grep -v -x -e bridge -e host -e none || :
}

# The app has checked that the engine has no networks of its own (cmd_networks) while it ran:
# their subnets come from the old pool, and the rules cover only the new one. dockerd's network
# store goes too: it keeps the default bridge's subnet there and would put the old address back on
# pierside0 (seen with 29.10). With no networks of the user's in it, dockerd only recreates bridge,
# host and none; containers on the default bridge get addresses from the new pool at their start.
cmd_set_pool() {
	pool=${1:-}
	valid_pool "$pool" || die 3 "not an address pool: $pool"
	alive "$DOCKERD_PID" dockerd && die 3 "the engine is running; stop it first"
	mkdir -p "$ETC"
	load_pool && [ "$POOL" = "$pool" ] && { echo "unchanged"; return 0; }
	rm -f /var/lib/docker/network/files/local-kv.db || die 3 "couldn't reset dockerd's network store"
	echo "POOL=$pool" >"$CONF.part" && mv -f "$CONF.part" "$CONF" || die 3 "couldn't write $CONF"
	log "address pool changed to $pool"
	echo "changed"
}

cmd_info() {
	used=$(df -Pk / | awk 'NR == 2 { printf "%.0f", $3 * 1024 }')
	mem=$(awk '$1 == "MemTotal:" { printf "%.0f", $2 * 1024 }' /proc/meminfo)
	swap=$(awk '$1 == "SwapTotal:" { printf "%.0f", $2 * 1024 }' /proc/meminfo)
	echo "used=$used memory=$mem swap=$swap cpus=$(nproc)"
}

cmd_trim() {
	fstrim -v / || die 4 "fstrim failed"
}

# The new rootfs is unpacked next to this one and copied over it with GNU tar, which removes an
# existing file before it writes the new one (its default; --overwrite would write into it):
# files are replaced, never written into, so running programs keep the old ones. The engine's data
# (/var/lib/docker, containerd), the address pool and what WSL generates stay. Files the old
# version had and the new one doesn't (its manifest) are deleted.
cmd_apply_update() {
	# This file is replaced too: carry on from a copy (sh reads a script while it runs).
	case $0 in
	"$RUN"/*) ;;
	*)
		mkdir -p "$RUN" && cp "$ME" "$RUN/updater" || die 5 "couldn't copy the updater"
		exec sh "$RUN/updater" apply-update
		;;
	esac
	alive "$DOCKERD_PID" dockerd && die 5 "the engine is running; stop it first"
	rm -rf "$UPDATE"
	mkdir -p "$UPDATE/root" || die 5 "couldn't create $UPDATE"
	/bin/tar --version 2>/dev/null | grep -q GNU || die 5 "GNU tar is missing"
	/bin/tar -xzf - -C "$UPDATE/root" || die 5 "the new engine couldn't be unpacked"
	[ -s "$UPDATE/root/etc/pierside/engine-version" ] && [ -s "$UPDATE/root/etc/pierside/manifest" ] ||
		die 5 "that isn't Pierside's engine"
	sort "$ETC/manifest" >"$UPDATE/old" 2>/dev/null || : >"$UPDATE/old"
	sort "$UPDATE/root/etc/pierside/manifest" >"$UPDATE/new"
	from=$(cat "$ETC/engine-version" 2>/dev/null)
	/bin/tar -C "$UPDATE/root" \
		--exclude=./var/lib/docker --exclude=./var/lib/containerd \
		--exclude=./etc/pierside/network.conf \
		--exclude=./etc/pierside/daemon.json --exclude=./etc/pierside/daemon.json.previous \
		--exclude=./etc/hosts --exclude=./etc/hostname --exclude=./etc/resolv.conf \
		--exclude=./run --exclude=./tmp --exclude=./var/log --exclude=./proc --exclude=./sys --exclude=./dev \
		-cf - . | /bin/tar -C / -xpf - || die 5 "copying the new engine failed"
	comm -23 "$UPDATE/old" "$UPDATE/new" | while IFS= read -r f; do
		case $f in
		/var/lib/docker/* | /var/lib/containerd/* | "$CONF" | "$USER_CONF" | "$USER_CONF.previous") continue ;;
		esac
		[ -d "$f" ] || rm -f "$f"
	done
	rm -rf "$UPDATE"
	log "updated from ${from:-?} to $(cat "$ETC/engine-version")"
	echo "updated"
}

case ${1:-} in
start) shift; cmd_start "$@" ;;
stop) cmd_stop ;;
rules) shift; cmd_rules "$@" ;;
status) cmd_status ;;
keeper) cmd_keeper ;;
apply-update) cmd_apply_update ;;
config) shift; cmd_config "$@" ;;
networks) cmd_networks ;;
set-pool) shift; cmd_set_pool "$@" ;;
info) cmd_info ;;
trim) cmd_trim ;;
*) die 2 "usage: pierside-engine start [--pool a.b.0.0/16] | stop | rules [--check] | status | apply-update | config get|set|revert | networks | set-pool <pool> | info | trim" ;;
esac
