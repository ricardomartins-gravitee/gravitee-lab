# Use runtime providers

Runtimes is opt-in. Shared, Sandboxes, catalog installation, and existing Compose commands keep their behavior.
Runtime deployments have their own records in `.lab/deployments`, independent of the project's normal resources.
Each deployment keeps the target it was planned against. Changing the default Docker or Kubernetes context does not
move an existing deployment.

A provider implements target checks, planning, startup, inspection, logs, stop, and confirmed removal. It declares optional
capabilities such as Kubernetes port forwarding. The Lab command keeps a resolved plan and the engine or namespace identity.
It refuses to use a different target if the selected connection is changed or the namespace is replaced after planning.
Only the built-in Docker and Kubernetes providers are available. Local and remote describe a connection, not a provider.
Podman, automatic Compose-to-Kubernetes conversion, and third-party provider loading are outside this milestone.

## Connect to a remote Docker host

The Lab uses local Docker automatically for Shared and Sandboxes. To add another host, configure an SSH Docker context
using a trusted host key and noninteractive SSH authentication. The remote account must be able to use its default Docker
socket. For example:

```sh
docker context create demo-vm --docker host=ssh://demo@demo.example
```

Open **Configure > Runtimes**, choose **Add target**, select the SSH Docker context, and choose **Save and test**.
This does not switch Docker's active context. The Lab rejects an SSH target that points back at a known local engine.

## Run a Compose playground on remote Docker

Open the source playground's **More > Run on…** dialog, select the target, and choose **Start**. Open a running service
from the same dialog. The Lab publishes each supported port on the remote host's loopback and opens an SSH tunnel from
your machine when you choose **Open**. **Stop** keeps the deployment and its private volumes. Use **Delete deployment**
after stopping it to review and remove the remote containers, volumes, networks, and staged files.

This first workflow supports self-contained Compose playgrounds with prebuilt images, default Compose settings, private
volumes, and HTTP services published on IPv4 loopback. The Lab copies only regular, read-only bind-mounted files inside
the playground folder, up to 16 MB total, to a private directory on the host. It does not read local `.env` settings
into the deployment, mount credential files, start the shared Core on the host, or build images there. A playground
that needs the Core or catalog dependencies still runs through its normal **Start** action.

Try the pilot with the `remote-hello` Compose fixture in `lab-ui/tests/runtimes/fixtures`. Put the fixture folder in a
test Lab's Personal playgrounds, start it on a test SSH context, and open its HTTP service. The heading on the page
comes from the copied bind-mounted file. Stop and delete the test deployment from the dialog.

## Add and test a Kubernetes target

Open **Configure > Runtimes**, choose **Add target**, and select Kubernetes. Enter a local kubeconfig path, a context
from `kubectl --kubeconfig PATH config get-contexts`, and an existing namespace. The Lab stores the connection details
in `.lab/runtime-targets.json` without copying kubeconfig credentials. The test reads the selected namespace and supports
kubeconfigs without credential plugins. Use the runtime command to deploy Kubernetes bundles.

## Plan a deployment

Choose a directory of workload inputs you trust. Runtime bundles are explicit inputs to this command, not a new catalog
format. They do not replace or translate the catalog's Compose files.

- **Docker** uses a local Docker context and a bundle with a `compose.yml`. Use prebuilt images, project-owned volumes and
  bridge networks, and published ports that bind to loopback. A host file must be read-only and within the bundle.
- **Kubernetes** uses an existing namespace plus an explicit kubeconfig and context. Use a `kubernetes.json` bundle with a
  Kubernetes List or an array of native objects. You can render a pinned Helm chart and convert its output to JSON before
  planning. The first provider accepts Deployments, StatefulSets without claim templates, Jobs, ClusterIP Services with
  selectors, ConfigMaps and explicit persistent volume claims. It does not install a chart, create a namespace, grant roles,
  or manage an existing Helm or GitOps deployment.

```sh
gravitee-lab runtime plan --provider docker --context desktop-linux ./bundle
gravitee-lab runtime plan --provider kubernetes --kubeconfig ./proof.kubeconfig --context kind-lab \
  --namespace playground ./bundle
```

Review the target and resources returned by **plan**. The plan is private and includes the resolved configuration. Do not
publish or commit it. Starting it uses those inputs. A change to a read-only Docker bind input requires a new plan.

## Run and remove a deployment

Use the deployment ID returned by `plan`:

```sh
gravitee-lab runtime start DEPLOYMENT
gravitee-lab runtime inspect DEPLOYMENT
gravitee-lab runtime logs DEPLOYMENT SERVICE
```

Docker inspection shows published loopback ports. For a Kubernetes Service, use `gravitee-lab runtime forward DEPLOYMENT
SERVICE SERVICE_PORT --local LOCAL_PORT` and leave that terminal open while you use the endpoint.

Stop keeps volumes and files. Kubernetes scales its managed controllers to zero, and a completed seed Job remains in place.
Wait for an active seed before stopping. Use the removal preview to see exactly what would be deleted. The confirmation
applies to that deployment and that inventory. Removal does not delete a namespace or prune a Docker engine.

```sh
gravitee-lab runtime stop DEPLOYMENT
gravitee-lab runtime remove DEPLOYMENT
gravitee-lab runtime remove DEPLOYMENT --confirm FINGERPRINT
```

## Run the disposable Gravitee proof

The same small API fixture runs on both providers. It imports and starts a keyless API, makes a real request through the
gateway to its private backend, checks the seed log, and exercises stop and confirmed cleanup. The Kubernetes proof also
creates a neighboring object and verifies its identity and data after runtime cleanup.

Use Python with the seeder test dependencies, a local Docker context, and, for Kubernetes, a **disposable kind cluster**
with an explicit kubeconfig and the official APIM Helm chart archive at version 4.14.4.

```sh
python3 lab-ui/tests/runtimes/proof.py --provider docker --context desktop-linux
python3 lab-ui/tests/runtimes/proof.py --provider kubernetes --context kind-lab \
  --kubeconfig /path/to/disposable-kubeconfig --chart /path/to/apim-4.14.4.tgz
```
