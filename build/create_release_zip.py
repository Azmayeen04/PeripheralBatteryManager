from __future__ import annotations

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


def create_archive(folder: Path, output: Path) -> int:
    folder = folder.resolve()
    output = output.resolve()
    if not folder.is_dir():
        raise SystemExit(f"Release folder does not exist: {folder}")
    if folder == output or folder in output.parents:
        raise SystemExit("The ZIP output must be outside the folder being archived.")

    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()

    # Exclude development/test caches and bytecode from distributable archives.
    # They are never runtime dependencies and can contain stale interpreter artifacts.
    excluded_dirs = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".venv", "venv"}
    entries = []
    for path in sorted(folder.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(folder)
        if any(part in excluded_dirs for part in relative.parts):
            continue
        if path.suffix.casefold() in {".pyc", ".pyo"}:
            continue
        entries.append(path)
    if not entries:
        raise SystemExit(f"Refusing to create an empty release archive: {folder}")

    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=7) as archive:
        for path in entries:
            if path.is_symlink():
                raise SystemExit(f"Refusing to package a symbolic link: {path}")
            archive.write(
                path,
                path.relative_to(folder).as_posix(),
                compress_type=ZIP_STORED if path.suffix.casefold() == ".exe" else ZIP_DEFLATED,
            )

    with ZipFile(output, "r") as archive:
        names = archive.namelist()
        bad = [name for name in names if name.startswith("/") or ".." in Path(name).parts]
        if bad or archive.testzip() is not None:
            output.unlink(missing_ok=True)
            raise SystemExit("Archive validation failed: expected project files directly at archive root and valid CRCs.")
    print(f"Created {output} ({output.stat().st_size:,} bytes); project contents are at archive root.")
    return len(entries)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a PBM release ZIP with project contents directly at the archive root.")
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    count = create_archive(args.folder, args.output)
    print(f"Verified {count} files and archive CRCs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
