#!/usr/bin/env python3
"""Apply known post-release Windows build fixes to a Node.js source tree.

Idempotent. Safe to run on versions that already contain the fixes.

Fixes:
  * deps/crates/crates.gyp: link synchronization.lib (nodejs/node#67590).
    Needed when Rust >= 1.100 provides node_crates.lib and lld-link does not
    pick up rustc's default libraries (WaitOnAddress / WakeByAddress*).

  * node.gyp + tools/gen_node_def.cc: build gen_node_def for the *host* and
    parse the target DLL as an image (nodejs/node#63963, first released in
    24.20). Without this, `vcbuild ... arm64 dll` on an x64 machine dies
    after linking libnode.dll with:
      'out\\Release\\gen_node_def_host.exe' is not recognized ...
      error MSB8066: Custom build for 'out\\Release\\\\libnode.dll' ...
    (generate_node_def.vcxproj). The MSVS generator looks for
    gen_node_def_host.exe when want_separate_host_toolset is set, but older
    node.gyp never built a host tool, and the old gen_node_def used
    LoadLibrary which cannot load an ARM64 DLL on an x64 host.

  * node.gyp node_mksnapshot: drop BUILDING_NODE_EXTENSION only when that
    target already depends on the static `node_base` library (Node.js 24.20+
    layout from the same PR). On 22.x, node_mksnapshot still links the
    libnode DLL and must keep BUILDING_NODE_EXTENSION / dllimport, or the
    linker reports unresolved data symbols (cli_options, isolate_data_mutex_,
    wrapper_data_map_) without the __imp_ prefix.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PATCH_DIR = HERE / "patches"

GEN_NODE_DEF_OLD = """\
         'target_name': 'gen_node_def',
         'type': 'executable',
         'sources': [
           'tools/gen_node_def.cc'
         ],
       },
       {
         'target_name': 'generate_node_def',
         'dependencies': [
           'gen_node_def',
           '<(node_lib_target_name)',
         ],
"""

GEN_NODE_DEF_NEW = """\
         'target_name': 'gen_node_def',
         'type': 'executable',
         'sources': [
           'tools/gen_node_def.cc'
         ],
         'conditions': [
           # When cross-compiling, build this tool for the host so it can
           # run during the build. The MSVS generator expects it to be
           # named gen_node_def_host.exe in that case.
           # Upstream: nodejs/node#63963 (commit 4a425b41d9, first in 24.20).
           ['want_separate_host_toolset', {
             'toolsets': ['host'],
           }],
         ],
       },
       {
         'target_name': 'generate_node_def',
         'dependencies': [
           '<(node_lib_target_name)',
         ],
         'conditions': [
           ['want_separate_host_toolset', {
             'dependencies': ['gen_node_def#host'],
           }, {
             'dependencies': ['gen_node_def'],
           }],
         ],
"""

MKSNAPSHOT_DEFINES = re.compile(
    r"('target_name': 'node_mksnapshot',\n"
    r"(?:.*\n){0,40}?"
    r"      'defines': \[ 'NODE_WANT_INTERNALS=1' \],\n)",
)


def _log(msg: str) -> None:
    print(msg, flush=True)


def patch_crates_gyp(root: Path) -> None:
    path = root / "deps" / "crates" / "crates.gyp"
    if not path.is_file():
        _log("No deps/crates/crates.gyp: synchronization.lib fix not needed")
        return
    text = path.read_text(encoding="utf-8")
    if "synchronization" in text:
        _log("crates.gyp already links synchronization.lib")
        return
    new, n = re.subn(
        r"^(\s*)'-lntdll',\r?\n",
        r"\1'-lntdll',\n\1'-lsynchronization',\n",
        text,
        count=1,
        flags=re.M,
    )
    if n != 1 or "'-lsynchronization'" not in new:
        _log("::warning::crates.gyp has an unexpected layout; synchronization.lib fix not applied")
        return
    path.write_text(new, encoding="utf-8", newline="\n")
    _log("Patched crates.gyp: added -lsynchronization (nodejs/node#67590)")


def patch_gen_node_def(root: Path) -> None:
    gyp = root / "node.gyp"
    if not gyp.is_file():
        raise SystemExit(f"missing {gyp}")
    text = gyp.read_text(encoding="utf-8")
    if "gen_node_def#host" in text:
        _log("node.gyp already builds gen_node_def for the host toolset")
    elif GEN_NODE_DEF_OLD in text:
        text = text.replace(GEN_NODE_DEF_OLD, GEN_NODE_DEF_NEW, 1)
        gyp.write_text(text, encoding="utf-8", newline="\n")
        _log("Patched node.gyp: gen_node_def host toolset (nodejs/node#63963)")
    elif "target_name': 'gen_node_def'" in text:
        _log("::warning::node.gyp has gen_node_def but an unexpected layout; host-toolset fix not applied")
    else:
        _log("No gen_node_def target in node.gyp")

    # mksnapshot dllimport fix from the same PR.
    # Only valid when node_mksnapshot statically links node_base. On Node.js
    # 22.x it still depends on <(node_lib_target_name) (the shared DLL) and
    # includes node.gypi, which sets BUILDING_NODE_EXTENSION on executables
    # so data symbols are referenced as dllimport. Stripping that define
    # makes the linker look for the raw symbols, which are not in libnode.lib:
    #   unresolved external symbol ... node::per_process::cli_options
    #   unresolved external symbol ... IsolateData::isolate_data_mutex_
    #   unresolved external symbol ... IsolateData::wrapper_data_map_
    #   fatal error LNK1120: 3 unresolved externals (node_mksnapshot.exe)
    text = gyp.read_text(encoding="utf-8")
    m = MKSNAPSHOT_DEFINES.search(text)
    if m:
        already = "BUILDING_NODE_EXTENSION" in (m.group(0) + text[m.end(): m.end() + 400])
        # Scope the dependency check to this target (node_lib may also mention node_base).
        uses_static_base = "'node_base'" in m.group(0) or "node_base'," in m.group(0)
        if already:
            _log("node.gyp node_mksnapshot already drops BUILDING_NODE_EXTENSION")
        elif not uses_static_base:
            _log(
                "Skipping node_mksnapshot defines!: this tree links mksnapshot "
                "against the libnode DLL, not static node_base; "
                "BUILDING_NODE_EXTENSION must stay"
            )
        else:
            insert = (
                m.group(1)
                + "      # node_mksnapshot statically links node_base; it must not use the\n"
                + "      # dllimport path meant for executables that load the libnode DLL.\n"
                + "      # Upstream: nodejs/node#63963.\n"
                + "      'defines!': [ 'BUILDING_NODE_EXTENSION' ],\n"
            )
            gyp.write_text(text[: m.start()] + insert + text[m.end() :], encoding="utf-8", newline="\n")
            _log("Patched node.gyp: node_mksnapshot drops BUILDING_NODE_EXTENSION")
    src = root / "tools" / "gen_node_def.cc"
    patched = PATCH_DIR / "gen_node_def.cc"
    if not src.is_file():
        _log("No tools/gen_node_def.cc")
        return
    cur = src.read_text(encoding="utf-8", errors="replace")
    if "LOAD_LIBRARY_AS_IMAGE_RESOURCE" in cur:
        _log("tools/gen_node_def.cc already maps the DLL as an image resource")
        return
    if not patched.is_file():
        raise SystemExit(f"missing patch file {patched}")
    src.write_text(patched.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    _log("Replaced tools/gen_node_def.cc with the cross-compile-capable version (nodejs/node#63963)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("node_dir", type=Path)
    a = ap.parse_args()
    root = a.node_dir.resolve()
    if not (root / "vcbuild.bat").is_file():
        raise SystemExit(f"{root} does not look like a Node.js source tree")
    patch_crates_gyp(root)
    patch_gen_node_def(root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
