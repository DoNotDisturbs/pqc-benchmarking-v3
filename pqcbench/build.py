"""Fetch the sources and build the OpenSSL + liboqs + oqs-provider stacks."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .config import BUILD, LOGS, ROOT, SRC, BenchError, Stack, load

TOOLS = ("git", "perl", "make", "cmake", "ninja", "cc")


def say(text: str) -> None:
    print(f"==> {text}", flush=True)


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode:
        raise BenchError(f"git {' '.join(args)} failed in {repo}:\n{done.stderr.strip()}")
    return done.stdout.strip()


def run_logged(cmd: list, log: Path, cwd: Path | None = None) -> None:
    """Run a build command with its output in a log; on failure show the end of the log."""
    log.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(c) for c in cmd]
    with log.open("a") as out:
        out.write(f"\n+ {' '.join(cmd)}\n")
        out.flush()
        code = subprocess.run(cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT).returncode
    if code:
        lines = log.read_text(errors="replace").splitlines()
        errors = [x for x in lines if "error:" in x.lower()][:5]
        raise BenchError("\n".join([f"command failed with exit code {code}: {' '.join(cmd)}",
                                    *errors, "--- end of log", *lines[-15:], f"--- full log: {log}"]))


# --- sources ----------------------------------------------------------------


def sync_branch(repo: Path, url: str, branch: str, patches: list[str], fetch: bool = True) -> None:
    """Clone a branch or fast-forward the existing clone to it, then apply the patches.

    The patches of the last build are taken out first. Any other local change is an error."""
    if not (repo / ".git").exists():
        say(f"cloning {repo.name} ({branch}) from {url}")
        repo.parent.mkdir(parents=True, exist_ok=True)
        git(repo.parent, "clone", "--quiet", "--single-branch", "--branch", branch, url, str(repo))
        fetch = False
    applied = repo / ".git/bench-applied.patch"
    if applied.exists():
        git(repo, "apply", "-R", str(applied))
        applied.unlink()
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        raise BenchError(f"{repo} has local changes. Commit them in the fork, or remove them, and retry.")
    if fetch:
        git(repo, "remote", "set-url", "origin", url)
        git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        git(repo, "merge", "--quiet", "--ff-only", f"origin/{branch}")
    if patches:
        applied.write_text("".join((ROOT / p).read_text() for p in patches))
        git(repo, "apply", str(applied))


def sync_openssl(cfg: dict, profile: str) -> Path:
    """The pinned OpenSSL release with the profile's patches applied, in its own tree."""
    ossl = cfg["openssl"]
    repo = SRC / f"openssl-{profile}"
    if not (repo / ".git").exists():
        say(f"cloning OpenSSL {ossl['tag']} ({profile})")
        repo.parent.mkdir(parents=True, exist_ok=True)
        git(repo.parent, "-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1",
            "--branch", ossl["tag"], ossl["url"], str(repo))
    head = git(repo, "rev-parse", "HEAD")
    if head != ossl["commit"]:
        raise BenchError(f"{repo} is at {head}, expected {ossl['commit']} ({ossl['tag']}). "
                         f"Delete that folder and run setup again.")
    git(repo, "checkout", "--quiet", "--", ".")
    for patch in cfg["profiles"][profile]["openssl_patches"]:
        git(repo, "apply", str(ROOT / patch))
    return repo


# --- builds -----------------------------------------------------------------


