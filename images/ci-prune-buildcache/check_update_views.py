"""End-to-end checks of update_views.py against a local file:// mirror.

Runs real spack commands: it installs zlib, xz and gnuconfig into a temporary
store, pushes them to a temporary mirror, builds views with `spack buildcache
update-index`, sets spec manifest times with os.utime, then runs update_views.py
and checks the views, the keep list and the logs. Takes a few minutes.

Needs a spack with `update-index --hashes-file` and `--append-newer-than` (the
commit pinned in the Dockerfile) as `spack` on PATH. Run it from this directory
with the image's Python environment, so that update_views.py can import its
dependencies:

    uv run python check_update_views.py

Everything is created in a temporary directory, which is removed unless a check
fails. Your spack configuration, cache and store are not touched; if the spack
checkout's own config sets install_tree or misc_cache, the check stops instead.
"""

import functools
import glob
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

SCRIPT = pathlib.Path(__file__).with_name("update_views.py")
NOW = time.time()
DAY = 24 * 60 * 60

T = pathlib.Path(tempfile.mkdtemp(prefix="check-update-views-"))
M = T / "mirror"
ENV = {
    **{k: v for k, v in os.environ.items() if k != "SPACK_DISABLE_LOCAL_CONFIG"},
    "SPACK_USER_CONFIG_PATH": str(T / "config"),
    "SPACK_USER_CACHE_PATH": str(T / "cache"),
}
results = []


def sh(*args, check=True):
    out = subprocess.run(args, text=True, capture_output=True, env=ENV)
    if check and out.returncode != 0:
        sys.exit(f"{' '.join(args)} failed:\n{out.stdout}{out.stderr}\nKept {T}")
    return out


def spack(*args, check=True):
    return sh("spack", *args, check=check)


def check(label, ok, detail=""):
    results.append(ok)
    print("PASS" if ok else "FAIL", label, detail if not ok else "", flush=True)


@functools.cache
def tree(name):
    """Hashes of name and its dependencies, except externals (which aren't pushed)."""
    out = spack("find", "-d", "--format", "{hash} {external}", name).stdout.splitlines()
    return {line.split()[0] for line in out if line.strip() and line.split()[1] == "False"}


def manifest(name):
    pattern = f"{M}/v3/manifests/spec/{name}/*-{HASHES[name]}.spec.manifest.json"
    return glob.glob(pattern)[0]


def index_manifest(view):
    return M / "v3/manifests/index" / (f"{view}/" if view else "") / "index.manifest.json"


def listed(view):
    """Hashes a view's index lists as in the build cache."""
    m = json.loads(index_manifest(view).read_text())
    record = next(r for r in m["data"] if r["mediaType"].endswith("v9+json"))
    blob = glob.glob(f"{M}/blobs/sha256/*/{record['checksum']}")[0]
    installs = json.loads(pathlib.Path(blob).read_text())["database"]["installs"]
    return {h for h, r in installs.items() if r.get("in_buildcache")}


def make_view(view, names):
    """Write a view as CI might have left it."""
    hashes_file = T / "view-hashes.txt"
    hashes_file.write_text("".join(HASHES[n] + "\n" for n in names))
    spack(
        "buildcache",
        "update-index",
        "-y",
        "--force",
        "--hashes-file",
        str(hashes_file),
        "--name",
        view,
        "demo",
    )


def set_times():
    """Every spec manifest is old except xz's; the prune's cutoff is a day ago."""
    for m in glob.glob(f"{M}/v3/manifests/spec/**/*.spec.manifest.json", recursive=True):
        os.utime(m, (NOW - 10 * DAY, NOW - 10 * DAY))
    os.utime(manifest("xz"), (NOW, NOW))
    os.utime(index_manifest(""), (NOW - DAY, NOW - DAY))


def index_mtimes():
    root = M / "v3/manifests/index"
    return {
        str(p.relative_to(root)): p.stat().st_mtime_ns for p in root.rglob("index.manifest.json")
    }


