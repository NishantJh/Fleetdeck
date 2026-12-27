"""Docker Compose stacks on a machine: finding them, checking for newer images, updating them.

Stacks are found through the labels Compose puts on every container it makes
(``com.docker.compose.project`` and friends), so no paths have to be configured and it works for
stacks started by hand, by Arcane or by anything else that uses Compose.

* **Scan** (read-only): lists the stacks and, for each service, whether the image its container was
  made from is still the one its tag points at on the machine.
* **Check** = pull every stack's images (nothing is restarted), then scan: containers that run an older
  image than the freshly pulled one are "update available".
* **Update** one stack: pull, ``up -d`` for the services that are running now (a service somebody
  stopped stays stopped), optionally delete unused (dangling) images.

Every script runs as root through the usual executors (SSH, ``pct exec``, guest agent, Incus exec);
the dashboard's sudo rule already gives root, so machines set up earlier need no change.
"""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from .models import ExecResult, NetworkAddress, PortMapping, ProxyRoute, Stack, StackService, StacksResult
from .proxy_readers import MAX_CADDY_JSON, MAX_JSON, MAX_LINES, PROXY_SCAN_SH, TAG, routes_from_lines
from .updates import _CONTAINER_ID
from .urls import safe_host, safe_path, safe_url

US = "\x1f"  # separates fields; never in a name, path or image reference

# Compose project names: lower-case letters, digits, dashes and underscores (older versions allowed
# more). Checked because the name is put into a shell command.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PATH = re.compile(r"^/[^\x00-\x1f\x7f]*$")

