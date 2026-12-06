#!/usr/bin/env bash
#
# setup.sh — fetch and build the PQC OpenSSL stack into ./workspace (git-ignored).
#
#   OpenSSL (pinned tag)  ->  custom liboqs  ->  custom oqs-provider
#
# Layout produced:
#   workspace/src/{openssl,liboqs,oqs-provider}   full git clones (you can commit/push from here)
#   workspace/build/{openssl,liboqs,oqs-provider} out-of-tree build dirs
#   workspace/install/                             single install prefix
#       bin/openssl
#       lib/libcrypto.*, lib/libssl.*, lib/liboqs.*
#       lib/ossl-modules/oqsprovider.{so,dylib}
#   workspace/openssl.cnf                          activates default + oqsprovider
#   workspace/env.sh                               `source` it to use the stack
#
# Usage:
#   ./setup.sh [command] [options]
#
# Commands:
#   all       fetch + build everything (default)
#   fetch     clone or update the sources only
#   build     build components (default: openssl liboqs oqs-provider)
#   status    show the checked-out revision of each source and the install state
#   verify    run the installed openssl and list the oqsprovider signature algorithms
#   clean     remove build + install dirs (keeps sources); add --all to drop sources too
#
# Options:
#   --only <list>   comma-separated subset: openssl,liboqs,oqs-provider
#   --generate      re-run oqs-provider's code generator (oqs-template/generate.py)
#                   against workspace/src/liboqs before building the provider.
#                   This modifies the oqs-provider source tree.
#   --fresh         wipe the selected components' build dirs before building
#   -j, --jobs N    parallel build jobs (default: number of CPUs)
#   -h, --help      show this help
#
# Every setting in the CONFIG block below can be overridden from the environment, e.g.
#   LIBOQS_BRANCH=my-branch ./setup.sh
#   LIBOQS_CMAKE_ARGS="-DOQS_DIST_BUILD=OFF" ./setup.sh build --only liboqs,oqs-provider

set -euo pipefail

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------
OPENSSL_REPO="${OPENSSL_REPO:-https://github.com/openssl/openssl.git}"
OPENSSL_TAG="${OPENSSL_TAG:-openssl-4.1.1}"

LIBOQS_REPO="${LIBOQS_REPO:-https://github.com/DoNotDisturbs/liboqs.git}"
LIBOQS_BRANCH="${LIBOQS_BRANCH:-0.16.0-round3-dev}"          # TODO: set final branch

OQSPROV_REPO="${OQSPROV_REPO:-https://github.com/DoNotDisturbs/oqs-provider.git}"
OQSPROV_BRANCH="${OQSPROV_BRANCH:-0.12.0-round3-dev}"        # TODO: set final branch

BUILD_TYPE="${BUILD_TYPE:-Release}"
# Extra arguments passed straight through to each build's configure step.
OPENSSL_CONFIG_ARGS="${OPENSSL_CONFIG_ARGS:-}"
LIBOQS_CMAKE_ARGS="${LIBOQS_CMAKE_ARGS:-}"
OQSPROV_CMAKE_ARGS="${OQSPROV_CMAKE_ARGS:-}"

# ----------------------------------------------------------------------------
# Paths
# ----------------------------------------------------------------------------
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WS="${WORKSPACE:-$ROOT/workspace}"
SRC="$WS/src"
BLD="$WS/build"
PREFIX="$WS/install"
MODULES_DIR="$PREFIX/lib/ossl-modules"

OS="$(uname -s)"
if [ "$OS" = "Darwin" ]; then
    MOD_EXT="dylib"; LIBPATH_VAR="DYLD_LIBRARY_PATH"
    NCPU="$(sysctl -n hw.ncpu)"
else
    MOD_EXT="so"; LIBPATH_VAR="LD_LIBRARY_PATH"
    NCPU="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)"
fi

ALL_COMPONENTS="openssl liboqs oqs-provider"

# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_B=$'\033[1m'; C_G=$'\033[32m'; C_Y=$'\033[33m'; C_R=$'\033[31m'; C_0=$'\033[0m'
else
    C_B=""; C_G=""; C_Y=""; C_R=""; C_0=""
fi
log()  { printf '%s==>%s %s\n' "$C_B$C_G" "$C_0" "$*"; }
warn() { printf '%swarning:%s %s\n' "$C_Y" "$C_0" "$*" >&2; }
die()  { printf '%serror:%s %s\n' "$C_R" "$C_0" "$*" >&2; exit 1; }

