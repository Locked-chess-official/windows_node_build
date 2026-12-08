# windows_node_build

Builds [Node.js](https://github.com/nodejs/node) from source on Windows as a **shared library** (`libnode.dll`) for **x64, arm64 and x86**, packs a **trimmed** zip per architecture (the embedder headers, `libnode.dll`/`libnode.lib`, `node.exe`, `config.gypi` and npm), and publishes the zips to a GitHub Release named after the Node.js version.

The zips are consumed by [node_python_bridge](https://github.com/Locked-chess-official/node_python_bridge) (`tools/fetch_libnode.py`, `NODEBRIDGE_LIBNODE_REPO=Locked-chess-official/windows_node_build`), but they work for any embedder.

## Workflows

| Workflow | File | Purpose |
| --- | --- | --- |
| Build Node.js (shared, Windows) | [`build-node-shared.yml`](.github/workflows/build-node-shared.yml) | Builds one Node.js ref for one or all architectures and publishes it. Manual trigger only. |
| Detect new Node.js releases | [`detect-node-releases.yml`](.github/workflows/detect-node-releases.yml) | Runs monthly; starts the build workflow for every supported LTS version / architecture that has not been built yet. |

## Architectures

| Arch | Runner | Node.js versions | Notes |
| --- | --- | --- | --- |
| `x64` | `windows-2022` | all | NASM for OpenSSL asm |
| `arm64` | `windows-11-arm` (native, default) or `windows-2022` (`arm64_mode: cross`) | >= 19 | no NASM. Native needs a Node.js whose `vcbuild.bat` knows VS 2026 (24.14+ / 26+): the arm runner has only VS 2026. Older tags are automatically cross-compiled on `windows-2022` (VS 2022). |
| `x86` | `windows-2022` | **<= 22 only** | Node.js 23 dropped 32-bit Windows; requesting x86 for 23+ fails, `arch: all` skips it |

ClangCL is used for Node.js >= 24 (required upstream; `vcbuild.bat` forces it anyway). Node.js >= 26 also needs Rust (`deps/crates`, Temporal): it is preinstalled on the x64 image and installed with rustup when missing.

## Build workflow

1. `resolve` (ubuntu): normalises `node_ref`, reads `NODE_MAJOR_VERSION` from the tag, decides ClangCL and the architecture matrix.
2. `build` (one job per arch, `fail-fast: false`, `timeout-minutes: 355`, build step 340 min):
   picks the drive with the most free space, shallow-clones Node.js, sets up Python 3.12 / NASM / Rust,
   applies build fixes that the release still needs (see below), runs
   `vcbuild.bat release <arch> dll nosign [clang-cl]`, then `scripts/package_libnode.py`
   (which also checks that `libnode.dll` and `node.exe` are PE images of the right machine type), runs `node.exe -p process.version` from the extracted zip (native builds only), and uploads the zips as an artifact (14 days).
3. `publish` (ubuntu, the only job with `contents: write`): creates the release if needed and uploads every architecture that built; it then fails if any architecture failed.

Inputs:

| Input | Default | Description |
| --- | --- | --- |
| `node_ref` | `v24.11.1` | Node.js tag or branch. Only `vX.Y.Z` tags are published (`24.11.1` is accepted as `v24.11.1`). |
| `arch` | `all` | `all`, `x64`, `x86` or `arm64`. |
| `arm64_mode` | `native` | `native` (windows-11-arm) or `cross` (cross-compile on windows-2022). |
| `use_clang` | `auto` | `auto`: ClangCL for Node.js >= 24; `true` / `false`. |
| `include_npm` | `true` | Put `deps/npm` into the zip. |
| `publish` | `true` | Publish to the release (ignored for non-tag refs). |
| `publish_run_id` | (empty) | Skip the build and publish artifacts from this earlier run id (they are kept 14 days). The publish job must pass `github-token` to `download-artifact` and have `actions: read`, otherwise the action looks only at the current run and finds no zips. |

### Build fixes applied to released versions

- **Visual Studio on `windows-11-arm`:** that image ships only VS 2026. Node.js 22.x and 24.13 and earlier only look for VS 2022, fail with `Failed to find a suitable Visual Studio installation`, and **exit 0**, so a later packaging step would be the first to fail (`config.gypi` missing). The resolve job detects this (whether `vcbuild.bat` contains `vs2026`) and cross-compiles those versions on `windows-2022` instead. The build step also fails immediately unless `config.gypi` and `out\Release\libnode.dll` / `libnode.lib` exist.
- **Shared-library arm64 cross-compile (`gen_node_def`)** (Node.js 22.x and 24.19 and earlier): `vcbuild ... arm64 dll` on an x64 host links `libnode.dll`, then dies with `'out\Release\gen_node_def_host.exe' is not recognized` / `MSB8066` on `generate_node_def.vcxproj`. Older `node.gyp` builds `gen_node_def` only for the *target* (so the MSVS generator looks for a host exe that was never produced), and `tools/gen_node_def.cc` uses `LoadLibrary`, which cannot parse an ARM64 DLL on an x64 host. Fixed upstream in [nodejs/node#63963](https://github.com/nodejs/node/pull/63963) (first released in 24.20). The workflow applies that host-toolset gyp change and the `LOAD_LIBRARY_AS_IMAGE_RESOURCE` tool only when the tree lacks them. The matching `node_mksnapshot` `'defines!': [ 'BUILDING_NODE_EXTENSION' ]` is applied only if that target already depends on the static `node_base` library (the 24.20+ layout). On 22.x, `node_mksnapshot` still links the libnode DLL and must keep `BUILDING_NODE_EXTENSION` (dllimport); dropping it causes LNK2001 on data symbols such as `per_process::cli_options`.
- **`synchronization.lib` for Rust std** (Node.js 26.x with Rust >= 1.100): the Rust standard library now uses `WaitOnAddress` / `WakeByAddressSingle` / `WakeByAddressAll`, and `deps/crates/crates.gyp` did not link `synchronization.lib`, so linking `mksnapshot` failed. Fixed upstream in [nodejs/node#67590](https://github.com/nodejs/node/pull/67590); the workflow adds `-lsynchronization` only when the tree lacks it.

## Release layout

- **Tag / release:** the Node.js version, e.g. `v24.11.1`. The tag is only a version label. When a release is first created, `gh release create $TAG` (no `--target`) lets GitHub place the tag on the **current default-branch tip**. It is not required to point at the workflow commit that built the zip — that SHA is recorded in each zip's `BUILD-INFO.json` (`workflow_commit`, `build_run`) and in the release notes. Releases are created with `--latest=false`; `fetch_libnode.py` picks the newest `vX.Y.Z` release that has the requested asset.
- **Assets per architecture:**
  - `libnode-win-<arch>.zip` (`x64`, `arm64`, `x86`)
  - `libnode-win-<arch>.zip.sha256` (uploaded last: marks the architecture as finished)
  - `libnode-win-<arch>-pdb.zip` (+ `.sha256`): debug symbols (`libnode.pdb`, `node.pdb`), optional
- Re-running a build replaces the assets of that architecture.
- Do **not** create the tag or the release with `--target <build sha>`, and do **not** `git push` a tag that points at a historical build commit. `GITHUB_TOKEN` cannot be given `workflows: write`. If that commit's `.github/workflows` differs from `main`, GitHub rejects the ref (`HTTP 403: Resource not accessible by integration`, or `refusing to allow a GitHub App to create or update workflow … without workflows permission`; see [cli/cli#9514](https://github.com/cli/cli/issues/9514) and [actions/checkout#1421](https://github.com/actions/checkout/issues/1421)). An existing tag at any commit is reused and never moved.

### What is in `libnode-win-<arch>.zip`

The zip keeps the Node.js **source-tree layout** (no top-level folder), so the extracted directory can be used directly as `NODE_SOURCE_DIR`:

| Path | Why |
| --- | --- |
| `out/Release/libnode.dll` | the shared library (runtime) |
| `out/Release/libnode.lib` | import library (link time) |
| `out/Release/node.exe` | the `node` CLI from the same build, linked against `libnode.dll` (kept beside it so it runs from the extracted tree); used to run npm / node-gyp with the same Node.js as the embedded runtime. Zips published before this change do not have it (`BUILD-INFO.json`: `includes_node_exe`). |
| `src/node.h`, `node_api.h`, `node_api_types.h`, `js_native_api*.h`, `node_buffer.h`, `node_object_wrap.h`, `node_version.h` | public embedder headers |
| `deps/v8/include/` (public V8, cppgc, libplatform headers) | `node.h` includes `v8.h` / `v8-platform.h` |
| `deps/uv/include/` | libuv headers (`uv.h`) |
| `deps/zlib/zlib.h`, `zconf.h` | public zlib headers |
| `config.gypi`, `common.gypi` | build configuration (V8 defines such as pointer compression are derived from it) |
| `deps/npm/` (without `docs/`, `man/`) | npm CLI, for `python -m nodebridge npm ...` |
| `LICENSE`, `BUILD-INFO.json` | Node.js licence; version, arch, ClangCL, commit, run id |

The header list is taken from Node.js' own `tools/install.py` (the files `install.py install --headers-only` installs as `include/node/`), so it follows upstream. **Not included:** object files, static intermediate libraries, tests, generated sources, OpenSSL headers (`--with-openssl` adds them) and the PDB (separate asset). Size: roughly 25-40 MiB zipped per arch (libnode.dll ~70-90 MiB uncompressed, headers ~1.3 MiB, npm ~11 MiB) instead of several GiB for the whole tree, so archives are never split.

Package locally after a build:

```bat
python scripts\package_libnode.py --node-dir C:\node --arch x64 --out dist\libnode-win-x64.zip --pdb-zip dist\libnode-win-x64-pdb.zip
```

## Monthly detection workflow

Runs at 03:17 UTC on the 1st of every month and on demand (`dry_run` only reports).

**Stable versions** (rule at the top of the workflow): lines from [`schedule.json`](https://raw.githubusercontent.com/nodejs/Release/main/schedule.json) with `lts` <= today <= `end`, newest release of each from [`index.json`](https://nodejs.org/dist/index.json).

For each version and each architecture in `ARCHES` (default `x64 x86 arm64`; x86 is skipped for Node.js >= 23, arm64 for < 19) it starts the build unless `libnode-win-<arch>.zip.sha256` is already in the release or a build for that version (that arch, or `all`) is queued / running.

## Repository setup

- **Settings → Actions → General → Workflow permissions**: allow the permissions requested by the workflows (`contents: write` and `actions: read` for the publish job, so it can download artifacts from a previous run via `publish_run_id`; `actions: write` for detection).
- Scheduled workflows run only from the default branch and are disabled after 60 days without activity.
- GitHub-hosted jobs are limited to 6 hours; builds use `timeout-minutes: 355`.
- `windows-11-arm` runners are available for public repositories; for a private repository use `arm64_mode: cross`.

## Building locally

Visual Studio 2022 (17.14) or 2026 with "Desktop development with C++" and the ClangCL components (Node.js 24+), Python 3, NASM (x64/x86), Rust (Node.js 26+):

```bat
git clone --depth 1 --branch v24.11.1 https://github.com/nodejs/node.git
cd node
vcbuild.bat release x64 dll
```

See the official [BUILDING.md](https://github.com/nodejs/node/blob/main/BUILDING.md#windows).