SCAN_SCRIPT = r"""
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH
export LC_ALL=C
US=$(printf '\037')
__PROXY_SCAN__
# Caddy installed natively (not in Docker): read its Caddyfile, size-capped and read-only.
if [ -r /etc/caddy/Caddyfile ]; then
  head -c 200000 /etc/caddy/Caddyfile 2>/dev/null | head -n 2000 | while IFS= read -r line; do
    case "$line" in
      *reverse_proxy*|*"{"*|*"}"*) printf '__CF__%s%s%s\n' "$US" native "$line" ;;
    esac
  done
fi
if ! command -v docker >/dev/null 2>&1; then echo "__DOCKER__=none"; exit 0; fi
if ! docker_version=$(docker info --format '{{.ServerVersion}}' 2>/dev/null); then
  echo "__DOCKER__=down"
  docker info 2>&1 | tail -n 3 | sed 's/^/! /'
  exit 0
fi
echo "__DOCKER__=yes"
printf '__DOCKER_VERSION__=%s\n' "$docker_version"
# The machine's own reachable address, for published-port links (never a container-only name).
host_name=$(hostname 2>/dev/null | head -n 1 | cut -c1-253)
host_ip=$(ip route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i=="src") {print $(i+1); exit}}')
[ -n "$host_ip" ] || host_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
printf '__H__%s%s%s%s%s\n' "$US" "$host_name" "$US" "$host_ip"
# Every other name and IPv4 address the machine answers to, so a proxy's upstream can be matched to it.
host_fqdn=$(hostname -f 2>/dev/null | head -n 1 | cut -c1-253)
host_ips=$(hostname -I 2>/dev/null)
[ -n "$host_ips" ] || host_ips=$(ip -o -4 addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | tr '\n' ' ')
printf '__HA__%s%s%s%s\n' "$US" "$host_fqdn" "$US" "$host_ips"
if docker compose version >/dev/null 2>&1; then echo "__COMPOSE__=v2"
elif command -v docker-compose >/dev/null 2>&1; then echo "__COMPOSE__=v1"
else echo "__COMPOSE__=none"; fi
ids=$(docker ps -a -q 2>/dev/null)
[ -n "$ids" ] || exit 0
L='com.docker.compose'
lab() { printf '{{with index .Config.Labels "%s"}}{{.}}{{end}}' "$1"; }
F="__C__${US}$(lab $L.project)${US}$(lab $L.service)"
F="$F${US}$(lab $L.project.working_dir)${US}$(lab $L.project.config_files)"
F="$F${US}{{.Config.Image}}${US}{{.Image}}${US}{{.State.Status}}${US}{{.Id}}"
F="$F${US}{{.HostConfig.NetworkMode}}${US}{{.Name}}"
docker inspect --format "$F" $ids 2>/dev/null
# containerd image store: the platform manifest each container was made from. Its .Image is the multi-platform index,
# which changes (new attestations, another platform rebuilt) while Compose rightly leaves the container alone.
docker inspect --format "__M__${US}{{.Id}}${US}{{json .ImageManifestDescriptor}}" $ids 2>/dev/null
# Ports, declared ports and networks: the services catalogue uses published host ports and macvlan IPs only.
docker inspect --format "__P__${US}{{.Id}}${US}{{json .NetworkSettings.Ports}}" $ids 2>/dev/null
docker inspect --format "__E__${US}{{.Id}}${US}{{json .Config.ExposedPorts}}" $ids 2>/dev/null
NETF='__N__${US}{{.Id}}${US}{{.HostConfig.NetworkMode}}${US}'
NETF="$NETF{{range $n, $v := .NetworkSettings.Networks}}{{$n}}={{$v.IPAddress}};{{end}}"
docker inspect --format "$NETF" $ids 2>/dev/null
# Only the labels the catalogue may use. Secrets in middleware/auth/header labels never leave the machine.
LBL='{{range $k, $v := .Config.Labels}}{{$k}}{{"\x1f"}}{{$v}}{{"\n"}}{{end}}'
for id in $ids; do
  docker inspect --format "$LBL" "$id" 2>/dev/null | head -n 200 | cut -c1-600 | while IFS="$US" read -r k v; do
    case "$k" in
      caddy|caddy_*|caddy.*|traefik.http.routers.*|VIRTUAL_HOST|VIRTUAL_PORT|VIRTUAL_PROTO|fleetdeck.url|fleetdeck.ui|fleetdeck.category|fleetdeck.description|homepage.name|homepage.href|homepage.description|homepage.group|homepage.icon|dashgate.name|dashgate.url|dashgate.description|dashgate.group|dashgate.icon)
        printf '__L__%s%s%s%s%s%s%s\n' "$US" "$id" "$US" "$k" "$US" "$v" ;;
    esac
  done
done
for img in $(docker inspect --format '{{.Config.Image}}' $ids 2>/dev/null | sort -u); do
  id=$(docker image inspect --format '{{.Id}}' "$img" 2>/dev/null) || continue
  # Every sha256 in the tag's JSON: with the containerd image store the tag is a multi-platform index
  # while containers report the ID of their platform's manifest, which is listed in there.
  known=$(docker image inspect "$img" 2>/dev/null | grep -oE 'sha256:[0-9a-f]{64}' | sort -u | tr '
' ',')
  plat=$(docker image inspect --format '{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}' "$img" 2>/dev/null)
  # The JSON above does not list the platform's manifest; asking for the platform does (Docker 28+).
  pm=$(docker image inspect --platform "$plat" --format '{{.Id}}' "$img" 2>/dev/null) && known="$known$pm"
  echo "__I__${US}${img}${US}${id}${US}${known%,}${US}${plat}"
  echo "__R__${US}${img}${US}$(docker image inspect --format '{{join .RepoDigests ","}}' "$img" 2>/dev/null)"
done
# The driver decides whether a container IP is a LAN address (macvlan/ipvlan) or only internal (bridge/overlay).
docker inspect --format '{{range $n, $v := .NetworkSettings.Networks}}{{$n}}{{"\n"}}{{end}}' $ids 2>/dev/null \
  | sort -u | head -n 50 | while read -r net; do
  [ -n "$net" ] || continue
  driver=$(docker network inspect --format '{{.Driver}}' "$net" 2>/dev/null) || continue
  printf '__ND__%s%s%s%s%s\n' "$US" "$net" "$US" "$driver"
done
# Caddy: read the Caddyfile and keep only site lines, braces and reverse_proxy directives. Read-only.
for id in $ids; do
  image=$(docker inspect --format '{{.Config.Image}}' "$id" 2>/dev/null)
  case "$image" in
    *caddy*)
      docker exec "$id" sh -c 'cat /etc/caddy/Caddyfile 2>/dev/null || cat /config/Caddyfile 2>/dev/null' 2>/dev/null \
        | head -c 200000 | head -n 2000 | while IFS= read -r line; do
          case "$line" in
            *reverse_proxy*|*"{"*|*"}"*) printf '__CF__%s%s%s\n' "$US" "$id" "$line" ;;
          esac
        done
      # The live config also has imported files and config from labels (caddy-docker-proxy).
      px_caddy_api "$id" | px_emit "ca:$id" ;;
  esac
done
exit 0
"""
SCAN_SCRIPT = SCAN_SCRIPT.replace("__PROXY_SCAN__\n", PROXY_SCAN_SH.lstrip("\n"))


def own_container_id(mountinfo: str) -> str | None:
    """The ID of the container this dashboard runs in (it is in the path of the bind-mounted /etc/hostname)."""
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) >= 5 and fields[4] == "/etc/hostname" and (m := _CONTAINER_ID.search(fields[3])):
            return m[0]
    return None


