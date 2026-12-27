# Fleetdeck

<p align="center">
  <a href="https://github.com/NishantJh/Fleetdeck/stargazers"><img src="https://img.shields.io/github/stars/NishantJh/Fleetdeck?style=for-the-badge&logo=github&logoColor=white&label=stars&color=f5c542" alt="GitHub stars" height="36"></a>
  <a href="https://github.com/NishantJh/Fleetdeck/releases/latest"><img src="https://img.shields.io/github/v/release/NishantJh/Fleetdeck?style=for-the-badge&logo=github&logoColor=white&label=release&color=2ea043" alt="Latest release" height="36"></a>
  <a href="https://github.com/NishantJh/Fleetdeck/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/NishantJh/Fleetdeck/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI" alt="CI status" height="36"></a>
  <a href="https://github.com/NishantJh/Fleetdeck/actions/workflows/image.yml"><img src="https://img.shields.io/github/actions/workflow/status/NishantJh/Fleetdeck/image.yml?branch=main&style=for-the-badge&logo=docker&logoColor=white&label=image" alt="Image build status" height="36"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/NishantJh/Fleetdeck?style=for-the-badge&color=blue" alt="License: GPL-3.0" height="36"></a>
</p>

<p align="center">
  <a href="https://github.com/NishantJh/Fleetdeck/pkgs/container/fleetdeck"><img src="https://img.shields.io/badge/ghcr.io-fleetdeck-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="Container image: ghcr.io/nishantjh/fleetdeck" height="36"></a>
  <img src="https://img.shields.io/badge/image-linux%2Famd64%20%7C%20linux%2Farm64-6DB33F?style=for-the-badge&logo=docker&logoColor=white" alt="Image platforms: linux/amd64 and linux/arm64" height="36">
  <img src="https://img.shields.io/badge/manages-Proxmox%20%7C%20Incus%20%7C%20Debian%20%7C%20Ubuntu%20%7C%20Raspberry%20Pi-E57000?style=for-the-badge&logo=proxmox&logoColor=white" alt="Manages Proxmox, Incus, Debian, Ubuntu and Raspberry Pi machines" height="36">
  <img src="https://img.shields.io/badge/updates-apt%20%7C%20dnf%20%7C%20yum%20%7C%20apk%20%7C%20pacman-555?style=for-the-badge&logo=linux&logoColor=white" alt="Package managers: apt, dnf, yum, apk, pacman" height="36">
  <a href="https://github.com/sponsors/NishantJh"><img src="https://img.shields.io/badge/sponsor-GitHub%20Sponsors-ea4aaa?style=for-the-badge&logo=githubsponsors&logoColor=white" alt="Sponsor on GitHub Sponsors" height="36"></a>
</p>

