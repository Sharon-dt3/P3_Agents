"""Where credentials come from. Nothing in the repo, the config files or the logs holds a credential: a config names a secret, and this finds it.

Today the only provider reads environment variables, which is what local work and a first deployment use. The interface is
small on purpose so an AWS Secrets Manager provider can replace it without touching a connector.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Protocol


class MissingSecretError(Exception):
    """A secret a connector needs is not set. The message names the secret, never a value."""


class SecretProvider(Protocol):
    def get(self, name: str) -> str: ...


class EnvSecretProvider:
    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self._environ = os.environ if environ is None else environ

    def get(self, name: str) -> str:
        value = self._environ.get(name, "").strip()
        if not value:
            raise MissingSecretError(f"the secret {name} is not set (put it in .env or the environment)")
        return value
