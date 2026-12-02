#!/usr/bin/env spack-python
"""
Regenerate the buildcache view index for each stack with

    spack buildcache update-index --append-newer-than <run started> \
        --hashes-file <stack file> --name <stack> <mirror>

which writes the stack's specs plus the entries of the view's current index whose
spec manifest CI pushed after this run started, and those entries' dependencies.
spack writes the index conditionally on S3 and retries if CI wrote it in between.
Every hash the rebuilt stack views list is then added to the keep list, so the
prune can't delete a spec a view still lists. So is every hash listed by a view
that is left alone because it was updated recently.

It also empties the view index of every view that should no longer reference
specs in the mirror, so that pruning cannot leave it pointing at deleted
binaries (views that are already empty are left alone).

Before writing anything, it stops if any index in the mirror is in a format newer
than this spack writes (see check_index_formats). If update-index fails for a view,
the other stack views are still updated, no further view is emptied, and it then
fails so that the prune doesn't run.

Views it empties:
  - snapshot views (snapshots/...) that --snapshot-views does not list as
    unexpired; snapshots/develop-latest is kept only while every spec it lists
    survives the prune (see latest_snapshot_status)
  - any other view with no stack in this run that has not been updated
    for --retire-after-days (e.g. a stack removed from CI)

This script is meant to be run using:
    `spack python update_views.py --mirror <mirror> --keeplist <file> --run-started <time> --snapshot-views <file> <stack_file> [...]`
"""

import argparse
import contextlib
import json
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import sentry_sdk

import spack.binary_distribution as bindist
import spack.config
import spack.paths
import spack.spec
import spack.stage
import spack.util.web as web_util
from spack.enums import InstallRecordStatus
from spack.mirrors.utils import require_mirror_name
from spack.util import tty

LATEST_SNAPSHOT_VIEW = "snapshots/develop-latest"


class IndexFormatError(Exception):
    """An index in the mirror is in a format this spack can't write."""


class ViewUpdateError(Exception):
    """`spack buildcache update-index` failed for one or more views."""


sentry_sdk.init(
    # This cron job only runs every other day,
    # so just record all transactions.
    traces_sample_rate=1.0,
)


def manifest_hash(manifest: str) -> str:
    # The hash is the last "-" field of the manifest's file name
    return manifest.split("/")[-1].split("-")[-1].split(".")[0]


def buildcache_class():
    return bindist.get_url_buildcache_class(
        layout_version=bindist.CURRENT_BUILD_CACHE_LAYOUT_VERSION
    )


def prune_cutoff(url: str) -> float:
    """The time before which prune.py may delete specs that are not in the keep list.

    Mirrors spack.buildcache_prune.prune_buildcache: the top-level index's mtime,
    or now if the mirror has no top-level index.
    """
    stat = web_util.stat_url(buildcache_class().get_index_url(url))
    return stat[1] if stat is not None else time.time()


def update_index(args: List[str], dry_run: bool) -> None:
    """Run `spack buildcache update-index` with args, or print it on a dry run.

    Raises ViewUpdateError, with spack's last error line, if it fails.
    """
    subcommand = ["buildcache", "update-index", "-y", *args]
    printable = f"spack {shlex.join(subcommand)}"
    if dry_run:
        tty.info(f"Would run: {printable}")
        return
    command = [spack.paths.spack_script, *subcommand]
    last_line = last_error = ""
    with subprocess.Popen(command, stderr=subprocess.PIPE, text=True) as proc:
        # Pass stderr through as it arrives, remembering the last error line
        assert proc.stderr is not None
        for line in proc.stderr:
            sys.stderr.write(line)
            sys.stderr.flush()
            last_line = line.strip() or last_line
            if line.startswith("==> Error"):
                last_error = line.strip()
    if proc.returncode < 0:
        try:
            killed_by = signal.Signals(-proc.returncode).name
        except ValueError:  # e.g. Linux real-time signals have no name
            killed_by = f"signal {-proc.returncode}"
        raise ViewUpdateError(f"{printable} was killed by {killed_by}")
    if proc.returncode != 0:
        detail = last_error or last_line
        raise ViewUpdateError(f"{printable} exited with {proc.returncode}: {detail}")


