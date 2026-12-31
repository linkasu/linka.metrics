#!/usr/bin/env python3
"""Read-only, bounded runtime metadata probe. Never print subprocess diagnostics."""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
from decimal import Decimal
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

LIMIT = 512 * 1024
BASELINE = "f0b6415700357cdc507973727bd4e0b3286adafe"
RETENTION = tuple("RETENTION_V2_" + x for x in (
    "COMMON", "TECHNICAL", "PLAYS", "PRODUCT", "OUTCOME", "INGEST_BATCHES",
    "REGISTRY", "PRIVACY", "DELETION_PROGRESS"))
ROLES = ("clickhouse", "writer", "analytics-worker", "migrate",
         "privacy-worker", "caddy", "disk-alert")
PREFIX = "ghcr.io/linkasu/linka.plays-metric-"
QUERIES = (
    "SELECT name, engine, sorting_key, partition_key, "
    "match(create_table_query, '(?i)(^|[[:space:]])TTL[[:space:]]') AS has_ttl "
    "FROM system.tables WHERE database = 'linka_metric' "
    "ORDER BY name LIMIT 256 FORMAT JSONEachRow",
    "SELECT table, name, type FROM system.columns WHERE database = 'linka_metric' "
    "ORDER BY table, position LIMIT 2048 FORMAT JSONEachRow",
    "SELECT count() AS entries, uniqExact(cluster) AS clusters "
    "FROM system.clusters FORMAT JSONEachRow",
)
REMOTE_PHASES = ("initialize", "docker_metadata", "caddy_metadata", "runtime_binding",
                 "clickhouse_metadata", "projection")
REMOTE_KINDS = ("command", "timeout", "output_limit", "encoding", "evidence", "unexpected")


class Failure(Exception):
    def __init__(self, phase, code=1, remote_failure=None):
        self.phase, self.code = phase, code
        self.remote_failure = None if remote_failure is None else remote_details(remote_failure)


def remote_details(value):
    require(type(value) is dict and value.keys() == {"phase", "kind", "exit_code"})
    require(type(value["phase"]) is str and value["phase"] in REMOTE_PHASES)
    require(type(value["kind"]) is str and value["kind"] in REMOTE_KINDS)
    require(type(value["exit_code"]) is int and -255 <= value["exit_code"] <= 255)
    return {key: value[key] for key in ("phase", "kind", "exit_code")}


def remote_envelope(text):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result)
            result[key] = value
        return result

    require(len(text) <= LIMIT)
    value = json.loads(text.decode("utf-8"), object_pairs_hook=unique_object)
    require(type(value) is dict and value.keys() == {"probe_failure", "phase", "kind", "exit_code"}
            and value["probe_failure"] is True)
    return remote_details({key: value[key] for key in ("phase", "kind", "exit_code")})


def bounded_run(argv, data=None, timeout=20, env=None):
    """Bound both pipes in memory; no raw output is ever attached to an exception."""
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env)
    except OSError:
        raise Failure("command", 127) from None
    buffers = {process.stdout: bytearray(), process.stderr: bytearray()}
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            for pipe in buffers:
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ)
            if data:
                os.set_blocking(process.stdin.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE)
            else:
                process.stdin.close()
            pending = memoryview((data or "").encode())
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Failure("timeout", 124)
                for key, _ in selector.select(min(remaining, 1)):
                    pipe = key.fileobj
                    if pipe is process.stdin:
                        try:
                            written = os.write(pipe.fileno(), pending[:8192])
                            pending = pending[written:]
                        except BrokenPipeError:
                            pending = pending[:0]
                        if not pending:
                            selector.unregister(pipe)
                            pipe.close()
                    else:
                        chunk = os.read(pipe.fileno(), 8192)
                        if not chunk:
                            selector.unregister(pipe)
                        else:
                            buffers[pipe].extend(chunk)
                            if sum(map(len, buffers.values())) > LIMIT:
                                raise Failure("output_limit", 1)
            try:
                code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise Failure("timeout", 124) from None
            if code:
                phase = "command"
                if Path(argv[0]).name == "ssh":
                    if code == 1:
                        try:
                            details = remote_envelope(bytes(buffers[process.stdout]))
                        except (Failure, ValueError, UnicodeError, TypeError, RecursionError):
                            pass
                        else:
                            raise Failure("remote_probe_failed", 1, details)
                    phase = "ssh_transport_other"
                    message = bytes(buffers[process.stderr]).lower()
                    for kind, patterns in (
                            ("ssh_host_key_mismatch", (b"remote host identification has changed",
                                                      b"host key verification failed")),
                            ("ssh_key_invalid", (b"invalid format", b"error in libcrypto",
                                                 b"unprotected private key file", b"bad permissions")),
                            ("ssh_auth_rejected", (b"permission denied (publickey",
                                                   b"no supported authentication methods available")),
                            ("network_failure", (b"connection refused", b"connection timed out",
                                                 b"operation timed out", b"no route to host",
                                                 b"network is unreachable", b"could not resolve hostname",
                                                 b"connection reset by peer"))):
                        if any(pattern in message for pattern in patterns):
                            phase = kind
                            break
                raise Failure(phase, code)
            try:
                return buffers[process.stdout].decode("utf-8")
            except UnicodeError:
                raise Failure("encoding") from None
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout, process.stderr):
            if not pipe.closed:
                pipe.close()


