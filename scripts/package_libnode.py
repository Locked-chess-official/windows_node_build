#!/usr/bin/env python3
"""Package a Windows shared Node.js build (vcbuild ... dll) into a trimmed zip.

The zip keeps the *source-tree layout* that node_python_bridge expects
(find_node.py / tools/fetch_libnode.py, i.e. what NODE_SOURCE_DIR points at),
but only with the files an embedder needs:

    config.gypi  common.gypi  LICENSE  BUILD-INFO.json
    src/node.h  src/node_api.h  src/node_version.h ...    (public embedder headers)
    deps/v8/include/**.h                                  (public V8/cppgc/libplatform headers)
    deps/uv/include/**.h                                  (libuv headers)
    deps/zlib/zlib.h  deps/zlib/zconf.h
    out/Release/libnode.dll  out/Release/libnode.lib
    out/Release/node.exe                                  (node CLI linked to libnode.dll, beside it)
    deps/npm/**                                           (npm CLI, unless --no-npm)

The header set is taken from Node.js' own `tools/install.py` (the same files
`install.py install --headers-only` would install as include/node/), so it
follows upstream when headers are added or removed. Object files, static
intermediate libraries, test binaries and generated sources are NOT included.
node.exe (the CLI that `vcbuild ... dll` links against libnode.dll) is stored
next to libnode.dll so it runs straight from the extracted tree (--no-node-exe
leaves it out). The PDBs (libnode.pdb, node.pdb) can be written to a separate
zip (--pdb-zip).

Usage (from anywhere):
    python package_libnode.py --node-dir C:\\node --arch x64 --out dist\\libnode-win-x64.zip
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import struct
import sys
import zipfile
from pathlib import Path

# PE machine types (IMAGE_FILE_MACHINE_*)
PE_MACHINE = {"x64": 0x8664, "x86": 0x014C, "arm64": 0xAA64}

# Used only when tools/install.py cannot be imported (very old/new trees).
FALLBACK_SRC_HEADERS = [
    "src/node.h", "src/node_api.h", "src/js_native_api.h", "src/js_native_api_types.h",
    "src/node_api_types.h", "src/node_buffer.h", "src/node_object_wrap.h", "src/node_version.h",
]

# Directories of the npm package that are not needed at run time.
NPM_SKIP_DIRS = {"docs", "man", ".github"}

# Files that must be in every zip (node_python_bridge contract).
REQUIRED = [
    "src/node.h", "src/node_version.h", "src/node_buffer.h", "src/node_api.h",
    "deps/v8/include/v8.h", "deps/v8/include/v8-platform.h", "deps/v8/include/v8config.h",
    "deps/uv/include/uv.h", "config.gypi",
    "out/Release/libnode.dll", "out/Release/libnode.lib",
]


def pe_machine(path: Path) -> int:
    with open(path, "rb") as f:
        head = f.read(4096)
    if head[:2] != b"MZ":
        raise SystemExit(f"{path}: not a PE file")
    off = struct.unpack_from("<I", head, 0x3C)[0]
    if head[off:off + 4] != b"PE\0\0":
        raise SystemExit(f"{path}: bad PE signature")
    return struct.unpack_from("<H", head, off + 4)[0]


def header_files_from_install_py(root: Path, with_openssl: bool) -> list[str]:
    """Ask Node's tools/install.py which headers it would install; return paths relative to root."""
    install_py = root / "tools" / "install.py"
    spec = importlib.util.spec_from_file_location("node_install_py", install_py)
    mod = importlib.util.module_from_spec(spec)
    old_cwd = os.getcwd()
    os.chdir(root)  # install.py works with paths relative to the source root
    try:
        spec.loader.exec_module(mod)
        opts = mod.parse_options(["install", "--headers-only", "--root-dir", str(root),
                                  "--config-gypi-path", "config.gypi", "--is-win", "--silent"])
        recorded: list[str] = []

        def record(options, paths, dest):
            for p in paths:
                ap = Path(p) if os.path.isabs(p) else (root / p)
                recorded.append(ap.resolve().relative_to(root.resolve()).as_posix())

        mod.headers(opts, record)
    finally:
        os.chdir(old_cwd)
    out = []
    for rel in dict.fromkeys(recorded):
        if rel.startswith("deps/openssl/") and not with_openssl:
            continue
        out.append(rel)
    return out


def header_files_fallback(root: Path) -> list[str]:
    files = list(FALLBACK_SRC_HEADERS) + ["config.gypi", "common.gypi"]
    for base in ("deps/v8/include", "deps/uv/include"):
        files += [p.relative_to(root).as_posix() for p in (root / base).rglob("*.h")]
    files += ["deps/zlib/zlib.h", "deps/zlib/zconf.h"]
    return files