usage() { sed -n '2,/^set -euo/p' "${BASH_SOURCE[0]}" | sed '$d' | sed 's/^# \{0,1\}//'; }

need() {
    local missing=""
    for t in "$@"; do command -v "$t" >/dev/null 2>&1 || missing="$missing $t"; done
    [ -z "$missing" ] || die "missing required tools:$missing"
}

has() { case " $COMPONENTS " in *" $1 "*) return 0 ;; esac; return 1; }

is_dirty() { [ -n "$(git -C "$1" status --porcelain --untracked-files=no)" ]; }

# Clone or update a repo that tracks a branch.
sync_branch() {  # name url branch
    local name="$1" url="$2" branch="$3" dir="$SRC/$1"
    if [ ! -d "$dir/.git" ]; then
        log "cloning $name ($branch)"
        git clone --branch "$branch" "$url" "$dir"
        return
    fi
    log "updating $name ($branch)"
    git -C "$dir" remote set-url origin "$url"
    git -C "$dir" fetch --prune origin
    if is_dirty "$dir"; then
        warn "$name has local changes; leaving the checkout as is ($(git -C "$dir" rev-parse --abbrev-ref HEAD))"
        return
    fi
    if git -C "$dir" show-ref --verify --quiet "refs/heads/$branch"; then
        git -C "$dir" checkout -q "$branch"
    else
        git -C "$dir" checkout -q -b "$branch" --track "origin/$branch"
    fi
    git -C "$dir" merge --ff-only -q "origin/$branch" \
        || warn "$name: local $branch has diverged from origin/$branch; not updated"
}

# Clone or move a shallow checkout to a tag.
sync_tag() {  # name url tag
    local name="$1" url="$2" tag="$3" dir="$SRC/$1"
    if [ ! -d "$dir/.git" ]; then
        log "cloning $name ($tag)"
        git -c advice.detachedHead=false clone --depth 1 --branch "$tag" "$url" "$dir"
        return
    fi
    if [ "$(git -C "$dir" describe --tags --exact-match 2>/dev/null || true)" = "$tag" ]; then
        log "$name already at $tag"
        return
    fi
    is_dirty "$dir" && die "$name has local changes; refusing to switch to $tag"
    log "switching $name to $tag"
    git -C "$dir" fetch --depth 1 origin "refs/tags/$tag:refs/tags/$tag"
    git -C "$dir" -c advice.detachedHead=false checkout -q "$tag"
}

prepare_build_dir() {  # dir
    if [ "$FRESH" = 1 ]; then rm -rf "$1"; fi
    mkdir -p "$1"
}

# ----------------------------------------------------------------------------
# Steps
# ----------------------------------------------------------------------------
do_fetch() {
    need git
    mkdir -p "$SRC"
    if has openssl;      then sync_tag    openssl      "$OPENSSL_REPO" "$OPENSSL_TAG"; fi
    if has liboqs;       then sync_branch liboqs       "$LIBOQS_REPO"  "$LIBOQS_BRANCH"; fi
    if has oqs-provider; then sync_branch oqs-provider "$OQSPROV_REPO" "$OQSPROV_BRANCH"; fi
}

build_openssl() {
    need perl make
    local src="$SRC/openssl" bld="$BLD/openssl"
    [ -d "$src" ] || die "openssl source missing; run ./setup.sh fetch"
    prepare_build_dir "$bld"

    # Reconfigure whenever the source tag changes or nothing is configured yet.
    local want; want="$(git -C "$src" describe --tags --always) $OPENSSL_CONFIG_ARGS"
    if [ ! -f "$bld/Makefile" ] || [ "$(cat "$bld/.configured" 2>/dev/null)" != "$want" ]; then
        rm -rf "$bld"; mkdir -p "$bld"
        log "configuring OpenSSL ($OPENSSL_TAG)"
        local extra=""
        # Bake the lib dir into the binaries on Linux; macOS uses absolute install names.
        [ "$OS" != "Darwin" ] && extra="-Wl,-rpath,$PREFIX/lib"
        # shellcheck disable=SC2086
        (cd "$bld" && "$src/Configure" \
            --prefix="$PREFIX" --openssldir="$PREFIX/ssl" --libdir=lib \
            shared no-tests no-docs $extra $OPENSSL_CONFIG_ARGS)
        echo "$want" > "$bld/.configured"
    fi
    log "building OpenSSL"
    make -C "$bld" -j"$JOBS"
    make -C "$bld" install_sw install_ssldirs >/dev/null
}

