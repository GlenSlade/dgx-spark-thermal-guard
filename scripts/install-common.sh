# Shared by the install-*.sh scripts (sourced, not run). Needs DIR set to the clone.
#
# The root services must not run files the user can edit, or anything running
# as the user could get root by editing them. So the root-run files are copied
# into a root-owned folder, and the units run that copy. The data files
# (state.json, guard-config.json, ...) stay in the clone; the units point back
# at it with MANAGEGPU_DATA. Re-run sudo ./install.sh after a `git pull`; the
# dashboard flags a stale copy.

LIB=/usr/local/lib/dgx-spark-thermal-guard
UNIT_DIR=/usr/local/lib/systemd/system   # below /etc and /run in systemd's search path,
                                         # so `systemctl mask --runtime` can override it
OLD_UNIT_DIR=/etc/systemd/system         # where earlier versions put the units
ROOT_FILES="thermal_guard.py manage_gpu.py managegpu-boot.sh managegpu-cpucap.sh"
SAFE_RE='^/[A-Za-z0-9_./+-]*$'

need_root() { [ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }; }

# Unit files take the path unquoted: refuse anything unusual rather than break.
check_dir() {
  [[ "$DIR" =~ $SAFE_RE ]] || {
    echo "This folder's path ($DIR) contains characters a systemd unit can't take" >&2
    echo "safely (spaces, %, quotes...). Move it to a plain path and re-run." >&2
    exit 2; }
}

install_root_copy() {
  install -d -o root -g root -m 0755 "$LIB"
  local f
  for f in $ROOT_FILES; do
    install -o root -g root -m 0644 "$DIR/$f" "$LIB/$f"
  done
  chmod 0755 "$LIB/managegpu-boot.sh" "$LIB/managegpu-cpucap.sh"
}

# Drop a unit file left in the old location by an earlier version.
remove_old_unit() {
  local unit="$1"
  if [ -f "$OLD_UNIT_DIR/$unit" ]; then
    # its enable symlinks point at the old file: drop them too (callers re-enable)
    find "$OLD_UNIT_DIR" -path "*.wants/$unit" -type l -delete
    rm -f "$OLD_UNIT_DIR/$unit"
    echo "removed the old $OLD_UNIT_DIR/$unit"
  fi
}

# was_disabled <unit>: true if the unit exists (either location) and is disabled.
was_disabled() {
  { [ -f "$UNIT_DIR/$1" ] || [ -f "$OLD_UNIT_DIR/$1" ]; } &&
    [ "$(systemctl is-enabled "$1" 2>/dev/null)" = "disabled" ]
}