def _own_id() -> str | None:
    try:
        return own_container_id(Path("/proc/self/mountinfo").read_text())
    except OSError:
        return None


def _json_object(raw: str) -> dict | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _caddy_site_hosts(head: str) -> tuple[list[str], bool]:
    """Hosts and the TLS default from a Caddyfile site line (before its opening brace)."""
    hosts: list[str] = []
    tls = True
    for raw in re.split(r"[,\s]+", head.strip()):
        raw = raw.strip()
        if not raw or raw.startswith(("(", "@", ":")):
            continue
        scheme = ""
        if "://" in raw:
            scheme, _, raw = raw.partition("://")
        if scheme == "http" or raw.endswith(":80"):
            tls = False
        if host := safe_host(raw):
            hosts.append(host)
    return hosts[:10], tls


def _parse_caddyfile(lines: list[str]) -> list[ProxyRoute]:
    """Concrete host -> upstream routes from simple Caddyfile site blocks. Best effort, read-only.

    Handles the common ``site { reverse_proxy upstream }`` form (including nested handle/route blocks)
    and ignores snippets, wildcards, placeholders and non-reverse_proxy handlers."""
    routes: list[ProxyRoute] = []
    stack: list[tuple[list[str], bool, int]] = []
    depth = 0
    for raw in lines:
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.endswith("{"):
            hosts, tls = _caddy_site_hosts(line[:-1]) if depth == 0 else ([], True)
            stack.append((hosts, tls, depth))
            depth += 1
            continue
        if line.startswith("}"):
            depth = max(0, depth - 1)
            while stack and stack[-1][2] >= depth:
                stack.pop()
            continue
        if not line.startswith("reverse_proxy"):
            continue
        hosts, tls = next(((h, t) for h, t, _ in reversed(stack) if h), ([], True))
        if not hosts:
            continue
        upstream = ""
        for token in shlex.split(line)[1:]:
            if token in ("{", "}") or token.startswith(("/", "@")):
                continue
            upstream = token
            break
        if not upstream or "{" in upstream:
            continue
        upstream = upstream.split("://", 1)[-1].rstrip("/")
        if upstream.startswith("unix/"):
            continue
        for host in hosts:
            if len(routes) >= 200:
                return routes
            routes.append(ProxyRoute(host=host, tls=tls, upstream=upstream[:256]))
    return routes


def _parse_ports(raw: str) -> list[PortMapping]:
    """Published ports from ``docker inspect``'s NetworkSettings.Ports JSON."""
    data = _json_object(raw)
    if data is None:
        return []
    out: list[PortMapping] = []
    for key, values in list(data.items())[:50]:
        if not isinstance(key, str) or "/" not in key:
            continue
        port, _, protocol = key.partition("/")
        if not port.isdigit() or not 1 <= int(port) <= 65535 or not isinstance(values, list):
            continue
        for item in values[:10]:
            if not isinstance(item, dict):
                continue
            host_port = item.get("HostPort")
            if not isinstance(host_port, str) or not host_port.isdigit() or not 1 <= int(host_port) <= 65535:
                continue
            host_ip = item.get("HostIp") if isinstance(item.get("HostIp"), str) else ""
            out.append(
                PortMapping(
                    host_ip=host_ip[:64],
                    host_port=int(host_port),
                    container_port=int(port),
                    protocol=(protocol or "tcp")[:8],
                )
            )
    return out[:50]


def _parse_exposed(raw: str) -> list[int]:
    """Ports from ``docker inspect``'s Config.ExposedPorts JSON (the only port info for host networking)."""
    data = _json_object(raw)
    if data is None:
        return []
    out: list[int] = []
    for key in list(data)[:50]:
        if not isinstance(key, str) or "/" not in key:
            continue
        port = key.partition("/")[0]
        if port.isdigit() and 1 <= int(port) <= 65535 and int(port) not in out:
            out.append(int(port))
    return out[:20]


def _parse_networks(raw: str) -> list[NetworkAddress]:
    out: list[NetworkAddress] = []
    for item in raw.split(";"):
        name, sep, ip = item.partition("=")
        name, ip = name.strip()[:128], ip.strip()[:64]
        if sep and name:
            out.append(NetworkAddress(name=name, ip=ip))
    return out[:20]


def _scan_host(value: str) -> str:
    """A name or address from the scan, or '' when unusable or not reachable from a browser."""
    value = value.strip()
    if not value:
        return ""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return safe_host(value) or ""
    if address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
        return ""
    return str(address)


def _tri_bool(value: str) -> bool | None:
    value = value.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return None


