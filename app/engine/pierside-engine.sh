#!/bin/sh
# pierside-engine: runs Pierside's dockerd in this WSL2 distro and keeps its network rules.
#
# All WSL2 distros share one network namespace, so Docker's own iptables rules are off
# (dockerd_flags): a second dockerd there flushes the first one's fixed-name chains. These rules do
# that job for our own networks only, in chains of our own that Docker never touches:
#   - containers on one network reach each other, two of our networks don't reach each other;
#   - out only through the network cards (the default route's; with WSL's mirrored network also a VPN's
#     or a second card's), never into another engine's networks in the shared namespace, and nothing
#     from elsewhere reaches ours;
#   - masquerade out through them.
# Networks in our address pool are matched by it; those with addresses of their own, internal ones and
# IPv6 by their bridges, set again as soon as a network comes or goes (watch).
# The keeper puts them back when something else removes them (iptables -F in another distro, ufw).
#
#   start [--pool <a.b.0.0/16>]   bridge, rules, dockerd, keeper; the pool is kept from the first start
#   stop                          dockerd gets SIGTERM (containers stop cleanly), the keeper ends; exit 7:
#                                 it took too long and was killed
#   rules [--check]               set the rules again / exit 1 when one is missing
#   status                        one line of key=value
#   finish-update                 the staged new rootfs (stage-update.sh) over this one, data kept; can be repeated
#   apply-update                  a new rootfs (tar.gz) on stdin: both steps, for an older app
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
# Exit codes: 2 usage, 3 address pool, 4 start, 5 update, 6 settings refused, 7 killed.
set -u
set -f
umask 022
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
WATCH_PID=$RUN/watch.pid
NETS=$ETC/networks
FWD=PIERSIDE-FWD
NAT=PIERSIDE-NAT
KEEP_EVERY=30
UPDATE=/var/lib/pierside-update
SYSNET=/sys/class/net
STOP_MIN=30
STOP_MAX=300 # own_engine.rs STOP_WAIT is longer
LOG_MAX=10000000
LOG_KEEP=5000000

say() { echo "pierside-engine: $*" >&2; }
log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >>"$LOG"; }
die() { say "$2"; log "error: $2"; exit "$1"; }

# A log that got too long: its last part goes to $LOG.1 and it starts anew, as the same file. All who write to
# it append, so dockerd goes on at the new end. What is written in this very moment can be lost.
cut_log() {
	size=$(stat -c %s "$LOG" 2>/dev/null) && [ "$size" -gt "$LOG_MAX" ] || return 0
	tail -c "$LOG_KEEP" "$LOG" >"$LOG.1.part" && mv -f "$LOG.1.part" "$LOG.1" && : >"$LOG" && log "what was here before is in $LOG.1"
}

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

# The ways out, in one line: the default route's interface (eth0 in NAT mode), then the other network cards
# with an IPv4 address. With mirrored networking each of Windows' networks is one, a VPN's too. Bridges,
# veths, tunnels and the like of any engine here are virtual devices, a card isn't. loopback0 is Windows'
# loopback in that mode.
uplink() {
	def=$(ip -4 route show default 2>/dev/null | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }')
	out=$def
	for i in $(ip -4 -o addr show up scope global 2>/dev/null | awk '{ sub(/@.*/, "", $2); print $2 }' | sort -u); do
		[ "$i" != "$def" ] && [ "$i" != loopback0 ] || continue
		case $(readlink "$SYSNET/$i") in "" | */virtual/*) continue ;; esac
		out="$out $i"
	done
	echo $out
}

is_uplink() { case " $UP " in *" $1 "*) return 0 ;; esac; return 1; }

# ---- our networks that the pool's rules don't cover ----
#
# $NETS, one line per network: <bridge> <yes|no: separate it by its bridge> <uplink|closed> <yes|no: IPv6> <its
# IPv4 subnets, comma-joined, or ->. By bridge: a network with addresses outside the pool, and an internal one.
# Matched by interface, not by address: another engine in the namespace may use the same range.
# The file outlives a stop, so the rules are there before dockerd starts the containers again.

in_pool() {
	case $1 in
	"${POOL%.0.0/16}".*/*) [ "${1#*/}" -ge 16 ] ;;
	*) return 1 ;;
	esac
}

