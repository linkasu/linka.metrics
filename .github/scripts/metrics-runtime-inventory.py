#!/usr/bin/env python3
"""CI-only controller. One sanitized artifact; no raw command output or retries."""
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile

PROBE_PATH = Path(__file__).with_name("metrics-runtime-probe.py")
PROBE = runpy.run_path(str(PROBE_PATH))
Failure = PROBE["Failure"]
require = PROBE["require"]
validate = PROBE["validate"]
bounded_run = PROBE["bounded_run"]
LIMIT = PROBE["LIMIT"]
BASELINE = PROBE["BASELINE"]
CADDY_HASH = "e46a8c69179886d1b4144fd09a71bc84deec9c052d2722031186a6ede203d525"
SECRETS = ("VPS_HOST", "VPS_USER", "VPS_DEPLOY_PATH", "VPS_SSH_KEY", "VPS_KNOWN_HOSTS",
           "WRITER_URL", "YC_SA_KEY_JSON", "YC_CLOUD_ID", "YC_FOLDER_ID")
SCOPES = [
    "Observed VPS host only; does not prove global writer uniqueness.",
    "Metadata only; no event or consent rows, migrations or deployment actions.",
    "Pinned file and Docker configuration do not prove Caddy live loaded configuration.",
    "Disk numbers describe the deployment directory filesystem, not necessarily data volumes.",
    "Image counts use Docker ps references, include stopped containers and writer-image workers.",
    "Stability means matching before/after snapshots, not continuous monitoring.",
]
CLOUD_SCHEMA = {
    "container_id": lambda x: type(x) is str and re.fullmatch(r"[a-z0-9]{10,64}", x) is not None,
    "revision_id": lambda x: type(x) is str and re.fullmatch(r"[a-z0-9]{10,64}", x) is not None,
    "image": lambda x: type(x) is str and re.fullmatch(
        r"cr\.yandex/[a-z0-9]+/linka-plays-metric-collector"
        r"(?::[a-zA-Z0-9_.-]+|@sha256:[a-f0-9]{64})", x) is not None,
    "concurrency": PROBE["NUMBER"], "memory_bytes": PROBE["NUMBER"],
    "cores": PROBE["NUMBER"], "core_fraction": PROBE["NUMBER"],
    "writer_url_matches_secret": PROBE["BOOL"], "unchanged": PROBE["BOOL"],
}
FAILURE_KINDS = ("none", "ssh_auth_rejected", "ssh_host_key_mismatch", "ssh_key_invalid",
                 "network_failure", "ssh_transport_other", "known_host_missing", "unexpected")
REPORT_SCHEMA = {
    "schema_version": lambda x: type(x) is int and x == 2,
    "source_sha": lambda x: type(x) is str and re.fullmatch(r"[a-f0-9]{40}", x) is not None,
    "baseline_sha": lambda x: x == BASELINE,
    "run_id": lambda x: type(x) is str and re.fullmatch(r"[0-9]{1,20}", x) is not None,
    "run_attempt": lambda x: type(x) is str and re.fullmatch(r"[0-9]{1,5}", x) is not None,
    "status": lambda x: x in ("observed", "partial", "failure"),
    "phase": lambda x: x in ("initialize", "cloud_before", "ssh_preflight", "ssh_connect",
                           "ssh_probe", "ssh_close", "cloud_after", "complete"),
    "exit_code": lambda x: type(x) is int and -255 <= x <= 255,
    "failure_kind": lambda x: type(x) is str and x in FAILURE_KINDS,
    "ssh_preflight": {"key_parse_ok": PROBE["BOOL"], "known_host_match": PROBE["BOOL"],
                      "connection_attempted": PROBE["BOOL"]},
    "scopes": lambda x: x == SCOPES,
    "host": lambda x: x is None or PROBE["validate_host"](x),
    "cloud": lambda x: x is None or valid_subtree(x, CLOUD_SCHEMA),
}


