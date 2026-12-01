#!/usr/bin/env bash
# Run inside a fresh Linux guest, before its runner is registered
# (providers/tart-linux/runner.sh, TARTCI_LINUX_GUEST_HARDEN=1).
#
# The Cirrus Labs Ubuntu base the golden is built from ships an `admin`
# account with a published default password. Softnet stops this guest from
# opening connections to other guests, but it accepts incoming traffic, so a
# guest on Tart's shared NAT could still log in here with that password. This
# locks the account's password, turns sshd password and keyboard-interactive
# login off, and proves both. Key login, which the supervisor uses, and
# passwordless sudo, which the jobs use, are untouched.
#
# Prints TARTCI_GUEST_HARDEN lines; exits non-zero when any proof fails, and
# the supervisor then discards the VM without registering a runner.
set -euo pipefail

account="$(id -un)"
dropin=/etc/ssh/sshd_config.d/00-tartci-pubkey-only.conf

sudo -n install -d -m 0755 /etc/ssh/sshd_config.d
# sshd takes the first value it reads for a keyword and reads sshd_config.d in
# name order, so 00- wins over a cloud-init 50- file that allows passwords.
printf '%s\n' \
  'PasswordAuthentication no' \
  'KbdInteractiveAuthentication no' \
  'PermitRootLogin no' \
  | sudo -n tee "$dropin" >/dev/null
sudo -n chmod 0644 "$dropin"
sudo -n passwd -l "$account" >/dev/null
# The supervisor's first SSH login already started ssh.service (from
# ssh.socket), and that daemon keeps its old configuration until reloaded. A
# failed reload fails the proof; `sshd -T` below reads only the files, so the
# supervisor also proves from the host that the running daemon offers
# publickey only.
if ! sudo -n systemctl try-reload-or-restart ssh.service; then
  printf 'TARTCI_GUEST_HARDEN FAIL sshd reload failed\n'
  exit 1
fi

failed=0
effective="$(sudo -n sshd -T 2>/dev/null || true)"
for want in 'passwordauthentication no' 'kbdinteractiveauthentication no' 'permitrootlogin no'; do
  if printf '%s\n' "$effective" | grep -qx "$want"; then
    printf 'TARTCI_GUEST_HARDEN ok sshd %s\n' "$want"
  else
    printf 'TARTCI_GUEST_HARDEN FAIL sshd does not report: %s\n' "$want"
    failed=1
  fi
done
status="$(sudo -n passwd -S "$account" 2>/dev/null | awk '{print $2}')"
if [ "$status" = L ]; then
  printf 'TARTCI_GUEST_HARDEN ok password locked for %s\n' "$account"
else
  printf 'TARTCI_GUEST_HARDEN FAIL password status for %s is %s, not L\n' "$account" "${status:-unknown}"
  failed=1
fi
exit "$failed"
