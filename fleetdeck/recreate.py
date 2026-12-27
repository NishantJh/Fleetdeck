"""Updating a Docker container that was not made with Compose.

There is no file to ``compose up`` again, so the container is rebuilt from what Docker says about it
(``docker inspect``): pull the image, stop the old container and keep it renamed, create a new one with the
same settings from the new image, start it and watch it. If any step fails, or the new one does not stay up,
the new one is removed and the old one is renamed back and started. Only the old container is removed at the
end, never its volumes.

Settings are only copied when we know how to say them again. A container with a setting that is not covered
(or one that another tool manages) is refused before anything is touched, with the reason.

Nothing here talks to a machine: the scripts are run by the job code over the machine's executor.
"""

import json
import re
import shlex
from dataclasses import dataclass

# A job's ``stack`` field holds this prefix plus the container name for these updates. A Compose project name
# can't contain ":", so it never collides with a stack.
PREFIX = "container:"
BACKUP_SUFFIX = ".fleetdeck-old"
IMAGE_MARK = "__FD_IMAGE__"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_HEX12 = re.compile(r"^[0-9a-f]{12}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")

# Labels that show another tool owns the container: it would undo or fight an update done from here.
_MANAGED_BY = (
    ("com.docker.compose.", "it belongs to a Compose project"),
    ("com.docker.stack.", "it belongs to a Docker stack"),
    ("com.docker.swarm.", "it belongs to a Docker swarm service"),
    ("net.unraid.docker.", "Unraid manages it"),
    ("io.portainer.", "Portainer manages it"),
    ("arcane", "Arcane manages it"),
)

# HostConfig entries with nothing to carry over (defaults, or covered by Mounts / the network code).
_IGNORED = frozenset(
    "Binds Mounts PortBindings NetworkMode LogConfig ContainerIDFile ConsoleSize MaskedPaths ReadonlyPaths "
    "Isolation MemorySwappiness KernelMemory KernelMemoryTCP VolumeDriver Cgroup CpuCount CpuPercent "
    "IOMaximumIOps IOMaximumBandwidth CpuRealtimePeriod CpuRealtimeRuntime BlkioWeight".split()
)
# HostConfig entries copied by _host_args. Anything else with a value is a setting we can't repeat.
_HANDLED = frozenset(
    "Privileged ReadonlyRootfs Init PublishAllPorts AutoRemove RestartPolicy CapAdd CapDrop Devices "
    "DeviceCgroupRules DeviceRequests ExtraHosts Dns DnsSearch DnsOptions GroupAdd SecurityOpt Sysctls Ulimits "
    "ShmSize Memory MemoryReservation MemorySwap NanoCpus CpuShares CpusetCpus CpusetMems CpuQuota CpuPeriod "
    "PidsLimit OomKillDisable OomScoreAdj PidMode IpcMode UTSMode UsernsMode CgroupnsMode Runtime Tmpfs".split()
)
_DEFAULT_SHM = 67108864


class Unsupported(ValueError):
    """The container can't be rebuilt exactly; the message says why."""


@dataclass
class Plan:
    name: str
    image: str
    old_image_id: str
    create: list[str]  # arguments for ``docker create`` after ``--name``, image excluded
    command: list[str]  # arguments after the image
    env: list[str]
    networks: list[tuple[str, list[str]]]  # extra networks to connect before start: (network, options)
    stop_timeout: int | None = None


def backup_name(name: str) -> str:
    return name + BACKUP_SUFFIX


def is_container_job(stack: str | None) -> bool:
    return bool(stack) and stack.startswith(PREFIX)


def container_of(stack: str) -> str:
    return stack[len(PREFIX) :]


def valid_name(name: str) -> bool:
    return bool(_NAME.match(name))


def inspect_script(name: str) -> str:
    """Reads the container and the image it was made from. Changes nothing."""
    n = shlex.quote(name)
    return (
        "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH\n"
        f"docker inspect --type container {n} || exit 2\n"
        f'echo "{IMAGE_MARK}"\n'
        f"docker image inspect \"$(docker inspect --type container --format '{{{{.Image}}}}' {n})\" || exit 3\n"
    )