def valid_subtree(value, schema):
    validate(value, schema)
    return True


def secret_material(env):
    values = [env.get(name, "") for name in SECRETS]
    try:
        key = json.loads(env.get("YC_SA_KEY_JSON", ""))
    except (ValueError, TypeError):
        return values
    if type(key) is dict and type(key.get("private_key")) is str:
        values.append(key["private_key"])
    return values


def encode_report(report, secrets):
    validate(report, REPORT_SCHEMA)
    text = json.dumps(report, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    require(len(text.encode()) < LIMIT)
    # No opaque free-text diagnostics, raw URLs, PEM keys or credential fragments.
    require(not any(marker in text for marker in
                    ("https://", "http://", "PRIVATE KEY", "probe_failure", "raw_stderr")))
    # Fixed public scope text is not runtime evidence (e.g. user "deploy").
    material = json.dumps({**report, "scopes": []}, ensure_ascii=True, separators=(",", ":"))
    for secret in secrets:
        if secret:
            require(secret not in material)
            require(json.dumps(secret, ensure_ascii=True)[1:-1] not in material)
            for line in secret.splitlines():
                if len(line) >= 16:
                    require(line not in material)
    return text


def ssh_target(host, user):
    require(type(host) is str and len(host) <= 253 and re.fullmatch(
        r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", host) is not None)
    require(type(user) is str and re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user) is not None)
    return user + "@" + host


def private_file(path, content):
    with open(path, "x", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(content)
    return path


def active_revision(run, yc, container_id):
    revisions = json.loads(run(yc + ["serverless", "container", "revision", "list",
                                    "--container-id", container_id, "--format", "json"]))
    require(type(revisions) is list and len(revisions) <= 128)
    active = [r for r in revisions if r.get("status") == "ACTIVE"]
    require(len(active) == 1)
    revision = active[0]
    require(revision.get("container_id") == container_id)
    return revision


def cloud_result(container_id, before, after, writer_url):
    resources = before["resources"]
    result = {
        "container_id": container_id, "revision_id": before["id"],
        "image": before["image"]["image_url"],
        "concurrency": int(before["concurrency"]),
        "memory_bytes": int(resources["memory"]), "cores": int(resources["cores"]),
        "core_fraction": int(resources["core_fraction"]),
        "writer_url_matches_secret": before["image"].get("environment", {}).get("WRITER_URL") == writer_url,
        "unchanged": before == after,
    }
    validate(result, CLOUD_SCHEMA)
    return result


def observe(env, temporary, progress, run=bounded_run):
    for name in SECRETS:
        require(env.get(name))
    target = ssh_target(env["VPS_HOST"], env["VPS_USER"])
    require(hashlib.sha256(Path("Caddyfile").read_bytes()).hexdigest() == CADDY_HASH)
    private_file(temporary / "key", env["VPS_SSH_KEY"] + "\n")
    private_file(temporary / "known_hosts", env["VPS_KNOWN_HOSTS"] + "\n")
    key = json.loads(env["YC_SA_KEY_JSON"])
    require(type(key) is dict)
    # A private config file isolates YC from any preexisting profile and credentials.
    profile = json.dumps({"current": "inventory", "profiles": {"inventory": {
        "service-account-key": key, "cloud-id": env["YC_CLOUD_ID"],
        "folder-id": env["YC_FOLDER_ID"]}}})
    private_file(temporary / "yc.yaml", profile)
    yc = [str(Path.home() / "yandex-cloud/bin/yc"), "--config", str(temporary / "yc.yaml")]
    child_env = {"PATH": os.defpath, "HOME": str(temporary), "LANG": "C.UTF-8"}

    def command(argv, **kwargs):
        return run(argv, env=child_env, **kwargs)

    progress["phase"] = "ssh_preflight"
    preflight = progress["ssh_preflight"]
    try:
        command(["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", str(temporary / "key")])
    except Failure as error:
        raise Failure("ssh_key_invalid", error.code) from None
    preflight["key_parse_ok"] = True
    try:
        command(["/usr/bin/ssh-keygen", "-F", env["VPS_HOST"],
                 "-f", str(temporary / "known_hosts")])
    except Failure as error:
        raise Failure("known_host_missing", error.code) from None
    preflight["known_host_match"] = True
    progress["phase"] = "cloud_before"
    container = json.loads(command(yc + ["serverless", "container", "get", "--name",
                                        "linka-plays-metric-collector", "--format", "json"]))
    container_id = container["id"]
    require(container.get("name") == "linka-plays-metric-collector"
            and container.get("folder_id") == env["YC_FOLDER_ID"])
    require(CLOUD_SCHEMA["container_id"](container_id))
    before = active_revision(command, yc, container_id)
    # A separate /tmp socket directory avoids Unix socket path length limits.
    with tempfile.TemporaryDirectory(prefix="metrics-ssh-", dir="/tmp") as sockets:
        os.chmod(sockets, 0o700)
        ssh = ["/usr/bin/ssh", "-F", "/dev/null", "-i", str(temporary / "key"),
               "-o", "UserKnownHostsFile=" + str(temporary / "known_hosts"),
               "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
               "-o", "CheckHostIP=no",
               "-o", "IdentitiesOnly=yes", "-o", "ForwardAgent=no",
               "-o", "GlobalKnownHostsFile=/dev/null", "-o", "IdentityAgent=none",
               "-o", "PreferredAuthentications=publickey", "-o", "PasswordAuthentication=no",
               "-o", "KbdInteractiveAuthentication=no",
               "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "ConnectionAttempts=1", "-o", "LogLevel=ERROR",
               "-o", "ControlPath=" + str(Path(sockets) / "master")]
        opened = False
        try:
            progress["phase"] = "ssh_connect"
            preflight["connection_attempted"] = True
            command(ssh + ["-o", "ControlMaster=yes", "-o", "ControlPersist=no",
                           "-MNf", target])
            opened = True
            config = {"baseline": BASELINE, "deploy_path": env["VPS_DEPLOY_PATH"],
                      "expected_writer_url": env["WRITER_URL"],
                      "caddy_hash": CADDY_HASH}
            program = "CONFIG = " + repr(config) + "\n" + PROBE_PATH.read_text()
            progress["phase"] = "ssh_probe"
            host = json.loads(command(ssh + ["-o", "ControlMaster=no", "-o", "ProxyCommand=false",
                                            target, "python3 -"],
                                      data=program, timeout=180))
            PROBE["validate_host"](host)
        finally:
            if opened:
                previous_phase = progress["phase"]
                progress["phase"] = "ssh_close"
                command(ssh + ["-o", "ProxyCommand=false", "-O", "exit", target], timeout=10)
                progress["phase"] = previous_phase
    progress["phase"] = "cloud_after"
    after = active_revision(command, yc, container_id)
    cloud = cloud_result(container_id, before, after, env["WRITER_URL"])
    return host, cloud


def complete(host, cloud):
    return (PROBE["validate_host"](host) and host["unchanged"]
            and cloud["unchanged"] and cloud["writer_url_matches_secret"]
            and all(x["running"] for x in host["containers"]
                    if x["role"] in ("writer", "clickhouse", "caddy"))
            and all(host[name] for name in (
                "writer_clickhouse_binding", "writer_url_domain_matches",
                "caddyfile_matches_source", "caddyfile_mount_matches", "caddy_writer_network_binding"))
            and all(value is not None for container in host["containers"]
                    if container["role"] == "writer"
                    for value in container["retention_seconds"].values()))


def main():
    env = os.environ
    report = {
        "schema_version": 2, "source_sha": env.get("GITHUB_SHA", ""),
        "baseline_sha": BASELINE, "run_id": env.get("GITHUB_RUN_ID", ""),
        "run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""), "status": "failure",
        "phase": "initialize", "exit_code": 1, "scopes": SCOPES, "host": None, "cloud": None,
        "failure_kind": "none",
        "ssh_preflight": {"key_parse_ok": False, "known_host_match": False,
                          "connection_attempted": False},
    }
    destination = None
    try:
        validate(report, REPORT_SCHEMA)
        root = Path(env["RUNNER_TEMP"]).resolve(strict=True)
        candidate = root / ("metrics-runtime-inventory-" + report["run_id"]
                            + "-" + report["run_attempt"])
        candidate.mkdir(mode=0o700)
        destination = candidate
        require(env.get("GITHUB_REPOSITORY") == "linkasu/linka.metrics"
                and env.get("GITHUB_REF") == "refs/heads/build/metrics-runtime-inventory-20261231"
                and env.get("GITHUB_RUN_ATTEMPT") == "1")
        report["phase"] = "cloud_before"
        with tempfile.TemporaryDirectory(prefix="metrics-private-", dir=root) as directory:
            os.chmod(directory, 0o700)
            host, cloud = observe(env, Path(directory), report)
        report.update(host=host, cloud=cloud, phase="complete",
                      status="observed" if complete(host, cloud) else "partial",
                      exit_code=0 if complete(host, cloud) else 1)
    except Failure as error:
        report.update(status="failure", exit_code=max(-255, min(255, error.code)),
                      host=None, cloud=None,
                      failure_kind=error.phase if error.phase in FAILURE_KINDS[1:] else "unexpected")
    except Exception:
        report.update(status="failure", exit_code=1, host=None, cloud=None, failure_kind="unexpected")
    if destination is None:
        return 1
    try:
        try:
            text = encode_report(report, secret_material(env))
        except Exception:
            report.update(status="failure", exit_code=1, host=None, cloud=None, failure_kind="unexpected")
            text = encode_report(report, secret_material(env))
        private_file(destination / "result.json", text + "\n")
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("created=true\n")
    except Exception:
        return 1
    return report["exit_code"]


def self_test():
    from contextlib import nullcontext
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import Mock, mock_open, patch
    import ast

    cases = 0
    with tempfile.TemporaryDirectory(prefix="metrics-private-file-self-test-") as directory:
        path = Path(directory) / "synthetic.txt"
        assert private_file(path, "synthetic-only\n") == path
        assert path.stat().st_mode & 0o7777 == 0o600
        original = path.read_bytes()
        assert original == b"synthetic-only\n"
        try:
            private_file(path, "replacement")
            assert False
        except FileExistsError:
            pass
        assert path.read_bytes() == original
    assert not Path(directory).exists()
    cases += 1
    assert ssh_target("example.invalid", "deploy") == "deploy@example.invalid"
    for host, user in (("-oProxyCommand=x", "a"), ("a;id", "a"), ("a", "a b"), ("a", "-root")):
        try:
            ssh_target(host, user)
            assert False
        except Failure:
            pass
    cases += 1
    report = {"schema_version": 2, "source_sha": "a" * 40, "baseline_sha": BASELINE,
              "run_id": "123", "run_attempt": "1", "status": "failure",
              "phase": "initialize", "exit_code": 1, "scopes": SCOPES,
              "host": None, "cloud": None, "failure_kind": "none",
              "ssh_preflight": {"key_parse_ok": False, "known_host_match": False,
                                "connection_attempted": False}}
    assert json.loads(encode_report(report, ["canary-secret"])) == report
    for altered, secrets in (({**report, "extra": "canary"}, []),
                             (report, ["a" * 40]), ({**report, "raw_stderr": "secret"}, []),
                             ({**report, "failure_kind": "secret-canary"}, []),
                             ({**report, "public_key": "synthetic-public-key-canary"}, []),
                             ({**report, "known_hosts": "synthetic-known-host-canary"}, [])):
        try:
            encode_report(altered, secrets)
            assert False
        except Failure:
            pass
    cases += 1
    revision = {"id": "a" * 20, "container_id": "b" * 20, "status": "ACTIVE",
                "concurrency": "16", "resources": {"memory": "268435456", "cores": "1",
                "core_fraction": "100"}, "image": {
                    "image_url": "cr.yandex/abc/linka-plays-metric-collector:sha-" + "a" * 40,
                    "environment": {"WRITER_URL": "https://canary.invalid"}}}
    cloud = cloud_result("b" * 20, revision, revision, "https://canary.invalid")
    assert cloud["unchanged"] and cloud["writer_url_matches_secret"]
    assert not cloud_result("b" * 20, revision, {**revision, "id": "c" * 20},
                            "https://canary.invalid")["unchanged"]
    cases += 1
    calls = []

    def fake(argv, **kwargs):
        calls.append(argv)
        assert argv == ["yc", "serverless", "container", "revision", "list",
                        "--container-id", "b" * 20, "--format", "json"]
        return json.dumps([revision])

    assert active_revision(fake, ["yc"], "b" * 20) == revision
    assert len(calls) == 1
    for bad in ([], [revision, revision]):
        try:
            active_revision(lambda *a: json.dumps(bad), ["yc"], "b" * 20)
            assert False
        except Failure:
            pass
    cases += 1

    host = {
        "containers": [{
            "role": "writer", "id": "1" * 64, "image_id": "sha256:" + "2" * 64,
            "image": "ghcr.io/linkasu/linka.plays-metric-writer:fixture", "running": True,
            "published_ports": False, "memory_bytes": 1, "nano_cpus": 1,
            "retention_seconds": {name: 3600 for name in PROBE["RETENTION"]},
        }], "host_matching_image_count": 2, "host_writer_image_count": 2,
        "disk_total_bytes": 1000, "disk_free_bytes": 500, "writer_clickhouse_binding": True,
        "writer_url_domain_matches": True, "caddyfile_matches_source": True,
        "caddyfile_mount_matches": True, "caddy_writer_network_binding": True,
        "unchanged": True, "tables": [{"name": "events", "engine": "MergeTree",
            "sorting_key": "id", "partition_key": "", "has_ttl": True}],
        "columns": [{"table": "events", "name": "id", "type": "String"}],
        "cluster_entries": 0, "cluster_count": 0,
    }
    for role, digit, image in (("clickhouse", "3", "clickhouse/clickhouse-server:25.3"),
                               ("caddy", "4", "caddy:2")):
        host["containers"].append({**deepcopy(host["containers"][0]), "role": role,
                                   "id": digit * 64, "image": image})
    positive = {**report, "status": "observed", "phase": "complete", "exit_code": 0,
                "host": host, "cloud": cloud}
    assert complete(host, cloud)
    serialized = encode_report(positive, ["canary-secret"])
    assert "canary.invalid" not in serialized
    for bad in (
            {**host, "environment": {"PASSWORD": "secret"}},
            {**host, "raw_stderr": "canary"},
            {**host, "containers": [{**host["containers"][0], "env": []}]}):
        try:
            encode_report({**positive, "host": bad}, [])
            assert False
        except Failure:
            pass
    try:
        encode_report(positive, ["MergeTree"])
        assert False
    except Failure:
        pass
    try:
        encode_report(positive, secret_material({
            "YC_SA_KEY_JSON": json.dumps({"private_key": "MergeTree"})}))
        assert False
    except Failure:
        pass
    assert not complete({**host, "unchanged": False}, cloud)
    assert not complete(host, {**cloud, "unchanged": False})
    assert not complete({**host, "writer_clickhouse_binding": False}, cloud)
    missing_retention = deepcopy(host)
    missing_retention["containers"][0]["retention_seconds"][PROBE["RETENTION"][0]] = None
    assert not complete(missing_retention, cloud)
    for bad in ({**host, "containers": []}, {**host, "tables": []}):
        try:
            encode_report({**positive, "host": bad}, [])
            assert False
        except Failure:
            pass
    oversized = deepcopy(host)
    oversized["columns"] = [{"table": "events", "name": ("n" * 123) + str(i),
                             "type": "T" * 256} for i in range(2048)]
    try:
        encode_report({**positive, "host": oversized}, [])
        assert False
    except Failure:
        pass
    cases += 1

    env = {name: "synthetic-" + name.lower() for name in SECRETS}
    env.update(VPS_HOST="fixture.invalid", VPS_USER="deploy",
               VPS_DEPLOY_PATH="/fixture", WRITER_URL="https://canary.invalid",
               YC_SA_KEY_JSON=json.dumps({"private_key": "synthetic-private-key"}))
    commands, files = [], {}

    def fake_command(argv, data=None, **kwargs):
        commands.append(argv)
        assert kwargs["env"] == {"PATH": os.defpath, "HOME": "/private-fixture", "LANG": "C.UTF-8"}
        assert not any(env[name] in " ".join(argv) for name in (
            "VPS_SSH_KEY", "VPS_KNOWN_HOSTS", "YC_SA_KEY_JSON", "YC_FOLDER_ID", "WRITER_URL"))
        if argv[0] == "/usr/bin/ssh-keygen":
            if argv[1] == "-y":
                assert argv == ["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", "/private-fixture/key"]
                return "synthetic-public-key-canary"
            assert argv == ["/usr/bin/ssh-keygen", "-F", "fixture.invalid",
                            "-f", "/private-fixture/known_hosts"]
            return "synthetic-known-host-canary"
        if argv[0].endswith("/yc"):
            assert [c[0] for c in commands[:2]] == ["/usr/bin/ssh-keygen"] * 2
            assert argv[:3] == ["/runner/yandex-cloud/bin/yc", "--config",
                               "/private-fixture/yc.yaml"]
            if argv[3:6] == ["serverless", "container", "get"]:
                assert argv[6:] == ["--name", "linka-plays-metric-collector", "--format", "json"]
                return json.dumps({"id": "b" * 20, "name": "linka-plays-metric-collector",
                                   "folder_id": env["YC_FOLDER_ID"]})
            assert argv[3:] == ["serverless", "container", "revision", "list",
                                "--container-id", "b" * 20, "--format", "json"]
            return json.dumps([revision])
        assert argv[0] == "/usr/bin/ssh"
        assert "StrictHostKeyChecking=yes" in argv and "UpdateHostKeys=no" in argv
        assert "ForwardAgent=no" in argv and "IdentitiesOnly=yes" in argv
        assert "ConnectionAttempts=1" in argv and "IdentityAgent=none" in argv
        assert "ControlPath=/tmp/synthetic-socket/master" in argv
        if argv[-1] == "python3 -":
            assert "ControlMaster=no" in argv and "ProxyCommand=false" in argv
            supplied = ast.literal_eval(data.splitlines()[0].removeprefix("CONFIG = "))
            assert supplied == {"baseline": BASELINE, "deploy_path": env["VPS_DEPLOY_PATH"],
                                "expected_writer_url": env["WRITER_URL"], "caddy_hash": CADDY_HASH}
            return json.dumps(host)
        assert argv[-3:] in (["ControlPersist=no", "-MNf", "deploy@fixture.invalid"],
                             ["-O", "exit", "deploy@fixture.invalid"])
        if "-O" in argv:
            assert "ProxyCommand=false" in argv and "exit" in argv
        return ""

    # No real files, chmod, subprocesses or network in this orchestration test.
    with patch.object(Path, "home", return_value=Path("/runner")), \
            patch.object(Path, "read_bytes", return_value=b"synthetic"), \
            patch.object(Path, "read_text", return_value="# synthetic probe"), \
            patch.object(hashlib, "sha256", return_value=SimpleNamespace(hexdigest=lambda: CADDY_HASH)), \
            patch.object(tempfile, "TemporaryDirectory",
                         side_effect=lambda **kw: nullcontext("/tmp/synthetic-socket")), \
            patch.object(os, "chmod"), \
            patch.dict(globals(), private_file=lambda path, value: files.update({path.name: value})):
        progress = deepcopy(report)
        observed_host, observed_cloud = observe(env, Path("/private-fixture"), progress, fake_command)
        assert observed_host == host and observed_cloud == cloud and progress["phase"] == "cloud_after"
        assert len(commands) == 8 and sum("-MNf" in c for c in commands) == 1
        assert commands[-2][-3:] == ["-O", "exit", "deploy@fixture.invalid"]
        assert set(files) == {"key", "known_hosts", "yc.yaml"}
        assert files["key"] == env["VPS_SSH_KEY"] + "\n"
        assert files["known_hosts"] == env["VPS_KNOWN_HOSTS"] + "\n"
        assert all(progress["ssh_preflight"].values())
        assert len([c for c in commands if c[0] == "/usr/bin/ssh"]) == 3
        encoded = encode_report({**positive, "ssh_preflight": progress["ssh_preflight"]},
                                secret_material(env))
        assert "synthetic-public-key-canary" not in encoded and "synthetic-known-host-canary" not in encoded
        cases += 1
        profile = json.loads(files["yc.yaml"])
        assert profile == {"current": "inventory", "profiles": {"inventory": {
            "service-account-key": json.loads(env["YC_SA_KEY_JSON"]),
            "cloud-id": env["YC_CLOUD_ID"], "folder-id": env["YC_FOLDER_ID"]}}}
        assert type(profile["profiles"]["inventory"]["service-account-key"]) is dict
        assert all(c[1:3] == ["--config", "/private-fixture/yc.yaml"]
                   for c in commands if c[0].endswith("/yc"))
        before_commands = len(commands)
        try:
            observe({**env, "YC_SA_KEY_JSON": json.dumps("/synthetic/key.json")},
                    Path("/private-fixture"), {}, fake_command)
            assert False
        except Failure:
            pass
        assert len(commands) == before_commands
        cases += 1
        commands.clear()

        for failing_mode, kind, expected_flags in (
                ("-y", "ssh_key_invalid", {"key_parse_ok": False, "known_host_match": False,
                                          "connection_attempted": False}),
                ("-F", "known_host_missing", {"key_parse_ok": True, "known_host_match": False,
                                             "connection_attempted": False})):
            progress = deepcopy(report)

            def preflight_denied(argv, **kwargs):
                if argv[0] == "/usr/bin/ssh-keygen" and argv[1] == failing_mode:
                    commands.append(argv)
                    raise Failure("command", 1)
                return fake_command(argv, **kwargs)

            try:
                observe(env, Path("/private-fixture"), progress, preflight_denied)
                assert False
            except Failure as error:
                assert error.phase == kind
            assert progress["phase"] == "ssh_preflight"
            assert progress["ssh_preflight"] == expected_flags
            assert all(c[0] == "/usr/bin/ssh-keygen" for c in commands)
            assert len(commands) == (1 if failing_mode == "-y" else 2)
            commands.clear()
            cases += 1

        def denied(argv, **kwargs):
            if argv[-1] == "python3 -":
                commands.append(argv)
                raise Failure("ssh_transport_other", 13)
            return fake_command(argv, **kwargs)

        progress = deepcopy(report)
        try:
            observe(env, Path("/private-fixture"), progress, denied)
            assert False
        except Failure as error:
            assert error.code == 13
        assert commands[-1][-3:] == ["-O", "exit", "deploy@fixture.invalid"]
        assert len(commands) == 7 and all(progress["ssh_preflight"].values())
        assert progress["phase"] == "ssh_probe"
        assert sum("-MNf" in c for c in commands) == 1
        cases += 1
        commands.clear()

        def connect_denied(argv, **kwargs):
            if "-MNf" in argv:
                assert progress["phase"] == "ssh_connect"
                assert progress["ssh_preflight"]["connection_attempted"]
                commands.append(argv)
                raise Failure("ssh_auth_rejected", 255)
            return fake_command(argv, **kwargs)

        progress = deepcopy(report)
        try:
            observe(env, Path("/private-fixture"), progress, connect_denied)
            assert False
        except Failure as error:
            assert error.phase == "ssh_auth_rejected" and error.code == 255
        assert len(commands) == 5 and commands[-1][-2] == "-MNf"
        assert sum(c[0] == "/usr/bin/ssh" for c in commands) == 1
        assert all(progress["ssh_preflight"].values())
        cases += 1

    ci_env = {**env, "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "123",
              "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": "/runner-temp",
              "GITHUB_REPOSITORY": "linkasu/linka.metrics",
              "GITHUB_REF": "refs/heads/build/metrics-runtime-inventory-20261231",
              "GITHUB_OUTPUT": "/synthetic-output"}
    with patch.dict(os.environ, ci_env, clear=True), \
            patch.object(Path, "resolve", lambda self, strict=False: self), \
            patch.object(Path, "mkdir", side_effect=FileExistsError), \
            patch.dict(globals(), private_file=Mock()) as namespace:
        assert main() == 1
        namespace["private_file"].assert_not_called()
    cases += 1
    for kind in ("command",) + FAILURE_KINDS[1:] + ("secret-canary", "native"):
        saved = {}
        preflight_failure = kind in ("ssh_key_invalid", "known_host_missing")
        expected_phase = "ssh_preflight" if preflight_failure else "ssh_connect"
        expected_flags = {"key_parse_ok": kind != "ssh_key_invalid",
                          "known_host_match": not preflight_failure,
                          "connection_attempted": not preflight_failure}

        def failed_observe(env, temporary, progress):
            progress["phase"] = expected_phase
            progress["ssh_preflight"].update(expected_flags)
            if kind == "native":
                raise ValueError("secret-canary")
            raise Failure(kind, 7)

        with patch.dict(os.environ, ci_env, clear=True), \
                patch.object(Path, "resolve", lambda self, strict=False: self), \
                patch.object(Path, "mkdir"), patch.object(os, "chmod"), \
                patch.object(tempfile, "TemporaryDirectory", return_value=nullcontext("/private-fixture")), \
                patch("builtins.open", mock_open()) as output, \
                patch.dict(globals(), observe=failed_observe,
                           private_file=lambda path, text: saved.update({str(path): text})):
            expected_code = 1 if kind == "native" else 7
            assert main() == expected_code
            text = saved["/runner-temp/metrics-runtime-inventory-123-1/result.json"]
            failed = json.loads(text)
            assert failed["status"] == "failure" and failed["host"] is None
            assert failed["exit_code"] == expected_code and failed["phase"] == expected_phase
            assert failed["failure_kind"] == (kind if kind in FAILURE_KINDS[1:] else "unexpected")
            assert failed["ssh_preflight"] == expected_flags and "secret-canary" not in text
            assert len(saved) == 1
            output().write.assert_called_once_with("created=true\n")
        cases += 1
    saved = {}
    with patch.dict(os.environ, {**ci_env, "GITHUB_RUN_ATTEMPT": "2"}, clear=True), \
            patch.object(Path, "resolve", lambda self, strict=False: self), \
            patch.object(Path, "mkdir"), patch("builtins.open", mock_open()), \
            patch.dict(globals(), observe=Mock(),
                       private_file=lambda path, text: saved.update({str(path): text})) as namespace:
        assert main() == 1
        namespace["observe"].assert_not_called()
        failed = json.loads(saved["/runner-temp/metrics-runtime-inventory-123-2/result.json"])
        assert failed["phase"] == "initialize"
        assert not any(failed["ssh_preflight"].values())
    cases += 1
    print(f"controller self-test: {cases} scenario groups passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        try:
            sys.exit(main())
        except Exception:
            sys.exit(1)