def run(stacks, keep=(), unexpired=(), retire_days=14, dry=False, raw=None):
    """Run update_views.py; stacks maps a view to package names, raw to file contents."""
    stacks_dir = T / "stacks"
    shutil.rmtree(stacks_dir, ignore_errors=True)
    stacks_dir.mkdir()
    for view, text in (raw or {}).items():
        (stacks_dir / f"{view}.txt").write_text(text)
    for view, names in stacks.items():
        hashes = set().union(*(tree(n) for n in names)) if names else set()
        (stacks_dir / f"{view}.txt").write_text("".join(h + "\n" for h in sorted(hashes)))
    (T / "keeplist.txt").write_text("".join(HASHES[n] + "\n" for n in keep))
    (T / "view_keeplist.txt").unlink(missing_ok=True)
    (T / "snapshot_views.json").write_text(json.dumps({"unexpired": list(unexpired)}))
    out = sh(
        "spack",
        "python",
        str(SCRIPT),
        "--mirror",
        "demo",
        "--keeplist",
        str(T / "keeplist.txt"),
        "--run-started",
        str(NOW - 3600),
        "--snapshot-views",
        str(T / "snapshot_views.json"),
        "--retire-after-days",
        str(retire_days),
        *(["--dry-run"] if dry else []),
        *sorted(str(f) for f in stacks_dir.iterdir()),
        check=False,
    )
    out.text = out.stdout + out.stderr
    return out


def kept():
    return set((T / "keeplist.txt").read_text().split())


try:
    help_text = spack("buildcache", "update-index", "--help", check=False).stdout
except FileNotFoundError:
    help_text = ""
if "--hashes-file" not in help_text or "--append-newer-than" not in help_text:
    shutil.rmtree(T)
    sys.exit("No spack on PATH with update-index --hashes-file and --append-newer-than")

print(f"Working in {T}")
print("Installing zlib, xz and gnuconfig...", flush=True)
settings = {"install_tree:root": T / "store", "misc_cache": T / "misc-cache"}
for key, path in settings.items():
    spack("config", "--scope", "user", "add", f"config:{key}:{path}")
    # A higher scope, such as etc/spack in the spack checkout, would override it
    value = spack("config", "get", "config").stdout
    if str(path) not in value:
        shutil.rmtree(T)
        sys.exit(f"This spack's own config sets config:{key}; the check would write there")
spack("install", "--fail-fast", "--no-cache", "zlib", "xz", "gnuconfig")
HASHES = {
    n: spack("find", "--format", "{hash}", n).stdout.split()[0]
    for n in ("zlib", "xz", "gnuconfig")
}
ZLIB = tree("zlib")

spack("mirror", "add", "--scope", "user", "--unsigned", "demo", M.as_uri())
spack("buildcache", "push", "--unsigned", "demo", "zlib", "xz", "gnuconfig")
spack("buildcache", "update-index", "demo")

print("Stack views")
make_view("stackA", ["zlib", "xz", "gnuconfig"])
set_times()
out = run({"stackA": ["zlib"]})
got, want = listed("stackA"), ZLIB | tree("xz")  # gnuconfig is a dependency of xz
check(
    "keeps the stack's specs, new CI entries and their dependencies",
    got == want,
    sorted(got ^ want),
)
check("every hash the stack view lists is in the keep list", got <= kept(), sorted(got - kept()))
check("old dependency of a new entry is in the keep list", HASHES["gnuconfig"] in kept())
view_kept = set((T / "view_keeplist.txt").read_text().split())
check("view_keeplist.txt has exactly the added hashes", view_kept == got, sorted(view_kept ^ got))
check("logs the keep list's new size", "hashes in all)" in out.text)

make_view("stackA", ["zlib", "gnuconfig"])
set_times()
run({"stackA": ["zlib"]})
check("drops an old CI entry", listed("stackA") == ZLIB, sorted(listed("stackA") ^ ZLIB))

print("Dry runs")
make_view("stackA", ["zlib", "xz", "gnuconfig"])
make_view("old-stack", ["gnuconfig"])
set_times()
before = index_mtimes()
out = run({"stackA": ["zlib"]}, retire_days=0, dry=True)
check("change no view", index_mtimes() == before)
check("leave the keep list alone", kept() == set())
check("write no view_keeplist.txt", not (T / "view_keeplist.txt").exists())
check(
    "print the stack command",
    "Would run: spack buildcache update-index -y --append-newer-than" in out.text,
)
check("print the emptying command", "--force --hashes-file" in out.text)
check(
    "say they would empty a view, not that they are",
    "Would empty view index old-stack" in out.text and "Emptying view index" not in out.text,
)
out = run({"stackA": []}, dry=True)
check("warn about an empty stack file", "No specs found for view stackA" in out.text)

