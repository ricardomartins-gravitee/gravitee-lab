"""Docker and Compose command spelling shared by the Lab and the runtime provider."""


def docker_command(context=None, *, endpoint=None):
    connection = ["--host", endpoint] if endpoint else ["--context", context] if context else []
    return ["docker", *connection]


def compose_command(context=None, *, endpoint=None):
    return [*docker_command(context, endpoint=endpoint), "compose", "--progress", "plain"]
