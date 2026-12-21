"""What the agent may ask of the Docker engine (ordo/control/docker_policy.py)."""
from __future__ import annotations

import pytest

from ordo.control import docker_policy as policy
from ordo.control.docker_policy import Refused


def check(host_config: dict, ordinary=lambda name: None) -> None:
    policy.check_host_config(host_config, code_folder="C:/dev", ordinary=ordinary)


@pytest.mark.parametrize("host_config", [
    {},
    # What the docker CLI sends for a plain `docker run`: every field, mostly empty.
    {"Binds": None, "NetworkMode": "default", "Privileged": False, "CapAdd": None, "Devices": [], "PidMode": "",
     "IpcMode": "", "UsernsMode": "", "CgroupParent": "", "DeviceRequests": None, "MaskedPaths": None, "Runtime": ""},
    {"Binds": ["ordo_hermes-home:/x:ro", "/c/dev/games:/g", "C:\\dev\\games:/g", "c:/DEV/games:/g"]},
    {"Mounts": [{"Type": "volume", "Source": "v", "Target": "/x"}, {"Type": "tmpfs", "Target": "/t"}]},
    {"CapAdd": ["CHOWN", "CAP_NET_ADMIN"], "Devices": [{"PathOnHost": "/dev/net/tun"}]},
    {"SecurityOpt": ["no-new-privileges:true"], "NetworkMode": "container:other"},
])
def test_an_ordinary_container_is_allowed(host_config):
    check(host_config)


@pytest.mark.parametrize("host_config", [
    {"Privileged": True},
    {"PRIVILEGED": True},
    {"CapAdd": ["SYS_ADMIN"]},
    {"CapAdd": ["cap_all"]},
    {"Devices": [{"PathOnHost": "/dev/sda"}]},
    {"DeviceCgroupRules": ["b *:* rwm"]},
    {"PidMode": "host"}, {"NetworkMode": "host"}, {"IpcMode": "host"}, {"UTSMode": "host"}, {"CgroupnsMode": "host"},
    {"UsernsMode": "host"},
    {"SecurityOpt": ["seccomp=unconfined"]},
    {"MaskedPaths": []}, {"ReadonlyPaths": []},
    {"CgroupParent": "/x"}, {"Runtime": "other"},
    {"Binds": ["/:/h"]}, {"Binds": ["/var/run/docker.sock:/s"]}, {"Binds": ["C:\\:/h"]}, {"Binds": ["/c/Users:/h"]},
    {"Binds": ["/c/dev/../Users:/h"]}, {"Binds": ["/c/development:/h"]}, {"Binds": ["/opt/data/x:/h"]},
    {"Mounts": [{"Type": "bind", "Source": "/etc", "Target": "/h"}]},
    {"Mounts": [{"type": "BIND", "source": "/etc", "target": "/h"}]},
    {"Mounts": [{"Type": "volume", "Source": "v", "Target": "/h", "VolumeOptions": {"DriverConfig": {
        "Options": {"type": "none", "o": "bind", "device": "/"}}}}]},
    # The engine reads the bind from `o` and ignores the type.
    {"Mounts": [{"Type": "volume", "Source": "v", "Target": "/h", "VolumeOptions": {"DriverConfig": {
        "Options": {"type": "tmpfs", "o": "size=1m,rbind", "device": "/"}}}}]},
    {"Mounts": [{"Type": "volume", "Source": "v", "Target": "/h", "VolumeOptions": {"DriverConfig": {
        "Options": {"type": "tmpfs", "device": "/dev/sda1"}}}}]},
    {"Mounts": [{"Type": "volume", "Source": "v", "Target": "/h", "VolumeOptions": {"DriverConfig": {
        "Options": {"type": "tmpfs", "device": "tmpfs", "an-option-of-a-later-engine": "x"}}}}]},
    {"AnOptionOfALaterEngine": True},
])
def test_a_container_that_could_reach_the_host_is_refused(host_config):
    with pytest.raises(Refused):
        check(host_config)


def test_a_field_given_twice_in_different_cases_is_refused():
    with pytest.raises(Refused, match="twice"):
        check({"Privileged": False, "privileged": True})


@pytest.mark.parametrize("raw", [
    b'{"HostConfig": {"Privileged": true}, "HostConfig": {}}', b"[]", b"{", b"\xff",
])
def test_a_body_the_engine_could_read_differently_is_refused(raw):
    with pytest.raises(Refused):
        policy.parse_body(raw)


@pytest.mark.parametrize("host_config, name", [
    ({"VolumesFrom": ["other:ro"]}, "other"), ({"PidMode": "container:other"}, "other"),
])
def test_a_container_whose_rights_are_shared_is_looked_at(host_config, name):
    asked = []
    check(host_config, ordinary=asked.append)
    assert asked == [name]


