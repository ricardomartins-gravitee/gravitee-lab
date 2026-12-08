"""The built-in providers shared by the CLI and the Lab UI."""

from .docker import Docker
from .kubernetes import Kubernetes

PROVIDERS = {"docker": Docker(), "kubernetes": Kubernetes()}
