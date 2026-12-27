import subprocess
import time
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from test_jobs import FakeExecutor, _inventory, _target

from fleetdeck import recreate
from fleetdeck.app import create_app
from fleetdeck.config import AppConfig
from fleetdeck.jobs import JobManager
from fleetdeck.models import DockerSettings, StackService, StacksResult

CID = "ab" * 32


def container(**over):
    base = {
        "Id": CID,
        "Name": "/web1",
        "Image": "sha256:" + "0d" * 32,
        "State": {"Running": True},
        "Config": {
            "Image": "ghcr.io/acme/web:latest",
            "Hostname": CID[:12],
            "Env": ["FOO=bar", "SECRET=a b$c", "PATH=/usr/bin", "VERSION=1"],
            "Cmd": ["serve"],
            "Entrypoint": ["/entry.sh"],
            "Labels": {"a": "b", "org.image": "x"},
            "ExposedPorts": {"80/tcp": {}, "9000/tcp": {}},
            "StopTimeout": 30,
        },
        "HostConfig": {
            "NetworkMode": "mynet",
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "PortBindings": {"80/tcp": [{"HostIp": "", "HostPort": "8080"}]},
            "CapAdd": ["NET_ADMIN"],
            "Memory": 134217728,
            "ShmSize": 67108864,
            "Privileged": False,
            "LogConfig": {"Type": "json-file", "Config": {}},
            "MaskedPaths": ["/proc/kcore"],
            "ConsoleSize": [0, 0],
            "CgroupnsMode": "private",
            "IpcMode": "private",
            "Runtime": "runc",
            "Tmpfs": {"/run/x": "rw,size=1m"},
        },
        "Mounts": [
            {
                "Type": "bind",
                "Source": "/srv/data",
                "Destination": "/data",
                "RW": False,
                "Mode": "ro,z",
                "Propagation": "rprivate",
            },
            {"Type": "volume", "Name": "vol1", "Destination": "/var/lib/x", "RW": True},
        ],
        "NetworkSettings": {
            "Networks": {
                "mynet": {"Aliases": ["web", CID[:12]], "IPAMConfig": {"IPv4Address": "10.1.0.5"}},
                "other": {"Aliases": ["alt", "web1"]},
            }
        },
    }
    for key, value in over.items():
        base[key] = value
    return base


IMAGE = {
    "Config": {
        "Env": ["PATH=/usr/bin", "VERSION=1"],
        "Cmd": ["serve"],
        "Entrypoint": ["/entry.sh"],
        "Labels": {"org.image": "x"},
        "ExposedPorts": {"80/tcp": {}},
    }
}


def test_plan_copies_what_the_user_set_and_leaves_image_defaults_to_the_new_image():
    p = recreate.plan(container(), IMAGE)
    args = p.create
    assert p.image == "ghcr.io/acme/web:latest"
    assert p.env == ["FOO=bar", "SECRET=a b$c"]  # image's own PATH and VERSION come from the new image
    assert p.command == []  # Cmd and Entrypoint are the image's
    assert "--entrypoint" not in args
    for pair in (
        ("--label", "a=b"),
        ("--restart", "unless-stopped"),
        ("--cap-add", "NET_ADMIN"),
        ("--memory", "134217728"),
        ("-p", "8080:80/tcp"),
        ("--tmpfs", "/run/x:rw,size=1m"),
        ("--network", "mynet"),
        ("--ip", "10.1.0.5"),
        ("--network-alias", "web"),
        ("--stop-timeout", "30"),
        ("--expose", "9000/tcp"),
        ("-v", "/srv/data:/data:ro,z"),
        ("-v", "vol1:/var/lib/x"),
    ):
        assert any(args[i : i + 2] == list(pair) for i in range(len(args))), pair
    assert "--hostname" not in args  # the default one is the old container's ID
    assert "org.image=x" not in args
    assert p.networks == [("other", ["--alias", "alt"])]
    assert p.stop_timeout == 30


def test_plan_keeps_a_changed_command_and_entrypoint():
    c = container()
    c["Config"] = {**c["Config"], "Cmd": ["--flag", "x y"], "Entrypoint": ["/bin/run", "first"]}
    p = recreate.plan(c, IMAGE)
    assert ["--entrypoint", "/bin/run"] == p.create[p.create.index("--entrypoint") : p.create.index("--entrypoint") + 2]
    assert p.command == ["first", "--flag", "x y"]


def test_plan_host_network_and_default_bridge():
    c = container()
    c["HostConfig"] = {"NetworkMode": "host"}
    assert recreate.plan(c, IMAGE).create[-2:] == ["--network", "host"] or "host" in recreate.plan(c, IMAGE).create
    c["HostConfig"] = {"NetworkMode": "default"}
    c["NetworkSettings"] = {"Networks": {"bridge": {"Aliases": None}}}
    p = recreate.plan(c, IMAGE)
    assert "bridge" in p.create and p.networks == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda c: c["Config"]["Labels"].update({"com.docker.compose.project": "x"}), "Compose"),
        (lambda c: c["Config"]["Labels"].update({"net.unraid.docker.managed": "dockerman"}), "Unraid"),
        (lambda c: c["Config"]["Labels"].update({"io.portainer.stack": "1"}), "Portainer"),
        (lambda c: c["State"].update({"Running": False}), "not running"),
        (lambda c: c["Config"].update({"Image": "sha256:" + "ab" * 32}), "image ID"),
        (lambda c: c["HostConfig"].update({"VolumesFrom": ["db"]}), "VolumesFrom"),
        (lambda c: c["HostConfig"].update({"CgroupParent": "/x"}), "CgroupParent"),
        (lambda c: c["Config"]["Env"].append("BAD=a\nb"), "line break"),
        (lambda c: c["Mounts"].append({"Type": "npipe", "Destination": "/x"}), "npipe"),
        (lambda c: c.update({"Name": "/bad name"}), "name"),
    ],
)
def test_plan_refuses_what_it_cannot_copy_exactly(change, why):
    c = container()
    change(c)
    with pytest.raises(recreate.Unsupported, match=why):
        recreate.plan(c, IMAGE)


