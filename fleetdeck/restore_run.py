"""Restore test, step 2: the script that restores a copy of a guest on its node, boots it and deletes it.

The whole test is one POSIX sh script that runs as root on the Proxmox node. Run detached (see
detached.py), it finishes and cleans up even if the dashboard stops. It only ever deletes a guest it
restored itself: the ID was unused before, this run recorded it, and the config carries our tag (or is
still locked by the restore this very run started).

The script reports through lines that start with ``@@``; :func:`apply_marker` turns them into the job's state.
"""

from __future__ import annotations

import math
import re
import shlex

from .models import RestoreTestState
from .restore_test import GIB, SAFE_KEYS, Disk, RestorePlan

TAG = "fleetdeck-restore-test"
ID_FIRST, ID_LAST = 9900, 9999
RECORDS = "/var/lib/homelab-manager/restore-test"
CPU_LIMIT = 2
BWLIMIT_KIB = 102400  # 100 MiB/s, so a test does not starve the running guests of disk
RESTORE_TIMEOUT = 7200
BOOT_TIMEOUT = 300
_MOUNT = re.compile(r"^/[A-Za-z0-9._@+/-]*$")
_STORAGE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")


def _disk_arg(storage: str, disk: Disk) -> str:
    size = max(1, math.ceil((disk.size_bytes or 0) / GIB))
    value = f"{storage}:{size}"
    if disk.key != "rootfs":
        if not disk.mount or not _MOUNT.match(disk.mount):
            raise ValueError(f"the backup's config has an unusual mount path on {disk.key}, so it is not restored")
        value += f",mp={disk.mount}"
    return f"--{disk.key} {shlex.quote(value)}"


def _restore_command(plan: RestorePlan, storage: str) -> str:
    vol = shlex.quote(plan.volid)
    if plan.kind == "qemu":
        return f'qmrestore {vol} "$ID" --storage {storage} --unique 1 --bwlimit {BWLIMIT_KIB}'
    # Naming the disks makes Proxmox ignore the backup's own list, so bind mounts of live data stay out.
    disks = " ".join(_disk_arg(storage, d) for d in plan.safe.disks)
    return (
        f'pct restore "$ID" {vol} --storage {storage} {disks} --unprivileged 1 --onboot 0 '
        f"--memory {plan.safe.memory_mb} --swap 0 --tags {TAG} --bwlimit {BWLIMIT_KIB}"
    )


def _check_block(plan: RestorePlan) -> str:
    """How the started copy is checked: a command inside a container, the guest agent inside a VM."""
    if plan.kind == "lxc":
        return """n=0
while [ $n -lt 30 ]; do
  timeout 10 pct exec "$ID" -- true >/dev/null 2>&1 && { up=1; break; }
  sleep 2; n=$((n+1))
done
sleep 10
{ [ -n "$up" ] && pct status "$ID" | grep -q running; } || fail "It started but did not answer a command inside it"
result pass "Restored, started and answered a command inside it"
"""
    if plan.safe.has_agent:
        return f"""end=$(($(date +%s) + {BOOT_TIMEOUT}))
while [ "$(date +%s)" -lt $end ]; do
  qm agent "$ID" ping >/dev/null 2>&1 && {{ up=1; break; }}
  sleep 5
done
[ -n "$up" ] || fail "It started but its guest agent did not answer"
result pass "Restored, started and its guest agent answered"
"""
    return """sleep 30
qm status "$ID" | grep -q running || fail "It stopped again right after starting"
result partial "Restored and started. It has no guest agent, so nothing inside could be checked"
"""