def require(condition):
    if not condition:
        raise Failure("evidence")


def duration(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:ns|us|µs|μs|ms|s|m|h)"
            r"(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:ns|us|µs|μs|ms|s|m|h))*", value):
        return None
    units = {"ns": Decimal("1e-9"), "us": Decimal("1e-6"), "µs": Decimal("1e-6"),
             "μs": Decimal("1e-6"), "ms": Decimal(".001"), "s": Decimal(1),
             "m": Decimal(60), "h": Decimal(3600)}
    nanos = sum(int(Decimal(n) * units[u] * 10**9) for n, u in re.findall(
        r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)", value))
    return nanos / 10**9 if 0 < nanos <= 2**63 - 1 else None


def rows(text):
    require(len(text.encode()) <= LIMIT)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def metadata_template():
    fields = {
        "id": ".Id", "image": ".Config.Image", "image_id": ".Image",
        "state": ".State.Status",
        "memory": ".HostConfig.Memory", "nano_cpus": ".HostConfig.NanoCpus",
        "networks": ".NetworkSettings.Networks", "ports": ".NetworkSettings.Ports",
        "mounts": ".Mounts",
        "started_at": ".State.StartedAt", "restart_count": ".RestartCount",
    }
    # Labels, paths, networks and addresses stay in memory, never in the report.
    labels = ",".join(json.dumps(key) + ':{{json (index .Config.Labels '
                      + json.dumps(key) + ")}}" for key in (
                          "com.docker.compose.project", "com.docker.compose.project.working_dir",
                          "com.docker.compose.service", "com.docker.compose.config-hash"))
    return ("{" + ",".join('"' + k + '":{{json ' + v + "}}" for k, v in fields.items())
            + ',"labels":{' + labels + "}}")


def snapshot(run, deployment):
    listed = rows(run(["docker", "ps", "-a", "--no-trunc", "--format", "{{json .}}"]))
    require(len(listed) <= 128)
    projects = set()
    parsed = []
    for row in listed:
        labels = dict(entry.split("=", 1) for entry in row.get("Labels", "").split(",")
                      if "=" in entry)
        directory = labels.get("com.docker.compose.project.working_dir")
        try:
            matches = directory and str(Path(directory).resolve(strict=True)) == deployment
        except OSError:
            matches = False
        if matches:
            project = labels.get("com.docker.compose.project")
            safe_text(project, r"[a-z0-9][a-z0-9_-]*", 128)
            projects.add(project)
        parsed.append((row, labels))
    ids = [row["ID"] for row, labels in parsed if row["Image"].startswith(PREFIX)
           or labels.get("com.docker.compose.project") in projects]
    require(all(re.fullmatch(r"[a-f0-9]{64}", x) for x in ids))
    if not ids:
        return []
    result = json.loads(run(["docker", "inspect", "--format",
                            "[" + metadata_template() + "]"] + ids).replace("]\n[", ","))
    require(len(result) == len(ids) and {x["id"] for x in result} == set(ids))
    return sorted(result, key=lambda x: x["id"])


def runtime_env(run, container, names):
    predicates = " ".join('(eq $k "' + name + '")' for name in names)
    template = ('{{range .Config.Env}}{{$k := index (split . "=") 0}}'
                '{{if or ' + predicates + '}}{{json .}}{{"\\n"}}{{end}}{{end}}')
    entries = rows(run(["docker", "inspect", "--format", template, container["id"]]))
    result = {}
    for entry in entries:
        key, value = entry.split("=", 1)
        require(key in names and key not in result)
        result[key] = value
    return result


def target(containers, deployment):
    matches = []
    for container in containers:
        labels = container.get("labels") or {}
        directory = labels.get("com.docker.compose.project.working_dir")
        try:
            matches_path = directory and str(Path(directory).resolve(strict=True)) == deployment
        except OSError:
            matches_path = False
        if matches_path:
            matches.append(container)
    projects = {x["labels"].get("com.docker.compose.project") for x in matches}
    require(len(projects) == 1 and None not in projects and "" not in projects)
    project = next(iter(projects))
    selected = [x for x in containers
                if (x["labels"] or {}).get("com.docker.compose.project") == project]
    require({x["id"] for x in matches} == {x["id"] for x in selected})
    for role in ("clickhouse", "writer", "caddy"):
        require(sum(x["labels"].get("com.docker.compose.service") == role
                    for x in selected) == 1)
    require(all(x["labels"].get("com.docker.compose.service") in ROLES for x in selected))
    return selected


def binding(writer, clickhouse, environment):
    require(environment.get("CLICKHOUSE_DATABASE") == "linka_metric")
    if environment.get("CLICKHOUSE_ADDRS") != "clickhouse:9000":
        return False
    common = set(writer["networks"]) & set(clickhouse["networks"])
    return any("clickhouse" in (clickhouse["networks"][n].get("Aliases") or [])
               for n in common)


def safe_text(value, pattern, maximum):
    require(type(value) is str and len(value) <= maximum
            and re.fullmatch(pattern, value) is not None)


def validate(value, schema):
    """Closed recursive schema, shared with the controller; no extra fields."""
    if isinstance(schema, dict):
        require(type(value) is dict and value.keys() == schema.keys())
        for key in schema:
            validate(value[key], schema[key])
    elif isinstance(schema, list):
        require(type(value) is list and len(value) <= schema[1])
        for entry in value:
            validate(entry, schema[0])
    else:
        require(schema(value))


BOOL = lambda x: type(x) is bool
NUMBER = lambda x: type(x) in (int, float) and 0 <= x <= 2**64
IDENT = lambda x: type(x) is str and re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}", x) is not None
TOKEN = lambda x: type(x) is str and len(x) <= 256 and re.fullmatch(
    r"(?:[a-zA-Z0-9_(), .]|'UTC'){1,256}", x) is not None