def _fingerprint(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def build_openssl(cfg: dict, profile: str, jobs: int) -> None:
    patches = [(ROOT / p).read_text() for p in cfg["profiles"][profile]["openssl_patches"]]
    want = _fingerprint(cfg["openssl"], patches)
    base = BUILD / "openssl" / profile
    prefix, stamp = base / "install", base / "built"
    if stamp.exists() and stamp.read_text() == want:
        say(f"OpenSSL ({profile}) is up to date")
        return
    src = sync_openssl(cfg, profile)
    log = LOGS / f"openssl-{profile}.log"
    log.unlink(missing_ok=True)
    shutil.rmtree(base, ignore_errors=True)
    (base / "build").mkdir(parents=True)
    say(f"building OpenSSL ({profile})")
    run_logged([src / "Configure", f"--prefix={prefix}", f"--openssldir={prefix}/ssl", "--libdir=lib",
                *cfg["openssl"]["configure"], f"-Wl,-rpath,{prefix}/lib"], log, cwd=base / "build")
    run_logged(["make", f"-j{jobs}"], log, cwd=base / "build")
    run_logged(["make", "install_sw", "install_ssldirs"], log, cwd=base / "build")
    stamp.write_text(want)


def build_liboqs(cfg: dict, stack: Stack, src: Path, jobs: int) -> None:
    script = src / cfg["rounds"][stack.round]["build_script"]
    opt = cfg["profiles"][stack.profile]["liboqs_opt"]
    options = [f"-DCMAKE_INSTALL_PREFIX={stack.prefix}", "-DCMAKE_INSTALL_LIBDIR=lib",
               f"-DOPENSSL_ROOT_DIR={stack.openssl_prefix}", "-DOQS_USE_OPENSSL=ON", "-DBUILD_SHARED_LIBS=OFF"]
    # The script compiles everything again each time, so skip it when nothing changed.
    want = _fingerprint(git(src, "rev-parse", "HEAD"), opt, options,
                        (BUILD / "openssl" / stack.profile / "built").read_text())
    stamp = stack.dir / "liboqs-built"
    if stamp.exists() and stamp.read_text() == want:
        say(f"liboqs ({stack.name}) is up to date")
        return
    stamp.unlink(missing_ok=True)
    log = LOGS / f"{stack.name}-liboqs.log"
    log.unlink(missing_ok=True)
    say(f"building liboqs ({stack.name}: {script.name} --opt {opt})")
    run_logged([script, "--opt", opt, "-b", stack.liboqs_build, "-j", jobs, "--lib-only", "--no-link", "--",
                *options], log)
    run_logged(["cmake", "--install", stack.liboqs_build], log)
    stamp.write_text(want)


def build_provider(stack: Stack, src: Path, jobs: int) -> None:
    log = LOGS / f"{stack.name}-provider.log"
    log.unlink(missing_ok=True)
    out = stack.dir / "provider"
    say(f"building oqs-provider ({stack.name})")
    run_logged(["cmake", "-G", "Ninja", "-S", src, "-B", out, "-DCMAKE_BUILD_TYPE=Release",
                f"-DCMAKE_INSTALL_PREFIX={stack.prefix}",
                f"-DCMAKE_INSTALL_RPATH={stack.openssl_prefix}/lib",
                f"-DOPENSSL_ROOT_DIR={stack.openssl_prefix}",
                f"-Dliboqs_DIR={stack.prefix}/lib/cmake/liboqs",
                f"-DOPENSSL_MODULES_PATH={stack.modules}"], log)
    run_logged(["cmake", "--build", out, "-j", jobs], log)
    run_logged(["cmake", "--install", out], log)


def write_openssl_conf(stack: Stack) -> None:
    stack.openssl_conf.write_text(f"""\
# Generated by bench.py: loads the default provider and this stack's oqsprovider.
openssl_conf = openssl_init

[openssl_init]
providers = provider_sect

[provider_sect]
default = default_sect
oqsprovider = oqsprovider_sect

[default_sect]
activate = 1

[oqsprovider_sect]
module = {stack.modules}/oqsprovider.so
activate = 1

[req]
distinguished_name = req_dn

[req_dn]
""")


def openssl(stack: Stack, *args: str, check: bool = True, only: str = "") -> subprocess.CompletedProcess:
    """Run this stack's openssl command."""
    done = subprocess.run([str(stack.openssl), *args], env=stack.env(only), capture_output=True, text=True)
    if check and done.returncode:
        raise BenchError(f"openssl {' '.join(args)} failed ({stack.name}):\n{done.stderr.strip()}")
    return done


def liboqs_defines(stack: Stack) -> dict[str, str]:
    """The #define lines of the built liboqs configuration."""
    header = stack.liboqs_build / "include/oqs/oqsconfig.h"
    pairs = (line.split(maxsplit=2) for line in header.read_text().splitlines() if line.startswith("#define "))
    return {p[1]: (p[2].strip('"') if len(p) > 2 else "") for p in pairs}


def write_info(cfg: dict, stack: Stack, liboqs: Path, provider: Path) -> None:
    """Record exactly what this stack was built from."""
    first = lambda *cmd: subprocess.run(cmd, capture_output=True, text=True).stdout.splitlines()[0]
    defines = liboqs_defines(stack)
    providers = openssl(stack, "list", "-providers").stdout
    if "oqsprovider" not in providers:
        raise BenchError(f"{stack.name}: OpenSSL does not load oqsprovider")
    info = {
        "stack": stack.name, "round": stack.round, "profile": stack.profile,
        "built": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "openssl": {"version": openssl(stack, "version").stdout.strip(), "tag": cfg["openssl"]["tag"],
                    "commit": cfg["openssl"]["commit"],
                    "patches": cfg["profiles"][stack.profile]["openssl_patches"]},
        "liboqs": {"branch": cfg["rounds"][stack.round]["liboqs_branch"], "commit": git(liboqs, "rev-parse", "HEAD"),
                   "opt": cfg["profiles"][stack.profile]["liboqs_opt"], "target": defines.get("OQS_OPT_TARGET"),
                   "accel_symmetric": "OQS_ACCEL_SYMMETRIC" in defines},
        "oqs-provider": {"branch": cfg["rounds"][stack.round]["provider_branch"],
                         "commit": git(provider, "rev-parse", "HEAD"),
                         "patches": cfg["oqs-provider"].get("patches", [])},
        "sha256": {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in (
            stack.modules / "oqsprovider.so", stack.openssl_prefix / "lib/libcrypto.so.4", stack.openssl)},
        "compiler": first("cc", "--version"), "cmake": first("cmake", "--version"),
    }
    # Keep the file, and with it the build time, if nothing changed: sessions compare it.
    old = json.loads(stack.info.read_text()) if stack.info.exists() else {}
    if {**old, "built": None} != {**info, "built": None}:
        stack.info.write_text(json.dumps(info, indent=2) + "\n")


def setup(stacks: list[Stack], jobs: int | None = None, fetch: bool = True) -> None:
    """Fetch what is needed and build the given stacks. Everything is incremental."""
    missing = [t for t in TOOLS if not shutil.which(t)]
    if missing:
        raise BenchError(f"missing tools: {', '.join(missing)}")
    cfg, jobs = load(), jobs or os.cpu_count() or 4
    synced: set[Path] = set()

    def source(name: str, round_: str, branch: str) -> Path:
        repo = SRC / f"{name}-{round_}"
        if repo not in synced:
            sync_branch(repo, cfg[name]["url"], branch, cfg[name].get("patches", []), fetch)
            synced.add(repo)
        return repo

    for profile in dict.fromkeys(s.profile for s in stacks):
        build_openssl(cfg, profile, jobs)
    for stack in stacks:
        rnd = cfg["rounds"][stack.round]
        liboqs = source("liboqs", stack.round, rnd["liboqs_branch"])
        provider = source("oqs-provider", stack.round, rnd["provider_branch"])
        stack.dir.mkdir(parents=True, exist_ok=True)
        build_liboqs(cfg, stack, liboqs, jobs)
        build_provider(stack, provider, jobs)
        write_openssl_conf(stack)
        write_info(cfg, stack, liboqs, provider)
        say(f"{stack.name} is ready")