# Reads the engine's networks into $NETS. 1: dockerd didn't answer, the last list stays.
read_networks() {
	i=0
	while :; do
		ids=$(docker network ls -q --no-trunc --filter driver=bridge 2>/dev/null) || return 1
		[ -n "$ids" ] || return 1
		# shellcheck disable=SC2086
		nets=$(docker network inspect $ids --format '{{.Id}} {{.Internal}} {{.EnableIPv6}} {{range .IPAM.Config}}{{.Subnet}},{{end}} {{with index .Options "com.docker.network.bridge.name"}}{{.}}{{end}}' 2>/dev/null) && break
		i=$((i + 1)) # one was removed in between
		[ "$i" -lt 4 ] || return 1
	done
	echo "$nets" | while read -r id internal ipv6 subnets name; do
		br=${name:-br-$(printf %.12s "$id")}
		# Nothing but a bridge of ours: a name the user gave could be another interface's.
		echo "$br" | grep -Eq '^[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}$' && [ "$br" != lo ] && [ "$br" != docker0 ] && [ -d "/sys/class/net/$br/bridge" ] || continue
		own=no way=uplink six=no v4=
		for s in $(echo "$subnets" | tr ',' ' '); do
			case $s in *:*) continue ;; esac
			v4=$v4${v4:+,}$s
			in_pool "$s" || own=yes
		done
		if [ "$internal" = true ]; then own=yes way=closed; fi
		[ "$br" = "$BR" ] && own=no
		[ "$ipv6" = true ] && six=yes
		if [ "$own" = yes ] || [ "$six" = yes ]; then echo "$br $own $way $six ${v4:--}"; fi
	done | sort >"$NETS.part" || return 1
	if cmp -s "$NETS.part" "$NETS"; then rm -f "$NETS.part"; else mv -f "$NETS.part" "$NETS"; fi
}

networks() { [ -f "$NETS" ] && cat "$NETS"; }

# ---- the rules ----

# What iptables-restore gets: our chains, whole. Another process never sees them half filled.
rules_v4() {
	echo "*filter"
	echo ":$FWD - [0:0]"
	networks | while read -r br own way _ _; do
		[ "$own" = yes ] && ! is_uplink "$br" || continue
		echo "-A $FWD -i $br -o $br -m physdev --physdev-is-bridged -j ACCEPT"
		if [ "$way" = uplink ]; then
			for u in $UP; do
				echo "-A $FWD -i $br -o $u -j ACCEPT"
				echo "-A $FWD -i $u -o $br -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT"
			done
		fi
		echo "-A $FWD -i $br -j DROP"
		echo "-A $FWD -o $br -j DROP"
	done
	echo "-A $FWD -s $POOL -d $POOL -m physdev --physdev-is-bridged -j ACCEPT"
	echo "-A $FWD -s $POOL -d $POOL -j DROP"
	for u in $UP; do
		echo "-A $FWD -s $POOL -o $u -j ACCEPT"
		echo "-A $FWD -d $POOL -i $u -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT"
	done
	echo "-A $FWD -s $POOL -j DROP"
	echo "-A $FWD -d $POOL -j DROP"
	echo "COMMIT"
	echo "*nat"
	echo ":$NAT - [0:0]"
	for u in $UP; do
		echo "-A $NAT -s $POOL -o $u -j MASQUERADE"
		networks | while read -r br own way _ v4; do
			[ "$own" = yes ] && [ "$way" = uplink ] && ! is_uplink "$br" && [ "$v4" != - ] || continue
			for s in $(echo "$v4" | tr ',' ' '); do
				in_pool "$s" || echo "-A $NAT -s $s -o $u -j MASQUERADE"
			done
		done
	done
	echo "COMMIT"
}