def _hosts_from_rule(rule: str) -> list[str]:
    """Concrete hosts from a Traefik rule's ``Host(...)`` matchers. HostRegexp is deliberately ignored."""
    out: list[str] = []
    for match in re.finditer(r"\bHost(?:Header)?\s*\(([^)]*)\)", rule):
        args = match.group(1)
        found = re.findall(r"[`\"']([^`\"']+)[`\"']", args) or [x.strip() for x in args.split(",")]
        for raw in found:
            host = safe_host(raw)
            if host and host not in out:
                out.append(host)
    return out


def _path_from_rule(rule: str) -> str:
    match = re.search(r"\bPathPrefix\s*\(\s*[`\"']([^`\"']+)[`\"']", rule)
    return safe_path(match.group(1)) or "/" if match else "/"


class ServiceLabels(NamedTuple):
    """What the filtered labels say about one container (see ``_parse_labels``)."""

    proxy: list[ProxyRoute]
    urls: list[str]
    ui: bool | None
    category: str
    description: str
    display_name: str
    icon: str


def _label_icon(value: str) -> str:
    """A dashboard-icons slug from a homepage.icon / dashgate.icon value, or ''."""
    name = value.strip().lower()
    for ext in (".png", ".webp", ".svg", ".ico"):
        if name.endswith(ext):
            name = name[: -len(ext)]
            break
    return name if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name) else ""


def _parse_labels(labels: dict[str, str]) -> ServiceLabels:
    """Proxy routes, explicit URLs, the ui override and the card fields from a filtered label set.

    fleetdeck.* labels win; homepage.* (and dashgate.*) labels are read too so a container already set
    up for those dashboards keeps its URL, name, group, icon and description. Only the keys captured by
    SCAN_SCRIPT reach here, and middleware/auth/header labels are ignored even if they share a prefix.
    Values are capped again here."""
    proxy: list[ProxyRoute] = []
    fleetdeck_urls: list[str] = []
    extra_urls: list[str] = []  # dashgate.url / homepage.href, behind fleetdeck.url
    ui: bool | None = None
    categories: dict[str, str] = {}
    descriptions: dict[str, str] = {}
    display_name = ""
    icon = ""
    traefik: dict[str, dict[str, str]] = {}
    nginx_tls = False

    def add(kind: str, host: str, path: str = "/", tls: bool = True) -> None:
        if len(proxy) >= 10 or not (host := safe_host(host)):
            return
        path = safe_path(path) or "/"
        if not any(r.kind == kind and r.host == host and r.path == path for r in proxy):
            proxy.append(ProxyRoute(kind=kind, host=host, path=path, tls=tls))

    for key, value in labels.items():
        key, value = key[:128], value[:512]
        if key == "fleetdeck.ui":
            ui = _tri_bool(value)
        elif key in ("fleetdeck.category", "dashgate.group", "homepage.group"):
            clean = value.strip()
            if re.fullmatch(r"[A-Za-z0-9 &_/-]{1,40}", clean):
                categories[key.split(".", 1)[0]] = clean
        elif key in ("fleetdeck.description", "dashgate.description", "homepage.description"):
            descriptions[key.split(".", 1)[0]] = " ".join(value.split())[:160]
        elif key in ("dashgate.name", "homepage.name"):
            display_name = " ".join(value.split())[:128] or display_name
        elif key in ("dashgate.icon", "homepage.icon"):
            icon = _label_icon(value) or icon
        elif key in ("fleetdeck.url", "dashgate.url", "homepage.href"):
            bucket = fleetdeck_urls if key == "fleetdeck.url" else extra_urls
            for part in re.split(r"[\s,;]+", value):
                url = safe_url(part)
                if url and url not in bucket and len(bucket) < 5:
                    bucket.append(url)
        elif key == "caddy" or re.fullmatch(r"caddy_[0-9]+", key):
            for host in re.split(r"[\s,]+", value):
                add("caddy", host)
        elif key.startswith("traefik.http.routers."):
            router, _, prop = key.removeprefix("traefik.http.routers.").partition(".")
            if router and prop in ("rule", "entrypoints", "tls", "tls.certresolver"):
                traefik.setdefault(router, {})[prop] = value
        elif key == "VIRTUAL_HOST":
            for host in value.split(","):
                add("nginx", host, tls=False)
        elif key == "VIRTUAL_PROTO":
            nginx_tls = value.strip().lower() in ("https", "443")

    if nginx_tls:
        proxy = [r.model_copy(update={"tls": True}) if r.kind == "nginx" else r for r in proxy]
    for props in list(traefik.values())[:10]:
        hosts = _hosts_from_rule(props.get("rule", ""))
        path = _path_from_rule(props.get("rule", ""))
        tls = (
            props.get("tls", "").lower() in ("true", "1")
            or "tls.certresolver" in props
            or "websecure" in props.get("entrypoints", "").lower()
        )
        for host in hosts[:10]:
            add("traefik", host, path, tls)
    urls: list[str] = []
    for url in [*fleetdeck_urls, *extra_urls]:
        if url not in urls and len(urls) < 5:
            urls.append(url)
    return ServiceLabels(
        proxy=proxy,
        urls=urls,
        ui=ui,
        category=categories.get("fleetdeck") or categories.get("dashgate") or categories.get("homepage", ""),
        description=(descriptions.get("fleetdeck") or descriptions.get("dashgate") or descriptions.get("homepage", "")),
        display_name=display_name,
        icon=icon,
    )


