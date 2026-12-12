"""`catalog.py ci run [PATH] [--all] [--app NAME]`: the local runner behind `make ci`. It runs on a person's
machine what the CI of a catalog runs without a license, in the order CI runs it, on the architecture of this machine:

    plan        the units changed since `origin/main` (`--all` for every unit)
    manifests   every image they pull exists in its registry
    build       the apps of those units, for this machine's architecture
    test        the tests of each app in its image, offline (`--app NAME`: that app alone)
    smoke       what does not need the platform starts and answers
    scan        the images the build made have no critical flaw that has a fix
    gitleaks    the secrets of every commit since the base, where Docker can run the pinned container

(`make ci` runs `check` first.) The plan is the CI's own function with the same inputs, so the units a person builds before the
push are the units the pull request will build; the one difference is the architecture, which here is the machine's.

A scan that cannot run here because Docker is not installed or not running is **said and skipped, never silent**, with that
reason, and a run that skipped something does not say it is all good; the scan that cannot run for any other reason (a base git
does not know, a container that failed, a report that is not JSON) is a stage that could not run, with the stage's own words. A
stage the change does not ask for (no unit changed, or nothing in it builds: a README alone, or no app) is not asked, as CI does
not ask it, so that such a change can end in All good. A unit the trust policy refuses ends the run before anything is built (that
is what `check` is for); a build that fails ends the tests of that run (they would test an image that is not there).

The folder is read where it is, as `make check` reads it (a temporary project of this run in which it is linked: nothing is linked
into the Lab and nothing of it is written), so `make ci` needs no `make dev` first; the catalogs it includes from have to be the
Lab's own, installed or linked.

Exit 0 every stage that ran passed (the skipped ones are listed), 1 one of them found something to fix, 2 this machine cannot
run it.

Python 3.9 and later, standard library only."""

import io
import json
import os
import sys
from typing import Callable, Dict, List, NamedTuple, Optional

from .. import report, tree as trees
from . import SKIPPABLE, Usage, entry, host_platform, load, parsed, parser, refusals, stage_main
from . import plan as planning
from .build import app_of, specs_of

ORDER = ("manifests", "build", "test", "smoke", "scan", "gitleaks")
STAGE_OF = {"scan": "scan-built"}   # the stage word of a step whose name here is shorter
SCANS = ("scan", "gitleaks")   # the steps that run a pinned container: one this machine cannot run is a skip, with its reason


class Step(NamedTuple):
    """How a stage ended in this run: `state` is passed, failed, error (this machine cannot run it), skipped (it cannot run here,
    or has no image to work on) or absent (the change does not ask for it)."""
    name: str
    state: str
    note: str = ""


def stage_function(name: str, stages: Optional[Dict[str, Callable]] = None) -> Callable:
    """The `main` of a stage (a step of this run, or the stage word it stands for)."""
    return stages[name] if stages and name in stages else stage_main(STAGE_OF.get(name, name))


def units_with_app(units, root: str, name: str, lab=None) -> List[str]:
    """The keys of the loaded units that build an app of this name."""
    specs, _, _ = specs_of(units, host_platform(), root, lab, local=True)
    return sorted({spec.unit for spec in specs if app_of(spec.context) == name})


@entry
def main(argv, out, err, **seams) -> int:
    found = parser("run", "Plan, manifests, build and test on this machine, as CI does.", ci=False)
    found.add_argument("--all", action="store_true", help="every unit, not only those changed since the base")
    found.add_argument("--app", default=None, help="build and test this app only (the folder of its build context)")
    args = parsed(found, argv)
    root = os.path.abspath(args.path)
    platform = host_platform()
    steps: List[Step] = []

    base, plan = _local_plan(root, platform, args.all)
    print("== plan", file=out)
    out.write("\n".join(planning.lines_of(plan)) + "\n")
    if plan.problems:
        out.write(report.render(plan.problems, "text"))
        steps.append(Step("plan", "failed"))
        return finish(steps, out)
    steps.append(Step("plan", "passed", f"{len(plan.units)} units"))
    loading, wanted = _load_local_units(plan, root, args.app, seams.get("lab"))
    if loading is not None and loading.refused:
        out.write(report.render(refusals(loading.refused, "tried"), "text"))
        steps.append(Step("units", "failed", "the trust policy refuses a unit: make check says why"))
        return finish(steps, out)
    if args.app and not wanted:
        raise Usage(f"no app named {report.printable(args.app)[:60]} in the units that changed (use --all for every unit)")
    if not plan.units:
        print("Nothing changed in a unit: there is nothing to check, build or start; the commits are still scanned.", file=out)
    units_json = json.dumps(wanted)
    stages = seams.pop("stages", None)
    app = ["--app", args.app] if args.app else []
    asked = {"manifests": [root, "--units", units_json],
             "build": [root, "--units", units_json, "--platform", platform, *app],
             "test": [root, "--units", units_json, *app],
             "smoke": [root, "--units", units_json],
             "scan": [root, "--units", units_json, *app],
             "gitleaks": [root, "--base", base]}
    package = sys.modules[__package__]
    before = package.LOADER

    def given(folder, wanted_names):
        """The one reading, given to every stage for the units it asks for (none is refused: a refusal ended the run above)."""
        keep = set(wanted_names)
        return package.Loading([each for each in loading.units if (each.kind, each.name) in keep], [])
    if loading is not None:
        package.LOADER = given
    try:
        steps.extend(_run_stages(plan, asked, out, err, stages, seams))
    finally:
        package.LOADER = before
    return finish(steps, out)