# IPv6 stays inside each network: dockerd switches IPv6 forwarding on for the first network that has it.
rules_v6() {
	echo "*filter"
	echo ":$FWD - [0:0]"
	networks | while read -r br _ _ six _; do
		[ "$six" = yes ] && ! is_uplink "$br" || continue
		echo "-A $FWD -i $br -o $br -m physdev --physdev-is-bridged -j ACCEPT"
		echo "-A $FWD -i $br -j DROP"
		echo "-A $FWD -o $br -j DROP"
	done
	echo "COMMIT"
}

# Our chains as they are now, in the kernel's words.
chains_now() {
	iptables -w -S "$FWD" 2>/dev/null
	iptables -w -t nat -S "$NAT" 2>/dev/null
	ip6tables -w -S "$FWD" 2>/dev/null || :
}

# IPv6 rules are needed, or there are some to take away. A computer without IPv6 never gets here.
v6_wanted() { networks | grep -q ' yes [^ ]*$' || ip6tables -w -n -L "$FWD" >/dev/null 2>&1; }

# jump <iptables|ip6tables> <table> <from> <to>: first in <from> when it isn't there at all.
jump() {
	"$1" -w -t "$2" -C "$3" -j "$4" 2>/dev/null || "$1" -w -t "$2" -I "$3" 1 -j "$4"
}

# <iptables|ip6tables>: into FORWARD and DOCKER-USER. The latter: another dockerd in the namespace
# jumps there before its own rules (which accept its containers' traffic to anywhere) and keeps what's
# in it. Created here when missing, so a dockerd starting later finds our jump already in it.
jumps() {
	{ "$1" -w -n -L DOCKER-USER >/dev/null 2>&1 || "$1" -w -N DOCKER-USER; } &&
		jump "$1" filter DOCKER-USER "$FWD" &&
		jump "$1" filter FORWARD "$FWD"
}

wanted() { rules_v4; rules_v6; }

# The rules we want are the ones we set last, nobody changed them since, and they are in use.
rules_ok() {
	[ -s "$RUN/rules.set" ] && [ "$(wanted)" = "$(cat "$RUN/rules.wanted" 2>/dev/null)" ] &&
		[ "$(chains_now)" = "$(cat "$RUN/rules.set")" ] &&
		iptables -w -C FORWARD -j "$FWD" 2>/dev/null &&
		iptables -w -C DOCKER-USER -j "$FWD" 2>/dev/null &&
		iptables -w -t nat -C POSTROUTING -j "$NAT" 2>/dev/null || return 1
	v6_wanted || return 0
	ip6tables -w -C FORWARD -j "$FWD" 2>/dev/null && ip6tables -w -C DOCKER-USER -j "$FWD" 2>/dev/null
}

apply_rules() {
	rules_v4 | iptables-restore -w --noflush &&
		jumps iptables &&
		jump iptables nat POSTROUTING "$NAT" || return 1
	if v6_wanted; then
		rules_v6 | ip6tables-restore -w --noflush && jumps ip6tables || return 1
	fi
	chains_now >"$RUN/rules.set" && wanted >"$RUN/rules.wanted" && echo "$UP" >"$RUN/uplink"
}

# <reason the caller knows, for the log, or nothing>: reads the networks and sets what isn't right. One at
# a time: the keeper, the watcher and a command may meet. The subshell keeps the lock from dockerd.
refresh_rules() {
	(
		flock 9
		was=$(cat "$RUN/rules.wanted" 2>/dev/null)
		if alive "$DOCKERD_PID" dockerd; then read_networks; fi
		UP=$(uplink)
		rules_ok && exit 0
		if [ -n "$was" ] && [ "$was" = "$(wanted)" ]; then
			date -u +%Y-%m-%dT%H:%M:%SZ >"$RUN/restored-at"
			log "network rules were changed by something else; set again"
		elif [ -n "$was" ] && [ "$UP" != "$(cat "$RUN/uplink" 2>/dev/null)" ]; then
			log "the way out is now ${UP:-nothing}; rules set again"
		fi
		apply_rules
	) 9>"$RUN/rules.lock"
}