def build_script(plan: RestorePlan, storage: str, run_id: str) -> str:
    if not _STORAGE.match(storage):
        raise ValueError(f"unusual storage name {storage!r}")
    if not re.match(r"^[A-Za-z0-9]{1,32}$", run_id):
        raise ValueError("bad run id")
    lxc = plan.kind == "lxc"
    tool = "pct" if lxc else "qm"
    conf_dir = "lxc" if lxc else "qemu-server"
    disk_keys = "rootfs|mp[0-9]+" if lxc else "(scsi|virtio|sata|ide)[0-9]+|efidisk0|tpmstate0"
    plain = "|".join(k for k in SAFE_KEYS[plan.kind] if k != "boot")
    name_key = "hostname" if lxc else "name"
    name = "fdtest-" + (re.sub(r"[^A-Za-z0-9-]+", "-", plan.name).strip("-")[:50] or str(plan.vmid))
    return f"""
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH
export LC_ALL=C
TAG={TAG}
DIR={RECORDS}
CONF=/etc/pve/{conf_dir}
ID= ; CREATING= ; RESULT= ; CLEAN=
step() {{ echo "@@step $1"; }}
result() {{ RESULT=$1; echo "@@result $1 $2"; }}
fail() {{ result fail "$1"; exit 1; }}

volumes() {{ pvesm list {storage} --vmid "$1" 2>/dev/null | awk 'NR>1 {{print $1}}'; }}

# Deletes one test copy. The caller has already made sure it is ours.
destroy() {{
  d_tool=$1; d_id=$2; d_conf=$3
  values=$(awk -F': ' '/^\\[/ {{exit}} {{print $2}}' "$d_conf" | cut -d, -f1)
  owned=$(echo "$values" | grep -E "^[^/]+:(.*/)?(vm|subvol|base)-$d_id-")
  $d_tool unlock "$d_id" >/dev/null 2>&1
  $d_tool stop "$d_id" >/dev/null 2>&1
  $d_tool destroy "$d_id" 2>&1
  [ -e "$d_conf" ] && return 1
  for v in $owned; do pvesm free "$v" >/dev/null 2>&1; done
  return 0
}}

cleanup() {{
  trap '' INT TERM HUP
  if [ -z "$ID" ]; then
    echo "@@cleanup done Nothing was created"
  else
    step cleanup
    C=$CONF/$ID.conf
    if [ ! -e "$C" ]; then
      for v in $(volumes "$ID"); do pvesm free "$v" 2>&1; done
      CLEAN=done
    elif grep -q "^tags:.*$TAG" "$C" || {{ [ -n "$CREATING" ] && grep -qx 'lock: create' "$C"; }}; then
      destroy {tool} "$ID" "$C" && CLEAN=done
    fi
    if [ "$CLEAN" = done ]; then
      rm -f "$DIR/{run_id}.run"
      echo "@@cleanup done The test copy $ID was deleted"
    else
      echo "@@cleanup failed The test copy $ID is still on the node. Check it, then run: {tool} destroy $ID"
    fi
  fi
  [ -n "$RESULT" ] || result fail "The test stopped before it finished"
}}

mkdir -p "$DIR" || fail "could not create $DIR"
exec 9>"$DIR/lock"
flock -n 9 || fail "another restore test is running on this node"
trap 'exit 130' INT TERM HUP
trap cleanup EXIT

# Copies left by a run that was cut off (node reboot, power cut).
for rec in "$DIR"/*.run; do
  [ -e "$rec" ] || continue
  read -r r_tool r_id r_dir < "$rec"
  r_conf=/etc/pve/$r_dir/$r_id.conf
  if [ ! -e "$r_conf" ]; then rm -f "$rec"
  elif grep -q "^tags:.*$TAG" "$r_conf"; then
    echo "== Deleting the test copy $r_id left by an earlier test"
    destroy "$r_tool" "$r_id" "$r_conf" && rm -f "$rec"
  else echo "! $r_id was used by an earlier test but is not tagged as a test copy, so it is not touched"
  fi
done

step prepare
i={ID_FIRST}
while [ $i -le {ID_LAST} ]; do
  if pvesh get /cluster/nextid --vmid $i >/dev/null 2>&1 && [ -z "$(volumes $i)" ]; then ID=$i; break; fi
  i=$((i+1))
done
[ -n "$ID" ] || fail "no unused ID between {ID_FIRST} and {ID_LAST}"
echo "@@id $ID"
echo "{tool} $ID {conf_dir}" > "$DIR/{run_id}.run" || {{ ID= ; fail "could not write the test's record"; }}

step restore
echo "== Restoring the backup to the new ID $ID on {storage}"
CREATING=1
timeout {RESTORE_TIMEOUT} {_restore_command(plan, storage)} 2>&1 || fail "The restore failed. The log says why"

step isolate
C=$CONF/$ID.conf
[ -e "$C" ] || fail "The restore made no config for $ID"
# Rewrite the config from the safe list: no network card, no host mounts, no hardware, no hooks.
new=$(awk '
  /^\\[/ {{ exit }}
  {{ key=$0; sub(/:.*/, "", key); val=$0; sub(/^[^:]*:[ ]*/, "", val) }}
  key ~ /^({plain})$/ {{ print; next }}
  key ~ /^({disk_keys})$/ && index(val, "{storage}:") == 1 && val !~ /media=cdrom/ {{ print; disks[key]=1; next }}
  key == "boot" {{ boot=val; next }}
  END {{
    if (boot ~ /^order=/) {{
      sub(/^order=/, "", boot); n=split(boot, o, ";"); s=""
      for (i=1; i<=n; i++) if (o[i] in disks) s = s (s == "" ? "" : ";") o[i]
      if (s != "") print "boot: order=" s
    }} else if (boot != "") print "boot: " boot
  }}
' "$C")
# Kept even if the rewrite fails, so the copy stays recognisable.
printf '%s\\n{name_key}: {name}\\nonboot: 0\\ncpulimit: {CPU_LIMIT}\\ntags: %s\\n' "$new" "$TAG" > "$DIR/{run_id}.conf"
cat "$DIR/{run_id}.conf" > "$C" || fail "Could not write the copy's config"
rm -f "$DIR/{run_id}.conf"
CREATING=
left=$({tool} config "$ID" | awk -F: '{{print $1}}' |
  grep -Ev '^({plain}|{disk_keys}|boot|{name_key}|onboot|cpulimit|tags|digest)$')
[ -z "$left" ] || fail "The copy still has settings that are not on the safe list: $(echo $left). It was not started"
{'grep -qx "unprivileged: 1" "$C" || fail "The copy is privileged, so it was not started"' if lxc else ""}
echo "== The copy has no network card and only its own disks"

step boot
timeout {BOOT_TIMEOUT} {tool} start "$ID" 2>&1 || fail "The copy did not start"

step check
up=
{_check_block(plan)}
"""


def apply_marker(state: RestoreTestState, line: str) -> bool:
    """Updates ``state`` from one ``@@`` line of the script. False: an ordinary line, to show in the log."""
    if not line.startswith("@@"):
        return False
    key, _, rest = line[2:].strip().partition(" ")
    if key == "step":
        state.step = rest
    elif key == "id" and rest.isdigit():
        state.copy_id = int(rest)
    elif key in ("result", "cleanup"):
        value, _, note = rest.partition(" ")
        if key == "result" and value in ("pass", "partial", "fail"):
            # The first verdict is the one that counts: cleanup adds a generic one if none was given.
            if state.result is None:
                state.result, state.result_note = value, note
                if value == "fail":
                    state.failed_step = state.step
        elif key == "cleanup" and value in ("done", "failed"):
            state.cleanup, state.cleanup_note = value, note
    return True