build_liboqs() {
    need cmake ninja
    local src="$SRC/liboqs" bld="$BLD/liboqs"
    [ -d "$src" ] || die "liboqs source missing; run ./setup.sh fetch"
    [ -x "$PREFIX/bin/openssl" ] || die "OpenSSL is not installed in $PREFIX; build it first"
    prepare_build_dir "$bld"
    log "configuring liboqs ($(git -C "$src" rev-parse --abbrev-ref HEAD) @ $(git -C "$src" rev-parse --short HEAD))"
    # shellcheck disable=SC2086
    cmake -G Ninja -S "$src" -B "$bld" \
        -DCMAKE_BUILD_TYPE="$BUILD_TYPE" \
        -DCMAKE_INSTALL_PREFIX="$PREFIX" \
        -DCMAKE_INSTALL_LIBDIR=lib \
        -DCMAKE_INSTALL_RPATH="$PREFIX/lib" \
        -DCMAKE_PREFIX_PATH="$PREFIX" \
        -DOPENSSL_ROOT_DIR="$PREFIX" \
        -DOQS_USE_OPENSSL=ON \
        -DBUILD_SHARED_LIBS=OFF \
        -DOQS_BUILD_ONLY_LIB=ON \
        $LIBOQS_CMAKE_ARGS
    log "building liboqs"
    cmake --build "$bld" -j "$JOBS"
    cmake --install "$bld" >/dev/null
}

generate_provider() {
    local src="$SRC/oqs-provider" venv="$WS/.venv"
    need python3
    if [ ! -x "$venv/bin/python" ]; then
        log "creating python venv for the oqs-provider generator"
        python3 -m venv "$venv"
        "$venv/bin/pip" install -q -r "$src/oqs-template/requirements.txt"
    fi
    log "regenerating oqs-provider sources from workspace/src/liboqs"
    (cd "$src" && LIBOQS_SRC_DIR="$SRC/liboqs" "$venv/bin/python" oqs-template/generate.py)
    is_dirty "$src" && warn "oqs-provider source tree changed by the generator; review with: git -C $src diff"
    return 0
}

build_provider() {
    need cmake ninja
    local src="$SRC/oqs-provider" bld="$BLD/oqs-provider"
    [ -d "$src" ] || die "oqs-provider source missing; run ./setup.sh fetch"
    [ -f "$PREFIX/lib/cmake/liboqs/liboqsConfig.cmake" ] || die "liboqs is not installed in $PREFIX; build it first"
    [ "$GENERATE" = 1 ] && generate_provider
    prepare_build_dir "$bld"
    log "configuring oqs-provider ($(git -C "$src" rev-parse --abbrev-ref HEAD) @ $(git -C "$src" rev-parse --short HEAD))"
    # shellcheck disable=SC2086
    cmake -G Ninja -S "$src" -B "$bld" \
        -DCMAKE_BUILD_TYPE="$BUILD_TYPE" \
        -DCMAKE_INSTALL_PREFIX="$PREFIX" \
        -DCMAKE_INSTALL_RPATH="$PREFIX/lib" \
        -DCMAKE_PREFIX_PATH="$PREFIX" \
        -DOPENSSL_ROOT_DIR="$PREFIX" \
        -Dliboqs_DIR="$PREFIX/lib/cmake/liboqs" \
        -DOPENSSL_MODULES_PATH="$MODULES_DIR" \
        $OQSPROV_CMAKE_ARGS
    log "building oqs-provider"
    cmake --build "$bld" -j "$JOBS"
    cmake --install "$bld" >/dev/null
}

write_runtime_files() {
    mkdir -p "$WS"
    cat > "$WS/openssl.cnf" <<EOF
# Generated by setup.sh — loads the default provider and oqsprovider.
openssl_conf = openssl_init

[openssl_init]
providers = provider_sect

[provider_sect]
default = default_sect
oqsprovider = oqsprovider_sect

[default_sect]
activate = 1

[oqsprovider_sect]
module = $MODULES_DIR/oqsprovider.$MOD_EXT
activate = 1

[req]
distinguished_name = req_dn

[req_dn]
EOF
    cat > "$WS/env.sh" <<EOF
# Generated by setup.sh. Use with:  source workspace/env.sh
export PQC_PREFIX="$PREFIX"
export PATH="$PREFIX/bin:\$PATH"
export OPENSSL_MODULES="$MODULES_DIR"
export OPENSSL_CONF="$WS/openssl.cnf"
export $LIBPATH_VAR="$PREFIX/lib\${$LIBPATH_VAR:+:\$$LIBPATH_VAR}"
EOF
}