def parse_inspect(stdout: str) -> tuple[dict, dict]:
    head, sep, tail = stdout.partition(IMAGE_MARK)
    try:
        container, image = json.loads(head)[0], json.loads(tail)[0] if sep else {}
    except (ValueError, IndexError, KeyError, TypeError):
        raise Unsupported("Docker's description of the container could not be read") from None
    if not isinstance(container, dict) or not isinstance(image, dict):
        raise Unsupported("Docker's description of the container could not be read")
    return container, image


def _list(value) -> list:
    return list(value) if isinstance(value, list) else []


def _q(args: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in args)


def _ns(value) -> str:
    return f"{int(value)}ns"


def _mounts(container: dict, out: list[str]) -> None:
    for m in _list(container.get("Mounts")):
        kind, dest = m.get("Type"), m.get("Destination", "")
        if not dest.startswith("/"):
            raise Unsupported(f"a mount point {dest!r} is not an absolute path")
        if kind == "bind":
            opts = ["ro" if not m.get("RW", True) else ""]
            opts += [o for o in str(m.get("Mode", "")).split(",") if o in ("z", "Z")]
            prop = m.get("Propagation") or "rprivate"
            if prop != "rprivate":
                opts.append(prop)
            spec = f"{m.get('Source', '')}:{dest}" + (":" + ",".join(o for o in opts if o) if any(opts) else "")
            out += ["-v", spec]
        elif kind == "volume":
            if not m.get("Name"):
                raise Unsupported(f"the volume at {dest} has no name")
            spec = f"{m['Name']}:{dest}" + ("" if m.get("RW", True) else ":ro")
            out += ["-v", spec]
        elif kind == "tmpfs":
            pass  # carried by HostConfig.Tmpfs
        else:
            raise Unsupported(f"the {kind} mount at {dest} is not supported")


def _host_args(hc: dict, out: list[str]) -> None:
    for key, value in hc.items():
        if key not in _HANDLED and key not in _IGNORED and value:
            raise Unsupported(f"it uses the setting {key}, which can't be copied exactly")
    if hc.get("Privileged"):
        out.append("--privileged")
    if hc.get("ReadonlyRootfs"):
        out.append("--read-only")
    if hc.get("Init"):
        out.append("--init")
    if hc.get("PublishAllPorts"):
        out.append("-P")
    if hc.get("AutoRemove"):
        out.append("--rm")
    rp = hc.get("RestartPolicy") or {}
    if rp.get("Name") not in (None, "", "no"):
        retries = rp.get("MaximumRetryCount") or 0
        out += ["--restart", rp["Name"] + (f":{retries}" if rp["Name"] == "on-failure" and retries else "")]
    for key, flag in (("CapAdd", "--cap-add"), ("CapDrop", "--cap-drop"), ("GroupAdd", "--group-add")):
        for v in _list(hc.get(key)):
            out += [flag, str(v)]
    for key, flag in (
        ("DeviceCgroupRules", "--device-cgroup-rule"),
        ("ExtraHosts", "--add-host"),
        ("Dns", "--dns"),
        ("DnsSearch", "--dns-search"),
        ("DnsOptions", "--dns-option"),
        ("SecurityOpt", "--security-opt"),
    ):
        for v in _list(hc.get(key)):
            out += [flag, str(v)]
    for d in _list(hc.get("Devices")):
        out += ["--device", f"{d['PathOnHost']}:{d['PathInContainer']}:{d.get('CgroupPermissions') or 'rwm'}"]
    for r in _list(hc.get("DeviceRequests")):
        if r.get("Driver") or r.get("Options") or r.get("Capabilities") not in ([["gpu"]], None):
            raise Unsupported("it uses a GPU request with options that can't be copied exactly")
        ids = _list(r.get("DeviceIDs"))
        count = r.get("Count", -1)
        out += ["--gpus", f"device={','.join(ids)}" if ids else "all" if count == -1 else str(count)]
    for k, v in (hc.get("Sysctls") or {}).items():
        out += ["--sysctl", f"{k}={v}"]
    for u in _list(hc.get("Ulimits")):
        out += ["--ulimit", f"{u['Name']}={u['Soft']}:{u['Hard']}"]
    for path, opts in (hc.get("Tmpfs") or {}).items():
        out += ["--tmpfs", f"{path}:{opts}" if opts else path]
    shm = hc.get("ShmSize")
    if shm and shm != _DEFAULT_SHM:
        out += ["--shm-size", str(shm)]
    memory, swap = hc.get("Memory") or 0, hc.get("MemorySwap") or 0
    if memory:
        out += ["--memory", str(memory)]
    if hc.get("MemoryReservation"):
        out += ["--memory-reservation", str(hc["MemoryReservation"])]
    if swap and swap != 2 * memory and (memory or swap == -1):
        out += ["--memory-swap", str(swap)]
    if hc.get("NanoCpus"):
        out += ["--cpus", f"{hc['NanoCpus'] / 1e9:.9g}"]
    for key, flag in (
        ("CpuShares", "--cpu-shares"),
        ("CpusetCpus", "--cpuset-cpus"),
        ("CpusetMems", "--cpuset-mems"),
        ("CpuQuota", "--cpu-quota"),
        ("CpuPeriod", "--cpu-period"),
        ("OomScoreAdj", "--oom-score-adj"),
    ):
        if hc.get(key):
            out += [flag, str(hc[key])]
    if (hc.get("PidsLimit") or 0) != 0:
        out += ["--pids-limit", str(hc["PidsLimit"])]
    if hc.get("OomKillDisable"):
        out.append("--oom-kill-disable")
    for key, flag, default in (
        ("PidMode", "--pid", ""),
        ("UTSMode", "--uts", ""),
        ("UsernsMode", "--userns", ""),
    ):
        if hc.get(key) not in (None, default):
            out += [flag, hc[key]]
    if hc.get("IpcMode") not in (None, "", "private"):
        out += ["--ipc", hc["IpcMode"]]
    if hc.get("CgroupnsMode") in ("host", "private"):
        out += ["--cgroupns", hc["CgroupnsMode"]]
    if hc.get("Runtime") not in (None, "", "runc"):
        out += ["--runtime", hc["Runtime"]]
    log = hc.get("LogConfig") or {}
    if log.get("Config") or log.get("Type") not in (None, "", "json-file"):
        out += ["--log-driver", log.get("Type") or "json-file"]
        for k, v in (log.get("Config") or {}).items():
            out += ["--log-opt", f"{k}={v}"]
    for binding, hosts in (hc.get("PortBindings") or {}).items():
        for h in hosts or [{}]:
            ip, port = h.get("HostIp") or "", h.get("HostPort") or ""
            out += ["-p", f"{ip}:{port}:{binding}" if ip else f"{port}:{binding}" if port else binding]


