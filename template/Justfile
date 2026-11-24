# Justfile for running tests across the monorepo
# Usage:
#   just test-all
#   just test <project> <env>
#   just test-affected
#   just test-affected origin/main 3.11
#
# Recipes must run on bash 3.2, the version macOS ships: no mapfile, no declare -A.

set minimum-version := "1.55.0"
set default-list := true
set shell := ["bash", "-euo", "pipefail", "-c"]

tooling_python := `cat .monorepo/tooling-python`
# Default Python version for local recipe invocations (test, lint, sync, etc.).
# Should match a CPython entry in [tool.monorepo.test].python-versions in pyproject.toml.
default_python := "3.10"

# Publish pending workspace projects to a package index, then create and push git tags.
# Pure-Python projects only — native (Rust) projects are released via the
# release-native.yml GitHub Actions workflow.
# Specify individual project names or 'all'.
# Pass '--target test' to publish to the test index for an upload-validation dry run
# (no git tags are created and native wheel builds are not triggered).
# Roles map to [[tool.uv.index]] names via [tool.monorepo.release] in pyproject.toml.
# Authentication: set UV_PUBLISH_TOKEN=<token> locally; CI uses OIDC Trusted Publishing.
# Example: just release all
# Example: just release dissect.util dissect.cstruct
# Example: just release all --target test
[group('release')]
release +args:
    .monorepo/release_pure.sh {{args}}

# Remove all built wheels and sdists from the dist/ directory.
[group('basics')]
[group('clean')]
clean:
    #!/usr/bin/env bash
    set -euo pipefail
    [[ -L dist ]] && { echo "error: dist is a symlink, refusing to remove" >&2; exit 1; }
    rm -rf "$PWD/dist"

# List workspace projects whose current version has no release tag (i.e. not yet published).
# Pass --names to get a bare newline-separated list of project names only.
[group('release')]
pending-releases *args:
    uv run --python "{{tooling_python}}" .monorepo/bump_version.py pending-releases {{args}}

# Update the version specifier for an internal dependency across all projects.
# Only modifies projects that already declare the dependency.
# Example: just set-constraint dissect.cstruct ">=4.7,<5"
[group('release')]
set-constraint package specifier:
    uv run --python "{{tooling_python}}" .monorepo/set_constraint.py '{{package}}' '{{specifier}}'

# Bump the minor version of one or more workspace projects.
# Specify individual project names, or 'auto' to bump only projects with new
# commits since their last release tag (pending projects are silently skipped).
# Refuses to bump any explicitly named project whose current version has no
# release tag yet — release pending projects first to avoid double-bumps.
# Refuses to bump any explicitly named project with no new commits since its
# last release tag — there is nothing to release.
# Example: just bump dissect.util dissect.cstruct
# Example: just bump auto
[group('release')]
bump +packages:
    uv run --python "{{tooling_python}}" .monorepo/bump_version.py bump {{packages}}
    uv lock

# Bump the patch version of one or more workspace projects.
# 'auto' is not supported — patch bumps always require explicit project names.
# Subject to the same guards as 'just bump': refuses to bump projects with no
# release tag (double-bump guard) or no new commits since the last release tag.
# Example: just bump-patch dissect.util
# Example: just bump-patch dissect.util dissect.cstruct
[group('release')]
bump-patch +packages:
    uv run --python "{{tooling_python}}" .monorepo/bump_version.py bump --patch {{packages}}
    uv lock

# Regenerate the dissect meta-project dependency list from current workspace versions.
[group('release')]
update-meta:
    uv run --python "{{tooling_python}}" .monorepo/update_meta_deps.py

# Run ruff check+format over all projects.
# Pass fix="true" to auto-fix instead of reporting.
[group('lint')]
ruff fix="false":
    uv run --group dev --python "{{tooling_python}}" ruff check {{ if fix == "true" { "--fix" } else { "" } }}
    uv run --group dev --python "{{tooling_python}}" ruff format {{ if fix == "true" { "" } else { "--check" } }}

# Run vermin minimum-version check over all projects.
# `typing_extensions` is excluded because vermin reports it as requiring ~2/~3
# (the module's own declared compatibility range), which is a false positive
# unrelated to the actual code under analysis.
# See: https://github.com/netromdk/vermin/issues/330
[group('lint')]
vermin:
    uv run --group dev --python "{{tooling_python}}" vermin -t={{default_python}}- --no-tips --lint --exclude typing_extensions projects

# Check formatting and linting (ruff + vermin).
[group('basics')]
[group('lint')]
lint:
    just ruff
    just vermin