def read_version(root: Path) -> str:
    text = (root / "src" / "node_version.h").read_text(encoding="utf-8", errors="replace")
    vals = {}
    for key in ("NODE_MAJOR_VERSION", "NODE_MINOR_VERSION", "NODE_PATCH_VERSION"):
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0] == "#define" and parts[1] == key:
                vals[key] = parts[2]
                break
    return "v{NODE_MAJOR_VERSION}.{NODE_MINOR_VERSION}.{NODE_PATCH_VERSION}".format(**vals)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--node-dir", required=True, type=Path)
    ap.add_argument("--arch", required=True, choices=sorted(PE_MACHINE))
    ap.add_argument("--config", default="Release", choices=["Release", "Debug"])
    ap.add_argument("--out", required=True, type=Path, help="output zip path")
    ap.add_argument("--pdb-zip", type=Path, help="also write libnode.pdb into this separate zip")
    ap.add_argument("--no-npm", action="store_true", help="do not include deps/npm")
    ap.add_argument("--no-node-exe", action="store_true",
                    help="do not include out/Release/node.exe (included by default)")
    ap.add_argument("--require-node-exe", action="store_true",
                    help="fail when out/Release/node.exe is missing")
    ap.add_argument("--with-openssl", action="store_true",
                    help="include the bundled OpenSSL headers (only needed by addons using OpenSSL)")
    ap.add_argument("--info", action="append", default=[], metavar="KEY=VALUE",
                    help="extra string field for BUILD-INFO.json (repeatable)")
    ap.add_argument("--skip-pe-check", action="store_true")
    a = ap.parse_args()

    root = a.node_dir.resolve()
    rel_out = f"out/{a.config}"
    out_dir = root / "out" / a.config
    dll, lib = out_dir / "libnode.dll", out_dir / "libnode.lib"
    node_exe = out_dir / "node.exe"

    def diagnose_missing(missing: Path) -> str:
        lines = [f"missing {missing} (is this a finished `vcbuild ... dll` tree?)"]
        def listing(dirpath: Path, label: str, limit: int = 40):
            if not dirpath.exists():
                lines.append(f"  {label}: directory does not exist")
                return
            items = sorted(dirpath.iterdir(), key=lambda p: p.name.lower())
            lines.append(f"  {label}: {len(items)} entries")
            for p in items[:limit]:
                kind = "dir" if p.is_dir() else f"{p.stat().st_size} bytes"
                lines.append(f"    {p.name}  ({kind})")
            if len(items) > limit:
                lines.append(f"    ... {len(items) - limit} more")
        listing(root, str(root))
        listing(out_dir, str(out_dir))
        for cand in (root / "config.gypi", root / "out" / "config.gypi", root / "Release" / "config.gypi"):
            if cand.is_file():
                lines.append(f"  note: config.gypi exists at {cand}")
        return "\n".join(lines)

    for f in (root / "src" / "node.h", root / "config.gypi", dll, lib):
        if not f.is_file():
            raise SystemExit(diagnose_missing(f))

    with_node_exe = not a.no_node_exe and node_exe.is_file()
    if not a.no_node_exe and not with_node_exe:
        if a.require_node_exe:
            raise SystemExit(diagnose_missing(node_exe))
        print(f"warning: {node_exe} not found; packaging without node.exe", file=sys.stderr)

    if not a.skip_pe_check:
        for f in [dll] + ([node_exe] if with_node_exe else []):
            got = pe_machine(f)
            if got != PE_MACHINE[a.arch]:
                raise SystemExit(f"{f}: PE machine 0x{got:04x} does not match --arch {a.arch} "
                                 f"(0x{PE_MACHINE[a.arch]:04x})")

    try:
        headers = header_files_from_install_py(root, a.with_openssl)
        header_source = "tools/install.py headers"
    except Exception as e:  # noqa: BLE001 - fall back to a fixed list
        print(f"warning: tools/install.py not usable ({e!r}); using the fallback header list",
              file=sys.stderr)
        headers = header_files_fallback(root)
        header_source = "fallback list"

    entries: list[tuple[Path, str]] = []   # (source file, path inside zip)
    for rel in headers:
        p = root / rel
        if p.is_file():
            entries.append((p, rel))
    for name in ("LICENSE",):
        if (root / name).is_file():
            entries.append((root / name, name))
    # Always store the build outputs under out/Release (what find_node.py looks for).
    entries.append((dll, "out/Release/libnode.dll"))
    entries.append((lib, "out/Release/libnode.lib"))
    if with_node_exe:
        # Same directory as libnode.dll: the loader finds the DLL beside the exe.
        entries.append((node_exe, "out/Release/node.exe"))
    if rel_out != "out/Release":
        print(f"note: {rel_out} is stored as out/Release", file=sys.stderr)

    if not a.no_npm and (root / "deps" / "npm").is_dir():
        npm = root / "deps" / "npm"
        for dirpath, dirnames, filenames in os.walk(npm):
            d = Path(dirpath)
            if d == npm:
                dirnames[:] = [n for n in dirnames if n not in NPM_SKIP_DIRS]
            for fn in filenames:
                p = d / fn
                entries.append((p, p.relative_to(root).as_posix()))

    # de-duplicate by archive name, keep first
    seen, unique = set(), []
    for src, arc in entries:
        key = arc.lower()
        if key not in seen:
            seen.add(key)
            unique.append((src, arc))
    entries = unique

    names = {arc for _, arc in entries}
    missing = [r for r in REQUIRED if r not in names]
    if missing:
        raise SystemExit("required files missing from the package: " + ", ".join(missing))

    variables = {}
    try:
        variables = ast.literal_eval((root / "config.gypi").read_text(encoding="utf-8"))["variables"]
    except Exception:  # noqa: BLE001
        pass
    info = {
        "node_version": read_version(root),
        "arch": a.arch,
        "config": a.config,
        "layout": "node-source-tree-trimmed/1",
        "header_source": header_source,
        "includes_npm": not a.no_npm and (root / "deps" / "npm").is_dir(),
        "includes_node_exe": with_node_exe,
        "includes_openssl_headers": a.with_openssl,
        "target_arch": variables.get("target_arch"),
        "clang": variables.get("clang"),
        "node_module_version": variables.get("node_module_version"),
        "libnode_dll_sha256": hashlib.sha256(dll.read_bytes()).hexdigest(),
    }
    if with_node_exe:
        info["node_exe"] = "out/Release/node.exe"
        info["node_exe_sha256"] = hashlib.sha256(node_exe.read_bytes()).hexdigest()
    for item in a.info:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise SystemExit(f"--info expects KEY=VALUE, got {item!r}")
        info[key] = value

    a.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = a.out.with_suffix(a.out.suffix + ".tmp")
    raw_total = 0
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for src, arc in sorted(entries, key=lambda e: e[1]):
            z.write(src, arc)
            raw_total += src.stat().st_size
        z.writestr("BUILD-INFO.json", json.dumps(info, indent=2) + "\n")
    os.replace(tmp, a.out)

    digest = hashlib.sha256(a.out.read_bytes()).hexdigest()
    a.out.with_name(a.out.name + ".sha256").write_text(f"{digest}  {a.out.name}\n", encoding="ascii")

    def mib(n):
        return f"{n / 1048576:.1f} MiB"

    groups: dict[str, int] = {}
    for src, arc in entries:
        k = ("deps/npm" if arc.startswith("deps/npm/") else
             arc if arc.startswith("out/") else
             "/".join(arc.split("/")[:3]) if arc.startswith("deps/") else arc.split("/")[0])
        groups[k] = groups.get(k, 0) + src.stat().st_size
    print(f"{a.out}: {len(entries) + 1} files, {mib(raw_total)} uncompressed, "
          f"{mib(a.out.stat().st_size)} zipped, sha256 {digest}")
    for k, v in sorted(groups.items(), key=lambda kv: -kv[1]):
        print(f"  {mib(v):>12}  {k}")

    if a.pdb_zip:
        pdb = out_dir / "libnode.pdb"
        if pdb.is_file():
            a.pdb_zip.parent.mkdir(parents=True, exist_ok=True)
            pdbs = [pdb]
            node_pdb = out_dir / "node.pdb"
            if with_node_exe and node_pdb.is_file():
                pdbs.append(node_pdb)
            with zipfile.ZipFile(a.pdb_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                for f in pdbs:
                    z.write(f, f"out/Release/{f.name}")
            d2 = hashlib.sha256(a.pdb_zip.read_bytes()).hexdigest()
            a.pdb_zip.with_name(a.pdb_zip.name + ".sha256").write_text(
                f"{d2}  {a.pdb_zip.name}\n", encoding="ascii")
            raw = sum(f.stat().st_size for f in pdbs)
            print(f"{a.pdb_zip}: {', '.join(f.name for f in pdbs)} {mib(raw)} -> "
                  f"{mib(a.pdb_zip.stat().st_size)} zipped")
        else:
            print(f"note: {pdb} not found; no PDB zip written", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
