"""Typed Phase 4 bundle renderer. No repository, GitHub, or Kubernetes writes occur here."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass

import yaml

from app.analysis.command_inference import command_blocker, command_inference
from app.bootstrap.access_policy import AccessPolicyError, access_policy_for_source
from app.bootstrap.contracts import (
    BUILD_SPECIFICATION_SCHEMA_VERSION,
    DEPLOYMENT_INTENT_SCHEMA_VERSION,
    GENERATED_WORKFLOW_PATH,
    IMAGE_BINDING_NAME,
    INFRASTRUCTURE_PLAN_SCHEMA_VERSION,
)
from app.bootstrap.managed_rails import SOURCE_MARKER
from app.bootstrap.native_runtime import (
    NATIVE_DOCKERIGNORE,
    NATIVE_UID,
    RUNTIME_SCRATCH_MOUNT,
    RUNTIME_SCRATCH_VOLUME,
    native_build,
)
from app.bootstrap.node_runtime import select_node_runtime
from app.bootstrap.postgres import migrated_start, postgres_for_source, postgres_volumes
from app.bootstrap.redis import (
    REDIS_PORT,
    REDIS_RESERVED_ENVIRONMENT,
    REDIS_WORKLOAD_REPLICAS,
    redis_for_source,
)
from app.bootstrap.tokens import token_for_source

MANAGED_PATHS = {
    "Dockerfile",
    ".dockerignore",
    GENERATED_WORKFLOW_PATH,
    "deploy/kubernetes/deployment.yaml",
    "deploy/kubernetes/service.yaml",
    "deploy/kubernetes/configmap.yaml",
    "deploy/kubernetes/ingress.yaml",
}
TEMPLATE_VERSION = "node-web-v4"
NODE_RUNTIME_UID = 1000
NODE_RUNTIME_GID = 1000
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


class PlanError(ValueError):
    pass


@dataclass(frozen=True)
class GeneratedBundle:
    files: dict[str, str]
    digest: str
    validation: dict


def canonical_digest(files: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for path, content in sorted(files.items()):
        digest.update(path.encode())
        digest.update(b"\0")
        digest.update(content.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def _yaml(value: dict) -> str:
    rendered = yaml.safe_dump(value, sort_keys=False, allow_unicode=False)
    yaml.safe_load(rendered)
    return rendered


def _command(value: list[str], field: str, runtime: str) -> list[str]:
    if not value or len(value) > 8 or any(not isinstance(part, str) or not part for part in value):
        raise PlanError(f"invalid_{field}")
    if (runtime == "nodejs" and value[0] not in {"npm", "node"}) or any(
        any(token in part for token in ";&|`$><\n\r") for part in value
    ):
        raise PlanError(f"unsafe_{field}")
    return value


def _name(value: str, field: str) -> str:
    if not _NAME.fullmatch(value) or len(value) > 63:
        raise PlanError(f"invalid_{field}")
    return value


def render(assessment: dict, intent: dict, profile: dict) -> GeneratedBundle:
    if assessment.get("schema_version") != "infrastructure-assessment-v2":
        raise PlanError("assessment_not_generatable")
    # Phase 4 resolves generic deployment uncertainty through the Kubernetes
    # recommendation and environment profile. The renderer validates every
    # concrete value it consumes below, so unrelated Phase 3 questions must not
    # block an otherwise safe bundle.
    if assessment.get("completion") not in {"complete", "partial"}:
        raise PlanError("assessment_requires_review")
    runtime = assessment.get("review", {}).get("runtime")
    postgres = postgres_for_source(assessment, profile.get("application_id", ""))
    if runtime == "ruby" and not postgres:
        raise PlanError("rails_requires_approved_database_and_secret_references_and_migration")
    if runtime not in {"nodejs", "python", "java", "ruby"}:
        raise PlanError("unsupported_runtime")
    inference = command_inference(assessment)
    if blocker := command_blocker(inference):
        raise PlanError(blocker)
    if runtime != "nodejs" and (
        not (inference.get("port") or assessment["review"].get("port"))
        or not (inference.get("health") or assessment["review"].get("health_path"))
    ):
        raise PlanError("native_service_requires_source_evidence_for_port_and_health_path")
    redis = redis_for_source(assessment, profile.get("application_id", ""))
    token = token_for_source(assessment, profile.get("application_id", ""))
    if not (postgres or redis or token) and (
        assessment.get("configuration", {}).get("required_variables")
        or assessment.get("dependencies", {}).get("detected_services")
    ):
        raise PlanError("native_service_requires_configuration_bindings")

    # Documents created by the first Phase 4 vertical slice predate explicit
    # version fields and are treated as v1 during the local migration period.
    if (
        intent.get("schema_version", DEPLOYMENT_INTENT_SCHEMA_VERSION)
        != DEPLOYMENT_INTENT_SCHEMA_VERSION
    ):
        raise PlanError("unsupported_intent_schema")
    name = _name(assessment["application"]["name"], "application_name")
    image_tag = assessment.get("repository", {}).get("commit_sha")
    if not isinstance(image_tag, str) or not re.fullmatch(r"[0-9a-f]{40}", image_tag):
        raise PlanError("invalid_repository_commit")
    build = intent["build"]
    if (
        build.get("schema_version", BUILD_SPECIFICATION_SCHEMA_VERSION)
        != BUILD_SPECIFICATION_SCHEMA_VERSION
    ):
        raise PlanError("unsupported_build_schema")
    install = _command(build["install_command"], "install_command", runtime)
    test = _command(build["test_command"], "test_command", runtime) if build.get("test_command") else None
    build_command = (
        _command(build["build_command"], "build_command", runtime) if build.get("build_command") else None
    )
    start = _command(build["start_command"], "start_command", runtime)
    port = intent["connectivity"]["port"]
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise PlanError("invalid_port")
    health = intent["connectivity"]["health_path"]
    if (
        not isinstance(health, str)
        or not health.startswith("/")
        or any(char.isspace() for char in health)
    ):
        raise PlanError("invalid_health_path")
    live = assessment.get("review", {}).get("liveness_path")
    if live and (not isinstance(live, str) or not re.fullmatch(r"/[A-Za-z0-9/_-]*", live)):
        raise PlanError("invalid_liveness_path")
    liveness = postgres.liveness_path if postgres else live or health
    try:
        access = access_policy_for_source(
            assessment, profile.get("application_id", ""),
            profile_id=profile.get("id", ""), namespace=profile["namespace"],
        )
    except AccessPolicyError as exc:
        raise PlanError(str(exc)) from exc
    if access:
        has_token_binding = bool(token or (redis and redis.api_token_secret) or (postgres and postgres.api_token))
        if (
            has_token_binding != (access.authentication == "application_bearer")
            or intent["connectivity"]["exposure"]["kind"] != access.exposure
            or (health, liveness) != (access.readiness_path, access.liveness_path)
            or (access.authentication == "none" and (
                not (redis and redis.redis_connection_secret)
                or "API_TOKEN" in intent["connectivity"].get("environment", {})
            ))
        ):
            raise PlanError("approved_access_policy_mismatch")
    image = build["image"]
    if not image.startswith(profile["registry"].rstrip("/") + "/"):
        raise PlanError("image_registry_denied")
    if postgres and (
        image != postgres.image_repository(profile["registry"])
        or intent["connectivity"]["exposure"]["kind"] != "internal"
        or "DATABASE_URL" in intent["connectivity"].get("environment", {})
        or (postgres.runtime == "java" and " ".join(start) != assessment.get("runtime", {}).get("command"))
        or intent["connectivity"].get("connections")
        or (postgres.ephemeral and intent["connectivity"]["replicas"] != 1)
    ):
        raise PlanError("approved_postgres_binding_mismatch")
    if redis and (
        image != redis.image_repository(profile["registry"])
        or intent["connectivity"]["exposure"]["kind"] != "internal"
        or intent["connectivity"]["replicas"] != REDIS_WORKLOAD_REPLICAS
        or intent["connectivity"].get("connections")
        or port == REDIS_PORT
        or REDIS_RESERVED_ENVIRONMENT & intent["connectivity"].get("environment", {}).keys()
    ):
        raise PlanError("approved_redis_binding_mismatch")
    if token and (
        image != token.image_repository(profile["registry"])
        or intent["connectivity"]["exposure"]["kind"] != "internal"
        or intent["connectivity"].get("connections")
    ):
        raise PlanError("approved_token_binding_mismatch")
    replicas = intent["connectivity"]["replicas"]
    if not isinstance(replicas, int) or not 1 <= replicas <= profile["max_replicas"]:
        raise PlanError("invalid_replicas")
    # JSONB can return keys in a different order from the recommendation.
    resources = {
        key: dict(sorted(values.items()))
        for key, values in sorted(intent["connectivity"]["resources"].items())
    }
    native = None
    if runtime != "nodejs":
        inferred_start = inference.get("commands", {}).get("start", {})
        verified_gunicorn = (
            inferred_start.get("selector") == "agent" and inferred_start.get("argv") == start
        )
        try:
            native = native_build(
                runtime, assessment.get("runtime", {}).get("version"),
                port, install, test, build_command, start, verified_gunicorn=verified_gunicorn,
                migration_module=postgres.migration_module if postgres and runtime == "python" else None,
                migration_command=postgres.migration(start) if postgres and runtime != "python" else None,
                bundler=assessment.get("runtime", {}).get("bundler"),
                ephemeral_postgres=bool(postgres and postgres.ephemeral),
            )
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
    environment = {"PORT": str(port), "HOST": "0.0.0.0"}
    if native is None:
        environment["NODE_ENV"] = "production"
    environment.update(intent["connectivity"].get("environment", {}))
    if native:
        if any(
            key in environment and environment[key] != value
            for key, value in native.environment.items()
        ):
            raise PlanError("native_runtime_environment_conflict")
        environment.update(native.environment)
    if any(re.search(r"(?i)(secret|token|password|api[_-]?key)", key) for key in environment):
        raise PlanError("sensitive_environment_value")
    secret_env = []
    if SOURCE_MARKER in environment:
        raise PlanError("managed_rails_source_marker_reserved")
    if postgres:
        secret_env = postgres.secret_env()
        if postgres.managed:
            environment[SOURCE_MARKER] = postgres.source_sha
    if token:
        secret_env = token.secret_env()
    if redis:
        environment.update(redis.environment())
        secret_env = redis.secret_env()
    for connection in intent["connectivity"].get("connections", []):
        prefix = connection["name"].upper().replace("-", "_")
        environment.update(
            {
                f"{prefix}_HOST": connection["host"],
                f"{prefix}_PORT": str(connection["port"]),
                f"{prefix}_PROTOCOL": connection["protocol"],
                f"{prefix}_TLS": connection["tls"],
            }
        )
        for reference in connection["secret_references"]:
            if reference["secret_name"] not in profile["allowed_secret_names"]:
                raise PlanError("secret_reference_denied")
            secret_env.append(
                {
                    "name": reference["environment_variable"],
                    "valueFrom": {
                        "secretKeyRef": {
                            "name": reference["secret_name"],
                            "key": reference["secret_key"],
                        }
                    },
                }
            )

    if native:
        dockerfile = native.dockerfile
        workflow_steps = [{"uses": profile["checkout_action"]}, *native.ci_steps]
    else:
        try:
            node_image, node_version = select_node_runtime(
                assessment.get("runtime", {}).get("version"), profile["node_base_image"]
            )
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
        docker_lines = [
            f"FROM {node_image}",
                "WORKDIR /app",
                "COPY package.json package-lock.json ./",
                f"RUN {json.dumps(install)}",
                "COPY . .",
        ]
        if build_command:
            docker_lines.append(f"RUN {json.dumps(build_command)}")
        dockerfile = "\n".join(
            docker_lines + [
                # Kubernetes cannot verify a named image user with runAsNonRoot.
                # Fail the build if a custom base has a different node identity,
                # rather than silently running it with another account's UID.
                "RUN " + json.dumps([
                    "sh", "-c",
                    f'test "$(id -u node)" = {NODE_RUNTIME_UID} && '
                    f'test "$(id -g node)" = {NODE_RUNTIME_GID}',
                ]),
                f"USER {NODE_RUNTIME_UID}:{NODE_RUNTIME_GID}",
                f"EXPOSE {port}",
                "CMD " + json.dumps(migrated_start(start, postgres.migration(start), postgres.ephemeral) if postgres else start),
                "",
            ]
        )
        workflow_steps = [
            {"uses": profile["checkout_action"]},
            {"uses": profile["setup_node_action"], "with": {"node-version": node_version, "cache": "npm"}},
            {"run": shlex.join(install)},
        ]
        if test:
            workflow_steps.append({"run": shlex.join(test)})
        else:
            workflow_steps.append({"run": "echo 'No test command was confirmed for this repository'; exit 1"})
        if build_command:
            workflow_steps.append({"run": shlex.join(build_command)})
    workflow_steps.append({"run": "docker build --file Dockerfile ."})
    artifact_script = """python3 - <<'PY'