def test_a_host_folder_becomes_a_subpath_of_the_code_volume():
    # The engine follows a link in a bind mount's source out of the folder; it refuses that for a subpath.
    host_config = {"Binds": ["data:/d", "/c/dev/Games/a:/g:ro"],
                   "Mounts": [{"Type": "bind", "Source": "C:/dev", "Target": "/all", "ReadOnly": False}]}
    assert policy.mount_from_code_volume(host_config, "C:/dev", "code") is True
    assert host_config == {"Binds": ["data:/d"], "Mounts": [
        {"Type": "volume", "Source": "code", "Target": "/g", "ReadOnly": True,
         "VolumeOptions": {"NoCopy": True, "Subpath": "Games/a"}},
        {"Type": "volume", "Source": "code", "Target": "/all", "ReadOnly": False, "VolumeOptions": {"NoCopy": True}},
    ]}


def test_a_linux_code_folder_is_case_sensitive():
    assert policy.subpath_of("/srv/dev/a", "/srv/dev") == "a"
    with pytest.raises(Refused):
        policy.subpath_of("/srv/Dev/a", "/srv/dev")
    with pytest.raises(Refused):
        policy.subpath_of("/srv/dev/a", "")


@pytest.mark.parametrize("method, path", [
    ("POST", "/v1.45/images/../containers/create"), ("POST", "/containers/%63reate"), ("POST", "//containers/create"),
    ("POST", "/grpc"), ("POST", "/swarm/init"), ("POST", "/plugins/pull"), ("POST", "/services/create"),
    ("POST", "/volumes/prune"), ("POST", "/containers/prune"), ("POST", "/images/load"), ("PATCH", "/containers/x/json"),
])
def test_a_route_that_is_not_known_is_refused(method, path):
    with pytest.raises(Refused):
        policy.route(method, path)


@pytest.mark.parametrize("method, path, action, name", [
    ("GET", "/v1.45/containers/web-1/json", "read", "web-1"),
    ("POST", "/v1.45/containers/create", "container.create", ""),
    ("GET", "/containers/web-1/archive", "container.copy", "web-1"),
    ("POST", "/images/ghcr.io/a/b:1/tag", "image.tag", "ghcr.io/a/b:1"),
    ("DELETE", "/volumes/data", "volume.remove", "data"),
])
def test_a_route_names_its_rule_and_its_target(method, path, action, name):
    call = policy.route(method, path)
    assert (call.action, call.name) == (action, name)


def test_a_gpu_container_needs_a_running_lease():
    assert policy.wants_gpu({"DeviceRequests": [{"Driver": "", "Count": -1}]})
    assert policy.wants_gpu({"runtime": "nvidia"})
    assert not policy.wants_gpu({"DeviceRequests": None, "Runtime": "runc"})
    policy.check_lease({"ordo.lease": "job-1"}, ["job-1"])
    for labels in ({}, {"ordo.lease": "job-2"}, {"ordo.lease": ""}):
        with pytest.raises(Refused, match="lease"):
            policy.check_lease(labels, ["job-1", ""])


@pytest.mark.parametrize("inspected, enters_host", [
    ({"HostConfig": {"Privileged": True}}, True),
    ({"HostConfig": {"PidMode": "host"}}, True),
    ({"HostConfig": {"CapAdd": ["CAP_SYS_ADMIN"]}}, True),
    ({"Mounts": [{"Type": "bind", "Source": "/var/run/docker.sock"}]}, True),
    ({"Mounts": [{"Type": "bind", "Source": "/run/host-services/docker.proxy.sock"}]}, True),
    ({"Mounts": [{"Type": "bind", "Source": "C:\\"}]}, True),
    ({"Mounts": [{"Type": "bind", "Source": "/run/desktop/mnt/host/c/"}]}, True),
    ({"Mounts": [{"Type": "bind", "Source": "/run/desktop/mnt/host/c/dev/x"}], "HostConfig": {}}, False),
    # Whatever a container could not be created with, it cannot be entered with either.
    *[({"HostConfig": {mode: "host"}}, True)
      for mode in ("NetworkMode", "PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode")],
    ({"HostConfig": {"NetworkMode": "ordo_default", "CgroupnsMode": "private", "IpcMode": "private"}}, False),
    ({"HostConfig": {"CapAdd": ["NET_ADMIN"], "Devices": [{"PathOnHost": "/dev/net/tun"}]}}, False),
    ({"HostConfig": {"CapAdd": ["CAP_NET_BROADCAST"]}}, True),
    ({"HostConfig": {"Devices": [{"PathOnHost": "/dev/kmsg"}]}}, True),
    ({"Mounts": [{"Type": "bind", "Source": "/etc"}]}, True),
    ({"Mounts": [{"Type": "bind", "Source": "/run/desktop/mnt/host/d/backups/key"}]}, True),
    ({"Mounts": [{"Type": "volume", "Source": "/var/lib/docker/volumes/x/_data"}]}, False),
])
def test_a_container_that_reaches_the_host_is_recognised(inspected, enters_host):
    assert (policy.extra_rights(inspected, "/c/dev") is not None) is enters_host


def test_a_memory_volume_is_allowed():
    policy.check_volume_options("local", {"type": "tmpfs", "device": "tmpfs", "o": "size=100m,uid=1000,noexec"})
    policy.check_volume_options(None, None)