def _health(config: dict, image: dict, out: list[str]) -> None:
    mine, theirs = config.get("Healthcheck"), (image.get("Config") or {}).get("Healthcheck")
    if not mine or mine == theirs:
        return
    test = _list(mine.get("Test"))
    if test == ["NONE"]:
        out.append("--no-healthcheck")
        return
    if test[:1] == ["CMD-SHELL"] and len(test) == 2:
        out += ["--health-cmd", test[1]]
    elif test[:1] == ["CMD"] and len(test) > 1:
        out += ["--health-cmd", _q(test[1:])]
    elif test:
        raise Unsupported("its health check can't be copied exactly")
    for key, flag in (
        ("Interval", "--health-interval"),
        ("Timeout", "--health-timeout"),
        ("StartPeriod", "--health-start-period"),
    ):
        if mine.get(key):
            out += [flag, _ns(mine[key])]
    if mine.get("Retries"):
        out += ["--health-retries", str(mine["Retries"])]


def _networks(container: dict, out: list[str]) -> list[tuple[str, list[str]]]:
    mode = (container.get("HostConfig") or {}).get("NetworkMode") or "default"
    if mode in ("host", "none") or mode.startswith("container:"):
        out += ["--network", mode]
        return []
    nets = (container.get("NetworkSettings") or {}).get("Networks") or {}
    primary = "bridge" if mode == "default" else mode
    cid = str(container.get("Id", ""))
    name = str(container.get("Name", "")).lstrip("/")

    def options(cfg: dict) -> list[str]:
        opts: list[str] = []
        ipam = cfg.get("IPAMConfig") or {}
        if ipam.get("IPv4Address"):
            opts += ["--ip", ipam["IPv4Address"]]
        if ipam.get("IPv6Address"):
            opts += ["--ip6", ipam["IPv6Address"]]
        for alias in _list(cfg.get("Aliases")):
            if alias != name and alias != cid[:12] and not _HEX12.match(str(alias)):
                opts += ["--network-alias", str(alias)]
        return opts

    out += ["--network", primary]
    first = options(nets.get(primary) or {}) if primary != "bridge" else []
    out += first
    extra: list[tuple[str, list[str]]] = []
    for net, cfg in nets.items():
        if net != primary:
            extra.append((net, [o.replace("--network-alias", "--alias") for o in options(cfg or {})]))
    return extra


