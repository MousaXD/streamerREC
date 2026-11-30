#!/usr/bin/env python3
"""Opt-in real Docker create-only fixture. Never use production project names."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[1]
RESERVE = 20 * 1024**3
MARGIN = 256 * 1024**2
ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
RESOURCE_ID = re.compile(r"[0-9a-f]{64}\Z")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(args, *, cwd=None, env=None, expected=0):
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True,
                            text=True, timeout=45)
    if result.returncode != expected:
        raise RuntimeError(f"{args[0]} command failed ({result.returncode}): "
                           f"{result.stderr.strip()[-2000:]}")
    return result.stdout.strip()


def docker(*args):
    return run(["docker", *args])


def budget(docker_root, fixture):
    free = min(shutil.disk_usage(p).free for p in (docker_root, fixture))
    available = next(int(line.split()[1]) * 1024
                     for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    require(free >= RESERVE + MARGIN, "Insufficient disk margin above 20 GiB reserve")
    require(available >= 1536 * 1024**2, "Insufficient available RAM for fixture")
    print(f"Budget: {free / 1024**3:.3f} GiB disk free, "
          f"{available / 1024**3:.3f} GiB RAM available", flush=True)


def fixture_ids(kind, project):
    args = (["ps", "-aq", "--no-trunc"] if kind == "container" else
            ["network", "ls", "-q", "--no-trunc"])
    ids = docker(*args, "--filter", f"label=com.docker.compose.project={project}").splitlines()
    require(all(RESOURCE_ID.fullmatch(i) for i in ids), "Unverified fixture resource ID")
    return ids


def cleanup(project):
    # Only resources with this new random project label, verified one by one.
    # No compose down, prune, volume deletion, force, or image removal.
    for resource_id in fixture_ids("container", project):
        identity = docker("container", "inspect", "--format",
                          '{{index .Config.Labels "com.docker.compose.project"}}|{{.State.Status}}',
                          resource_id)
        require(identity == project + "|created", "Refusing cleanup of unexpected container")
        docker("container", "rm", resource_id)
        print(f"Removed fixture container {resource_id}", flush=True)
    for resource_id in fixture_ids("network", project):
        identity = docker("network", "inspect", "--format",
                          '{{index .Labels "com.docker.compose.project"}}|{{.Internal}}|{{len .Containers}}',
                          resource_id)
        require(identity == project + "|true|0", "Refusing cleanup of unexpected network")
        docker("network", "rm", resource_id)
        print(f"Removed fixture network {resource_id}", flush=True)
    require(not fixture_ids("container", project) and not fixture_ids("network", project),
            "Fixture resources remain")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--egress", required=True)
    parser.add_argument("--recorder", required=True)
    parser.add_argument("--ingress", required=True)
    parser.add_argument("--signer-stand-in", required=True)
    parser.add_argument("--confirm-create-only", action="store_true", required=True)
    args = parser.parse_args()
    require(os.getuid() != 0, "Run as non-root local Docker operator")
    require(not (os.getenv("DOCKER_CONTEXT") and os.getenv("DOCKER_HOST")),
            "Ambiguous Docker endpoint")
    endpoint = os.getenv("DOCKER_HOST") or docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    require(endpoint.startswith("unix:///"), "Only a local Unix Docker socket is permitted")
    docker_root = Path(docker("info", "--format", "{{.DockerRootDir}}"))
    require(docker_root.is_absolute() and docker_root.is_dir(), "Docker root inaccessible")
    images = [args.egress, args.recorder, args.ingress, args.signer_stand_in]
    require(len(set(images)) >= 2, "Need distinct reviewed local images for mismatch test")
    for image in set(images):
        require(ID.fullmatch(image), "Provide full local image IDs")
        require(docker("image", "inspect", "--format", "{{.Id}}", image) == image,
                "Image not already local")
        require(docker("image", "inspect", "--format",
                       '{{json (index .Config "Volumes")}}', image) in ("null", "{}"),
                "Image declares volumes; fixture cannot guarantee exact cleanup")
    project = "srstagefixture" + uuid.uuid4().hex[:12]
    require(not fixture_ids("container", project) and not fixture_ids("network", project),
            "Fixture project already exists")
    print(f"Fixture project: {project}", flush=True)
    with tempfile.TemporaryDirectory(prefix=project + "-") as temporary:
        fixture = Path(temporary)
        budget(docker_root, fixture)
        # Copy the actual installer; replace its fixed names only inside this
        # disposable checkout. Its preflight and stage logic remain intact.
        install = (ROOT / "install.sh").read_text()
        for old, new in (("streamrec-local-signer", project + "-signer"),
                         ("streamrec-signer", project + "-legacy"),
                         ("streamerrec", project)):
            install = install.replace(old, new)
        (fixture / "install.sh").write_text(install)
        sdk = b"synthetic offline SDK; never executed\n"
        digest = hashlib.sha256(sdk).hexdigest()
        helper = (ROOT / "scripts/prepare_deployment_assets.py").read_text()
        helper = helper.replace("dee22566273d398e074df6db40f39cfd827f6b8efd6fc382de03c44c501299ac",
                                digest)
        (fixture / "scripts").mkdir()
        (fixture / "scripts/prepare_deployment_assets.py").write_text(helper)
        (fixture / "offline-sdk").write_bytes(sdk)
        # No published ports, external networks, enabled restart policy or
        # runnable service command. Keep original build/image/mount definitions.
        config = (ROOT / "docker-compose.yml").read_text()
        for old, new in (
                ("  outbound:\n    driver: bridge\n  ui_publish:\n    driver: bridge\n", ""),
                ("networks: [isolated, outbound]", "networks: [isolated]"),
                ("networks: [isolated, ui_publish]", "networks: [isolated]"),
                ("    ports:\n      - '127.0.0.1:8080:8080'\n", ""),
                ("container_name: streamrec-local-signer", "container_name: " + project + "-signer"),
                ("container_name: streamrec\n", "container_name: " + project + "-recorder\n"),
                ("restart: unless-stopped", 'restart: "no"')):
            require(config.count(old) == (3 if old == "restart: unless-stopped" else 1),
                    f"Fixture transformation no longer matches source: {old}")
            config = config.replace(old, new)
        (fixture / "docker-compose.yml").write_text(config)
        env = dict(os.environ, COMPOSE_PROFILES="", STREAMREC_HOST_UID=str(os.getuid()),
                   STREAMREC_EGRESS_IMAGE=images[0], STREAMREC_RECORDER_IMAGE=images[1],
                   STREAMREC_INGRESS_IMAGE=images[2], STREAMREC_SIGNER_IMAGE=images[3])
        compose = ["docker", "compose", "--env-file", "/dev/null", "-p", project,
                   "-f", "docker-compose.yml"]
        # Resolve and then replace entrypoints with /bin/false for every
        # fixture service, retaining the rest of the real service configuration.
        resolved = json.loads(run([*compose, "--profile", "signer", "config", "--format", "json"],
                                  cwd=fixture, env=env))
        require(set(resolved["networks"]) == {"isolated"} and
                resolved["networks"]["isolated"]["internal"] is True and
                resolved["networks"]["isolated"]["name"] == project + "_isolated",
                "Fixture network is not private and unique")
        for service in resolved["services"].values():
            require(not service.get("ports") and service["restart"] == "no" and
                    set(service["networks"]) == {"isolated"}, "Unsafe fixture service")
            service["entrypoint"] = ["/bin/false"]
            service["command"] = []
        # Preserve the original variable image selection for mismatch testing.
        for service, variable in zip(("egress", "streamrec", "ingress", "local-signer"),
                                     ("STREAMREC_EGRESS_IMAGE", "STREAMREC_RECORDER_IMAGE",
                                      "STREAMREC_INGRESS_IMAGE", "STREAMREC_SIGNER_IMAGE")):
            resolved["services"][service]["image"] = "${" + variable + "}"
        (fixture / "docker-compose.yml").write_text(json.dumps(resolved))

        def installer(*opts, expected=0):
            budget(docker_root, fixture)
            result = subprocess.run(["bash", "install.sh", *opts], cwd=fixture, env=env,
                                    capture_output=True, text=True, timeout=45)
            if expected == 0:
                require(result.returncode == 0, f"Installer {opts[0]} failed: {result.stderr[-2000:]}")
            else:
                require(result.returncode != 0 and
                        "does not match" in result.stderr, "Mismatch was not rejected by identity gate")
            print(f"{opts[0]}: exit {result.returncode}", flush=True)

        def snapshot():
            result = {}
            for resource_id in fixture_ids("container", project):
                output = docker("container", "inspect", "--format",
                                '{{index .Config.Labels "com.docker.compose.service"}}|{{.Image}}|'
                                '{{.State.Status}}|{{index .Config.Labels "com.docker.compose.config-hash"}}',
                                resource_id)
                service, image, state, config_hash = output.split("|")
                require(service not in result and state == "created" and
                        re.fullmatch("[0-9a-f]{64}", config_hash), "Unexpected fixture identity")
                result[service] = (resource_id, image, config_hash)
                print(f"{service}: {resource_id} {image} {config_hash}", flush=True)
            return result

        try:
            installer("--prepare-recorder")
            installer("--prepare-signer", str(fixture / "offline-sdk"))
            installer("--enroll-first-signer", "--confirm-first-attempt")
            # Partial creation, then fill missing services with actual installer.
            budget(docker_root, fixture)
            run([*compose, "create", "--no-build", "--pull", "never", "--no-recreate", "egress"],
                cwd=fixture, env=env)
            partial = snapshot()
            installer("--install-recorder", *images[:3])
            base = snapshot()
            require(set(base) == {"egress", "streamrec", "ingress"} and
                    base["egress"] == partial["egress"], "Partial staging recreated egress")
            installer("--install-recorder", *images[:3])
            require(snapshot() == base, "Repeat base staging changed identities")
            installer("--check-signer", images[3])
            installer("--upgrade-signer", images[3])
            all_services = snapshot()
            require(set(all_services) == set(base) | {"local-signer"} and
                    all(all_services[k] == base[k] for k in base), "Signer altered recorder")
            installer("--upgrade-signer", images[3])
            require(snapshot() == all_services, "Repeat signer staging changed identities")
            alternate = next(i for i in images if i != images[3])
            installer("--upgrade-signer", alternate, expected=1)
            require(snapshot() == all_services, "Mismatched candidate altered rollback container")
            budget(docker_root, fixture)
            print("PASS: real create, partial/repeat identity, mismatch preservation", flush=True)
        finally:
            cleanup(project)
    require(shutil.disk_usage(docker_root).free >= RESERVE, "Disk reserve breached")


if __name__ == "__main__":
    main()
