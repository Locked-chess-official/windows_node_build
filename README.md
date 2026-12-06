# windows_node_build

Builds [Node.js](https://github.com/nodejs/node) from source on Windows as a **shared library** (`libnode.dll`), zips the **whole** Node.js source/build directory (including the V8 and libuv headers), and publishes the zip to a GitHub Release named after the Node.js version.

## Workflows

| Workflow | File | Purpose |
| --- | --- | --- |
| Build Node.js (shared, Windows) | [`build-node-shared.yml`](.github/workflows/build-node-shared.yml) | Builds one Node.js ref for one architecture and publishes it. Manual trigger only. |
| Detect new Node.js releases | [`detect-node-releases.yml`](.github/workflows/detect-node-releases.yml) | Runs monthly; starts the build workflow for every stable Node.js version that has not been built yet. |

### Build workflow

On a `windows-2022` runner it:

1. Sets up Python 3.12 and NASM (Visual Studio 2022, ClangCL and Rust are preinstalled on the runner image).
2. Shallow-clones the requested Node.js tag into `C:\node`.
3. Runs `vcbuild.bat release <arch> dll nosign` (plus `clang-cl` when needed) to build with `--shared`.
4. Fails unless `out\Release\libnode.dll` exists.
5. Removes the `Release` (and `Debug`) links that `vcbuild` creates in the source root, so nothing is packed twice. Only the links are removed, not `out\Release`.
6. Zips the whole `C:\node` directory with 7-Zip into `node-<version>-win-<arch>-shared.zip`, and fails unless the zip contains `node\out\Release\libnode.dll`, `node\deps\v8\include\v8.h`, `node\deps\uv\include\uv.h` and `node\src\node.h`.
7. Uploads the result as a workflow artifact (kept 7 days).
8. If `node_ref` is a version tag such as `v22.12.0`, creates the GitHub Release/tag with that name (if missing) and uploads the zip plus a SHA-256 checksum file.

Run it from **Actions → Build Node.js (shared, Windows) → Run workflow**. Inputs:

| Input | Default | Description |
| --- | --- | --- |
| `node_ref` | `v22.12.0` | Node.js tag or branch to build. Only tags matching `vX.Y.Z` are published (`22.12.0` is accepted as `v22.12.0`). |
| `arch` | `x64` | `x64` or `arm64` (arm64 is cross-compiled on the x64 runner). |
| `use_clang` | `auto` | `auto`: use ClangCL only for Node.js >= 24 (required there); `true`: always; `false`: never. |
| `publish` | `true` | Publish to a GitHub Release (ignored, with a warning, if `node_ref` is not a version tag). |

There is no `push` trigger: a build takes hours and would overwrite releases. Only one build per `node_ref` + `arch` runs at a time.

### Release layout

- **Tag / release name:** the Node.js version tag, e.g. `v22.12.0`. The tag points at the commit of this repository that ran the build workflow (it is *this* repository's tag, not Node.js's).
- **Assets** (one set per architecture, so `x64` and `arm64` coexist in one release):
  - `node-v22.12.0-win-x64-shared.zip`
  - `node-v22.12.0-win-x64-shared.sha256.txt` (SHA-256 of the complete zip; uploaded last, it marks the build as finished)
- Re-running a build for the same version and architecture replaces its assets.

### Large builds: split archives (2 GiB limit)

GitHub release assets are limited to 2 GiB per file, and the zip contains the whole build directory (including intermediate object files), so it can be larger than that. If the zip is bigger than 1900 MiB it is split into raw parts instead:

```
node-v22.12.0-win-x64-shared.zip.001
node-v22.12.0-win-x64-shared.zip.002
...
```

Download **all** parts into one folder, then join them:

```bat
:: Windows cmd (list every part in order)
copy /b node-v22.12.0-win-x64-shared.zip.001 + node-v22.12.0-win-x64-shared.zip.002 node-v22.12.0-win-x64-shared.zip
```

```sh
# Linux / macOS / Git Bash / PowerShell (Unix tools)
cat node-v22.12.0-win-x64-shared.zip.0* > node-v22.12.0-win-x64-shared.zip
```

You can also extract directly with 7-Zip: `7z x node-v22.12.0-win-x64-shared.zip.001`.
Check the joined zip against `node-v22.12.0-win-x64-shared.sha256.txt` (`sha256sum -c`, or `Get-FileHash -Algorithm SHA256` on Windows).

The workflow artifact (not the release) contains the same files, so a downloaded artifact is a zip that contains the zip (or its parts): extract twice.

### What is in the zip

The zip has a top-level `node` folder:

| Path | Description |
| --- | --- |
| `node\out\Release\libnode.dll` | The Node.js shared library |
| `node\out\Release\libnode.lib` | Import library for linking against `libnode.dll` |
| `node\out\Release\node.exe` | Executable linked against `libnode.dll` |
| `node\src\` | Node.js embedder headers (`node.h`, `node_api.h`, ...) |
| `node\deps\v8\include\` | V8 headers |
| `node\deps\uv\include\` | libuv headers |

### Monthly detection workflow

Runs at 03:17 UTC on the 1st of every month and on demand (**Actions → Detect new Node.js releases → Run workflow**; the `dry_run` input only reports what would be built).

**What counts as a "stable" version** (the rule is documented at the top of the workflow file; edit the *Compute stable versions* step to change it):

1. Take the lines from [`schedule.json`](https://raw.githubusercontent.com/nodejs/Release/main/schedule.json) that are supported LTS lines today: `lts` date <= today <= `end` date (Active LTS and Maintenance LTS). "Current" lines and end-of-life lines are ignored.
2. For each such line, take its newest release from [`index.json`](https://nodejs.org/dist/index.json).

For each of those versions (and each architecture in `ARCHES`, default `x64`; change it at the top of the workflow file), it starts the build workflow unless:

- the release `<version>` already has the `node-<version>-win-<arch>-shared.sha256.txt` asset (built), or
- a build for that version and architecture is already queued or running.

## Repository setup

- **Settings → Actions → General → Workflow permissions** must be **Read and write permissions** (or at least allow the permissions requested by the workflows: `contents: write` for building, `actions: write` for detection).
- Scheduled workflows run only from the default branch, so push the workflows to the default branch first. GitHub disables scheduled workflows in a repository after 60 days without activity; re-enable them in the Actions tab if that happens.
- GitHub-hosted runners limit a job to 6 hours; the workflow uses `timeout-minutes: 360`.

## Building locally

Install Visual Studio 2022 (17.14) or 2026 with the "Desktop development with C++" workload (Node.js 24+ also needs the ClangCL components), Python 3 and NASM (Rust for Node.js 26+), then:

```bat
git clone --depth 1 --branch v22.12.0 https://github.com/nodejs/node.git
cd node
vcbuild.bat release x64 dll nosign
dir out\Release\libnode.dll
```

See the official [BUILDING.md](https://github.com/nodejs/node/blob/main/BUILDING.md#windows) for the complete list of prerequisites.