def plan(container: dict, image: dict) -> Plan:
    """What it takes to make this container again from a newer copy of its image."""
    config, hc = container.get("Config") or {}, container.get("HostConfig") or {}
    name = str(container.get("Name", "")).lstrip("/")
    if not valid_name(name):
        raise Unsupported("its name is not one Fleetdeck can use safely")
    if len(backup_name(name)) > 128:
        raise Unsupported("its name is too long to keep a copy under")
    if not (container.get("State") or {}).get("Running"):
        raise Unsupported("it is not running; an update does not start a stopped container")
    labels = config.get("Labels") or {}
    for key in labels:
        for prefix, why in _MANAGED_BY:
            if key.startswith(prefix) or (prefix == "arcane" and "arcane" in key.lower()):
                raise Unsupported(f"{why}; update it there")
    ref = str(config.get("Image", ""))
    if not ref or ref.startswith("sha256:") or re.fullmatch(r"[0-9a-f]{12,64}", ref):
        raise Unsupported("it was made from an image ID, not a name, so there is nothing newer to pull")
    if any(c in ref for c in " \t\n"):
        raise Unsupported("its image name is not valid")
    icfg = image.get("Config") or {}
    create: list[str] = []
    # Config
    hostname = config.get("Hostname") or ""
    mode = hc.get("NetworkMode") or "default"
    cid = str(container.get("Id", ""))
    if hostname and hostname != cid[:12] and not mode.startswith("container:") and mode != "host":
        create += ["--hostname", hostname]
    if config.get("Domainname"):
        create += ["--domainname", config["Domainname"]]
    if config.get("User") and config.get("User") != icfg.get("User"):
        create += ["--user", config["User"]]
    if config.get("WorkingDir") and config.get("WorkingDir") != icfg.get("WorkingDir"):
        create += ["--workdir", config["WorkingDir"]]
    if config.get("Tty"):
        create.append("--tty")
    if config.get("OpenStdin"):
        create.append("--interactive")
    if config.get("StopSignal") and config.get("StopSignal") != icfg.get("StopSignal"):
        create += ["--stop-signal", config["StopSignal"]]
    stop_timeout = config.get("StopTimeout")
    if stop_timeout is not None and stop_timeout != icfg.get("StopTimeout"):
        create += ["--stop-timeout", str(stop_timeout)]
    for k, v in sorted(labels.items()):
        if (icfg.get("Labels") or {}).get(k) != v:
            if "\n" in k or "\n" in str(v):
                raise Unsupported("a label contains a line break")
            create += ["--label", f"{k}={v}"]
    env_image = set(_list(icfg.get("Env")))
    env = [e for e in _list(config.get("Env")) if e not in env_image]
    for e in env:
        if "\n" in e or "\r" in e or not _ENV_NAME.match(e.split("=", 1)[0]) or "=" not in e:
            raise Unsupported("an environment variable has a line break or an unusual name")
    command = [str(c) for c in _list(config.get("Cmd"))]
    entry, ientry = _list(config.get("Entrypoint")), _list(icfg.get("Entrypoint"))
    if entry != ientry:
        create += ["--entrypoint", str(entry[0]) if entry else ""]
        command = [str(c) for c in entry[1:]] + command
    elif command == _list(icfg.get("Cmd")):
        command = []
    for port in sorted((config.get("ExposedPorts") or {}).keys() - (icfg.get("ExposedPorts") or {}).keys()):
        if port not in (hc.get("PortBindings") or {}):
            create += ["--expose", port]
    _health(config, image, create)
    _mounts(container, create)
    _host_args(hc, create)
    extra = _networks(container, create)
    return Plan(
        name=name,
        image=ref,
        old_image_id=str(container.get("Image", "")),
        create=create,
        command=command,
        env=env,
        networks=extra,
        stop_timeout=stop_timeout if isinstance(stop_timeout, int) and stop_timeout > 0 else None,
    )