> **Built with help from Claude Code, tested on real homelab hardware.** It has been run on a Proxmox VE host
> with Proxmox Backup Server, an Incus host, a Raspberry Pi 4 and an Ubuntu VPS. CI runs the linter and the
> test suite on every change, and the owner approves each merge. It has **not** had an independent security
> audit, so read [Safety](docs/DETAILED-README.md#safety) before you point it at machines you care about.

A self-hosted dashboard to update Proxmox, Incus, LXC, Docker and Linux servers from one place. Built for
homelabs: it covers Proxmox VE hosts, LXCs and VMs, Incus, Docker Compose stacks, and plain Debian or Ubuntu
machines such as a Raspberry Pi or VPS. See what's pending and update it, back up each machine's setup,
get notified when something needs attention, and open every service's own UI from one Services view.

![The dashboard (demo data)](docs/screenshots/dashboard-light.png#gh-light-mode-only)
![The dashboard (demo data)](docs/screenshots/dashboard-dark.png#gh-dark-mode-only)

![The Services view (demo data)](docs/screenshots/services-light.png#gh-light-mode-only)
![The Services view (demo data)](docs/screenshots/services-dark.png#gh-dark-mode-only)

* Checks and updates Proxmox VE (hosts, LXCs and VMs), Incus, and plain Linux machines such as a Raspberry Pi or VPS.
* Shows pending packages and reboots, updates on demand, and streams each job's output to the Activity panel.
* Takes snapshots before upgrades and updates Docker Compose stacks, including rootless Docker (each user's own daemon is found automatically, or pick a "Docker user" per machine). Containers made without Compose can be updated too, per container and with an automatic way back if the new one fails.
* A services catalogue that links to each app's UI through Caddy, Traefik or nginx-proxy labels, a Caddyfile, or a published port, grouped by category you can change per card. Optional, opt-in availability probes show each card's uptime history.
* Checks on a schedule and sends notifications through ntfy, Gotify, Discord, Telegram or a JSON webhook.
* Shows when each machine was last backed up, and can back up the settings of a host.

## Containers

Each machine can have its containers managed by Fleetdeck (Compose image checks and confirmed stack updates), monitored
only, handled by Dockhand, linked to another manager, or left off. Native checks compare registry digests without
pulling images, and the **Services** tab turns the same inventory into links to each service's own UI. See
[Containers and Dockhand](docs/DETAILED-README.md#containers-and-dockhand) and
[Services](docs/DETAILED-README.md#services).

## Quick start

1. Run [`docker-compose.yml`](docker-compose.yml) with `docker compose up -d`, or deploy it as a stack in your container manager.
2. Open `http://<this machine>:8080`. The setup page asks for the setup code from the container's log, then creates the admin login.
3. Add each machine, paste its generated script on it, and press Connect.

## Settings

Most installs change nothing here. These are set in the `environment:` part of [`docker-compose.yml`](docker-compose.yml),
or in a `.env` file next to it. A `.env` value only reaches the container once the compose file passes it on
(details in the [guide](docs/DETAILED-README.md#settings)).

* **`FLEETDECK_PORT`**: the host port, 8080 by default. If 8080 is taken, put `FLEETDECK_PORT=8081` in `.env`.
* **Image tag**: `image: ghcr.io/nishantjh/fleetdeck:2` takes every 2.x update. Use `:1.2.3` to pin one release.
* **`PUID` / `PGID`**: the user the app runs as, if the data folder has the wrong owner. Example: `PUID: "1000"`.
* **`FLEETDECK_BACKUP_FOLDER`**: where "Back up" saves archives, with that folder mounted into the container.
* **`TLS_CERT` / `TLS_KEY`**: serve HTTPS directly, using certificate files in `/data`.
* **`FLEETDECK_CONSOLE`** (`"1"` turns on Run command, see below) and **`FLEETDECK_DEMO`** (`"1"` shows demo machines): both off by default.

Everything else, such as the login, machines and notifications, is set on the setup page, which writes `config.yaml`.
After changing the compose file, run `docker compose up -d` again. A plain restart does not reload it.

## Run commands from the dashboard

Run command is off by default. To turn it on, add this under the Fleetdeck service's `environment:` in
[`docker-compose.yml`](docker-compose.yml), then run `docker compose up -d`:

```yaml
environment:
  FLEETDECK_CONSOLE: "1"
```

Then it appears in the dashboard:

* Each running machine's row gets a **Run command…** button. Stopped and offline machines don't show it.
* **Open terminal** is inside the Run command dialog. It appears only on SSH hosts, Proxmox nodes and Proxmox LXCs.
  Proxmox VMs get Run command only.

It needs a dashboard login (set on the setup page). Without one, the console stays off and the log says so. It
only answers from private networks and Tailscale, and asks for your password again each time you unlock it. Commands
run as root, so turn it on only if you need it. The full rules are in [docs/CONSOLE.md](docs/CONSOLE.md).

## Full documentation

The complete guide, with features, backups, install steps, configuration, security, HTTPS and development notes, is in **[docs/DETAILED-README.md](docs/DETAILED-README.md)**.

## Try it without any infrastructure

```bash
pip install -e ".[dev]"
FLEETDECK_DEMO=1 python -m fleetdeck   # http://localhost:8080
```

## Support

Fleetdeck is free. If it saves you time, you can sponsor it on [GitHub Sponsors](https://github.com/sponsors/NishantJh), or support it on [Ko-fi](https://ko-fi.com/nishant19836) or [PayPal](https://paypal.me/nishantjha1659).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