def _local_plan(root, platform, all_units):
    """Apply CI planning to the machine and its local change."""
    # plan: the CI's own function, on this machine's architecture
    tree = trees.FolderTree(root)
    repo = trees.is_repository(root)
    base = (trees.default_base(root) or "") if repo else ""
    reason = ""
    changed = None
    if not all_units:
        if not base:
            reason = "there is no origin/main to measure the change from" if repo else "this is not a git repository"
        else:
            changed = planning.changed_files(root, base, None)
            if changed is None:
                reason = "git could not say what changed"
    event = "workflow_dispatch" if all_units else "pull_request"
    return base, planning.compute(tree, event, changed, base, [platform], reason)


def _load_local_units(plan, root, app, lab):
    """Read the selected units once and apply the trust policy before opening any stage."""
    if not plan.units:
        return None, []
    names = [(kind, name) for kind, _, name in (key.partition(":") for key in plan.units)]
    loading = load(root, names)
    if loading.refused:
        return loading, []
    wanted = units_with_app(loading.units, root, app, lab) if app else [unit.key for unit in loading.units]
    return loading, wanted


def _stage_skip(name, plan, built):
    if name != "gitleaks" and not plan.units:
        return Step(name, "absent", "no unit changed")
    if name in ("build", "test", "scan") and not plan.compile:
        return Step(name, "absent", "the change builds nothing (a README alone, or no app)")
    if name in ("test", "scan") and not built:
        action = "test" if name == "test" else "scan"
        return Step(name, "skipped", f"the build did not end well, so there is no image to {action}")
    return None


def _run_stages(plan, asked, out, err, stages, seams):
    """Run the applicable stages in CI order, carrying the outcome of the build."""
    built = True
    for name in ORDER:
        skip = _stage_skip(name, plan, built)
        if skip:
            yield skip
            continue
        result = _run_stage(name, asked[name], out, err, stages, seams)
        if name == "build":
            built = result.state == "passed"
        yield result


def _run_stage(name, arguments, out, err, stages, seams):
    function = stage_function(name, stages)
    print(f"== {name}", file=out)
    said = io.StringIO() if name in SCANS else err
    code = function(arguments, out, said, **seams)
    why = not_here(said.getvalue()) if name in SCANS and code == 2 else None
    if said is not err and why is None:
        err.write(said.getvalue())
    if code == 0:
        return Step(name, "passed")
    if code == 1:
        return Step(name, "failed")
    if why:
        return Step(name, "skipped", why)
    return Step(name, "error", "this machine cannot run it")


def not_here(said: str) -> Optional[str]:
    """Why a stage that is not asked of a person's machine cannot run here, from the one line it wrote on exit 2, when it is one of
    the reasons that make it a skip (SKIPPABLE: no Docker, Docker not running); None for any other
    reason, which is shown as it was said."""
    for line in said.splitlines():
        if any(mark in line for mark in SKIPPABLE):
            return report.printable(line.partition("catalog.py ci: ")[2] or line)[:200]
    return None


def finish(steps: List[Step], out) -> int:
    """The last lines: what each stage did, and the exit code (2 for a stage this machine cannot run, 1 for one that found something)."""
    print("", file=out)
    width = max(len(each.name) for each in steps)
    for each in steps:
        mark = {"passed": "✓", "failed": "✗", "skipped": "-", "absent": "-", "error": "!"}[each.state]
        said = {"error": "could not run", "absent": "not asked"}.get(each.state, each.state)
        out.write(f"{mark} {each.name.ljust(width)}  {said}" + (f": {each.note}" if each.note else "") + "\n")
    failed = [each for each in steps if each.state == "failed"]
    skipped = [each for each in steps if each.state == "skipped"]
    errors = [each for each in steps if each.state == "error"]
    if failed:
        out.write(f"{len(failed)} stage{'s' if len(failed) != 1 else ''} to fix.\n")
    elif errors:
        out.write("Not everything could run on this machine.\n")
    elif skipped:
        out.write(f"{len(skipped)} stage{'s' if len(skipped) != 1 else ''} skipped.\n")
    else:
        out.write("All good\n")
    if failed:
        return 1
    if errors:
        return 2
    return 0
