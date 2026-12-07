#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# The final check of a borrowed host, as the OS user, after hack/host/wipe.sh wipe and
# hack/host/revert-root.sh. Reads only. Compares the host with what hack/host/baseline.sh --save
# kept: the home entries, the package names, the mode of /dev/kvm, the groups and the sysctls.
# Docker, the files of prep-root.sh and install-tools.sh, a network link of docker or kind, and a
# new entry of ours in ~/.cache or /tmp are differences too, so the docker lines are after
# revert-root.sh USER keep-docker. Copy this script out of the checkout before the wipe.
#   hack/host/final-check.sh
# Last line: FINAL_CHECK_PASS, or FINAL_CHECK_FAILED with the number of differences.
set -u
B="$HOME/.gym-substrate-host/baseline"
[ -s "$B/home.txt" ] || { echo "no baseline under $B"; exit 1; }
bad=0
diff_line() { echo "DIFF: $*"; bad=$((bad + 1)); }

home_now=$(find "$HOME" -mindepth 1 -maxdepth 1 -printf '%f\n' | grep -v -x '.gym-substrate-host' | sort)
echo "home entries: $(echo "$home_now" | wc -l) now, $(wc -l < "$B/home.txt") in the baseline"
d=$(comm -3 <(echo "$home_now") "$B/home.txt" | tr '\n\t' '  ')
[ -z "$d" ] || diff_line "home entries: $d"

pk_now=$(dpkg-query -W -f '${Package}\n' 2>/dev/null | sort)
echo "package names: $(echo "$pk_now" | wc -l) now, $(wc -l < "$B/pkgs.txt") in the baseline"
d=$(comm -3 <(echo "$pk_now") "$B/pkgs.txt" | tr '\n\t' '  ')
[ -z "$d" ] || diff_line "package names: $d"

if [ -s "$B/kvm.txt" ]; then
  k=$(stat -c '%a %U %G' /dev/kvm 2>&1)
  echo "/dev/kvm: $k (baseline $(cat "$B/kvm.txt"))"
  [ "$k" = "$(cat "$B/kvm.txt")" ] || diff_line "/dev/kvm is $k"
fi

g=$(id -Gn "$(id -un)")
echo "groups: $g (baseline $(cat "$B/groups.txt"))"
[ "$(echo "$g" | tr ' ' '\n' | sort | tr '\n' ' ')" = "$(tr ' ' '\n' < "$B/groups.txt" | sort | tr '\n' ' ')" ] || diff_line "groups are $g"

while IFS='=' read -r key want; do
  [ -n "$key" ] || continue
  have=$(sysctl -n "$key" 2>/dev/null | tr '\t' ' ')
  [ "$have" = "$want" ] || diff_line "sysctl $key is $have, baseline $want"
done < "$B/sysctl.txt"
echo "sysctls compared: $(wc -l < "$B/sysctl.txt")"

echo "docker group: $(getent group docker || echo none)"
getent group docker > /dev/null && diff_line "the docker group exists"
for f in /etc/sysctl.d/91-gym-substrate.conf /etc/security/limits.d/91-gym-substrate.conf /var/lib/docker /etc/docker \
  "$HOME/.local/bin/kubectl" "$HOME/.local/bin/uv" "$HOME/.local/bin/uvx" "$HOME/.local/share/uv" "$HOME/.config/uv"; do
  [ -e "$f" ] && diff_line "$f exists"
done

c=$(find "$HOME/.cache" -mindepth 1 -maxdepth 1 -newermt "$(cat "$B/when.txt")" -printf '%f ' 2>/dev/null)
echo "$HOME/.cache entries newer than the baseline: ${c:-none}"
[ -z "$c" ] || diff_line ".cache entries newer than the baseline: $c"
links=$(ip -br link 2>/dev/null | awk '$1 ~ /^(docker0|br-|veth)/ {print $1}' | tr '\n' ' ')
echo "docker and kind network links: ${links:-none}"
[ -z "$links" ] || diff_line "network links: $links"
echo "iptables rules that name DOCKER or KIND (they stay until a reboot): $(sudo -n iptables -S 2>/dev/null | grep -c -E 'DOCKER|KIND')"

mine=$(find /tmp -maxdepth 1 -user "$(id -un)" -newermt "$(cat "$B/when.txt")" 2>/dev/null | wc -l)
echo "/tmp entries of mine newer than the baseline: $mine"
[ "$mine" = 0 ] || diff_line "$mine entries of mine in /tmp"

echo "processes of $(id -un) (this login is among them):"
pgrep -u "$(id -un)" -a | cut -c1-120 | grep -v -E 'sshd|systemd|\(sd-pam\)|final-check|pgrep|cut|grep|head' | head -20

[ "$bad" = 0 ] || { echo "FINAL_CHECK_FAILED: $bad differences"; exit 1; }
echo "FINAL_CHECK_PASS"