def test_parse_inspect_reads_both_documents_and_rejects_junk():
    import json

    out = json.dumps([container()]) + "\n" + recreate.IMAGE_MARK + "\n" + json.dumps([IMAGE])
    c, i = recreate.parse_inspect(out)
    assert c["Name"] == "/web1" and i["Config"]["Cmd"] == ["serve"]
    with pytest.raises(recreate.Unsupported):
        recreate.parse_inspect("not json")


def test_update_script_is_valid_sh_keeps_secrets_off_the_command_line_and_can_roll_back():
    p = recreate.plan(container(), IMAGE)
    script = recreate.update_script(p, prune=True)
    subprocess.run(["sh", "-n"], input=script, text=True, check=True)
    env_block = script.split("<<'FD_ENV_END'\n", 1)[1].split("FD_ENV_END")[0]
    assert "SECRET=a b$c" in env_block
    assert "SECRET" not in script.replace("SECRET=a b$c\n", "")
    assert "--env-file" in script
    assert "web1.fleetdeck-old" in script
    assert "rollback" in script and "docker rename" in script
    assert "docker image prune -f" in script
    # The old container is only removed after the new one stayed up, and never with its volumes.
    assert script.rindex("docker rm ") > script.index("Waiting to see that it stays up")
    assert "docker rm -v" not in script and " -fv" not in script
    assert "docker network connect --alias alt other web1" in script


def test_update_script_refuses_to_start_over_a_leftover_old_container():
    script = recreate.update_script(recreate.plan(container(), IMAGE), prune=False)
    assert script.index("already here") < script.index("docker pull")


def _result(name="web1", status="running"):
    svc = StackService(name=name, image="x:1", status=status, container_name=name, container_id="cd" * 32)
    return StacksResult(checked_at=datetime.now(UTC), compose="v2", standalone=[svc])


def _jobs():
    jobs = JobManager(_inventory((_target(), FakeExecutor())))
    jobs._set_stacks("t1", _result())
    return jobs


def test_container_updates_must_be_allowed_per_container_first():
    jobs = _jobs()
    with pytest.raises(ValueError, match="not turned on"):
        jobs.submit("t1", "stack-update", stack="container:web1")
    jobs.set_standalone_update("t1", "web1", True)
    assert jobs.get_docker_settings("t1").standalone_updates == ["web1"]
    jobs.set_standalone_update("t1", "ghost", True)
    with pytest.raises(ValueError, match="no container"):
        jobs.submit("t1", "stack-update", stack="container:ghost")
    jobs.set_standalone_update("t1", "web1", False)
    assert jobs.get_docker_settings("t1").standalone_updates == ["ghost"]


def test_monitor_only_blocks_container_updates_and_stopped_ones_are_refused():
    jobs = _jobs()
    jobs.set_standalone_update("t1", "web1", True)
    jobs.set_docker_settings("t1", DockerSettings(mode="monitor"))
    assert jobs.get_docker_settings("t1").standalone_updates == ["web1"]  # kept when the policy is changed
    with pytest.raises(ValueError, match="monitor-only"):
        jobs.submit("t1", "stack-update", stack="container:web1")
    jobs.set_docker_settings("t1", DockerSettings(mode="managed"))
    jobs._set_stacks("t1", _result(status="exited"))
    with pytest.raises(ValueError, match="stopped"):
        jobs.submit("t1", "stack-update", stack="container:web1")


def test_set_standalone_update_rejects_bad_names():
    with pytest.raises(ValueError, match="container name"):
        _jobs().set_standalone_update("t1", "a b;rm", True)


def test_api_demo_allow_then_update_a_container_made_without_compose(tmp_path):
    cfg = AppConfig(demo=True, state_file=str(tmp_path / "state.db"))
    with TestClient(create_app(cfg)) as client:
        tid = next(v for v in client.get("/api/targets").json()["targets"] if v["target"]["name"] == "docker-vm")[
            "target"
        ]["id"]

        def view():
            return next(v for v in client.get("/api/targets").json()["targets"] if v["target"]["id"] == tid)

        def wait():
            for _ in range(80):
                if not view()["active_job"]:
                    return
                time.sleep(0.25)
            raise AssertionError("job did not finish")

        client.post("/api/actions", json={"action": "stacks", "target_ids": [tid]})
        wait()
        glances = next(x for x in view()["stacks"]["standalone"] if x["container_name"] == "glances")
        assert glances["outdated"] is True
        refused = client.post(
            "/api/actions", json={"action": "stack-update", "target_ids": [tid], "stack": "container:glances"}
        )
        assert "not turned on" in refused.json()["rejected"][tid]
        on = client.post(
            "/api/docker/standalone-updates", json={"target_id": tid, "container": "glances", "enabled": True}
        )
        assert on.json()["docker_settings"]["standalone_updates"] == ["glances"]
        sent = client.post(
            "/api/actions", json={"action": "stack-update", "target_ids": [tid], "stack": "container:glances"}
        )
        assert sent.json()["jobs"], sent.json()
        wait()
        glances = next(x for x in view()["stacks"]["standalone"] if x["container_name"] == "glances")
        assert glances["outdated"] is False
        assert (
            client.post(
                "/api/docker/standalone-updates", json={"target_id": "nope", "container": "x", "enabled": True}
            ).status_code
            == 404
        )