def update_script(p: Plan, prune: bool) -> str:
    """The script that makes the swap. Written so a failure at any step leaves the old container running."""
    name, bak = shlex.quote(p.name), shlex.quote(backup_name(p.name))
    image = shlex.quote(p.image)
    env = "".join(f"{e}\n" for e in p.env)
    create = _q(["docker", "create", "--name", p.name, *p.create])
    connect = "".join(
        f"docker network connect {_q(opts)} {shlex.quote(net)} {name} || rollback 'could not join network {net}'\n"
        if opts
        else f"docker network connect {shlex.quote(net)} {name} || rollback 'could not join network {net}'\n"
        for net, opts in p.networks
    )
    stop = f"-t {p.stop_timeout} " if p.stop_timeout else ""
    return (
        "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH\n"
        "export LC_ALL=C\n"
        # The env file holds secrets: private, and never on a command line.
        "ENVF=$(mktemp) || exit 1\n"
        "trap 'rm -f \"$ENVF\"' EXIT\n"
        'chmod 600 "$ENVF"\n'
        "cat > \"$ENVF\" <<'FD_ENV_END'\n" + env + "FD_ENV_END\n"
        f"if docker inspect --type container {bak} >/dev/null 2>&1; then\n"
        f'  echo "! a container named {backup_name(p.name)} is already here (left by an earlier update); '
        f'remove or rename it first" >&2\n  exit 1\nfi\n'
        f'echo "== Pulling {p.image}"\n'
        f'docker pull {image} || {{ echo "! pull failed; nothing was changed" >&2; exit 1; }}\n'
        f"NEW=$(docker image inspect --format '{{{{.Id}}}}' {image}) || exit 1\n"
        f'if [ "$NEW" = {shlex.quote(p.old_image_id)} ]; then\n'
        f'  echo "== {p.name} already runs this image; nothing to update"\n  exit 0\nfi\n'
        "rollback() {\n"
        '  echo "! $1; going back to the old container" >&2\n'
        f"  docker rm -f {name} >/dev/null 2>&1\n"
        f"  if docker rename {bak} {name} && docker start {name} >/dev/null; then\n"
        '    echo "== The old container is running again" >&2\n'
        "  else\n"
        f'    echo "! could not restart the old container; it is kept as {backup_name(p.name)}" >&2\n'
        "  fi\n"
        "  exit 1\n}\n"
        f'echo "== Stopping {p.name} (kept as {backup_name(p.name)} until the new one works)"\n'
        f'docker stop {stop}{name} >/dev/null || {{ echo "! could not stop it; nothing was changed" >&2; exit 1; }}\n'
        f"docker rename {name} {bak} || {{ docker start {name} >/dev/null; "
        'echo "! could not rename it; nothing was changed" >&2; exit 1; }\n'
        f'echo "== Creating the new container"\n'
        f'{create} --env-file "$ENVF" {image}{" " + _q(p.command) if p.command else ""}'
        " >/dev/null || rollback 'could not create the new container'\n"
        + connect
        + f"docker start {name} >/dev/null || rollback 'the new container did not start'\n"
        'echo "== Waiting to see that it stays up"\n'
        "i=0\nwhile :; do\n  sleep 2; i=$((i+1))\n"
        f"  st=$(docker inspect --format '{{{{.State.Status}}}}' {name} 2>/dev/null)\n"
        "  hl=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "
        f"{name} 2>/dev/null)\n"
        '  [ "$st" = running ] || rollback "the new container is $st"\n'
        '  case "$hl" in\n'
        "    healthy) break ;;\n"
        '    unhealthy) rollback "the new container is unhealthy" ;;\n'
        '    "") [ $i -ge 5 ] && break ;;\n'
        '    *) [ $i -ge 30 ] && rollback "the new container did not become healthy in time" ;;\n'
        "  esac\ndone\n"
        f'echo "== {p.name} is running the new image"\n'
        f'docker rm {bak} >/dev/null 2>&1 || echo "! could not remove the old container {backup_name(p.name)}" >&2\n'
        + ('echo "== Removing unused old images"\ndocker image prune -f\n' if prune else "")
    )
