# The first step of an engine update, sent by the app (own_engine.rs `stage_update`) and run by the shell of
# the engine that is there, whatever its version: unpacks the new rootfs (stdin) beside it. Nothing of
# the running system is touched. "complete" is written only when all of it is on the disk; from then on the
# new engine finishes the update with its own tools (pierside-engine finish-update).
# Exit 5: this update failed and the engine is as it was; 6: another update runs.
# $1: the rootfs's sha256, handed back to the app when the update is done.
U=/var/lib/pierside-update
fail() { echo "pierside-engine: $*" >&2; rm -f "$U/complete"; rm -rf "$U"; exit 5; }
exec 9>/run/pierside-update.lock
flock -n 9 || { echo "pierside-engine: another update is running" >&2; exit 6; }
rm -f "$U/complete" # first: what is left of a folder half deleted must not count as complete
rm -rf "$U" && mkdir -p "$U/root" || fail "couldn't create $U"
/bin/tar -xzf - -C "$U/root" || fail "the new engine couldn't be unpacked"
[ -s "$U/root/etc/pierside/engine-version" ] && [ -s "$U/root/etc/pierside/manifest" ] || fail "that isn't Pierside's engine"
cp "$U/root/bin/busybox.static" "$U/busybox" && cp "$U/root/usr/local/sbin/pierside-engine" "$U/updater" || fail "the new engine can't install itself"
echo "$1" >"$U/sha256" || fail "couldn't write $U"
sync
{ : >"$U/complete"; } && sync || fail "couldn't write $U"