# Auto-fix ruff issues (vermin has no auto-fix).
[group('basics')]
[group('lint')]
fix:
    just ruff true

# Run all tooling scripts tests (unit and integration)
# Example: just test-tooling -v
[group('tests-monorepo')]
test-tooling *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    export MONOREPO_FIXTURE="${MONOREPO_FIXTURE:-.}"
    uv run --group dev --python "{{tooling_python}}" pytest .monorepo/tests/ {{flags}}

# Run tooling unit tests
# Example: just test-tooling-unit -x
[group('tests-monorepo')]
test-tooling-unit *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    export MONOREPO_FIXTURE="${MONOREPO_FIXTURE:-.}"
    uv run --group dev --python "{{tooling_python}}" pytest .monorepo/tests/unit {{flags}}

# Run tooling integration tests
# Example: just test-tooling-integration -k "test_bump"
[group('tests-monorepo')]
test-tooling-integration *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    export MONOREPO_FIXTURE="${MONOREPO_FIXTURE:-.}"
    uv run --group dev --python "{{tooling_python}}" pytest .monorepo/tests/integration {{flags}}

# Run ruff check+format over the monorepo tooling scripts.
# Pass fix="true" to auto-fix instead of reporting.
[group('lint')]
lint-tooling fix="false":
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "{{fix}}" = "true" ]; then
        uv run --group dev --python "{{tooling_python}}" ruff check --fix .monorepo
        uv run --group dev --python "{{tooling_python}}" ruff format .monorepo
    else
        uv run --group dev --python "{{tooling_python}}" ruff check .monorepo
        uv run --group dev --python "{{tooling_python}}" ruff format --check .monorepo
    fi

# Build the Sphinx API-reference docs for every project that has a tests/_docs/
# directory and fail if sphinx-build emits any warnings.
# All workspace projects are installed as editable so autoapi can resolve imports
# across sibling projects.
# Example: just docs-check
[group('docs')]
docs-check:
    uv run --group docs --all-packages --all-extras --python "{{tooling_python}}" bash .monorepo/docs-check.sh