TYPE = lambda x: type(x) is str and len(x) <= 256 and x.isascii() and ";" not in x and re.fullmatch(
    r"[a-zA-Z_][a-zA-Z0-9_]*(?:\((?:[a-zA-Z0-9_(), .+=-]|"
    r"'(?:[^'\\\x00-\x1f\x7f]|\\[ -~])*')*\))?", x) is not None
IMAGE = lambda x: type(x) is str and len(x) <= 256 and re.fullmatch(
    r"(?:ghcr.io/linkasu/linka\.plays-metric-[a-z-]+|clickhouse/clickhouse-server|caddy)"
    r"(?::[a-zA-Z0-9_.-]+|@sha256:[a-f0-9]{64})?", x) is not None
HEX = lambda x: type(x) is str and re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", x) is not None
HOST_SCHEMA = {
    "containers": [{
        "role": lambda x: x in ROLES, "id": HEX, "image": IMAGE, "image_id": HEX,
        "running": BOOL, "published_ports": BOOL, "memory_bytes": NUMBER,
        "nano_cpus": NUMBER,
        "retention_seconds": {name: lambda x: x is None or NUMBER(x) for name in RETENTION},
    }, 32],
    "host_matching_image_count": NUMBER, "host_writer_image_count": NUMBER,
    "disk_total_bytes": NUMBER, "disk_free_bytes": NUMBER,
    "writer_clickhouse_binding": BOOL, "writer_url_domain_matches": BOOL,
    "caddyfile_matches_source": BOOL, "caddyfile_mount_matches": BOOL,
    "caddy_writer_network_binding": BOOL, "unchanged": BOOL,
    "tables": [{"name": IDENT, "engine": IDENT, "sorting_key": lambda x: x == "" or TOKEN(x),
                "partition_key": lambda x: x == "" or TOKEN(x), "has_ttl": BOOL}, 256],
    "columns": [{"table": IDENT, "name": IDENT, "type": TYPE}, 2048],
    "cluster_entries": NUMBER, "cluster_count": NUMBER,
}


def validate_host(value):
    validate(value, HOST_SCHEMA)
    roles = [x["role"] for x in value["containers"]]
    ids = [x["id"] for x in value["containers"]]
    require(len(roles) == len(set(roles)) and len(ids) == len(set(ids))
            and {"clickhouse", "writer", "caddy"} <= set(roles))
    require(value["tables"] and value["columns"])
    tables = [x["name"] for x in value["tables"]]
    columns = [(x["table"], x["name"]) for x in value["columns"]]
    require(len(tables) == len(set(tables)) and len(columns) == len(set(columns))
            and all(table in tables for table, _ in columns))
    return True


