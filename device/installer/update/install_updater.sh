#!/usr/bin/env bash
# Installs the root updater that remote updates rely on. Safe to run again.
# Called by install.sh; run it on its own to add remote update to a device
# that was installed before 0.1.14, after the files of the release are in place.
# Files that are changed by hand later need it again, or updates are refused.
set -Eeuo pipefail

readonly INSTALL_ROOT="/opt/stream-hub-device"
readonly DATA_DIR="/etc/stream-hub"
readonly SHARED_GROUP="stream-hub"
readonly SOURCE_ROOT="${STREAM_HUB_SOURCE_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)}"
readonly SUDOERS="/etc/sudoers.d/stream-hub-update"

fail() { printf '\n[stream-hub-update-install] ERROR: %s\n' "$*" >&2; exit 1; }

[[ "${EUID}" -eq 0 ]] || fail "Run as root"
getent group "${SHARED_GROUP}" >/dev/null || fail "group ${SHARED_GROUP} is missing; run the device installer first"

install -o root -g root -m 0755 \
  "${SOURCE_ROOT}/device/installer/update/stream_hub_update.py" \
  /usr/local/sbin/stream-hub-update
install -o root -g root -m 0644 \
  "${SOURCE_ROOT}/device/installer/systemd/stream-hub-update.service" \
  /etc/systemd/system/stream-hub-update.service
install -o root -g root -m 0644 \
  "${SOURCE_ROOT}/device/installer/systemd/stream-hub-update-recover.service" \
  /etc/systemd/system/stream-hub-update-recover.service

# Root-only working area; the agent may read the result file in it.
install -d -o root -g root -m 0755 "${INSTALL_ROOT}/update"
# Where the agent leaves the package it downloaded.
install -d -o root -g "${SHARED_GROUP}" -m 2770 "${DATA_DIR}/update"

candidate="$(mktemp)"
trap 'rm -f "${candidate}"' EXIT
printf '%s\n' \
  'stream-agent ALL=(root) NOPASSWD: /usr/bin/systemctl start --no-block stream-hub-update.service' \
  >"${candidate}"
visudo -cf "${candidate}" >/dev/null || fail "sudoers rule did not validate"
install -o root -g root -m 0440 "${candidate}" "${SUDOERS}"

systemctl daemon-reload
systemctl enable stream-hub-update-recover.service >/dev/null
# An update can only be undone if the release it starts from is known to be
# whole. Checks the installed files against this source and lists them.
/usr/bin/python3 /usr/local/sbin/stream-hub-update seal "${SOURCE_ROOT}" \
  || fail "the installed release does not match ${SOURCE_ROOT}"
printf '[stream-hub-update-install] updater installed\n'
