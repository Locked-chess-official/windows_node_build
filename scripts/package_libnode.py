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
    out/Release/node.def                                  (gen_node_def output: node.exe's forwarders)
    out/Release/node.dll                                  (forwarder DLL built from node.def, see below)
    out/Release/node_fwd.lib                              (import library of that node.dll)
    deps/npm/**                                           (npm CLI, unless --no-npm)

The header set is taken from Node.js' own `tools/install.py` (the same files
`install.py install --headers-only` would install as include/node/), so it
follows upstream when headers are added or removed. Object files, static
intermediate libraries, test binaries and generated sources are NOT included.
node.exe (the CLI that `vcbuild ... dll` links against libnode.dll) is stored
next to libnode.dll so it runs straight from the extracted tree (--no-node-exe
leaves it out). node.def is the module-definition file tools/gen_node_def.cc writes
in every shared build; the forwarder node.dll (no code, no imports, every export
`name = libnode.name`) and node_fwd.lib (its import library, import members name
node.dll) are built from it here and validated before packaging. The build's own
node.lib is the import library of node.exe and is not shipped. The PDBs (libnode.pdb, node.pdb) can be written to a separate
zip (--pdb-zip).

Usage (from anywhere):
    python package_libnode.py --node-dir C:\\node --arch x64 --out dist\\libnode-win-x64.zip
"""
from __future__ import annotations

import argparse
import ast
import glob
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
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


# ---------------------------------------------------------------------------
# node.def / forwarder node.dll
# ---------------------------------------------------------------------------
# Node's shared Windows build runs tools/gen_node_def.cc, which writes
# <PRODUCT_DIR>/node.def (out/Release/node.def): one `name = libnode.name [DATA]` line per named
# export of libnode.dll. node.exe is linked with it, so node.exe forwards those exports.
_DEF_LINE = re.compile(r"^(\S+)\s*=\s*([^\s.]+)\.(\S+?)(\s+DATA)?\s*$")


def find_node_def(root: Path, out_dir: Path) -> Path | None:
    for c in (out_dir / "node.def", root / "out" / "Release" / "node.def"):
        if c.is_file():
            return c
    return None


def check_node_def(node_def: Path) -> tuple[int, list[str]]:
    """(number of forwarder entries, problems)."""
    problems, n = [], 0
    for no, line in enumerate(node_def.read_text(encoding="utf-8-sig").splitlines(), 1):
        t = line.strip()
        if not t or t.startswith(";") or t.upper() == "EXPORTS" or t.upper().startswith("LIBRARY"):
            continue
        m = _DEF_LINE.match(t)
        if not m or m.group(2).lower() != "libnode" or m.group(1) != m.group(3):
            problems.append(f"line {no}: {t[:80]!r}")
            continue
        n += 1
    if n == 0:
        problems.append("no forwarder entries")
    return n, problems


def _vs_roots() -> list[Path]:
    roots = []
    vswhere = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / \
        "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if vswhere.is_file():
        r = subprocess.run([str(vswhere), "-all", "-products", "*", "-property", "installationPath"],
                           capture_output=True, text=True)
        roots += [Path(x.strip()) for x in r.stdout.splitlines() if x.strip()]
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            roots += [Path(x) for x in glob.glob(str(Path(base) / "Microsoft Visual Studio" / "*" / "*"))]
    return roots


def find_vcvarsall() -> Path | None:
    env = os.environ.get("NODEBRIDGE_VCVARSALL") or os.environ.get("VCVARSALL")
    if env and Path(env).is_file():
        return Path(env)
    for r in _vs_roots():
        c = r / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
        if c.is_file():
            return c
    return None


def _run_vc(arch: str, work: Path, commands: list[str]) -> None:
    vc = find_vcvarsall()
    if vc is None:
        raise RuntimeError("vcvarsall.bat not found (install the MSVC build tools)")
    host = "arm64" if os.environ.get("PROCESSOR_ARCHITECTURE", "").lower() == "arm64" else "x64"
    arg = arch if host == arch else f"{host}_{arch}"
    lines = ["@echo off", f'call "{vc}" {arg} >nul', "if errorlevel 1 exit /b 101"]
    for c in commands:
        lines += [c, "if errorlevel 1 exit /b 1"]
    (work / "b.cmd").write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
    r = subprocess.run(["cmd", "/d", "/c", str(work / "b.cmd")], cwd=work, capture_output=True, text=True,
                       errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"MSVC command failed ({r.returncode}): {(r.stdout + r.stderr).strip()[:800]}")


def build_forwarder(node_def: Path, libnode_lib: Path, arch: str, dest_dir: Path) -> tuple[Path, Path]:
    """Build the forwarder node.dll and its import library node_fwd.lib from Node's own node.def.

    Same recipe as node_python_bridge tools/node_dll.py:
      link /DLL /NOENTRY /NODEFAULTLIB /DEF:node.def /OUT:node.dll libnode.lib
      lib  /DEF:node_fwd.def /OUT:node_fwd.lib      (node_fwd.def = LIBRARY node.dll + the names)
    Raises RuntimeError."""
    machine = {"x64": "X64", "x86": "X86", "arm64": "ARM64"}[arch]
    entries, problems = parse_node_def(node_def)
    if problems:
        raise RuntimeError(f"{node_def}: {problems[:3]}")
    with tempfile.TemporaryDirectory(prefix="pkg-node-dll-") as td:
        w = Path(td)
        shutil.copy2(node_def, w / "node.def")
        fwd = ["LIBRARY node.dll", "EXPORTS"]
        fwd += [f"    {n}" + (" DATA" if d else "") for n, d in sorted(entries.items())]
        (w / "node_fwd.def").write_text("\n".join(fwd) + "\n", encoding="ascii")
        _run_vc(arch, w, [
            f'link /nologo /DLL /NOENTRY /NODEFAULTLIB /INCREMENTAL:NO /RELEASE /BREPRO '
            f'/MACHINE:{machine} /DEF:node.def /OUT:node.dll "{libnode_lib}"',
            f"lib /nologo /DEF:node_fwd.def /MACHINE:{machine} /OUT:node_fwd.lib",
        ])
        dest_dir.mkdir(parents=True, exist_ok=True)
        for name in ("node.dll", "node_fwd.lib"):
            if not (w / name).is_file():
                raise RuntimeError(f"{name} was not produced")
            shutil.copy2(w / name, dest_dir / name)
    return dest_dir / "node.dll", dest_dir / "node_fwd.lib"


def parse_node_def(node_def: Path) -> tuple[dict[str, bool], list[str]]:
    entries: dict[str, bool] = {}
    problems: list[str] = []
    for no, line in enumerate(node_def.read_text(encoding="utf-8-sig").splitlines(), 1):
        t = line.strip()
        if not t or t.startswith(";") or t.upper() == "EXPORTS" or t.upper().startswith("LIBRARY"):
            continue
        m = _DEF_LINE.match(t)
        if not m or m.group(2).lower() != "libnode" or m.group(1) != m.group(3):
            problems.append(f"line {no}: {t[:80]!r}")
            continue
        entries[m.group(1)] = bool(m.group(4))
    if not entries:
        problems.append("no forwarder entries")
    return entries, problems


def pe_exports(path: Path) -> dict:
    """Minimal PE reader: machine, is_dll, imports?, entry, {export name: forwarder or None}."""
    d = path.read_bytes()
    if d[:2] != b"MZ":
        raise ValueError(f"{path}: not a PE file")
    pe = struct.unpack_from("<I", d, 0x3C)[0]
    machine = struct.unpack_from("<H", d, pe + 4)[0]
    nsec = struct.unpack_from("<H", d, pe + 6)[0]
    chars = struct.unpack_from("<H", d, pe + 22)[0]
    opt_size = struct.unpack_from("<H", d, pe + 20)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", d, opt)[0]
    entry = struct.unpack_from("<I", d, opt + 16)[0]
    dd = opt + (112 if magic == 0x20B else 96)
    secs = []
    for i in range(nsec):
        base = opt + opt_size + i * 40
        vs, va, rs, rp = struct.unpack_from("<IIII", d, base + 8)
        secs.append((va, max(vs, rs), rp))

    def off(rva):
        for va, size, rp in secs:
            if va <= rva < va + size:
                return rp + (rva - va)
        return None

    def cstr(o):
        return d[o:d.index(b"\0", o)].decode("ascii", "replace")

    exports = {}
    exp_rva, exp_size = struct.unpack_from("<II", d, dd)
    if exp_rva:
        o = off(exp_rva)
        (_f, _t, _a, _b, _n, _base, _nf, nnames, funcs, names, ords) = struct.unpack_from("<IIHHIIIIIII", d, o)
        fo, no, oo = off(funcs), off(names), off(ords)
        for i in range(nnames):
            nm = cstr(off(struct.unpack_from("<I", d, no + 4 * i)[0]))
            idx = struct.unpack_from("<H", d, oo + 2 * i)[0]
            frva = struct.unpack_from("<I", d, fo + 4 * idx)[0]
            exports[nm] = cstr(off(frva)) if exp_rva <= frva < exp_rva + exp_size else None
    imports = bool(struct.unpack_from("<I", d, dd + 8)[0]) or bool(struct.unpack_from("<I", d, dd + 8 * 13)[0])
    return {"machine": machine, "is_dll": bool(chars & 0x2000), "imports": imports, "entry": entry,
            "exports": exports}


def forwarder_problems(node_dll: Path, node_def: Path, arch: str) -> list[str]:
    """node.dll must be a DLL of `arch`, import nothing, have no entry point, and export exactly the
    names of node.def, each a forwarder to libnode.<same name>."""
    pe = pe_exports(node_dll)
    problems = []
    if pe["machine"] != PE_MACHINE[arch]:
        problems.append(f"machine 0x{pe['machine']:04x} is not {arch}")
    if not pe["is_dll"]:
        problems.append("not a DLL")
    if pe["imports"]:
        problems.append("has imports")
    if pe["entry"]:
        problems.append("has an entry point")
    want = set(parse_node_def(node_def)[0])
    got = set(pe["exports"])
    if want != got:
        problems.append(f"export set differs from node.def: {len(want - got)} missing, {len(got - want)} extra")
    bad = [n for n, f in pe["exports"].items() if f != f"libnode.{n}"]
    if bad:
        problems.append(f"{len(bad)} exports are not forwarders to libnode.<name>, e.g. {bad[:3]}")
    return problems


def import_lib_dll_names(path: Path) -> set[str]:
    """DLL names recorded in the import members of a COFF import library (ASCII scan)."""
    data = path.read_bytes()
    return {m.decode("ascii").lower() for m in re.findall(rb"\x00([A-Za-z0-9_\-]+\.(?:dll|exe))\x00", data)}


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
    ap.add_argument("--no-node-def", action="store_true",
                    help="do not include out/Release/node.def (gen_node_def output)")
    ap.add_argument("--require-node-def", action="store_true",
                    help="fail when out/Release/node.def is missing or does not match")
    ap.add_argument("--no-node-dll", action="store_true",
                    help="do not include the forwarder out/Release/node.dll")
    ap.add_argument("--require-node-dll", action="store_true",
                    help="fail when the forwarder out/Release/node.dll cannot be provided")
    ap.add_argument("--no-node-fwd-lib", action="store_true",
                    help="do not include out/Release/node_fwd.lib (import library of the forwarder node.dll)")
    ap.add_argument("--require-node-fwd-lib", action="store_true",
                    help="fail when out/Release/node_fwd.lib cannot be provided")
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

    # node.def (gen_node_def output) and the forwarder node.dll built from it.
    node_def = None if a.no_node_def else find_node_def(root, out_dir)
    node_def_entries = 0
    if node_def is not None:
        node_def_entries, def_problems = check_node_def(node_def)
        if def_problems:
            msg = f"{node_def}: not a valid gen_node_def file: {def_problems[:3]}"
            if a.require_node_def:
                raise SystemExit(msg)
            print(f"warning: {msg}; packaging without node.def", file=sys.stderr)
            node_def = None
    if node_def is None and not a.no_node_def:
        if a.require_node_def:
            raise SystemExit(diagnose_missing(out_dir / "node.def"))
        print(f"warning: {out_dir / 'node.def'} not found; packaging without node.def", file=sys.stderr)
    if node_def is not None:
        entries.append((node_def, "out/Release/node.def"))

    gen_dir = Path(tempfile.mkdtemp(prefix="pkg-libnode-"))
    node_dll = node_fwd = None
    if not (a.no_node_dll and a.no_node_fwd_lib):
        # Always built from the build's own node.def (a node.dll lying in the tree may be something
        # generated afterwards and is not trusted).
        err = None
        if node_def is None:
            err = "no valid node.def"
        else:
            try:
                node_dll, node_fwd = build_forwarder(node_def, lib, a.arch, gen_dir)
                probs = forwarder_problems(node_dll, node_def, a.arch)
                dlls = import_lib_dll_names(node_fwd)
                if dlls != {"node.dll"}:
                    probs.append(f"node_fwd.lib import members name {sorted(dlls)}, expected node.dll")
                if probs:
                    err = "validation failed: " + "; ".join(probs)
                    node_dll = node_fwd = None
            except (RuntimeError, OSError, ValueError) as e:
                err = str(e)
        if err:
            for flag, what in ((a.require_node_dll and not a.no_node_dll, "node.dll"),
                               (a.require_node_fwd_lib and not a.no_node_fwd_lib, "node_fwd.lib")):
                if flag:
                    raise SystemExit(f"the forwarder {what} is required but could not be built: {err}")
            print(f"warning: packaging without the forwarder node.dll / node_fwd.lib: {err}", file=sys.stderr)
    if node_dll is not None and not a.no_node_dll:
        entries.append((node_dll, "out/Release/node.dll"))
    else:
        node_dll = None
    if node_fwd is not None and not a.no_node_fwd_lib:
        entries.append((node_fwd, "out/Release/node_fwd.lib"))
    else:
        node_fwd = None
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
    info["includes_node_def"] = node_def is not None
    if node_def is not None:
        info["node_def"] = "out/Release/node.def"
        info["node_def_sha256"] = hashlib.sha256(node_def.read_bytes()).hexdigest()
        info["node_def_entries"] = node_def_entries
    info["includes_node_dll"] = node_dll is not None
    if node_dll is not None:
        info["node_dll"] = "out/Release/node.dll"
        info["node_dll_sha256"] = hashlib.sha256(node_dll.read_bytes()).hexdigest()
    info["includes_node_fwd_lib"] = node_fwd is not None
    if node_fwd is not None:
        info["node_fwd_lib"] = "out/Release/node_fwd.lib"
        info["node_fwd_lib_sha256"] = hashlib.sha256(node_fwd.read_bytes()).hexdigest()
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
    shutil.rmtree(gen_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
