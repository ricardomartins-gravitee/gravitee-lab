# Use runtime providers

The first runtime interface is available in the Lab command. It is opt-in. The normal Lab UI, local Core, catalog
installation, and existing Compose commands keep their behavior. Runtime deployments have their own records in
`.lab/deployments`, independent of the project's normal resources. Use a separate target and runtime record for each
deployment. Changing the default Docker context or the current Kubernetes context does not move a recorded deployment.

A provider implements target checks, planning, startup, inspection, logs, stop, and confirmed removal. It declares optional
capabilities such as Kubernetes port forwarding. The Lab command keeps a resolved plan and the engine or namespace identity.
It refuses to use a different target if the selected connection is changed or the namespace is replaced after planning.
Only the built-in Docker and Kubernetes providers are available. Local and remote describe a connection, not a provider.
Remote file staging, Podman, catalog-managed native manifests and third-party provider loading are outside this milestone.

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