def view_metadata(url: str, view: str):
    return bindist.MirrorMetadata(url, bindist.CURRENT_BUILD_CACHE_LAYOUT_VERSION, view)


def read_view_index(db, url: str, view: str) -> Tuple[bool, Optional[str]]:
    """Load the current index of a view into db.

    Returns whether the view has an index, and the ETag of its index manifest (None
    if the mirror doesn't report one, e.g. file://), for a conditional write.
    """
    metadata = view_metadata(url, view)
    try:
        bindist.BINARY_INDEX._fetch_and_cache_index(metadata, force=True)
    except bindist.BuildcacheIndexNotExists:
        return False, None
    with bindist.BINARY_INDEX.read_index(metadata) as f:
        db._read_from_stream(f)
    etag = bindist.BINARY_INDEX._local_index_cache[str(metadata)].get("etag")
    return True, etag


def listed_specs(db) -> Iterator[spack.spec.Spec]:
    """The specs a view index says are in the build cache.

    Skips dependencies the index knows about but doesn't provide.
    """
    for spec in db.query_local(installed=InstallRecordStatus.ANY):
        record = db.query_local_by_spec_hash(spec.dag_hash())
        if record and record.in_buildcache:
            yield spec


def list_view_indices(url: str) -> Dict[str, float]:
    """Map each view in the mirror to the mtime of its index manifest ("" is the top level)."""
    index = bindist.BuildcacheComponent.INDEX
    index_dir = "/".join(buildcache_class().get_relative_path_components(index)) + "/"
    manifests, _ = bindist.get_entries_from_cache(url, component_type=index)
    # .../v3/manifests/index/<view>/index.manifest.json
    return {
        m.partition(index_dir)[2].removesuffix("index.manifest.json").rstrip("/"): mtime
        for m, mtime in manifests.items()
    }


def index_records(url: str, view: str) -> List[dict]:
    """The blob records of a view's index manifest, one per index format."""
    manifest = json.loads(web_util.read_text(buildcache_class().get_index_url(url, view)))
    return manifest["data"]


def check_index_formats(url: str, views: Dict[str, float]) -> None:
    """Stop if any index in the mirror is in a format this spack doesn't know.

    Writing an index only replaces the index in the format this spack writes; an
    index in another format is kept (spack/spack#53094), and newer clients read
    the newest format they know. If CI runs a spack that writes a newer format than
    this one, that newer index would keep listing every spec this run prunes, for
    every client that reads it. So the pruner's spack must be at least as new as
    CI's.
    """
    known = buildcache_class().component_to_media_types(bindist.BuildcacheComponent.INDEX)
    unknown = {}
    for view in sorted(views):
        types = sorted({record["mediaType"] for record in index_records(url, view)} - set(known))
        if types:
            unknown[view or "(top-level)"] = types
    if unknown:
        details = "; ".join(f"{view}: {', '.join(types)}" for view, types in unknown.items())
        raise IndexFormatError(
            f"Index formats unknown to this spack (which writes {known[0]}) found in {url}: "
            f"{details}. Update the spack commit in images/ci-prune-buildcache/Dockerfile "
            "to one that writes the newest format; aborting before writing any index."
        )


def view_specs(url: str, view: str) -> Optional[List[spack.spec.Spec]]:
    """The specs a view lists, or None if the view has no index.

    The index read is the newest format this spack knows, which check_index_formats
    makes the format it writes.
    """
    with temporary_database() as db:
        found, _ = read_view_index(db, url, view)
        if not found:
            return None
        return list(listed_specs(db))


