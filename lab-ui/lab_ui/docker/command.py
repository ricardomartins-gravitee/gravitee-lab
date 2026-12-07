"""Compose command spelling shared by the existing Lab and the Docker runtime provider."""


def compose_command(context=None):
    return ["docker", *(["--context", context] if context else []), "compose", "--progress", "plain"]
