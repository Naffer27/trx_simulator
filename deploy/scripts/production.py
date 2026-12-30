"""Build or verify the production tree without a live checkout or a database."""
import argparse
from hashlib import sha256
import importlib.metadata as packages
import json
from pathlib import Path
import re
import sys


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def safe(root, name):
    p = root / name
    require(not Path(name).is_absolute() and ".." not in Path(name).parts and
            p.resolve() == p and p.is_relative_to(root) and not p.is_symlink(), name)
    return p


def digest(data):
    return sha256(data).hexdigest()


def materialize(root, name, change):
    path = safe(root, name)
    if not change:
        return path.read_bytes()
    original = change["source"]
    if original is None:
        require(not path.exists(), "Unexpected source " + name)
        lines = []
    else:
        raw = path.read_bytes()
        require(digest(raw) == original, "Source changed " + name)
        lines = raw.decode("utf-8").splitlines(True)
    output = []
    cursor = 0
    for start, stop, replacement in change["edits"]:
        require(cursor <= start <= stop <= len(lines), "Invalid patch")
        output.extend(lines[cursor:start])
        output.extend(replacement)
        cursor = stop
    output.extend(lines[cursor:])
    return "".join(output).encode("utf-8")


def runtime(root):
    count = 0
    for line in safe(root, "requirements.txt").read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, sep, expected = line.strip().partition("==")
        require(sep and packages.version(name) == expected, "Version mismatch " + name)
        count += 1
    import django
    require(count > 0 and packages.version("Django") == django.get_version(), "Django import")
    print("Runtime OK", count, "Django", django.get_version())


def run(action, source, target, check_runtime=False):
    source = source.resolve(strict=True)
    manifest = json.loads(safe(source, "deploy/production.json").read_bytes())
    patch = safe(source, "deploy/production.patch").read_bytes()
    require(manifest["schema"] == 1 and digest(patch) == manifest["patch_sha256"], "Profile")
    changes = json.loads(patch)
    files = manifest["files"]
    require(set(changes) <= files.keys() and not files.keys() & set(manifest["omitted"]), "Inventory")
    if action == "build":
        require(not target.exists() and not target.is_symlink(), "Destination must be new")
        target = target.absolute()
        require(target == target.resolve() and not target.is_relative_to(source), "Separate destination required")
    else:
        target = target.resolve(strict=True)
    built = {}
    for name, expected in files.items():
        require(re.fullmatch(r"[a-zA-Z0-9_./ -]+", name) and
                all(not part.startswith(".") and part not in ("media", "dev_emails")
                    for part in Path(name).parts), "Unexpected path " + name)
        out = safe(target, name)
        data = materialize(source, name, changes.get(name)) if action == "build" else out.read_bytes()
        require(digest(data) == expected, "Drift " + name)
        if action == "build":
            built[name] = data
    for name in manifest["omitted"]:
        require(not safe(target, name).exists(), "Unexpected file " + name)
    if action == "build":
        target.mkdir(mode=0o700)
        for name, data in built.items():
            path = safe(target, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(data)
            require(digest(path.read_bytes()) == files[name], "Copy " + name)
    if check_runtime:
        runtime(target)
    print(action, "OK", len(files), "files", len(changes), "overrides",
          len(manifest["omitted"]), "excluded")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("build", "verify"))
    cli.add_argument("target", type=Path)
    cli.add_argument("--runtime", action="store_true", help="check pinned packages in this interpreter")
    opts = cli.parse_args()
    try:
        run(opts.action, Path(__file__).resolve().parents[2], opts.target, opts.runtime)
    except (ValueError, KeyError, OSError, packages.PackageNotFoundError) as exc:
        sys.exit(str(exc))