print("Recently updated views")
make_view("stackA", ["zlib"])
make_view("recent-stack", ["gnuconfig"])
set_times()
before = index_mtimes()["recent-stack/index.manifest.json"]
out = run({"stackA": ["zlib"]})
check("are left alone", index_mtimes()["recent-stack/index.manifest.json"] == before)
check("have their specs added to the keep list", HASHES["gnuconfig"] in kept())
check("are logged as protected", "(its specs are in the keep list)" in out.text)

print("Retired views")
make_view("stackA", ["zlib"])  # lists nothing that protects gnuconfig
make_view("old-stack", ["gnuconfig"])
make_view("snapshots/develop-2026-01-01", ["gnuconfig"])
make_view("snapshots/develop-2026-11-30", ["gnuconfig"])
make_view("snapshots/develop-latest", ["gnuconfig"])  # old and not kept: will be pruned
set_times()
unexpired = ["snapshots/develop-2026-11-30"]
run({"stackA": ["zlib"]}, unexpired=unexpired, retire_days=0)
check("a retired stack is emptied", listed("old-stack") == set())
check("an expired snapshot is emptied", listed("snapshots/develop-2026-01-01") == set())
check(
    "an unexpired snapshot is left alone",
    listed("snapshots/develop-2026-11-30") == {HASHES["gnuconfig"]},
)
check(
    "develop-latest listing a pruned spec is emptied", listed("snapshots/develop-latest") == set()
)
before = index_mtimes()
time.sleep(1.1)
run({"stackA": ["zlib"]}, unexpired=unexpired, retire_days=0)
rewritten = sorted(p for p, t in index_mtimes().items() if before.get(p) != t)
check(
    "a second run only rewrites the stack view",
    rewritten == ["stackA/index.manifest.json"],
    rewritten,
)

make_view("snapshots/develop-latest", ["gnuconfig"])
set_times()
out = run({"stackA": ["zlib"]}, keep=["gnuconfig"])
check(
    "develop-latest listing only kept specs is left alone",
    listed("snapshots/develop-latest") == {HASHES["gnuconfig"]},
)
check(  # old-stack was just emptied, so it counts as recently updated
    "a recently emptied view isn't logged as having specs",
    "Leaving view index old-stack" not in out.text,
)

print("A failed view")
make_view("stackA", ["zlib", "xz"])
make_view("old-stack", ["gnuconfig"])
set_times()
out = run({"stackA": ["zlib"]}, retire_days=0, raw={"stackB": "not-a-hash\n"})
check("fails the run", out.returncode != 0, out.returncode)
final = [line for line in out.text.splitlines() if "Could not update view indices" in line]
check(
    "names only the failed view in the final error",
    final == ["==> Error: Could not update view indices: stackB. Not pruning."],
    final,
)
failed = [line for line in out.text.splitlines() if "Updating view index stackB failed" in line]
check(
    "quotes spack's error line",
    len(failed) == 1 and "exited with 1: ==> Error:" in failed[0] and "spec hash" in failed[0],
    failed,
)
want = ZLIB | {HASHES["xz"]}  # --hashes-file doesn't add xz's dependencies to the view
check("doesn't stop the other stacks", listed("stackA") == want, sorted(listed("stackA") ^ want))
check("empties no view", listed("old-stack") == {HASHES["gnuconfig"]})
check("logs the views it didn't empty", "Not emptying view index old-stack" in out.text)
check("still keeps the updated stack's specs", listed("stackA") <= kept())

print("Index formats")
path = index_manifest("old-stack")
m = json.loads(path.read_text())
m["data"].append(
    {**m["data"][0], "mediaType": "application/vnd.spack.db.v10+json", "checksum": "8" * 64}
)
path.write_text(json.dumps(m))
before = index_mtimes()
out = run({"stackA": ["zlib"]}, retire_days=0)
check(
    "an unknown format stops the run",
    out.returncode != 0 and "Index formats unknown to this spack" in out.text,
    out.text[-300:],
)
check("nothing is written after an unknown format", index_mtimes() == before)

print("spack's index cache")
indices = T / "misc-cache" / "indices"
records = json.loads((indices / "contents.json").read_text())
stale = [key for key, record in records.items() if not (indices / record["index_path"]).exists()]
check("has no record pointing at a deleted file", not stale, stale)

passed = sum(results)
print(f"{passed}/{len(results)} checks passed")
if passed == len(results):
    shutil.rmtree(T)
else:
    print(f"Kept {T} for debugging")
    sys.exit(1)
