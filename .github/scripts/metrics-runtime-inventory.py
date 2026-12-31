#!/usr/bin/env python3
"""CI-only controller. One sanitized artifact; no raw command output or retries."""
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile
import time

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
                 "network_failure", "ssh_transport_other", "known_host_missing", "unexpected",
                 "remote_probe_failed")
REPORT_SCHEMA = {
    "schema_version": lambda x: type(x) is int and x == 3,
    "source_sha": lambda x: type(x) is str and re.fullmatch(r"[a-f0-9]{40}", x) is not None,
    "baseline_sha": lambda x: x == BASELINE,
    "run_id": lambda x: type(x) is str and re.fullmatch(r"[0-9]{1,20}", x) is not None,
    "run_attempt": lambda x: type(x) is str and re.fullmatch(r"[0-9]{1,5}", x) is not None,
    "status": lambda x: x in ("observed", "partial", "failure"),
    "phase": lambda x: x in ("initialize", "cloud_before", "ssh_preflight", "ssh_connect",
                           "ssh_probe", "ssh_close", "cloud_after", "complete"),
    "exit_code": lambda x: type(x) is int and -255 <= x <= 255,
    "failure_kind": lambda x: type(x) is str and x in FAILURE_KINDS,
    "remote_failure": lambda x: x is None or bool(PROBE["remote_details"](x)),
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


def remaining_budget(env):
    value = env.get("DIAGNOSTIC_PUSHED_AT")
    require(type(value) is str and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|\+00:00)", value) is not None)
    pushed = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    elapsed = time.time() - pushed
    require(0 <= elapsed < 20 * 60)
    return 20 * 60 - elapsed


def ssh_preflight(env, temporary, progress, command):
    progress["phase"] = "ssh_preflight"
    for name in ("VPS_HOST", "VPS_USER", "VPS_SSH_KEY", "VPS_KNOWN_HOSTS"):
        require(env.get(name))
    target = ssh_target(env["VPS_HOST"], env["VPS_USER"])
    private_file(temporary / "key", env["VPS_SSH_KEY"] + "\n")
    private_file(temporary / "known_hosts", env["VPS_KNOWN_HOSTS"] + "\n")
    preflight = progress["ssh_preflight"]
    try:
        command(["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", str(temporary / "key")])
    except Failure as error:
        if error.phase == "evidence":
            raise
        raise Failure("ssh_key_invalid", error.code) from None
    preflight["key_parse_ok"] = True
    try:
        command(["/usr/bin/ssh-keygen", "-F", env["VPS_HOST"],
                 "-f", str(temporary / "known_hosts")])
    except Failure as error:
        if error.phase == "evidence":
            raise
        raise Failure("known_host_missing", error.code) from None
    preflight["known_host_match"] = True
    return target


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
    require(env.get("GITHUB_RUN_ATTEMPT") == "1")
    remaining_budget(env)
    for name in SECRETS:
        require(env.get(name))
    require(hashlib.sha256(Path("Caddyfile").read_bytes()).hexdigest() == CADDY_HASH)
    key = json.loads(env["YC_SA_KEY_JSON"])
    require(type(key) is dict)
    # A private config file isolates YC from any preexisting profile and credentials.
    profile = json.dumps({"current": "inventory", "profiles": {"inventory": {
        "service-account-key": key, "cloud-id": env["YC_CLOUD_ID"],
        "folder-id": env["YC_FOLDER_ID"]}}})
    private_file(temporary / "yc.yaml", profile)
    yc = [str(Path.home() / "yandex-cloud/bin/yc"), "--config", str(temporary / "yc.yaml")]
    child_env = {"PATH": os.defpath, "HOME": str(temporary), "LANG": "C.UTF-8"}
    preflight = progress["ssh_preflight"]

    def command(argv, timeout=20, **kwargs):
        timeout = min(timeout, remaining_budget(env))
        if argv[0] == "/usr/bin/ssh":
            preflight["connection_attempted"] = True
        return run(argv, env=child_env, timeout=timeout, **kwargs)

    target = ssh_preflight(env, temporary, progress, command)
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
        config = {"baseline": BASELINE, "deploy_path": env["VPS_DEPLOY_PATH"],
                  "expected_writer_url": env["WRITER_URL"],
                  "caddy_hash": CADDY_HASH}
        program = "CONFIG = " + repr(config) + "\n" + PROBE_PATH.read_text()
        progress["phase"] = "ssh_probe"
        host = json.loads(command(ssh + ["-o", "ControlMaster=yes", "-o", "ControlPersist=no",
                                        target, "python3 -"], data=program, timeout=180))
        PROBE["validate_host"](host)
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


def main(local_only=False):
    env = os.environ
    report = {
        "schema_version": 3, "source_sha": env.get("GITHUB_SHA", ""),
        "baseline_sha": BASELINE, "run_id": env.get("GITHUB_RUN_ID", ""),
        "run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""), "status": "failure",
        "phase": "initialize", "exit_code": 1, "scopes": SCOPES, "host": None, "cloud": None,
        "failure_kind": "none",
        "remote_failure": None,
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
        remaining_budget(env)
        report["phase"] = "cloud_before"
        with tempfile.TemporaryDirectory(prefix="metrics-private-", dir=root) as directory:
            os.chmod(directory, 0o700)
            if local_only:
                child_env = {"PATH": os.defpath, "HOME": directory, "LANG": "C.UTF-8"}

                def command(argv, timeout=20):
                    return bounded_run(argv, env=child_env,
                                       timeout=min(timeout, remaining_budget(env)))

                ssh_preflight(env, Path(directory), report, command)
            else:
                host, cloud = observe(env, Path(directory), report)
        if local_only:
            destination.rmdir()
            return 0
        report.update(host=host, cloud=cloud, phase="complete",
                      status="observed" if complete(host, cloud) else "partial",
                      exit_code=0 if complete(host, cloud) else 1)
    except Failure as error:
        report.update(status="failure", exit_code=max(-255, min(255, error.code)),
                      host=None, cloud=None,
                      failure_kind=error.phase if error.phase in FAILURE_KINDS[1:] else "unexpected")
        if error.phase == "remote_probe_failed" and error.remote_failure is not None:
            report["remote_failure"] = PROBE["remote_details"](error.remote_failure)
    except Exception:
        report.update(status="failure", exit_code=1, host=None, cloud=None, failure_kind="unexpected")
    if destination is None:
        return 1
    try:
        try:
            text = encode_report(report, secret_material(env))
        except Exception:
            report.update(status="failure", exit_code=1, host=None, cloud=None,
                          failure_kind="unexpected", remote_failure=None)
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
    workflow = (Path(__file__).parents[1] / "workflows/metrics-runtime-inventory.yml").read_text()
    assert "--local-preflight" in workflow
    assert workflow.index("id: preflight") < workflow.index("name: Install official YC CLI")
    steps = workflow.split("      - ")
    local_step = next(step for step in steps if "id: preflight\n" in step)
    installer = next(step for step in steps if step.startswith("name: Install official YC CLI"))
    collection = next(step for step in steps if "id: inventory\n" in step)
    assert workflow.index("ref: ${{ github.sha }}") < workflow.index("id: preflight")
    local_secrets = {"VPS_HOST", "VPS_USER", "VPS_SSH_KEY", "VPS_KNOWN_HOSTS"}
    assert set(re.findall(r"secrets\.([A-Z_]+)", local_step)) == local_secrets
    assert len(re.findall(r"secrets\.", local_step)) == 4
    assert set(re.findall(r"^          ([A-Z_]+):", local_step, re.MULTILINE)) == (
        local_secrets | {"DIAGNOSTIC_PUSHED_AT"})
    assert "env:" not in workflow.split("    steps:\n", 1)[0]
    assert "env:" not in installer and "secrets." not in installer
    assert "        if:" not in installer + collection
    assert "continue-on-error" not in local_step + installer + collection
    assert "steps.preflight.outputs.created == 'true' || steps.inventory.outputs.created == 'true'" in workflow
    cases += 1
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
    report = {"schema_version": 3, "source_sha": "a" * 40, "baseline_sha": BASELINE,
              "run_id": "123", "run_attempt": "1", "status": "failure",
              "phase": "initialize", "exit_code": 1, "scopes": SCOPES,
              "host": None, "cloud": None, "failure_kind": "none", "remote_failure": None,
              "ssh_preflight": {"key_parse_ok": False, "known_host_match": False,
                                "connection_attempted": False}}
    assert json.loads(encode_report(report, ["canary-secret"])) == report
    details = {"phase": "clickhouse_metadata", "kind": "command", "exit_code": 13}
    for bad_details in ({**details, "extra": "secret-canary"},
                        {**details, "kind": "secret-canary"},
                        {**details, "exit_code": True}):
        try:
            encode_report({**report, "remote_failure": bad_details}, [])
            assert False
        except Failure:
            pass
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
    pushed_at = "2026-12-31T12:00:00Z"
    pushed_time = datetime.fromisoformat(pushed_at.replace("Z", "+00:00")).timestamp()
    env.update(VPS_HOST="fixture.invalid", VPS_USER="deploy",
               VPS_DEPLOY_PATH="/fixture", WRITER_URL="https://canary.invalid",
               YC_SA_KEY_JSON=json.dumps({"private_key": "synthetic-private-key"}),
               GITHUB_RUN_ATTEMPT="1", DIAGNOSTIC_PUSHED_AT=pushed_at)
    commands, files = [], {}

    def fake_command(argv, data=None, **kwargs):
        commands.append(argv)
        assert 0 < kwargs["timeout"] <= (180 if argv[0] == "/usr/bin/ssh" else 20)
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
        assert "-MNf" not in argv and "-O" not in argv and argv[-1] == "python3 -"
        assert "ControlMaster=yes" in argv and "ControlPersist=no" in argv
        assert "ProxyCommand=false" not in argv
        assert "StrictHostKeyChecking=yes" in argv and "UpdateHostKeys=no" in argv
        assert "ForwardAgent=no" in argv and "IdentitiesOnly=yes" in argv
        assert "ConnectionAttempts=1" in argv and "IdentityAgent=none" in argv
        assert "ControlPath=/tmp/synthetic-socket/master" in argv
        supplied = ast.literal_eval(data.splitlines()[0].removeprefix("CONFIG = "))
        assert supplied == {"baseline": BASELINE, "deploy_path": env["VPS_DEPLOY_PATH"],
                            "expected_writer_url": env["WRITER_URL"], "caddy_hash": CADDY_HASH}
        return json.dumps(host)

    # No real files, chmod, subprocesses or network in this orchestration test.
    with patch.object(Path, "home", return_value=Path("/runner")), \
            patch.object(time, "time", return_value=pushed_time + 60), \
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
        assert len(commands) == 6 and sum("ControlMaster=yes" in c for c in commands) == 1
        assert commands[-2][-2:] == ["deploy@fixture.invalid", "python3 -"]
        assert set(files) == {"key", "known_hosts", "yc.yaml"}
        assert files["key"] == env["VPS_SSH_KEY"] + "\n"
        assert files["known_hosts"] == env["VPS_KNOWN_HOSTS"] + "\n"
        assert all(progress["ssh_preflight"].values())
        assert len([c for c in commands if c[0] == "/usr/bin/ssh"]) == 1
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
        assert commands[-1][-2:] == ["deploy@fixture.invalid", "python3 -"]
        assert len(commands) == 5 and all(progress["ssh_preflight"].values())
        assert progress["phase"] == "ssh_probe"
        assert sum("ControlMaster=yes" in c for c in commands) == 1
        cases += 1
        commands.clear()

        def remote_denied(argv, **kwargs):
            if argv[0] == "/usr/bin/ssh":
                commands.append(argv)
                raise Failure("remote_probe_failed", 1, details)
            return fake_command(argv, **kwargs)

        progress = deepcopy(report)
        try:
            observe(env, Path("/private-fixture"), progress, remote_denied)
            assert False
        except Failure as error:
            assert error.phase == "remote_probe_failed" and error.code == 1
            assert error.remote_failure == details
        assert len(commands) == 5 and sum(c[0] == "/usr/bin/ssh" for c in commands) == 1
        assert progress["phase"] == "ssh_probe" and all(progress["ssh_preflight"].values())
        cases += 1
        commands.clear()

        def connect_denied(argv, **kwargs):
            if argv[0] == "/usr/bin/ssh":
                assert progress["phase"] == "ssh_probe"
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
        assert len(commands) == 5 and commands[-1][-1] == "python3 -"
        assert sum(c[0] == "/usr/bin/ssh" for c in commands) == 1
        assert all(progress["ssh_preflight"].values())
        cases += 1
        commands.clear()
        received_timeouts = []

        def clamped(argv, **kwargs):
            received_timeouts.append(kwargs["timeout"])
            return fake_command(argv, **kwargs)

        with patch.object(time, "time", return_value=pushed_time + 1199):
            observe(env, Path("/private-fixture"), deepcopy(report), clamped)
        assert len(received_timeouts) == 6 and all(0 < value <= 1 for value in received_timeouts)
        cases += 1
        commands.clear()
        clock = [pushed_time + 60]

        def expires_after_yc(argv, **kwargs):
            output = fake_command(argv, **kwargs)
            if argv[0].endswith("/yc") and "revision" in argv:
                clock[0] = pushed_time + 1200
            return output

        progress = deepcopy(report)
        with patch.object(time, "time", side_effect=lambda: clock[0]):
            try:
                observe(env, Path("/private-fixture"), progress, expires_after_yc)
                assert False
            except Failure:
                pass
        assert len(commands) == 4 and all(c[0] != "/usr/bin/ssh" for c in commands)
        assert not progress["ssh_preflight"]["connection_attempted"]
        cases += 1

    ci_env = {**env, "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "123",
              "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": "/runner-temp",
              "GITHUB_REPOSITORY": "linkasu/linka.metrics",
              "GITHUB_REF": "refs/heads/build/metrics-runtime-inventory-20261231",
              "GITHUB_OUTPUT": "/synthetic-output"}
    local_calls, private_paths = [], []
    failed_mode = None

    def local_keygen(argv, **kwargs):
        assert argv[0] == "/usr/bin/ssh-keygen"
        assert argv[1] in ("-y", "-F") and 0 < kwargs["timeout"] <= 20
        path = Path(argv[-1])
        assert path.parent.parent == owned_root
        assert path.stat().st_mode & 0o7777 == 0o600
        assert path.parent.stat().st_mode & 0o7777 == 0o700
        assert set(p.name for p in path.parent.iterdir()) == {"key", "known_hosts"}
        assert set(kwargs["env"]) == {"PATH", "HOME", "LANG"}
        assert kwargs["env"]["HOME"] == str(path.parent)
        if argv[1] == "-y":
            assert argv[1:-1] == ["-y", "-P", "", "-f"]
            assert path.read_text() == local_env["VPS_SSH_KEY"] + "\n"
        else:
            assert argv[1:-1] == ["-F", local_env["VPS_HOST"], "-f"]
            assert path.read_text() == local_env["VPS_KNOWN_HOSTS"] + "\n"
        local_calls.append(argv)
        private_paths.append(path.parent)
        if argv[1] == failed_mode:
            raise Failure("command", 1)
        return "synthetic-public-key-canary synthetic-known-host-canary"

    # Real owned directories/files, but every executable is stubbed.
    with tempfile.TemporaryDirectory(prefix="metrics-local-preflight-self-test-") as directory:
        owned_root = Path(directory)
        local_env = {key: value for key, value in ci_env.items()
                     if key not in SECRETS or key in local_secrets}
        local_env.update(RUNNER_TEMP=directory, GITHUB_OUTPUT=str(owned_root / "outputs"))
        with patch.dict(os.environ, local_env, clear=True), \
                patch.object(time, "time", return_value=pushed_time + 60), \
                patch.dict(globals(), bounded_run=local_keygen, observe=Mock()) as namespace:
            assert main(local_only=True) == 0
            namespace["observe"].assert_not_called()
        assert len(local_calls) == 2 and list(owned_root.iterdir()) == []
        assert all(not path.exists() for path in private_paths)
        full_env = {**ci_env, "RUNNER_TEMP": directory, "GITHUB_OUTPUT": local_env["GITHUB_OUTPUT"]}
        with patch.dict(os.environ, full_env, clear=True), \
                patch.object(time, "time", return_value=pushed_time + 60), \
                patch.dict(globals(), observe=Mock(return_value=(host, cloud))):
            assert main() == 0
        result = owned_root / "metrics-runtime-inventory-123-1/result.json"
        assert result.stat().st_mode & 0o7777 == 0o600
        assert json.loads(result.read_text())["status"] == "observed"
        assert (owned_root / "outputs").read_text() == "created=true\n"
    cases += 1
    for failed_mode, overrides, kind in (
            ("-y", {}, "ssh_key_invalid"),
            ("-F", {}, "known_host_missing"),
            (None, {"DIAGNOSTIC_PUSHED_AT": ""}, "unexpected"),
            (None, {"DIAGNOSTIC_PUSHED_AT": "secret-canary"}, "unexpected"),
            (None, {"DIAGNOSTIC_PUSHED_AT": "2027-01-01T00:00:00Z"}, "unexpected"),
            (None, {"DIAGNOSTIC_PUSHED_AT": "2026-12-31T11:40:00Z"}, "unexpected"),
            (None, {"GITHUB_REF": "refs/heads/not-authorized"}, "unexpected"),
            (None, {"GITHUB_RUN_ATTEMPT": "2"}, "unexpected")):
        local_calls.clear()
        private_paths.clear()
        with tempfile.TemporaryDirectory(prefix="metrics-local-preflight-self-test-") as directory:
            owned_root = Path(directory)
            local_env = {key: value for key, value in ci_env.items()
                         if key not in SECRETS or key in local_secrets}
            local_env.update(RUNNER_TEMP=directory, GITHUB_OUTPUT=str(owned_root / "outputs"))
            local_env.update(overrides)
            with patch.dict(os.environ, local_env, clear=True), \
                    patch.object(time, "time", return_value=pushed_time + 60), \
                    patch.dict(globals(), bounded_run=local_keygen, observe=Mock()) as namespace:
                assert main(local_only=True) == 1
                namespace["observe"].assert_not_called()
            attempt = local_env["GITHUB_RUN_ATTEMPT"]
            text = (owned_root / f"metrics-runtime-inventory-123-{attempt}/result.json").read_text()
            failed = json.loads(text)
            assert encode_report(failed, secret_material(local_env)) == text.rstrip("\n")
            assert failed["status"] == "failure" and failed["failure_kind"] == kind
            assert failed["host"] is None and failed["cloud"] is None and failed["remote_failure"] is None
            assert failed["phase"] == ("ssh_preflight" if failed_mode else "initialize")
            assert failed["ssh_preflight"] == {
                "key_parse_ok": failed_mode == "-F", "known_host_match": False,
                "connection_attempted": False}
            assert len(local_calls) == (1 if failed_mode == "-y" else 2 if failed_mode == "-F" else 0)
            assert all(not path.exists() for path in private_paths)
            assert (owned_root / "outputs").read_text() == "created=true\n"
            assert "synthetic-public-key-canary" not in text and "synthetic-known-host-canary" not in text
        cases += 1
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
        expected_phase = "ssh_preflight" if preflight_failure else "ssh_probe"
        expected_flags = {"key_parse_ok": kind != "ssh_key_invalid",
                          "known_host_match": not preflight_failure,
                          "connection_attempted": not preflight_failure}

        def failed_observe(env, temporary, progress):
            progress["phase"] = expected_phase
            progress["ssh_preflight"].update(expected_flags)
            if kind == "native":
                raise ValueError("secret-canary")
            if kind == "remote_probe_failed":
                raise Failure(kind, 1, details)
            raise Failure(kind, 7)

        with patch.dict(os.environ, ci_env, clear=True), \
                patch.object(time, "time", return_value=pushed_time + 60), \
                patch.object(Path, "resolve", lambda self, strict=False: self), \
                patch.object(Path, "mkdir"), patch.object(os, "chmod"), \
                patch.object(tempfile, "TemporaryDirectory", return_value=nullcontext("/private-fixture")), \
                patch("builtins.open", mock_open()) as output, \
                patch.dict(globals(), observe=failed_observe,
                           private_file=lambda path, text: saved.update({str(path): text})):
            expected_code = 1 if kind in ("native", "remote_probe_failed") else 7
            assert main() == expected_code
            text = saved["/runner-temp/metrics-runtime-inventory-123-1/result.json"]
            failed = json.loads(text)
            assert failed["status"] == "failure" and failed["host"] is None
            assert failed["exit_code"] == expected_code and failed["phase"] == expected_phase
            assert failed["failure_kind"] == (kind if kind in FAILURE_KINDS[1:] else "unexpected")
            assert failed["remote_failure"] == (details if kind == "remote_probe_failed" else None)
            assert failed["ssh_preflight"] == expected_flags and "secret-canary" not in text
            assert len(saved) == 1
            output().write.assert_called_once_with("created=true\n")
        cases += 1
    for blocked in (
            {**ci_env, "GITHUB_RUN_ATTEMPT": "2"},
            {key: value for key, value in ci_env.items() if key != "DIAGNOSTIC_PUSHED_AT"},
            {**ci_env, "DIAGNOSTIC_PUSHED_AT": "secret-canary"},
            {**ci_env, "DIAGNOSTIC_PUSHED_AT": "2027-01-01T00:00:00Z"},
            {**ci_env, "DIAGNOSTIC_PUSHED_AT": "2026-12-31T11:40:00Z"},
            {**ci_env, "DIAGNOSTIC_PUSHED_AT": "2026-13-31T00:00:00Z"},
            {**ci_env, "DIAGNOSTIC_PUSHED_AT": "2026-12-31T12:00:00+01:00"}):
        saved = {}
        with patch.dict(os.environ, blocked, clear=True), \
                patch.object(time, "time", return_value=pushed_time + 60), \
                patch.object(Path, "resolve", lambda self, strict=False: self), \
                patch.object(Path, "mkdir"), patch("builtins.open", mock_open()), \
                patch.dict(globals(), observe=Mock(),
                           private_file=lambda path, text: saved.update({str(path): text})) as namespace:
            assert main() == 1
            namespace["observe"].assert_not_called()
            failed = json.loads(next(iter(saved.values())))
            assert failed["phase"] == "initialize" and failed["remote_failure"] is None
            assert not any(failed["ssh_preflight"].values())
            assert "secret-canary" not in next(iter(saved.values()))
        cases += 1
    print(f"controller self-test: {cases} scenario groups passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        try:
            require(sys.argv[1:] in ([], ["--local-preflight"]))
            sys.exit(main(local_only=bool(sys.argv[1:])))
        except Exception:
            sys.exit(1)