# Remove all Sphinx build artefacts (cached environment + autoapi-generated RST
# files) so that the next docs-check starts from a clean state.
# Run this after changing conf.py or autoapi_options to avoid stale output.
# Example: just docs-clean
[group('docs')]
docs-clean:
    #!/usr/bin/env bash
    set -euo pipefail
    for d in projects/*/tests/_docs; do
        [[ -d "$d" ]] || continue
        rm -rf "$d/build" "$d/api"
    done

# Sync the workspace virtual environment.
# Creates (or updates) the default venv, installs all workspace projects as
# editable with all extras and the dev dependency group.
# Example: just sync
# Example: just sync 3.12
[group('basics')]
sync env=default_python:
    uv sync --group dev --all-packages --all-extras --python {{env}}

# Run pytest for a single project using `uv` to create the environment.
# --all-packages installs all workspace members as editable so sibling deps are importable.
# --all-extras ensures optional dependencies (e.g. backports.zstd) are available.
# -n auto (pytest-xdist): distributes tests across one worker process per CPU core.
#   Tests run concurrently; order is non-deterministic; each worker is a fresh subprocess.
# Extra pytest args follow project+env and are forwarded verbatim; quoting is preserved
# via [positional-arguments], so expressions with spaces work without extra quoting
# (env must be given explicitly to pass extra args, since it precedes them).
# Example: just test dissect.xfs 3.11
# Example: just test dissect.xfs 3.11 -k test_foo
# Example: just test dissect.xfs 3.11 -k "serialize and not slow"
[group('basics')]
[group('tests')]
[positional-arguments]
test project env=default_python *args:
    #!/usr/bin/env bash
    set -uo pipefail
    shift 2  # drop project + env; "$@" is now just the extra pytest args
    uv run --group dev --all-packages --all-extras --python {{env}} \
        pytest -n auto projects/{{project}} "$@" \
        || exit_code=$?
    # Exit code 5 means no tests were collected — not a failure.
    [ "${exit_code:-0}" -eq 5 ] || exit "${exit_code:-0}"

# Run pytest for every project using the given Python version.
# Skips directories that don't have a pyproject.toml.
# A failing project does not stop the run: the failed projects are listed at the
# end and the recipe exits non-zero. Ctrl-C stops the whole run.
# Extra pytest args follow env and are forwarded verbatim (quoting preserved).
# Example: just test-all 3.10 -k test_foo
# Example: just test-all 3.10 -k "serialize and not slow"
[group('tests')]
[group('basics')]
[positional-arguments]
test-all env=default_python *args:
    #!/usr/bin/env bash
    set -euo pipefail
    shift 1  # drop env; "$@" is now just the extra pytest args
    # Without this, Ctrl-C would only end the current project and the loop would go on.
    trap 'exit 130' INT
    failed=()
    for d in projects/*; do
        if [ -f "$d/pyproject.toml" ]; then
            project_name=$(basename "$d")
            echo "--- Running tests for $project_name with Python {{env}} ---"
            just test "$project_name" {{env}} "$@" || failed+=("$project_name")
        fi
    done
    if (( ${#failed[@]} )); then
        echo "Tests FAILED with Python {{env}} for: ${failed[*]}" >&2
        exit 1
    fi

# Run pytest for every project across all configured Python environments.
# Reads python-versions from [tool.monorepo.test] in pyproject.toml.
# Like test-all, a failing version does not stop the run.
[group('tests')]
test-all-envs:
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'exit 130' INT
    envs=$(uv run --python "{{tooling_python}}" .monorepo/python_versions.py --format versions)
    failed=()
    for env in $envs; do
        echo "=== Testing with Python $env ==="
        just test-all "$env" || failed+=("$env")
    done
    if (( ${#failed[@]} )); then
        echo "Tests FAILED with Python ${failed[*]} (failed projects are listed at the end of each run)" >&2
        exit 1
    fi

# Run tests only for projects affected by changes vs a base ref.
# Like test-all, a failing project does not stop the run.
# Example: just test-affected origin/main 3.11
[group('tests')]
[group('basics')]
test-affected ref="origin/main" env=default_python:
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'exit 130' INT
    # git diff only sees files git already tracks, so also list new files that have not
    # been added yet (ignored files excluded). Keep these as separate assignments: inside
    # a single $(...) a failing git diff (e.g. an unknown ref) would go unnoticed.
    changed=$(git diff --name-only {{ref}})
    untracked=$(git ls-files --others --exclude-standard)
    packages=$(printf '%s\n' "$changed" "$untracked" | uv run --python "{{tooling_python}}" .monorepo/affected_tests.py)
    if [ -z "$packages" ]; then
        echo "No projects affected. Nothing to do."
        exit 0
    fi
    echo "Affected projects: $packages"
    failed=()
    for pkg in $packages; do
        echo "--- Running tests for $pkg with Python {{env}} ---"
        just test "$pkg" {{env}} || failed+=("$pkg")
    done
    if (( ${#failed[@]} )); then
        echo "Tests FAILED with Python {{env}} for: ${failed[*]}" >&2
        exit 1
    fi

# Compile the Rust extension in-place for a single native project.
# The .so lands in src/..., directly visible to the uv editable install.
# Pass env to pin the Python version so the .so ABI matches the test run.
# Requires: cargo/rustup installed locally.
# Example: just build-native-inplace dissect.util 3.12
[group('build-native')]
build-native-inplace project env=default_python:
    #!/usr/bin/env bash
    set -euo pipefail
    cd projects/{{project}}
    uv run --python {{env}} --with setuptools-rust python -c "from setuptools import setup; setup()" build_ext --inplace

# Compile the Rust extensions in-place for all native projects.
# Example: just build-all-native-inplace 3.12
[group('build-native')]
build-all-native-inplace env=default_python:
    #!/usr/bin/env bash
    set -euo pipefail
    native_projects=$(uv run --python "{{tooling_python}}" .monorepo/native_projects.py)
    if [[ -z "$native_projects" ]]; then
        echo "No native projects found."
        exit 0
    fi
    for pkg in $native_projects; do
        echo "--- Building native extension for $pkg with Python {{env}} ---"
        just build-native-inplace "$pkg" {{env}}
    done

# Compile the Rust extension in-place and run pytest with DISSECT_FORCE_NATIVE set.
# Fails (not skips) if the compiled extension cannot be imported.
# Extra pytest args follow project+env and are forwarded verbatim (quoting preserved).
# Example: just test-native dissect.util 3.12
# Example: just test-native dissect.util 3.12 -k test_lz4
# Example: just test-native dissect.util 3.12 -k "lz4 or zstd"
[group('tests-native')]
[positional-arguments]
test-native project env=default_python *args:
    #!/usr/bin/env bash
    set -euo pipefail
    shift 2  # drop project + env; "$@" is now just the extra pytest args
    just build-native-inplace {{project}} {{env}}
    DISSECT_FORCE_NATIVE=1 just test {{project}} {{env}} "$@"

# Build all native extensions in-place, then run the full test suite across every project.
# DISSECT_FORCE_NATIVE causes native projects to fail (not skip) if the .so is unavailable.
# Example: just test-native-all 3.10
[group('tests-native')]
test-native-all env=default_python:
    just build-all-native-inplace {{env}}
    DISSECT_FORCE_NATIVE=1 just test-all {{env}}

# Build all native extensions in-place, then run tests for affected projects only.
# All extensions are always built (not just affected ones) so that non-affected native
# projects are available as compiled dependencies for the projects under test.
# Trade-off: O(all native) builds vs. O(affected native) — acceptable while the number
# of native projects stays small and each has a pure-Python fallback.
# DISSECT_FORCE_NATIVE causes native projects to fail (not skip) if the .so is unavailable.
# Example: just test-native-affected origin/main 3.10
[group('tests-native')]
test-native-affected ref="origin/main" env=default_python:
    just build-all-native-inplace {{env}}
    DISSECT_FORCE_NATIVE=1 just test-affected {{ref}} {{env}}

# Build native wheels (abi3 + free-threaded) for a single project via cibuildwheel.
# Runs abi3audit on the produced abi3 wheels to verify stable-ABI compliance.
# Python versions are taken from [tool.monorepo.test] python-versions.
# archs: value for CIBW_ARCHS — "auto" means host arch only; space-separated list enables
#        additional targets (caller must configure QEMU first for non-native arches).
# Requires Docker for Linux builds.
# Example: just build-native-wheels dissect.util
# Example: just build-native-wheels dissect.util "x86_64 i686 aarch64"
[group('build-native')]
build-native-wheels pkg archs="auto":
    #!/usr/bin/env bash
    set -euo pipefail
    out="dist/{{pkg}}"
    mkdir -p "$out"
    # CIBW_BUILD lists abi3 CPython + PyPy identifiers derived from python_versions.py.
    # Free-threaded targets (cp3??t-*) are handled separately in pass 2.
    cibw_build=$(uv run --python "{{tooling_python}}" .monorepo/python_versions.py --format cibw-build)
    min_abi=$(uv run --python "{{tooling_python}}" .monorepo/python_versions.py --format min-cpython-abi)
    echo "--- Building abi3 + free-threaded wheels for {{pkg}} (archs: {{archs}}) ---"
    # Pass 1: abi3 CPython + PyPy — py-limited-api floor derived from python-versions.
    CIBW_BUILD="$cibw_build" CIBW_ARCHS="{{archs}}" \
        CIBW_CONFIG_SETTINGS="--build-rust --build-option=--py-limited-api=$min_abi" \
        uv tool run --from "cibuildwheel==3.3.0" cibuildwheel \
            --config-file pyproject.toml \
            --output-dir "$out" \
            "projects/{{pkg}}"
    # Pass 2: free-threaded builds cannot use Py_LIMITED_API.
    CIBW_BUILD="cp3??t-*" CIBW_ARCHS="{{archs}}" \
        CIBW_CONFIG_SETTINGS="--build-rust" \
        uv tool run --from "cibuildwheel==3.3.0" cibuildwheel \
            --config-file pyproject.toml \
            --output-dir "$out" \
            "projects/{{pkg}}"
    # --- abi3audit (verify stable-ABI compliance of abi3 wheels) ---
    abi3_wheels=("$out"/*-abi3-*.whl)
    if [[ -e "${abi3_wheels[0]}" ]]; then
        echo "--- Running abi3audit for {{pkg}} ---"
        uv tool run abi3audit --strict --report "${abi3_wheels[@]}"
    fi

# Build native wheels for all native projects, or a caller-specified subset.
# archs: "auto" for host arch only (suitable for PRs); space-separated list for
#        multi-arch builds (caller must configure QEMU first for non-native arches).
# packages: space-separated project names, or 'all' to build every native project.
# Like test-all, a failing project does not stop the run.
# Example: just test-native-wheels                               # host arch only, all native projects
# Example: just test-native-wheels "x86_64 i686 aarch64"          # multi-arch (nightly/release)
# Example: just test-native-wheels auto "dissect.util dissect.fve" # specific projects only
[group('tests-native')]
test-native-wheels archs="auto" packages="all":
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'exit 130' INT
    to_build="{{packages}}"
    if [[ "$to_build" == "all" ]]; then
        to_build=$(uv run --python "{{tooling_python}}" .monorepo/native_projects.py)
    fi
    failed=()
    for pkg in $to_build; do
        just build-native-wheels "$pkg" "{{archs}}" || failed+=("$pkg")
    done
    if (( ${#failed[@]} )); then
        echo "Wheel build or tests FAILED for: ${failed[*]}" >&2
        exit 1
    fi