def latest_snapshot_status(
    url: str, survives_prune: Callable[[spack.spec.Spec], bool]
) -> Tuple[bool, str]:
    """Decide whether to keep the develop-latest view.

    The develop-latest view is only rewritten when snapshot views are created, so it
    can lag behind the develop-latest ref (it was frozen at develop-2026-10-19 while
    newer snapshots were taken). Rather than work out which snapshot it describes,
    check what matters: that every spec it lists survives the prune.

    Returns whether to keep the view, and why.
    """
    with temporary_database() as db:
        found, _ = read_view_index(db, url, LATEST_SNAPSHOT_VIEW)
        if not found:
            return True, "it has no index"
        stale: Optional[spack.spec.Spec] = next(
            (spec for spec in listed_specs(db) if not survives_prune(spec)), None
        )
    if stale is not None:
        return False, f"it lists {stale.name}/{stale.dag_hash()[:7]}, which the prune will delete"
    return True, "every spec it lists survives the prune"


@contextlib.contextmanager
def temporary_database():
    with tempfile.TemporaryDirectory(
        dir=spack.stage.stage_root(spack.config.CONFIG)
    ) as tmpdir:
        db = bindist.BuildCacheDatabase(tmpdir)
        db._write()
        yield db


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mirror",
        required=True,
        help="name of a configured mirror",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the update-index commands instead of running them",
    )
    parser.add_argument(
        "--keeplist",
        required=True,
        help="keep list passed to prune.py (written by fetch_keeplists.py); the "
        "hashes the stack views and recent views list are appended to it, and also "
        "written to view_keeplist.txt next to it",
    )
    parser.add_argument(
        "--run-started",
        type=float,
        required=True,
        help="when this run started, in seconds since the epoch; only view entries "
        "pushed after it are carried over",
    )
    parser.add_argument(
        "--snapshot-views",
        required=True,
        help="JSON file listing the unexpired snapshot views (written by fetch_keeplists.py)",
    )
    parser.add_argument(
        "--retire-after-days",
        type=int,
        default=14,
        help="empty a non-snapshot view with no stack in this run once it has not "
        "been updated for this many days (default: %(default)s)",
    )
    parser.add_argument(
        "stack_files",
        nargs="+",
        help="files listing a stack's spec hashes, one per line (written by "
        "fetch_keeplists.py); each file name without .txt is the view name",
    )
    args = parser.parse_args()

    mirror = require_mirror_name(args.mirror)
    url = mirror.push_url

    tty.info(f"Listing spec manifests in {url}...")
    manifest_to_mtime, _ = bindist.get_entries_from_cache(
        url, component_type=bindist.BuildcacheComponent.SPEC
    )
    manifests = list(manifest_to_mtime.keys())
    tty.info(f"Found {len(manifests)} spec manifests")

    # What prune.py will keep: specs in the keep list, plus specs whose manifest is
    # newer than its cutoff
    keep = set(pathlib.Path(args.keeplist).read_text().split())
    pruned_before = prune_cutoff(url)
    hash_to_mtime = {manifest_hash(m): mtime for m, mtime in manifest_to_mtime.items()}

    def manifest_exists(spec: spack.spec.Spec) -> bool:
        manifest_url = buildcache_class().get_manifest_url(spec, url)
        return web_util.stat_url(manifest_url) is not None

    def survives_prune(spec: spack.spec.Spec) -> bool:
        spec_hash = spec.dag_hash()
        if spec_hash in keep:
            return True
        if spec_hash in hash_to_mtime:
            # spack prunes objects modified at or before its cutoff
            return hash_to_mtime[spec_hash] > pruned_before
        # Not in the listing: pushed since then, or already gone from the mirror
        return manifest_exists(spec)

    tty.info(f"Listing view indices in {url}...")
    views = list_view_indices(url)
    check_index_formats(url, views)

    # A failed view doesn't stop the others; the run fails at the end instead
    failures: List[str] = []

    def update_view(view: str, update_args: List[str]) -> None:
        try:
            update_index(update_args, args.dry_run)
        except ViewUpdateError as e:
            tty.error(f"Updating view index {view} failed; continuing with the other views: {e}")
            failures.append(view)

    stacks = {pathlib.Path(f).name.removesuffix(".txt"): f for f in args.stack_files}
    for view, stack_file in stacks.items():
        if not pathlib.Path(stack_file).read_text().split():
            tty.warn(f"No specs found for view {view}; keeping only entries pushed during the run")
        if not args.dry_run:
            tty.info(f"Updating view index {view}...")
        update_view(
            view,
            [
                "--append-newer-than",
                str(args.run_started),
                "--hashes-file",
                stack_file,
                "--name",
                view,
                args.mirror,
            ],
        )

    # Views with no stack in this run, but updated recently, are left as they are
    retire_before = time.time() - args.retire_after_days * 24 * 60 * 60
    recent = [
        view
        for view, mtime in views.items()
        if view and view not in stacks and not view.startswith("snapshots/")
        and mtime >= retire_before
    ]
    # Read once: used for the keep list and to log them (None: deleted since listing)
    recent_specs = {view: view_specs(url, view) for view in recent}

    # Keep everything the views that stay in use list: stack views keep old
    # dependencies of entries CI pushed during the run, and recent views aren't rebuilt
    if args.dry_run:
        tty.info("Would add the hashes the stack views and recent views list to the keep list")
    else:
        updated = [view for view in stacks if view not in failures]
        listed = {s.dag_hash() for view in updated for s in view_specs(url, view) or []}
        listed.update(s.dag_hash() for specs in recent_specs.values() for s in specs or [])
        added = sorted(listed - keep)
        keeplist = pathlib.Path(args.keeplist)
        with keeplist.open("a") as f:
            f.writelines(h + "\n" for h in added)
        # Also on their own, so the uploaded keep list shows where they came from
        keeplist.with_name("view_keeplist.txt").write_text("".join(h + "\n" for h in added))
        keep.update(added)
        tty.info(
            f"Added {len(added)} hashes the stack views and recent views list to the "
            f"keep list ({len(keep)} hashes in all)"
        )

    # Empty the view indices that should no longer reference specs in the mirror
    snapshots = json.loads(pathlib.Path(args.snapshot_views).read_text())
    unexpired = set(snapshots["unexpired"])

    for view, mtime in sorted(views.items()):
        if not view or view in stacks or view in unexpired:
            continue

        if view == LATEST_SNAPSHOT_VIEW:
            keep_latest, reason = latest_snapshot_status(url, survives_prune)
            if keep_latest:
                tty.info(f"Leaving view index {view}: {reason}")
                continue
        elif view.startswith("snapshots/"):
            reason = "expired snapshot"
        elif mtime < retire_before:
            reason = f"no stack in this run, not updated for {args.retire_after_days} days"
        elif not recent_specs.get(view):
            # Includes views this pruner emptied recently
            tty.debug(f"View index {view} is empty or gone; no stack in this run")
            continue
        else:
            tty.info(
                f"Leaving view index {view}: no stack in this run, but updated in the "
                f"last {args.retire_after_days} days (its specs are in the keep list)"
            )
            continue

        specs = view_specs(url, view)
        if specs is None:
            tty.info(f"Leaving view index {view}: it was deleted during the run")
            continue
        if not specs:
            tty.debug(f"View index {view} is already empty ({reason})")
            continue

        if failures:
            # Nothing is pruned this run, so there's no reason to empty it yet
            tty.info(f"Not emptying view index {view} ({reason}): an earlier view update failed")
            continue

        if args.dry_run:
            tty.info(f"Would empty view index {view} ({reason})")
        else:
            tty.info(f"Emptying view index {view} ({reason})...")
        update_view(view, ["--force", "--hashes-file", os.devnull, "--name", view, args.mirror])

    # Stop before the prune: a view that wasn't updated may list specs it would delete
    if failures:
        raise ViewUpdateError(
            f"Could not update view indices: {', '.join(failures)}. Not pruning."
        )