def read_caddyfile(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
        content = stream.read(65537)
    require(len(content) <= 65536)
    return content


def collect(config, run, progress=None):
    progress = {} if progress is None else progress
    progress["phase"] = "initialize"
    require(config["baseline"] == BASELINE)
    deployment = str(Path(config["deploy_path"]).resolve(strict=True))
    require(Path(deployment).is_dir())
    progress["phase"] = "docker_metadata"
    before = snapshot(run, deployment)
    selected = target(before, deployment)
    by_role = {x["labels"]["com.docker.compose.service"]: x for x in selected}
    require(len(selected) == len(by_role))
    ch, writer, caddy = (by_role[x] for x in ("clickhouse", "writer", "caddy"))
    require(ch["image"].startswith("clickhouse/clickhouse-server:"))
    require(writer["image"].startswith(PREFIX + "writer:"))
    require(all(x["state"] == "running" for x in (ch, writer, caddy)))
    progress["phase"] = "caddy_metadata"
    caddyfile = Path(deployment) / "Caddyfile"
    file_before = read_caddyfile(caddyfile)
    file_hash = hashlib.sha256(file_before).hexdigest()
    mount_matches = any(m.get("Destination") == "/etc/caddy/Caddyfile"
                        and str(Path(m["Source"]).resolve(strict=True)) == str(caddyfile)
                        and m.get("RW") is False for m in caddy["mounts"])
    progress["phase"] = "runtime_binding"
    environments = {}
    for container in selected:
        role = container["labels"]["com.docker.compose.service"]
        names = list(RETENTION) + ["CLICKHOUSE_ADDRS", "CLICKHOUSE_DATABASE"]
        if role == "clickhouse":
            names += ["CLICKHOUSE_DB", "CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD"]
        if role == "caddy":
            names += ["WRITER_DOMAIN"]
        environments[role] = runtime_env(run, container, names)
    ch_env = environments["clickhouse"]
    require(ch_env.get("CLICKHOUSE_DB") == "linka_metric")
    require(ch_env.get("CLICKHOUSE_USER") and ch_env.get("CLICKHOUSE_PASSWORD"))
    bound = binding(writer, ch, environments["writer"])
    # Credentials are only ever sent to the existing client through stdin XML.
    xml = ("<config><host>127.0.0.1</host><port>9000</port><user>"
           + escape(ch_env["CLICKHOUSE_USER"]) + "</user><password>"
           + escape(ch_env["CLICKHOUSE_PASSWORD"]) + "</password></config>")
    progress["phase"] = "clickhouse_metadata"
    metadata = []
    for query in QUERIES:
        metadata.append(rows(run(["docker", "exec", "-i", ch["id"], "clickhouse-client",
                                  "--config-file", "/dev/stdin", "--readonly", "2",
                                  "--max_execution_time", "5", "--query", query], data=xml)))
    require(0 < len(metadata[0]) < 256 and 0 < len(metadata[1]) < 2048
            and len(metadata[2]) == 1)
    require(all(type(x["has_ttl"]) is int and x["has_ttl"] in (0, 1) for x in metadata[0]))
    progress["phase"] = "projection"
    tables = [{**x, "has_ttl": bool(x["has_ttl"])} for x in metadata[0]]
    require(metadata[2][0].keys() == {"entries", "clusters"})
    declared = urlsplit(config["expected_writer_url"])
    disk = os.statvfs(deployment)
    result = {
        "containers": [{
            "role": x["labels"]["com.docker.compose.service"], "id": x["id"],
            "image": x["image"], "image_id": x["image_id"],
            "running": x["state"] == "running", "published_ports": any(x["ports"].values()),
            "memory_bytes": x["memory"], "nano_cpus": x["nano_cpus"],
            "retention_seconds": {name: duration(environments[
                x["labels"]["com.docker.compose.service"]].get(name)) for name in RETENTION},
        } for x in selected],
        "host_matching_image_count": sum(x["image"].startswith(PREFIX) for x in before),
        "host_writer_image_count": sum(x["image"].startswith(PREFIX + "writer:") for x in before),
        "disk_total_bytes": disk.f_blocks * disk.f_frsize,
        "disk_free_bytes": disk.f_bavail * disk.f_frsize,
        "writer_clickhouse_binding": bound,
        "writer_url_domain_matches": bool(declared.scheme == "https"
            and declared.hostname == environments["caddy"].get("WRITER_DOMAIN")
            and declared.port in (None, 443) and not declared.username and not declared.password),
        "caddyfile_matches_source": file_hash == config["caddy_hash"],
        "caddyfile_mount_matches": mount_matches,
        "caddy_writer_network_binding": any(
            "writer" in (writer["networks"][name].get("Aliases") or [])
            for name in set(caddy["networks"]) & set(writer["networks"])),
        "unchanged": before == snapshot(run, deployment) and file_before == read_caddyfile(caddyfile),
        "tables": tables, "columns": metadata[1],
        "cluster_entries": int(metadata[2][0]["entries"]),
        "cluster_count": int(metadata[2][0]["clusters"]),
    }
    validate_host(result)
    serialized = json.dumps(result)
    for values in environments.values():
        for key in ("CLICKHOUSE_USER", "CLICKHOUSE_PASSWORD"):
            secret = values.get(key)
            if secret:
                require(secret not in serialized)
                require(json.dumps(secret)[1:-1] not in serialized)
    require(len(serialized.encode()) < LIMIT)
    return result


def probe_main(config, run):
    progress = {"phase": "initialize"}
    try:
        result = collect(config, run, progress)
    except Exception as error:
        phase = progress["phase"] if progress.get("phase") in REMOTE_PHASES else "initialize"
        kind = error.phase if isinstance(error, Failure) and error.phase in REMOTE_KINDS else "unexpected"
        code = error.code if isinstance(error, Failure) and type(error.code) is int else 1
        details = remote_details({"phase": phase, "kind": kind, "exit_code": max(-255, min(255, code))})
        print(json.dumps({"probe_failure": True, **details}, separators=(",", ":")))
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0


def self_test():
    from contextlib import redirect_stdout
    from copy import deepcopy
    import io
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    cases = 0
    assert duration("1h30m") == 5400
    assert duration("+.5s") == .5
    assert duration("1.5ns1.5ns") == 2e-9
    for invalid in ("", "0s", "-1s", "1d", "secret", "1s\n", "999999999999h", ".9ns"):
        assert duration(invalid) is None
    cases += 1
    writer = {"networks": {"n": {}}}
    ch = {"networks": {"n": {"Aliases": ["clickhouse"]}}}
    assert binding(writer, ch, {"CLICKHOUSE_DATABASE": "linka_metric",
                                "CLICKHOUSE_ADDRS": "clickhouse:9000"})
    assert not binding(writer, ch, {"CLICKHOUSE_DATABASE": "linka_metric",
                                    "CLICKHOUSE_ADDRS": "elsewhere:9000"})
    try:
        binding(writer, ch, {"CLICKHOUSE_DATABASE": "wrong"})
        assert False
    except Failure:
        pass
    cases += 1
    assert all(q.startswith("SELECT ") and "FROM system." in q
               and "FORMAT JSONEachRow" in q for q in QUERIES)
    assert "create_table_query" not in QUERIES[0].split(" AS has_ttl ")[1]
    for bad in ({"unexpected": "canary"}, {"unchanged": "true"}):
        try:
            validate(bad, HOST_SCHEMA)
            assert False
        except Failure:
            pass
    assert rows('{"ID":"abc"}\n') == [{"ID": "abc"}]
    assert not IMAGE("https://canary.invalid/secret")
    cases += 1
    for native in ("Enum8('pending' = 0, 'done' = 1)", "Object('json')",
                   "DateTime64(3, 'Europe/Moscow')"):
        assert TYPE(native)
    for invalid in ("String\n", "Object('js\x00on')", "String; SELECT 1",
                    "Enum8('pending;' = 0)", "https://canary.invalid/secret"):
        assert not TYPE(invalid)
    cases += 1

    content = b"synthetic pinned Caddyfile"
    config = {"baseline": BASELINE, "deploy_path": "/fixture",
              "expected_writer_url": "https://writer.invalid",
              "caddy_hash": hashlib.sha256(content).hexdigest()}
    containers = []
    for index, role in enumerate(("clickhouse", "writer", "caddy"), 1):
        image = {"clickhouse": "clickhouse/clickhouse-server:25.3",
                 "writer": PREFIX + "writer:sha-" + "a" * 40, "caddy": "caddy:2"}[role]
        containers.append({
            "id": str(index) * 64, "image": image, "image_id": "sha256:" + str(index) * 64,
            "labels": {"com.docker.compose.project": "fixture",
                       "com.docker.compose.project.working_dir": "/fixture",
                       "com.docker.compose.service": role},
            "state": "running", "memory": 1024, "nano_cpus": 500000000,
            "networks": {"fixture_backend": {"Aliases": [role]}}, "ports": {},
            "mounts": [{"Source": "/fixture/Caddyfile", "Destination": "/etc/caddy/Caddyfile",
                        "RW": False}] if role == "caddy" else [],
            "started_at": "fixture-start", "restart_count": 0,
        })

    def fixture_run(items, database="linka_metric", unstable=False, invalid_retention=False,
                    column_type="DateTime64(3, 'UTC')"):
        snapshots = 0

        def fake(argv, data=None, **kwargs):
            nonlocal snapshots
            assert argv[:2] in (["docker", "ps"], ["docker", "inspect"], ["docker", "exec"])
            if argv[:2] == ["docker", "ps"]:
                assert argv == ["docker", "ps", "-a", "--no-trunc", "--format", "{{json .}}"]
                snapshots += 1
                return "\n".join(json.dumps({
                    "ID": item["id"], "Image": item["image"],
                    "Labels": ",".join(k + "=" + v for k, v in item["labels"].items()),
                }) for item in items)
            if argv[:2] == ["docker", "inspect"]:
                assert argv[2] == "--format"
                if argv[3].startswith("["):
                    assert argv[3] == "[" + metadata_template() + "]"
                    selected = [deepcopy(item) for item in items if item["id"] in argv[4:]]
                    assert len(selected) == len(argv[4:])
                    if unstable and snapshots > 1:
                        selected[0]["restart_count"] += 1
                    return "\n".join(json.dumps([item]) for item in selected)
                item = next(x for x in items if x["id"] == argv[4])
                role = item["labels"]["com.docker.compose.service"]
                assert argv[3].startswith("{{range .Config.Env}}")
                assert "WRITER_HMAC" not in argv[3] and "JWT" not in argv[3]
                values = {
                    "writer": {**{name: "1h" for name in RETENTION},
                               "CLICKHOUSE_DATABASE": database, "CLICKHOUSE_ADDRS": "clickhouse:9000"},
                    "clickhouse": {"CLICKHOUSE_DB": database, "CLICKHOUSE_USER": "fixture_admin",
                                   "CLICKHOUSE_PASSWORD": "synthetic<&private>password"},
                    "caddy": {"WRITER_DOMAIN": "writer.invalid"},
                }[role]
                if invalid_retention and role == "writer":
                    values[RETENTION[0]] = "private-not-a-duration"
                return "\n".join(json.dumps(k + "=" + v) for k, v in values.items())
            assert argv[:5] == ["docker", "exec", "-i", "1" * 64, "clickhouse-client"]
            assert argv[5:12] == ["--config-file", "/dev/stdin", "--readonly", "2",
                                  "--max_execution_time", "5", "--query"]
            assert len(argv) == 13 and argv[12] in QUERIES
            assert "synthetic&lt;&amp;private&gt;password" in data
            assert "synthetic<&private>password" not in " ".join(argv)
            output = (
                [{"name": "events_v2", "engine": "MergeTree", "sorting_key": "event_id",
                  "partition_key": "toYYYYMM(occurred_at)", "has_ttl": 1}],
                [{"table": "events_v2", "name": "occurred_at", "type": column_type}],
                [{"entries": "0", "clusters": "0"}],
            )[QUERIES.index(argv[12])]
            return "\n".join(json.dumps(x) for x in output)

        return fake

    # All paths and commands are synthetic; no files, processes or network are used.
    with patch.object(Path, "resolve", lambda self, strict=False: self), \
            patch.object(Path, "is_dir", return_value=True), \
            patch.dict(globals(), read_caddyfile=lambda path: content), \
            patch.object(os, "statvfs", return_value=SimpleNamespace(
                f_blocks=100, f_frsize=4096, f_bavail=50)):
        progress = {}
        positive = collect(config, fixture_run(containers), progress)
        assert progress == {"phase": "projection"}
        assert positive["unchanged"] and positive["writer_clickhouse_binding"]
        assert positive["caddy_writer_network_binding"]
        assert positive["tables"][0]["has_ttl"] and len(positive["columns"]) == 1
        assert positive["cluster_count"] == 0
        assert "synthetic" not in json.dumps(positive)
        cases += 1
        isolated = deepcopy(containers)
        isolated[1]["networks"]["fixture_frontend"] = {"Aliases": []}
        isolated[2]["networks"] = {"fixture_frontend": {"Aliases": ["caddy"]}}
        observed = collect(config, fixture_run(isolated))
        assert observed["writer_clickhouse_binding"] and not observed["caddy_writer_network_binding"]
        cases += 1
        assert TYPE("Enum8('synthetic<&private>password' = 0)")
        try:
            collect(config, fixture_run(
                containers, column_type="Enum8('synthetic<&private>password' = 0)"))
            assert False
        except Failure:
            pass
        cases += 1
        duplicate = deepcopy(containers[1])
        duplicate["id"] = "4" * 64
        duplicate["labels"]["com.docker.compose.project"] = "other"
        duplicate["labels"]["com.docker.compose.project.working_dir"] = "/other"
        observed = collect(config, fixture_run(containers + [duplicate]))
        assert observed["host_writer_image_count"] == 2 and len(observed["containers"]) == 3
        cases += 1
        unrelated = deepcopy(duplicate)
        unrelated["id"] = "5" * 64
        unrelated["image"] = "unrelated/private:latest"
        observed = collect(config, fixture_run(containers + [unrelated]))
        assert observed["host_matching_image_count"] == 1
        cases += 1
        assert not collect(config, fixture_run(containers, unstable=True))["unchanged"]
        with patch.dict(globals(), read_caddyfile=Mock(side_effect=[content, b"changed"])):
            assert not collect(config, fixture_run(containers))["unchanged"]
        cases += 1
        invalid = collect(config, fixture_run(containers, invalid_retention=True))
        assert invalid["containers"][1]["retention_seconds"][RETENTION[0]] is None
        assert "private-not-a-duration" not in json.dumps(invalid)
        cases += 1
        for bad_config, runner in (
                ({**config, "deploy_path": "/wrong"}, fixture_run(containers)),
                (config, fixture_run(containers, database="wrong"))):
            progress = {}
            try:
                collect(bad_config, runner, progress)
                assert False
            except Failure:
                pass
            assert progress["phase"] == ("docker_metadata" if bad_config != config else "runtime_binding")
            cases += 1
        progress = {}
        with patch.dict(globals(), read_caddyfile=Mock(side_effect=Failure("command", 13))):
            try:
                collect(config, fixture_run(containers), progress)
                assert False
            except Failure:
                pass
        assert progress["phase"] == "caddy_metadata"
        cases += 1
        runner = fixture_run(containers)

        def metadata_denied(argv, **kwargs):
            if argv[:2] == ["docker", "exec"]:
                raise Failure("command", 13)
            return runner(argv, **kwargs)

        progress = {}
        try:
            collect(config, metadata_denied, progress)
            assert False
        except Failure:
            pass
        assert progress["phase"] == "clickhouse_metadata"
        cases += 1
    try:
        rows("x" * (LIMIT + 1))
        assert False
    except Failure:
        pass
    cases += 1
    details = {"phase": "clickhouse_metadata", "kind": "command", "exit_code": 13}
    envelope = json.dumps({"probe_failure": True, **details}).encode()
    malformed = [
        b"secret-canary", b"[]", b'{"probe_failure":true}',
        b"[" * 2000 + b"]" * 2000,
        envelope[:-1] + b',"extra":"secret-canary"}',
        envelope[:-1] + b',"phase":"docker_metadata"}',
        json.dumps({"probe_failure": 1, **details}).encode(),
        json.dumps({"probe_failure": True, **details, "phase": "secret-canary"}).encode(),
        json.dumps({"probe_failure": True, **details, "kind": "secret-canary"}).encode(),
        json.dumps({"probe_failure": True, **details, "exit_code": True}).encode(),
        json.dumps({"probe_failure": True, **details, "exit_code": "13"}).encode(),
        json.dumps({"probe_failure": True, **details, "exit_code": 256}).encode(),
    ]
    assert remote_envelope(envelope) == details
    for raw in malformed + [b" " * (LIMIT + 1)]:
        try:
            remote_envelope(raw)
            assert False
        except (Failure, ValueError, RecursionError):
            pass
    cases += 1
    for raised, expected_kind in ((Failure("command", 13), "command"),
                                   (ValueError("secret-canary"), "unexpected")):
        def broken_collect(config, run, progress):
            progress["phase"] = "clickhouse_metadata"
            raise raised

        output = io.StringIO()
        with patch.dict(globals(), collect=broken_collect), redirect_stdout(output):
            assert probe_main({}, Mock()) == 1
        assert remote_envelope(output.getvalue().encode()) == {
            "phase": "clickhouse_metadata", "kind": expected_kind,
            "exit_code": 13 if expected_kind == "command" else 1}
        assert "secret-canary" not in output.getvalue()
        cases += 1

    # Exercise bounded pipe handling without starting even a local child process.
    class Pipe:
        def __init__(self, number):
            self.number, self.closed = number, False

        def fileno(self):
            return self.number

        def close(self):
            self.closed = True

    class Process:
        def __init__(self, code):
            self.stdin, self.stdout, self.stderr = (Pipe(n) for n in (10, 11, 12))
            self.code, self.killed = code, False

        def wait(self, **kwargs):
            return self.code

        def poll(self):
            return self.code

        def kill(self):
            self.killed = True

    class Selector:
        def __init__(self):
            self.pipes = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def register(self, pipe, events):
            self.pipes[pipe] = events

        def unregister(self, pipe):
            del self.pipes[pipe]

        def get_map(self):
            return self.pipes

        def select(self, timeout):
            return [(SimpleNamespace(fileobj=pipe), 1) for pipe in self.pipes]

    pipe_cases = (
            ("synthetic-command", 0, b"{}", b"", None),
            ("synthetic-command", 7, b"", b"canary Permission denied (publickey)", "command"),
            ("synthetic-command", 0, b"x" * (LIMIT + 1), b"", "output_limit"),
            ("synthetic-command", 0, b"{}", b"secret-canary warning", None),
            ("/usr/bin/ssh", 0, b"{}", b"secret-canary close warning", None),
            ("/usr/bin/ssh", 255, b"", b"canary Permission denied (publickey)", "ssh_auth_rejected"),
            ("/usr/bin/ssh", 255, b"", b"canary Host key verification failed.", "ssh_host_key_mismatch"),
            ("/usr/bin/ssh", 255, b"", b"Load key canary: invalid format\nPermission denied (publickey)",
             "ssh_key_invalid"),
            ("/usr/bin/ssh", 255, b"", b"canary Connection timed out", "network_failure"),
            ("/usr/bin/ssh", 255, b"", b"canary unknown failure", "ssh_transport_other"),
            ("/usr/bin/ssh", 0, b"{}", b"x" * (LIMIT + 1), "output_limit"),
            ("/usr/bin/ssh", 1, envelope, b"", "remote_probe_failed"),
            ("/usr/bin/ssh", 255, envelope, b"", "ssh_transport_other"),
            ("synthetic-command", 1, envelope, b"", "command"),
    ) + tuple(("/usr/bin/ssh", 1, raw, b"", "ssh_transport_other") for raw in malformed)
    for executable, code, stdout, stderr, expected in pipe_cases:
        process = Process(code)
        chunks = {11: [stdout, b""], 12: [stderr, b""]}
        with patch.object(subprocess, "Popen", return_value=process) as popen, \
                patch.object(selectors, "DefaultSelector", Selector), \
                patch.object(os, "set_blocking"), \
                patch.object(os, "read", side_effect=lambda fd, n: chunks[fd].pop(0)):
            try:
                assert bounded_run([executable]) == "{}"
                assert expected is None
            except Failure as error:
                assert error.phase == expected
                assert "canary" not in str(error)
                assert not hasattr(error, "stderr")
                assert error.remote_failure == (details if expected == "remote_probe_failed" else None)
                if code:
                    assert error.code == code
            assert popen.call_args.args[0] == [executable]
        cases += 1
    real_popen = subprocess.Popen
    child_cases = (
        ("warning", "import sys; print('{}'); sys.stderr.write('secret-canary warning')", None, 5),
        ("nonzero", "import sys; sys.stderr.write('secret-canary'); sys.exit(7)", "command", 5),
        ("timeout", "import time; time.sleep(60)", "timeout", .2),
        ("wait_timeout", "import os,time; os.close(1); os.close(2); time.sleep(60)", "timeout", .2),
        ("stdout_overflow", "import os; os.write(1,b'x'*(512*1024+1))", "output_limit", 5),
        ("stderr_overflow", "import os; os.write(2,b'x'*(512*1024+1))", "output_limit", 5),
    )
    for name, program, expected, timeout in child_cases:
        owned = []

        def start_child(argv, **kwargs):
            assert argv == [sys.executable, "-c", program]
            process = real_popen(argv, **kwargs)
            owned.append(process)
            return process

        with patch.object(subprocess, "Popen", side_effect=start_child):
            try:
                assert bounded_run([sys.executable, "-c", program], timeout=timeout,
                                   env={"PATH": os.defpath}) == "{}\n"
                assert expected is None
            except Failure as error:
                assert error.phase == expected and "secret-canary" not in str(error)
        assert len(owned) == 1 and owned[0].poll() is not None
        assert all(pipe.closed for pipe in (owned[0].stdin, owned[0].stdout, owned[0].stderr))
        cases += 1
    print("actual local Python child cases: 6 passed; owned processes reaped and pipes closed")
    print(f"probe self-test: {cases} scenario groups passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        # The controller supplies CONFIG via its stdin bootstrap.
        sys.exit(probe_main(globals().get("CONFIG"), bounded_run))
