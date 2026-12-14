# Maintaining the repository

For the people who own the repository: moving or forking it, the one-time GitHub settings, and the pins to review by
hand. Contributors do not need this page: they read [CONTRIBUTING.md](../CONTRIBUTING.md).

## Moving or forking the repository

The owner and the repository name appear in clone and image addresses, in the documentation, and in the Lab UI.
`NOTICE` keeps the initial repository on purpose: its attribution term requires it. This sweep rewrites every other
file, this page included. Replace `OWNER/REPO` with the new owner and repository in lowercase, because image names must
be lowercase:

```bash
git grep -l 'gravitee-io-labs/gravitee-lab' -- . ':!NOTICE' | xargs sed -i.bak 's|gravitee-io-labs/gravitee-lab|OWNER/REPO|g'
```

```bash
find . -name '*.bak' -not -path './.git/*' -delete
```

A catalog pins the Lab by the commit of a release (`lab.ref` in its `.github/standard.json`, a commit that a tag `vX.Y.Z` or
`vX.Y.Z-rev.N` on `main` names: SD11), and its CI fetches that commit. When the history of this repository is rewritten or the repository is moved, the
pins point at nothing: move them to a release of the new history, `python3 lab-ui/catalog.py upgrade --fleet OWNER --lab-ref COMMIT`,
which opens a pull request on each catalog of the owner.

Then do these one-time steps on GitHub:

1. Make the `ghcr.io` packages public, so that `always` pull policies work without a login.
2. Enable branch protection on `main`: require a pull request and the CI jobs, `E2E result` among them ([End-to-end runs](#end-to-end-runs)).
3. Enable private vulnerability reporting (Settings > Code security), which [SECURITY.md](../SECURITY.md) relies on.
4. Enable secret scanning with push protection, and Dependabot alerts (Settings > Code security).
5. Require full-SHA pinning of actions, and approval of workflow runs from outside collaborators (Settings > Actions >
   General).
6. Delete the `ghcr.io` packages, Actions runs and caches that the repository does not use.
7. Name your maintainers in `.github/CODEOWNERS`, which the sweep leaves as it is, and decide on a code of conduct.
8. Check that the `REPOSITORY` constant in `lab-ui/web/js/dialogs/welcome.js` has the new address. The sweep rewrites it.

Set the repository Actions variable `PUBLISH_LAB_IMAGES` to `true` to publish a fork's seeder automatically when
its seeder changes on `main`. Run *Lab images* by hand from `main` for the first build or to retry a failed one.
The workflow pushes Linux AMD64 and ARM64 images to `ghcr.io/OWNER/REPO/seeder` using the workflow's own token.
Make that package public before using it without a registry login. Use the `sha-<short commit>` tag to choose a build.
Set `x-gravitee.seeder.published` in the fork's core Compose file to the package repository, without a tag.
The Lab UI picks the `source-<hash>` tag, which lets releases with identical seeder sources share a build.

## End-to-end runs

The **E2E** workflow starts the canary of the default catalog on the engine as a pull request leaves it, and every night on `main`. It proves
what the checks cannot: that the thing works. Its jobs and what they prove are in
[CONTRIBUTING.md](../CONTRIBUTING.md#what-ci-does). Two things need you, once.

### What it needs

1. **A CI license.** Make one for the purpose, not your own: short-lived, with the features the playgrounds need and no more, revocable
   alone, so that replacing it is a few minutes of work if it ever leaks. It reaches only the step that writes it to the runner's `.env`
   (a test of `.github/tests` keeps it so), and GitHub masks it in the logs.
2. **Two environments** (Settings > Environments), each with the secret `GRAVITEE_LICENSE`:
   - `e2e`: *Required reviewers* (maintainers; keep *Prevent self-review* on). Every job that runs the code of a pull request waits here.
     Leave the deployment branches unrestricted: a pull request runs on its merge reference, which a branch rule would refuse.
   - `e2e-nightly`: no reviewer, deployment branches limited to `main`. It runs the nightly job, which is the code of `main` alone.
   - Optionally, in both, `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (a read-only access token): Docker Hub counts what an address pulls
     and the runners share theirs, so that a heavy day can hit its limit.
3. **Actions settings** (Settings > Actions > General): *Require approval for all outside collaborators*, and leave *Send write tokens* and
   *Send secrets to workflows from pull requests* off. Keep the default workflow permission at *Read repository contents*.
4. **Branch protection** on `main`: require two checks, `CI result` and `E2E result`. `CI result` passes when every job of the CI
   workflow ended in success. `E2E result` fails when anything ended wrong, passes when there was nothing to try (documentation, say),
   and waits while a maintainer has not approved.
5. **`.github/CODEOWNERS`** sends at least `.github/`, `docker-compose.yml`, `seeder/`, `lab-ui/` and `Makefile` to the maintainers, so
   that a change to what runs with the license is read by one of them.
6. **The catalog to try**: the repository variable `CATALOG_REPOSITORY` (`owner/name`), without which nothing is tried, and `CATALOG_REF`
   for a known-good commit. While that catalog is private, the repository secret `CATALOG_DEPLOY_KEY`, a read-only deploy key of it.

A runner has 4 CPUs and 16 GB of memory in a public repository, enough for the playgrounds that ask for 10 GB. Disk is the tighter limit:
the job removes what the runner comes with and the lab does not use before it starts. If a job runs out of one or the other, use a larger
runner for the `e2e` job (`runs-on`).

### Approving a run

A pull request from this repository's own branches starts the jobs by itself, and the `e2e` jobs wait: open the run, *Review deployments*,
choose `e2e`, approve. **Read what you approve first**: the items, their Dockerfiles, seeds and Compose files, and the changes to `.github/`,
the `Makefile`, `seeder/` and `lab-ui/`. The workflow file a run uses is the one of the pull request, so a change to it is a change to
what runs with the license. Approving all the waiting jobs of a run takes one click.

A fork's pull request gets the jobs that need no secret. For the rest, after you have read it: Actions > E2E > *Run workflow* on `main`,
with its number and the commit you read, and again, after reading them, for any commit the author pushes later. Never push a fork's commit
to a branch of this repository: a push runs every workflow in it with the secrets. To try `main` or another branch of this repository, run
it there and leave the number empty. *Items* is `canary`, or items as `kind:id` separated by spaces.

### Reading a result

The page of a job lists what was tried and how long each step took, and under a failure the log of each container that was not up. An item
that cannot be tried in CI (it needs a setting only a person gives, a token for instance) says *not tried*, with a warning: try it by hand.
A night that fails opens an issue with the label `e2e-nightly`, or adds to the one that is open; the next night that passes closes it,
with a link to its run. The usual causes are a moving tag that changed (`latest`, `amp-demo-latest`), a product release that changed an
API a seed calls, and a registry that was down: the log says which.

## Publishing a version

Upstream, every merge to `main` is a version: the *Release* workflow tags the merge `vX.Y.Z` and publishes its release on GitHub,
with the pull requests merged since the version before. The Lab UI of every clone sees it at its next check and offers the update. Name
each pull request for the people who read it there: its title is a line of what the version changes.

The *Release* workflow does not run on a fork. A fork uses the upstream tag alone, such as `v1.20.15`, only when its release
commit is the same commit as that upstream release. With fork-only commits, use `v1.20.15-rev.1`, then `v1.20.15-rev.2`.
After merging a newer upstream release, use its bare tag if no fork-only commits remain, or start again at `v1.20.16-rev.1`
if they do. Keep the upstream tag on its original commit: do not move it to a fork commit. Revisions start at 1, have no
leading zeros or spaces, and sort after their parent and before the next upstream release: `v1.20.15-rev.9` is before
`v1.20.16`. An untagged fork commit is not a release. Catalog releases keep their own `vX.Y.Z` format.

Before merging, give the pull request the label of the number it raises:

| Label | Raises | For |
| --- | --- | --- |
| `major` | `2.0.0` | An update that needs a person to do something by hand |
| `minor` | `1.1.0` | A new feature |
| `catalog-format` | `1.1.0` | Something catalogs can use: a key, a label, a seed folder, a core service ([the contract](contract.md)) |
| none | `1.0.1` | A fix, and anything else |

A pull request that adds something catalogs can use gets `catalog-format`, with `major` too when it also needs people to act.
Its release lists it under *For catalogs*: that section is what a catalog may use from that version on, and an author who uses it
moves the catalog's pin to that release with `catalog.py upgrade --lab-ref latest`. GitHub lists a pull request under the first
section whose label it has, and only there: one labeled `major` and `catalog-format` is under *Changes that need you to do
something*, which comes first so that what needs people to act is never missed. Its title then says what catalogs can use.

When several pull requests are merged while a release is still running, the next release counts them all and raises the highest
number their labels ask for. A run that runs again does no harm: a commit that a version holds makes no second one, and
the release of a tag that has none is made then. The upstream workflow numbers only `vX.Y.Z`; the Lab also recognizes fork
releases `vX.Y.Z-rev.N`. A tag of another form (`v1.6.0-rc1`) is left alone. A tag is never moved once pushed: a clone that
updated to it keeps it, and the Lab UI offers only the tags that are on `main`.

The workflow pushes the tag with a deploy key, since the token of a workflow cannot be let past a ruleset. Set it up once:

1. **The key**: an SSH key made for the purpose (`ssh-keygen -t ed25519 -N "" -f release`), its public half added under
   Settings > Deploy keys with *Allow write access*, its private half as the secret `RELEASE_DEPLOY_KEY` of the environment
   `publish`, then both files deleted. Only the step that pushes the tag reads it (a test of `.github/tests` keeps it so).
2. **Two tag rulesets** on every tag: `catalog-tags` forbids deleting or moving a tag, with administrators alone as bypass, and
   `release-tags` forbids creating one, with administrators and deploy keys as bypass.
3. **The labels** `major`, `minor` and `catalog-format`.

To replace the key, make a new one, set the secret again and delete the old deploy key: nothing else changes.

### Syncing upstream releases into a fork

**Fork upstream sync** checks for published stable upstream releases daily at 05:37 UTC. Run it manually with **Preview**
to inspect the merge without publishing a branch. The workflow runs on the fork's default `main` branch.

The update starts from fork `main` and merges the upstream release commit. This keeps both histories and carries the
fork changes already on `main` forward. Review CI and the resulting files and **create a merge commit** when accepting
the PR. Squashing or rebasing the PR loses the upstream ancestry the next sync and the fork release planner rely on.
Keep feature branches and upstream drafts separate until their changes are ready for the fork.

Conflicts are listed in a failed run's summary. Resolve those on a branch based on current fork `main`, merge the
reported upstream tag there, and open a fork PR. The workflow uses one branch per release and respects previously
opened or dismissed PRs. Fork version publication still goes through **Fork release**, described below.

The schedule can preview updates using the read-only GitHub token. To publish the branches and open PRs automatically,
set a repository secret named `FORK_SYNC_TOKEN`. Use an expiring fine-grained token limited to this fork, with Contents,
Pull requests and Workflows write access. Workflows access lets GitHub accept upstream changes to workflow files. Only
the sync step uses this credential. An explicit **Preview** run stays read-only even when the secret exists. Enable the
scheduled workflow in Actions if GitHub disabled scheduled runs for the fork.

### Releasing a fork

Use the **Fork release** workflow on the fork's `main`. It is separate from the upstream **Release** workflow and never runs
on a merge by itself. Start with **Publish the previewed release** off: the run's summary shows the proposed tag, upstream
parent, exact commit and release notes. This preview writes no tag or GitHub release.

The workflow reads the fork's parent repository from GitHub and fetches its tags into a separate namespace. It selects the
newest upstream release on upstream `main` that the fork contains. That exact commit uses the bare upstream tag. Any fork
changes use `-rev.N`, starting at 1 for each parent, one number per release. A retry of a tagged commit reuses that tag; an
existing number is never reused for another commit. A bare fork tag that does not match its upstream commit stops the run.

After reviewing the preview and waiting for CI to pass, run it again with **Publish the previewed release** on and paste the
full commit SHA from the preview into **Full main commit SHA**. Publishing refuses if `main` moved or a tag names another
commit. It creates an annotated tag and a normal GitHub release, even though the revision suffix resembles a prerelease.
If a run stops after tagging, run it again for the same commit to finish its release.

Only the publishing job enters the `publish` environment and requests `contents: write`; it uses GitHub's workflow token,
not the upstream workflow's deploy key. Existing environment and tag protections still apply: a ruleset that refuses that
token will refuse publication. The workflow never bypasses protections or moves or deletes a tag.

An older Lab UI recognizes only bare upstream tags. After this change reaches the fork's `main`, update an existing fork
clone with Git and restart its Lab UI once; it then discovers revision tags through the usual update check. This changes no
running containers or data. A fresh clone of a fork release already has that support.

#### Updating the Ricardo catalog pins

After a successful publish on `ricardomartins-gravitee/gravitee-lab`, the release workflow updates the Lab pin and managed
files of Public Demos, Private Demos, and Experiments. Each catalog has its own job. An open `lab/pin-v…` PR from the
catalog's own repository gets the new commit, retaining edits already on its branch. A catalog that needs a PR gets a new
one for the release. GitHub signs the pin commit through the catalog's GitHub App. The workflow checks the signature
before updating the pin branch. Each catalog's PR event starts its CI, and the release summary links both.
Review and merge the PR in the catalog after CI passes.

To enable this once, install a private GitHub App on the three catalog repositories. Grant it **Actions** read access
and **Contents**, **Pull requests**, and **Workflows** write access. In the fork's `catalog-pins` Actions environment,
save the app's client ID as the variable `CATALOG_PIN_APP_CLIENT_ID` and its private key as the secret
`CATALOG_PIN_APP_PRIVATE_KEY`. The workflow creates a separate token for each catalog.

If a catalog job fails after publishing, rerun the failed job from Actions. If a branch conflict or catalog-specific
compatibility check needs attention, resolve it in that catalog's PR. Publishing the release has already succeeded.

## Pins to review by hand

Dependabot updates the actions, the Python requirements and the Dockerfiles. A few pins sit in text it does not read:
the header of `.github/workflows/ci.yml` lists them.

## Gravitee versions

The core runs the latest Gravitee release by default, so that a first start shows no update on the Dashboard. Gravitee's own
images follow its releases as soon as they are out. The defaults of the core's databases (MongoDB, Elasticsearch, Redis) are
reviewed by hand ([Pins to review by hand](#pins-to-review-by-hand)). The images of the Dockerfiles, the actions and the Python
requirements wait a week (Dependabot's `cooldown`), the usual time a release published to do harm is withdrawn.

Every morning, the workflow *Gravitee versions* compares the defaults of `docker-compose.yml` with the releases on Docker Hub
that every image of a default's variable has (the gateway's `-debian` image too), as the Images page offers them. A newer one
opens an issue with the label `gravitee-versions`, or updates the one that is open; the issue closes by itself once the
defaults are the latest. To follow a release:

1. Raise the default in `docker-compose.yml`.
2. Start the platform on it, then each playground of the catalogs, and move their `x-gravitee.tested` sets to it.
