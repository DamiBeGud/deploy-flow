"""Application access approvals independent of runtime and dependency bindings."""

import os
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError


class AccessPolicyError(ValueError):
    pass


class AccessPolicyBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    application_id: UUID
    application_name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    repository: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*$")
    source_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    profile_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    namespace: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    exposure: Literal["internal"]
    authentication: Literal["application_bearer", "none"]
    probe_authentication: Literal["none"]
    readiness_path: str = Field(pattern=r"^/[A-Za-z0-9/_-]*$", max_length=255)
    liveness_path: str = Field(pattern=r"^/[A-Za-z0-9/_-]*$", max_length=255)

    def model_context(self) -> dict[str, str | dict[str, str]]:
        return {
            "exposure": self.exposure,
            "authentication": self.authentication,
            "selected_kubernetes_probes": {
                "readiness_path": self.readiness_path,
                "liveness_path": self.liveness_path,
                "authentication": self.probe_authentication,
            },
        }


_CATALOG = TypeAdapter(list[AccessPolicyBinding])


def access_policy_for_source(
    assessment: dict, application_id: str, *, profile_id: str, namespace: str,
) -> AccessPolicyBinding | None:
    if not application_id:
        return None
    try:
        catalog = _CATALOG.validate_json(os.getenv("DF_APPROVED_ACCESS_POLICIES") or "[]")
    except ValidationError:
        raise AccessPolicyError("access_policy_catalog_invalid") from None
    assignments = [row for row in catalog if str(row.application_id) == application_id]
    if not assignments:
        return None
    matches = [row for row in assignments if row.profile_id == profile_id and row.namespace == namespace]
    if len(matches) != 1:
        raise AccessPolicyError("access_policy_target_mismatch")
    binding = matches[0]
    source = assessment.get("repository", {})
    slug = f"{source.get('owner', '')}/{source.get('name', '')}".lower()
    configuration = assessment.get("configuration", {})
    requires_token = "API_TOKEN" in configuration.get("required_variables", [])
    declares_token = requires_token or "API_TOKEN" in configuration.get("optional_variables", [])
    if (
        slug != binding.repository
        or source.get("commit_sha") != binding.source_sha
        or assessment.get("application", {}).get("name") != binding.application_name
        or (binding.authentication == "application_bearer" and not requires_token)
        or (binding.authentication == "none" and declares_token)
    ):
        raise AccessPolicyError("access_policy_source_mismatch")
    return binding