def parse_scan(res: ExecResult, own_id: str | None = None) -> StacksResult:
    """The stacks a scan found. ``own_id``: the dashboard's own container, whose stack is marked."""
    docker, compose, docker_version = "yes", "none", None
    local: dict[str, str] = {}  # image reference -> ID of what that tag points at now
    known: dict[str, set[str]] = {}  # image reference -> every digest that belongs to that tag's image
    digests: dict[str, list[str]] = {}  # image reference -> its registry digests
    platforms: dict[str, str] = {}  # image reference -> os/arch[/variant] of the local image
    rows: list[list[str]] = []
    manifests: dict[str, str] = {}  # container ID -> the platform manifest it was made from
    ports: dict[str, list[PortMapping]] = {}
    exposed: dict[str, list[int]] = {}
    networks: dict[str, list[NetworkAddress]] = {}
    drivers: dict[str, str] = {}
    labels: dict[str, dict[str, str]] = {}
    caddyfile: dict[str, list[str]] = {}
    proxy_files: dict[str, list[str]] = {}
    host_name, host_address = "", ""
    host_addresses: list[str] = []
    for line in res.stdout.splitlines():
        if line.startswith("__DOCKER__="):
            docker = line.split("=", 1)[1]
        elif line.startswith("__DOCKER_VERSION__="):
            value = line.split("=", 1)[1]
            if re.fullmatch(r"[0-9][A-Za-z0-9.+~_-]{0,63}", value):
                docker_version = value
        elif line.startswith("__COMPOSE__="):
            compose = line.split("=", 1)[1]
        elif line.startswith("__H__" + US):
            parts = line.split(US, 3)
            if len(parts) == 3:
                host_name = parts[1].strip()[:253]
                try:
                    address = ipaddress.ip_address(parts[2].strip())
                except ValueError:
                    pass
                else:
                    unusable = (
                        address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast
                    )
                    if not unusable:
                        host_address = str(address)
        elif line.startswith("__HA__" + US):
            parts = line.split(US)
            for raw in " ".join(parts[1:]).split():
                if len(host_addresses) >= 20:
                    break
                if (host := _scan_host(raw)) and host not in host_addresses:
                    host_addresses.append(host)
        elif line.startswith("__I__" + US):
            parts = line.split(US)
            if len(parts) in (3, 4, 5):
                local[parts[1]] = parts[2]
                known[parts[1]] = {x for x in (parts[3] if len(parts) > 3 else "").split(",") if x}
                if len(parts) == 5 and re.fullmatch(r"[a-z0-9]{1,16}/[a-z0-9_]{1,16}(/[a-z0-9]{1,8})?", parts[4]):
                    platforms[parts[1]] = parts[4]
        elif line.startswith("__R__" + US):
            parts = line.split(US)
            if len(parts) == 3:
                digests[parts[1]] = [x for x in parts[2].split(",") if x]
        elif line.startswith("__M__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3:
                digest = (_json_object(parts[2]) or {}).get("digest")
                if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                    manifests[parts[1]] = digest
        elif line.startswith("__P__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3:
                ports[parts[1]] = _parse_ports(parts[2])
        elif line.startswith("__E__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3:
                exposed[parts[1]] = _parse_exposed(parts[2])
        elif line.startswith("__N__" + US):
            parts = line.split(US, 3)
            if len(parts) == 4:
                networks[parts[1]] = _parse_networks(parts[3])
        elif line.startswith("__ND__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3 and _NAME.match(parts[1]):
                drivers[parts[1]] = parts[2][:32]
        elif line.startswith("__L__" + US):
            parts = line.split(US, 3)
            if len(parts) == 4 and _NAME.match(parts[1]):
                labels.setdefault(parts[1], {})[parts[2]] = parts[3]
        elif line.startswith("__CF__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3 and len(caddyfile.get(parts[1], [])) < 2000:
                caddyfile.setdefault(parts[1], []).append(parts[2][:600])
        elif line.startswith("__PF__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3 and TAG.match(parts[1]) and len(proxy_files.get(parts[1], [])) < MAX_LINES:
                capped = MAX_CADDY_JSON if parts[1][:2] == "ca" else MAX_JSON if parts[1][:2] == "ta" else 600
                proxy_files.setdefault(parts[1], []).append(parts[2][:capped])
        elif line.startswith("__C__" + US):
            parts = line.split(US)
            if len(parts) in (9, 11):
                rows.append(parts[1:])
    for items in networks.values():
        for item in items:
            item.driver = drivers.get(item.name, "")

    stacks: dict[str, Stack] = {}
    standalone: list[StackService] = []
    for row in rows:
        project, service, wd, files, image, image_id, status, cid = row[:8]
        mode = row[8] if len(row) > 8 else ""
        container_name = (row[9] if len(row) > 9 else "").lstrip("/")[:128]
        parsed = _parse_labels(labels.get(cid, {}))
        now = local.get(image, "")
        # Same ID (classic store), or the container's ID is one of the tag's own manifests (containerd
        # store). Unknown tag: don't guess. A wrong "up to date" is better than a permanent false alarm.
        manifest_id = manifests.get(cid, "")
        outdated = bool(now) and now != image_id and not {image_id, manifest_id} & known.get(image, set())
        fallback = container_name if _NAME.match(container_name) else cid[:12]
        name = service if _NAME.match(service) else fallback
        entry = StackService(
            name=name,
            image=image,
            status=status,
            outdated=outdated,
            image_id=image_id,
            manifest_id=manifest_id,
            tag_id=now,
            platform=platforms.get(image, ""),
            repo_digests=digests.get(image, []),
            container_id=cid,
            container_name=container_name,
            network_mode=mode[:64],
            ports=ports.get(cid, []),
            exposed_ports=exposed.get(cid, []),
            networks=networks.get(cid, []),
            proxy=parsed.proxy,
            explicit_urls=parsed.urls,
            ui=parsed.ui,
            category=parsed.category,
            description=parsed.description,
            display_name=parsed.display_name,
            icon=parsed.icon,
        )
        if not project:
            standalone.append(entry.model_copy(update={"name": fallback}))
            continue
        if not _NAME.match(project):
            continue
        stack = stacks.get(project)
        if stack is None:
            paths = [f for f in files.split(",") if _PATH.match(f)]
            stack = stacks[project] = Stack(name=project, working_dir=wd if _PATH.match(wd) else "", config_files=paths)
        stack.services.append(entry)
        if own_id and cid == own_id:
            stack.is_dashboard = True
    routes: list[ProxyRoute] = []
    for lines in caddyfile.values():
        routes.extend(_parse_caddyfile(lines))
    routes.extend(routes_from_lines(proxy_files))
    unique: list[ProxyRoute] = []
    seen: set[tuple[str, str, bool, str]] = set()
    for route in routes:
        key = (route.host, route.path, route.tls, route.upstream)
        if key not in seen:
            seen.add(key)
            unique.append(route)
    error = None
    if docker == "none":
        error = "Docker is not installed on this machine"
    elif docker == "down":
        detail = " ".join(ln[2:] for ln in res.stdout.splitlines() if ln.startswith("! "))
        error = "Docker did not answer" + (f": {detail}" if detail else "") + ". Is it running?"
    elif res.rc != 0:
        error = f"exit code {res.rc}: {(res.stderr or res.stdout).strip()[-300:]}"
    for stack in stacks.values():
        stack.services.sort(key=lambda s: s.name)
    standalone.sort(key=lambda s: s.name)
    return StacksResult(
        docker=docker,
        compose=compose,
        docker_version=docker_version,
        stacks=sorted(stacks.values(), key=lambda s: s.name),
        standalone=standalone,
        routes=unique[:400],
        host_name=host_name,
        host_address=host_address,
        host_addresses=host_addresses[:20],
        checked_at=datetime.now(UTC),
        error=error,
    )


_WRAP_HEAD = r"""
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH
FD_F=$(mktemp) || exit 1
cat > "$FD_F" <<'FD_SCRIPT_END'
"""

_WRAP_TAIL_AUTO = r"""
FD_SCRIPT_END
chmod 644 "$FD_F"
FD_SOCK=""
# Root has no working Docker here: look for a rootless Docker (a user's own daemon) and run as that user.
if command -v docker >/dev/null 2>&1 && ! docker info >/dev/null 2>&1; then
  for s in /run/user/*/docker.sock; do
    [ -S "$s" ] || continue
    uid=${s#/run/user/}; uid=${uid%%/*}
    u=$(getent passwd "$uid" | cut -d: -f1)
    [ -n "$u" ] || continue
    DOCKER_HOST="unix://$s" docker info >/dev/null 2>&1 || continue
    FD_SOCK=$s; FD_UID=$uid; FD_USER=$u; break
  done
fi
if [ -n "$FD_SOCK" ]; then
  echo "Docker here is rootless (user $FD_USER); running as that user." >&2
  su -s /bin/sh "$FD_USER" -c "XDG_RUNTIME_DIR=/run/user/$FD_UID DOCKER_HOST=unix://$FD_SOCK sh $FD_F"
else
  sh "$FD_F"
fi
rc=$?
rm -f "$FD_F"
exit $rc
"""

# {user} is a validated user name (see DockerSettings.docker_user), {fail} what to do when their Docker is down.
_WRAP_TAIL_USER = r"""
FD_SCRIPT_END
chmod 644 "$FD_F"
FD_USER={user}
FD_UID=$(id -u "$FD_USER" 2>/dev/null)
FD_SOCK=/run/user/$FD_UID/docker.sock
if [ -z "$FD_UID" ] || ! DOCKER_HOST="unix://$FD_SOCK" docker info >/dev/null 2>&1; then
  rm -f "$FD_F"
  {fail}
fi
su -s /bin/sh "$FD_USER" -c "XDG_RUNTIME_DIR=/run/user/$FD_UID DOCKER_HOST=unix://$FD_SOCK sh $FD_F"
rc=$?
rm -f "$FD_F"
exit $rc
"""

_DOWN_HINT = (
    "Rootless Docker of user $FD_USER is not running. It stops when that user logs out unless lingering is on: "
    "run 'loginctl enable-linger $FD_USER' on the machine, then 'systemctl --user start docker' as that user."
)


def docker_as_owner(script: str, user: str = "") -> str:
    """Wraps a Docker script so it runs against the right Docker daemon.

    ``user`` "" (automatic): root, and when root can't reach Docker but a user runs rootless Docker, as that
    user (their own daemon, ``docker login`` and files). Root is used whenever it works, so ordinary installs
    behave exactly as before. ``user`` "root": the script is not wrapped. Any other name: only that user's
    rootless Docker; when it is down, a scan reports "Docker did not answer" with the linger fix, and other
    scripts fail with the same text before anything is touched."""
    if user == "root":
        return script
    body = _WRAP_HEAD.lstrip("\n") + script.rstrip("\n") + "\n"
    if not user:
        return body + _WRAP_TAIL_AUTO.lstrip("\n")
    if "__DOCKER__=" in script:  # a scan: report instead of failing
        fail = f'echo "__DOCKER__=down"; echo "! {_DOWN_HINT}"; exit 0'
    else:
        fail = f'echo "{_DOWN_HINT}" >&2; exit 5'
    return body + _WRAP_TAIL_USER.format(user=shlex.quote(user), fail=fail).lstrip("\n")


# Prints "up<US>root" when root's Docker answers, "up<US>name" for each user whose rootless Docker answers, and
# "down<US>name" for a user who has rootless Docker set up (a systemd unit) that doesn't answer (also when
# a crashed daemon left its socket file behind).
DOCKER_OWNERS_SCRIPT = r"""
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH
US=$(printf '\037')
command -v docker >/dev/null 2>&1 || exit 0
if docker info >/dev/null 2>&1; then printf 'up%sroot\n' "$US"; fi
for s in /run/user/*/docker.sock; do
  [ -S "$s" ] || continue
  uid=${s#/run/user/}; uid=${uid%%/*}
  u=$(getent passwd "$uid" | cut -d: -f1)
  [ -n "$u" ] || continue
  if DOCKER_HOST="unix://$s" docker info >/dev/null 2>&1; then printf 'up%s%s\n' "$US" "$u"; fi
done
getent passwd | while IFS=: read -r u _ uid _ _ home _; do
  [ "$uid" -ge 1000 ] 2>/dev/null || continue
  [ -f "$home/.config/systemd/user/docker.service" ] || continue
  DOCKER_HOST="unix:///run/user/$uid/docker.sock" docker info >/dev/null 2>&1 || printf 'down%s%s\n' "$US" "$u"
done
exit 0
"""

_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def parse_docker_owners(stdout: str) -> tuple[list[str], list[str]]:
    """(owners that answer, users whose rootless Docker is set up but stopped). Root is the owner ""."""
    up: list[str] = []
    down: list[str] = []
    for line in stdout.splitlines():
        kind, _, name = line.partition(US)
        if kind == "up" and (name == "root" or _USER.match(name)) and ("" if name == "root" else name) not in up:
            up.append("" if name == "root" else name)
        elif kind == "down" and _USER.match(name) and name not in down:
            down.append(name)
    return up, down


def linger_hint(user: str) -> str:
    return (
        f"Rootless Docker of user {user} is not running. It stops when that user logs out unless lingering is on: "
        f"run 'loginctl enable-linger {user}' on the machine, then 'systemctl --user start docker' as that user."
    )


def _compose_args(stack: Stack) -> str:
    args = ["-p", stack.name]
    if stack.working_dir:
        args += ["--project-directory", stack.working_dir]
    for f in stack.config_files:
        args += ["-f", f]
    return " ".join(shlex.quote(a) for a in args)


_PRELUDE = r"""
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH
export LC_ALL=C COMPOSE_ANSI=never COMPOSE_PROGRESS=plain TERM=dumb
US=$(printf '\037')
if docker compose version >/dev/null 2>&1; then DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then DC=docker-compose
else echo "Docker Compose is not installed on this machine" >&2; exit 3; fi
"""


def _in_dir(stack: Stack) -> str:
    if not stack.working_dir:
        return ":"
    wd = shlex.quote(stack.working_dir)
    gone = shlex.quote(f"its folder {stack.working_dir} is gone")
    return f"[ -d {wd} ] || {{ echo {gone} >&2; exit 4; }}; cd {wd}"


def pull_script(stacks: list[Stack]) -> str:
    """Pulls the images of every stack (restarting nothing). A failing stack is reported on a
    ``__PULLFAIL__`` line and does not stop the others."""
    out = [_PRELUDE]
    for s in stacks:
        names = " ".join(shlex.quote(x.name) for x in s.running)
        args = _compose_args(s)
        # --ignore-buildable skips services built from a Dockerfile; older Compose doesn't know it.
        pull = f"{_in_dir(s)} && $DC {args} pull --quiet"
        out.append(
            f"echo {shlex.quote('== Checking ' + s.name)}\n"
            f"o=$( ( {pull} --ignore-buildable {names} ) 2>&1 ); r=$?\n"
            f'if [ $r -ne 0 ] && printf %s "$o" | grep -qiE "unknown flag|unrecognized"; then\n'
            f"  o=$( ( {pull} {names} ) 2>&1 ); r=$?; fi\n"
            f'if [ $r -ne 0 ]; then printf "__PULLFAIL__%s%s%s%s\\n" "$US" {shlex.quote(s.name)} "$US" '
            f"\"$(printf %s \"$o\" | tail -n 3 | tr '\\n\\t' '  ')\"; fi\n"
        )
    out.append("exit 0\n")
    return "".join(out)


def pull_images_script(images: list[str]) -> str:
    """Pulls these images (restarting nothing), for containers made without Compose. A failing image is reported
    on a ``__PULLFAIL__`` line, keyed by the image reference, and does not stop the others."""
    out = [_PRELUDE.split("if docker compose", 1)[0]]
    for image in images:
        q = shlex.quote(image)
        out.append(
            f"echo {shlex.quote('== Checking ' + image)}\n"
            f"o=$(docker pull --quiet {q} 2>&1); r=$?\n"
            f'if [ $r -ne 0 ]; then printf "__PULLFAIL__%s%s%s%s\\n" "$US" {q} "$US" '
            f"\"$(printf %s \"$o\" | tail -n 3 | tr '\\n\\t' '  ')\"; fi\n"
        )
    out.append("exit 0\n")
    return "".join(out)


def parse_pull_failures(stdout: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith("__PULLFAIL__" + US):
            parts = line.split(US, 2)
            if len(parts) == 3:
                out[parts[1]] = parts[2].strip()
    return out


def update_script(stack: Stack, prune: bool) -> str:
    """Pull and recreate what changed, for the services running now. Fails (exit 4) when the stack's
    folder is gone, before anything is touched."""
    names = " ".join(shlex.quote(x.name) for x in stack.running)
    args = _compose_args(stack)
    return (
        _PRELUDE
        + "set -e\n"
        + f"{_in_dir(stack)}\n"
        + f'echo "== Pulling {stack.name}"\n'
        + f"$DC {args} pull {names}\n"
        + f'echo "== Restarting what changed in {stack.name}"\n'
        + f"$DC {args} up -d --no-deps {names}\n"
        + ('echo "== Removing unused old images"\ndocker image prune -f\n' if prune else "")
    )
