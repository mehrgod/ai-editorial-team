"""Versioned Secrets Manager fake; never calls AWS."""

import json
from typing import Any, Callable


class VersionedSecretsManagerClient:
    def __init__(self, values: dict[str, Any]) -> None:
        self.versions = {"initial-version": values.copy()}
        self.current = "initial-version"
        self.labels: dict[str, str] = {}
        self.get_calls: list[str] = []
        self.put_calls: list[dict[str, Any]] = []
        self.stage_calls: list[dict[str, Any]] = []
        self.before_promote: Callable[[], None] | None = None

    @property
    def secret_payload(self) -> dict[str, Any]:
        return self.versions[self.current]

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:
        self.get_calls.append(SecretId)
        return {
            "SecretString": json.dumps(self.secret_payload),
            "VersionId": self.current,
        }

    def put_secret_value(
        self,
        SecretId: str,
        SecretString: str,
        ClientRequestToken: str | None = None,
        VersionStages: list[str] | None = None,
    ) -> dict[str, str]:
        self.put_calls.append({"SecretId": SecretId, "SecretString": SecretString})
        ClientRequestToken = (
            ClientRequestToken or f"direct-version-{len(self.put_calls)}"
        )
        self.versions[ClientRequestToken] = json.loads(SecretString)
        if VersionStages is None:
            self.current = ClientRequestToken
        else:
            for stage in VersionStages:
                self.labels[stage] = ClientRequestToken
        return {"VersionId": ClientRequestToken}

    def update_secret_version_stage(
        self,
        SecretId: str,
        VersionStage: str,
        RemoveFromVersionId: str,
        MoveToVersionId: str | None = None,
    ) -> None:
        self.stage_calls.append(
            {"stage": VersionStage, "from": RemoveFromVersionId, "to": MoveToVersionId}
        )
        if VersionStage == "AWSCURRENT":
            callback, self.before_promote = self.before_promote, None
            if callback is not None:
                callback()
            if self.current != RemoveFromVersionId:
                raise RuntimeError("AWSCURRENT changed concurrently")
            assert MoveToVersionId is not None
            self.current = MoveToVersionId
        else:
            assert self.labels[VersionStage] == RemoveFromVersionId
            del self.labels[VersionStage]

    def concurrent_update(self, values: dict[str, Any]) -> None:
        self.versions["concurrent-version"] = {**self.secret_payload, **values}
        self.current = "concurrent-version"