do_build() {
    mkdir -p "$BLD" "$PREFIX"
    if has openssl;      then build_openssl;  fi
    if has liboqs;       then build_liboqs;   fi
    if has oqs-provider; then build_provider; fi
    write_runtime_files
    log "done — installed into $PREFIX"
}

run_openssl() {
    OPENSSL_MODULES="$MODULES_DIR" OPENSSL_CONF="$WS/openssl.cnf" \
        env "$LIBPATH_VAR=$PREFIX/lib" "$PREFIX/bin/openssl" "$@"
}

do_verify() {
    [ -x "$PREFIX/bin/openssl" ] || die "no openssl in $PREFIX; run ./setup.sh build"
    [ -f "$MODULES_DIR/oqsprovider.$MOD_EXT" ] || die "oqsprovider not installed in $MODULES_DIR"
    log "$(run_openssl version)"
    run_openssl list -providers
    local sigs; sigs="$(run_openssl list -signature-algorithms -provider oqsprovider)"
    log "oqsprovider signature algorithms: $(printf '%s\n' "$sigs" | grep -c .)"
    printf '%s\n' "$sigs"
}

do_status() {
    local name dir
    for name in $ALL_COMPONENTS; do
        dir="$SRC/$name"
        if [ -d "$dir/.git" ]; then
            printf '%-13s %s @ %s%s\n' "$name" \
                "$(git -C "$dir" describe --tags --exact-match 2>/dev/null || git -C "$dir" rev-parse --abbrev-ref HEAD)" \
                "$(git -C "$dir" rev-parse --short HEAD)" \
                "$(is_dirty "$dir" && echo ' (modified)' || true)"
        else
            printf '%-13s not fetched\n' "$name"
        fi
    done
    printf '%-13s %s\n' "install" "$([ -x "$PREFIX/bin/openssl" ] && echo "$PREFIX" || echo 'not built')"
}

do_clean() {
    log "removing $BLD and $PREFIX"
    rm -rf "$BLD" "$PREFIX" "$WS/openssl.cnf" "$WS/env.sh"
    if [ "$CLEAN_ALL" = 1 ]; then
        local name
        for name in liboqs oqs-provider; do
            if [ -d "$SRC/$name/.git" ] && { is_dirty "$SRC/$name" \
                || [ -n "$(git -C "$SRC/$name" log --oneline --branches --not --remotes)" ]; }; then
                die "$name has uncommitted or unpushed work; not removing sources"
            fi
        done
        log "removing $WS"
        rm -rf "$WS"
    fi
}

# ----------------------------------------------------------------------------
# Argument parsing
# ----------------------------------------------------------------------------
CMD="all"; COMPONENTS="$ALL_COMPONENTS"; GENERATE=0; FRESH=0; CLEAN_ALL=0; JOBS="$NCPU"
case "${1:-}" in
    all|fetch|build|status|verify|clean) CMD="$1"; shift ;;
esac
while [ $# -gt 0 ]; do
    case "$1" in
        --only)      [ $# -ge 2 ] || die "--only needs a value"; COMPONENTS="$(echo "$2" | tr ',' ' ')"; shift 2 ;;
        --generate)  GENERATE=1; shift ;;
        --fresh)     FRESH=1; shift ;;
        --all)       CLEAN_ALL=1; shift ;;
        -j|--jobs)   [ $# -ge 2 ] || die "$1 needs a value"; JOBS="$2"; shift 2 ;;
        -h|--help)   usage; exit 0 ;;
        *)           usage >&2; die "unknown argument: $1" ;;
    esac
done
for c in $COMPONENTS; do
    case " $ALL_COMPONENTS " in *" $c "*) ;; *) die "unknown component: $c" ;; esac
done

case "$CMD" in
    all)    do_fetch; do_build; do_verify ;;
    fetch)  do_fetch ;;
    build)  do_build ;;
    status) do_status ;;
    verify) do_verify ;;
    clean)  do_clean ;;
esac