import json
import os
with open('deployflow-build.json', 'w', encoding='utf-8') as output:
    json.dump({
        'repository_id': int(os.environ['REPOSITORY_ID']),
        'commit_sha': os.environ['GITHUB_SHA'],
        'run_id': int(os.environ['GITHUB_RUN_ID']),
        'run_attempt': int(os.environ['GITHUB_RUN_ATTEMPT']),
        'image_repository': os.environ['IMAGE'],
        'image_digest': os.environ['IMAGE_DIGEST'],
    }, output, sort_keys=True)
PY"""
    workflow = {
        "name": "DeployFlow build",
        "on": {
            "push": {"branches": [build["branch"]]},
            "pull_request": {"branches": [build["branch"]]},
        },
        "env": {"IMAGE": image},
        "jobs": {
            "test": {
                "runs-on": "ubuntu-latest",
                "permissions": {"contents": "read"},
                "steps": workflow_steps,
            },
            "publish": {
                "if": "github.event_name == 'push'",
                "needs": ["test"],
                "runs-on": "ubuntu-latest",
                "permissions": {"contents": "read", "packages": "write"},
                "steps": [
                    {"uses": profile["checkout_action"]},
                    {
                        "uses": "docker/login-action@v3",
                        "with": {
                            "registry": "ghcr.io",
                            "username": "${{ github.actor }}",
                            "password": "${{ secrets.GITHUB_TOKEN }}",
                        },
                    },
                    {
                        "id": "image",
                        "uses": "docker/build-push-action@v6",
                        "with": {
                            "context": ".",
                            "file": "./Dockerfile",
                            "push": True,
                            "tags": "${{ env.IMAGE }}:${{ github.sha }}",
                        },
                    },
                    {
                        "name": "Write verified-build candidate",
                        "env": {
                            "REPOSITORY_ID": "${{ github.event.repository.id }}",
                            "IMAGE_DIGEST": "${{ steps.image.outputs.digest }}",
                        },
                        "run": artifact_script,
                    },
                    {
                        "uses": "actions/upload-artifact@v4",
                        "with": {"name": "deployflow-build", "path": "deployflow-build.json"},
                    },
                ],
            },
        },
    }
    labels = {"app.kubernetes.io/name": name, "app.kubernetes.io/managed-by": "deployflow"}
    if profile.get("application_id"):
        labels["app.kubernetes.io/instance"] = str(profile["application_id"])
    config = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": f"{name}-config", "namespace": profile["namespace"], "labels": labels},
        "data": environment,
    }
    # ConfigMap values used through envFrom are captured when a Pod starts.
    # Changing only the ConfigMap would otherwise leave running Pods unchanged.
    config_digest = hashlib.sha256(
        json.dumps(environment, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": profile["namespace"], "labels": labels},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": labels},
            "template": {
                "metadata": {
                    "labels": labels,
                    "annotations": {"deployflow.io/config-sha256": config_digest},
                },
                "spec": {
                    "automountServiceAccountToken": False,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [
                        {
                            "name": name,
                            "image": f"{image}:{image_tag}",
                            "imagePullPolicy": "IfNotPresent",
                            "ports": [{"containerPort": port, "name": "http"}],
                            "envFrom": [{"configMapRef": {"name": f"{name}-config"}}],
                            "env": secret_env,
                            "resources": resources,
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "readOnlyRootFilesystem": True,
                                "capabilities": {"drop": ["ALL"]},
                            },
                            "readinessProbe": {"httpGet": {"path": health, "port": "http"}},
                            "livenessProbe": {
                                "httpGet": {"path": liveness, "port": "http"}
                            },
                            **({
                                "startupProbe": {
                                    "httpGet": {"path": postgres.liveness_path, "port": "http"},
                                    "failureThreshold": 15,
                                    "periodSeconds": 5,
                                }
                            } if postgres else {}),
                        }
                    ],
                },
            },
        },
    }
    pod = deployment["spec"]["template"]["spec"]
    if runtime in {"java", "ruby"} or start[0] == "gunicorn":
        pod["securityContext"]["fsGroup"] = NATIVE_UID
        pod["volumes"] = [RUNTIME_SCRATCH_VOLUME]
        pod["containers"][0]["volumeMounts"] = [RUNTIME_SCRATCH_MOUNT]
    if runtime == "java" and not postgres:
        pod["containers"][0]["startupProbe"] = {
            "httpGet": {"path": health, "port": "http"},
            "periodSeconds": 2,
            "failureThreshold": 30,
        }
    if postgres and postgres.ephemeral:
        pod["securityContext"]["fsGroup"] = NATIVE_UID
        pod["initContainers"] = [postgres.database_sidecar()]
        pod["volumes"] = [*pod.get("volumes", []), *postgres_volumes()]
        deployment["spec"]["strategy"] = {"type": "Recreate"}
    if redis:
        pod["securityContext"]["fsGroup"] = NATIVE_UID
        pod["volumes"] = [RUNTIME_SCRATCH_VOLUME]
        if init_containers := redis.init_containers():
            pod["initContainers"] = init_containers
        pod["containers"].append(redis.worker(f"{image}:{image_tag}", config["metadata"]["name"]))
        deployment["spec"]["strategy"] = {"type": "Recreate"}
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": profile["namespace"], "labels": labels},
        "spec": {
            "type": "ClusterIP",
            "selector": labels,
            "ports": [{"name": "http", "port": port, "targetPort": "http"}],
        },
    }
    files = {
        "Dockerfile": dockerfile,
        ".dockerignore": NATIVE_DOCKERIGNORE if native else "node_modules\n.git\n.env\n",
        GENERATED_WORKFLOW_PATH: _yaml(workflow),
        "deploy/kubernetes/configmap.yaml": _yaml(config),
        "deploy/kubernetes/deployment.yaml": _yaml(deployment),
        "deploy/kubernetes/service.yaml": _yaml(service),
    }
    exposure = intent["connectivity"]["exposure"]
    if exposure["kind"] == "external":
        hostname = exposure.get("hostname")
        if not isinstance(hostname, str) or not hostname.endswith(profile["hostname_suffix"]):
            raise PlanError("hostname_denied")
        ingress = {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "Ingress",
            "metadata": {"name": name, "namespace": profile["namespace"], "labels": labels},
            "spec": {
                "ingressClassName": profile["ingress_class"],
                "rules": [
                    {
                        "host": hostname,
                        "http": {
                            "paths": [
                                {
                                    "path": exposure.get("path", "/"),
                                    "pathType": "Prefix",
                                    "backend": {
                                        "service": {"name": name, "port": {"name": "http"}}
                                    },
                                }
                            ]
                        },
                    }
                ],
            },
        }
        tls_secret = exposure.get("tls_secret_name")
        if tls_secret:
            if tls_secret not in profile["allowed_secret_names"]:
                raise PlanError("tls_secret_reference_denied")
            ingress["spec"]["tls"] = [{"hosts": [hostname], "secretName": tls_secret}]
        files["deploy/kubernetes/ingress.yaml"] = _yaml(ingress)
    validation = {
        "schema_version": INFRASTRUCTURE_PLAN_SCHEMA_VERSION,
        "status": "passed",
        "checks": [
            "typed-inputs",
            "yaml-parse",
            "restricted-pod-security",
            "registry",
            "namespace",
            "selector-port-consistency",
            "native-runtime-compatibility" if native else "node-runtime-compatibility",
        ],
        "provisional_image": f"{image}:{image_tag}",
        "image_binding": {
            "name": IMAGE_BINDING_NAME,
            "repository": image,
            "preview_reference": f"{image}:{image_tag}",
            "status": "provisional",
            "final_reference_kind": "digest",
        },
    }
    if native:
        validation["runtime_template"] = native.template
    return GeneratedBundle(files, canonical_digest(files), validation)