cmd_rules() {
	load_pool || die 3 "no address pool yet (start the engine first)"
	mkdir -p "$RUN"
	if [ "${1:-}" = "--check" ]; then
		UP=$(uplink)
		rules_ok
		return
	fi
	refresh_rules || die 4 "couldn't set the network rules"
}

cmd_keeper() {
	load_pool || die 3 "no address pool yet (start the engine first)"
	echo $$ >"$KEEPER_PID"
	while :; do
		alive "$WATCH_PID" pierside-engine || "$ME" watch &
		sleep "$KEEP_EVERY"
		alive "$DOCKERD_PID" dockerd || break
		refresh_rules || log "error: couldn't set the network rules"
		cut_log
	done
	rm -f "$KEEPER_PID"
}

# Sets the rules as soon as a network is made or removed. Ends with dockerd; the keeper starts it again.
cmd_watch() {
	load_pool || exit 3
	echo $$ >"$WATCH_PID"
	since=$(date +%s)
	refresh_rules || log "error: couldn't set the network rules"
	docker events --since "$since" --filter type=network --filter event=create --filter event=destroy --format x 2>/dev/null |
		while read -r _; do
			refresh_rules || log "error: couldn't set the network rules"
		done
	rm -f "$WATCH_PID"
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
	cut_log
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
	rm -f "$DOCKERD_PID" "$WATCH_PID" /var/run/docker.pid
	if ! refresh_rules; then
		# Rather an engine whose own-range networks wait for dockerd's answer than none.
		log "error: couldn't set the rules of the networks in $NETS; without them"
		rm -f "$NETS"
		refresh_rules || die 4 "couldn't set the network rules"
	fi

	ensure_user_conf
	log "starting dockerd (pool $POOL, uplink ${UP:-none})"
	# shellcheck disable=SC2046 # one word per flag, globbing is off
	setsid dockerd $(dockerd_flags) --pidfile "$DOCKERD_PID" \
		</dev/null >>"$LOG" 2>&1 &
	i=0
	while :; do
		if [ -S "$SOCK" ] && docker version >/dev/null 2>&1; then break; fi
		i=$((i + 1))
		# With many containers on a slow disk it can take minutes; one that gave up is seen below.
		if [ "$i" -gt 480 ]; then die 4 "dockerd didn't answer within 4 minutes; $LOG: $(tail -n 3 "$LOG" | tr '\n' ' ')"; fi
		if [ "$i" -gt 4 ] && ! alive "$DOCKERD_PID" dockerd; then
			die 4 "dockerd stopped while starting; $LOG: $(tail -n 3 "$LOG" | tr '\n' ' ')"
		fi
		sleep 0.5
	done
	refresh_rules || die 4 "couldn't set the network rules"
	start_keeper
	echo "started"
}

# The running containers, one line each: <pid> <id> <its own stop time in seconds, or nothing>.
running_containers() {
	ids=$(timeout 3 docker ps -q --no-trunc 2>/dev/null)
	[ -n "$ids" ] || return 0
	# shellcheck disable=SC2086
	timeout 3 docker inspect --format '{{.State.Pid}} {{.Id}} {{with .Config.StopTimeout}}{{.}}{{end}}' $ids 2>/dev/null
}

# <running_containers>: how long dockerd may take to stop, in seconds. It gives each container its own
# stop time (and 5 s more than the longest one), so we wait longer than that.
stop_limit() {
	echo "$1" | awk -v l="$STOP_MIN" -v m="$STOP_MAX" '$3 != "" { t = $3 < 0 ? m : $3 + 15; if (t > l) l = t } END { print (l > m ? m : l) }'
}

cmd_stop() {
	if alive "$KEEPER_PID" pierside-engine; then kill "$(cat "$KEEPER_PID")" 2>/dev/null; fi
	rm -f "$KEEPER_PID"
	if ! alive "$DOCKERD_PID" dockerd; then
		echo "not running"
		return 0
	fi
	p=$(cat "$DOCKERD_PID")
	was=$(running_containers) # asked before dockerd is told to stop
	limit=$(stop_limit "$was")
	log "stopping dockerd (up to $limit s)"
	kill -TERM "$p"
	i=0
	while [ -d "/proc/$p" ] && [ "$i" -lt "$((limit * 2))" ]; do
		sleep 0.5
		i=$((i + 1))
	done
	if [ -d "/proc/$p" ]; then
		log "error: dockerd didn't stop within $limit s; killed, with the containers still running"
		kill -KILL "$p"
		# They would go on without it, and the next dockerd waits for them again before it answers.
		echo "$was" | while read -r pid id _; do
			[ -n "$id" ] && grep -q "$id" "/proc/$pid/cgroup" 2>/dev/null && kill -KILL "$pid"
		done
		echo "killed"
		return 7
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
	echo "version=$v running=$running pool=$POOL uplink=$(echo "$UP" | tr " " ,) rules=$rules config=$config restored=$(cat "$RUN/restored-at" 2>/dev/null)"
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

# An update has two steps, so that it can be cut off at any moment (a crash, Windows shutting down) and still be
# finished. First the new rootfs is unpacked beside this one and written to the disk ($UPDATE, stage-update.sh,
# sent by the app). Then finish-update copies it over this one with the new engine's own script and a static
# busybox: nothing of what it replaces is needed, so the app can call it again however broken the rest is.
#
# GNU tar and busybox's remove an existing file before they write the new one: files are replaced, never
# written into, so running programs keep the old ones. The engine's data (/var/lib/docker, containerd), the
# address pool, the user's settings and what WSL generates stay. Files the old version had and the new one
# doesn't (its manifest) are deleted.

# For an app of 2.7.2 or older, which hands the rootfs to this command and knows no second step.
cmd_apply_update() {
	alive "$DOCKERD_PID" dockerd && die 5 "the engine is running; stop it first"
	rm -f "$UPDATE/complete"
	rm -rf "$UPDATE" && mkdir -p "$UPDATE/root" || die 5 "couldn't create $UPDATE"
	/bin/tar -xzf - -C "$UPDATE/root" || die 5 "the new engine couldn't be unpacked"
	[ -s "$UPDATE/root/etc/pierside/engine-version" ] && [ -s "$UPDATE/root/etc/pierside/manifest" ] ||
		die 5 "that isn't Pierside's engine"
	# An older engine has neither the tools nor the command: these do.
	cp /bin/busybox.static "$UPDATE/busybox" && cp "$ME" "$UPDATE/updater" || die 5 "couldn't copy the updater"
	sync
	: >"$UPDATE/complete" && sync || die 5 "couldn't write $UPDATE"
	exec "$UPDATE/busybox" sh "$UPDATE/updater" finish-update
}

cmd_finish_update() {
	# From here on only the static busybox.
	"$UPDATE/busybox" mkdir -p "$UPDATE/bin" "$RUN" && "$UPDATE/busybox" --install -s "$UPDATE/bin" || { say "the updater's tools are missing"; exit 5; }
	PATH=$UPDATE/bin
	exec 9>/run/pierside-update.lock
	# The app was ended while it waited for this same step, which went on: wait for it. (With the engine's own
	# tools as well: the other one deletes $UPDATE at its end.)
	i=0
	until PATH=$PATH:/usr/bin:/bin flock -n 9; do
		[ $((i += 1)) -le 120 ] || { say "another update is running"; exit 5; }
		PATH=$PATH:/usr/bin:/bin sleep 1
	done
	if [ ! -f "$UPDATE/complete" ]; then
		PATH=/usr/bin:/bin
		[ $i -gt 0 ] || die 5 "there is no update to finish"
		echo "updated=$(cat "$ETC/engine-version") sha256="
		return 0
	fi
	alive "$DOCKERD_PID" dockerd && die 5 "the engine is running; stop it first"
	from=$(cat "$ETC/engine-version" 2>/dev/null)
	# What the old version brought: kept before its manifest is replaced. A second try uses the first one's.
	if [ ! -f "$UPDATE/old" ]; then
		sort "$ETC/manifest" >"$UPDATE/old.part" 2>/dev/null || : >"$UPDATE/old.part"
		mv "$UPDATE/old.part" "$UPDATE/old"
		sync
	fi
	cd "$UPDATE/root" || die 5 "couldn't read $UPDATE"
	sort etc/pierside/manifest >"$UPDATE/new"
	rm -rf var/lib/docker var/lib/containerd run tmp var/log proc sys dev etc/hosts etc/hostname etc/resolv.conf \
		".$CONF" ".$NETS" ".$USER_CONF" ".$USER_CONF.previous"
	# The files WSL needs to run anything here at all: written beside, then renamed, so they are never half there.
	for p in etc/passwd etc/group etc/shadow etc/wsl.conf; do
		rm -f "/$p.new" && cp -p "$p" "/$p.new" || die 5 "copying the new engine failed (/$p)"
	done
	sync
	for p in etc/passwd etc/group etc/shadow etc/wsl.conf; do
		mv "/$p.new" "/$p" || die 5 "copying the new engine failed (/$p)"
	done
	(set -o pipefail; tar -cf - -X /dev/stdin . <<-END | tar -C / -xpf -
		./etc/passwd
		./etc/group
		./etc/shadow
		./etc/wsl.conf
	END
	) || die 5 "copying the new engine failed"
	bad=$(find . ! -type d | while IFS= read -r p; do
		if [ -L "$p" ]; then
			[ "$(readlink "$p")" = "$(readlink "/$p")" ] || echo "$p"
		elif [ -L "/$p" ] || ! cmp -s "$p" "/$p"; then
			echo "$p"
		fi
	done | head -n 3)
	[ -z "$bad" ] || die 5 "these files of the new engine didn't arrive: $(echo "$bad" | tr '\n' ' ')"
	comm -23 "$UPDATE/old" "$UPDATE/new" | while IFS= read -r p; do
		case $p in
		/var/lib/docker/* | /var/lib/containerd/* | "$UPDATE"/* | "$CONF" | "$NETS" | "$USER_CONF" | "$USER_CONF.previous") continue ;;
		esac
		[ -d "$p" ] || rm -f "$p"
	done
	sync
	to=$(cat "$ETC/engine-version")
	log "updated from ${from:-?} to $to"
	echo "updated=$to sha256=$(cat "$UPDATE/sha256" 2>/dev/null)"
	cd /
	rm -f "$UPDATE/complete"
	"$UPDATE/busybox" rm -rf "$UPDATE"
}

case ${1:-} in
start) shift; cmd_start "$@" ;;
stop) cmd_stop ;;
rules) shift; cmd_rules "$@" ;;
status) cmd_status ;;
keeper) cmd_keeper ;;
watch) cmd_watch ;;
apply-update) cmd_apply_update ;;
finish-update) cmd_finish_update ;;
config) shift; cmd_config "$@" ;;
networks) cmd_networks ;;
set-pool) shift; cmd_set_pool "$@" ;;
info) cmd_info ;;
trim) cmd_trim ;;
*) die 2 "usage: pierside-engine start [--pool a.b.0.0/16] | stop | rules [--check] | status | apply-update | finish-update | config get|set|revert | networks | set-pool <pool> | info | trim" ;;
esac
