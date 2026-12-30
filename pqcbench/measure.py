"""Run the certificate workflow of one algorithm and measure each openssl command."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .build import run_logged
from .config import BUILD, LOGS, ROOT, BenchError, Stack
from .registry import Algorithm

LAUNCHER = BUILD / "harness/launcher"
SUBJECT = "/C=US/ST=Georgia/L=Atlanta/O=My Company Inc/CN=mycompany.com"

# The five steps, in order. What each one costs in cryptography:
#   private  one key generation
#   public   nothing, only reading and writing the key
#   csr      one signature
#   cert     one verification (of the request) and one signature
#   verify   one verification; without -check_ss_sig, OpenSSL skips it for self-signed certificates
STEPS = {
    "private": ["genpkey", "{algorithm}", "-out", "{dir}/private.key"],
    "public": ["pkey", "-in", "{dir}/private.key", "-pubout", "-out", "{dir}/public.key"],
    "csr": ["req", "-new", "-key", "{dir}/private.key", "-out", "{dir}/request.csr", "-subj", SUBJECT],
    "cert": ["x509", "-req", "-days", "365", "-in", "{dir}/request.csr", "-signkey", "{dir}/private.key",
             "-out", "{dir}/certificate.crt"],
    "verify": ["verify", "-check_ss_sig", "-CAfile", "{dir}/certificate.crt", "{dir}/certificate.crt"],
}
FILES = {"private": "private.key", "public": "public.key", "csr": "request.csr", "cert": "certificate.crt"}
# Starts openssl and loads the providers, without any key or signature.
STARTUP = ["list", "-providers"]


def step_args(step: str, alg: Algorithm, directory: Path | str) -> list[str]:
    args = []
    for a in STEPS[step]:
        args += alg.genpkey if a == "{algorithm}" else [a.replace("{dir}", str(directory))]
    return args


def build_launcher() -> None:
    src = ROOT / "harness/launcher.c"
    if not LAUNCHER.exists() or LAUNCHER.stat().st_mtime < src.stat().st_mtime:
        LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
        run_logged(["cc", "-O2", "-Wall", "-Wextra", "-static", src, "-o", LAUNCHER], LOGS / "harness.log")


def _work_dir() -> Path:
    """A new private folder in memory, so that no disk is involved in the measurements."""
    base = Path("/dev/shm" if os.path.isdir("/dev/shm") else tempfile.gettempdir())
    for old in base.glob("pqcbench-*-*"):  # left behind by a run that was killed
        pid = old.name.split("-")[1]
        if pid.isdigit() and not Path("/proc", pid).exists() and old.stat().st_uid == os.getuid():
            shutil.rmtree(old, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix=f"pqcbench-{os.getpid()}-", dir=base))


class Bench:
    """One stack's openssl, started again and again through the launcher on one CPU."""

    def __init__(self, stack: Stack, cpu: int):
        build_launcher()
        self.stack = stack
        self.dir = _work_dir()
        self._stderr = self.dir / "stderr"
        self._proc = subprocess.Popen([str(LAUNCHER), str(cpu), str(self._stderr)], env=stack.env(), text=True,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def __enter__(self) -> "Bench":
        return self

    def __exit__(self, *_) -> None:
        self._proc.stdin.close()
        self._proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)

    def openssl(self, args: list[str], only: str) -> dict:
        """Measure one command, with oqsprovider registering only the algorithm "only"."""
        self._proc.stdin.write("\x1f".join([f"OQSPROV_ONLY={only}", str(self.stack.openssl), *args]) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            raise BenchError(f"the launcher stopped (exit code {self._proc.wait()})")
        result = json.loads(line)
        if result.pop("status"):
            reason = self._stderr.read_text(errors="replace").strip()
            raise BenchError(f"{self.stack.name}: openssl {' '.join(args)} failed:\n{reason}")
        return result

    def iteration(self, alg: Algorithm) -> dict[str, dict]:
        """All five steps once, with fresh files."""
        for old in self.dir.glob("*.*"):
            old.unlink()
        return {step: self.openssl(step_args(step, alg, self.dir), alg.only) for step in STEPS}

    def startup(self) -> dict:
        return self.openssl(STARTUP, "falcon512")

    def sizes(self, alg: Algorithm) -> dict[str, int]:
        """Sizes of the keys, signature and files of the last iteration."""
        return key_sizes(self.stack, alg, self.dir)


def key_sizes(stack: Stack, alg: Algorithm, directory: Path) -> dict[str, int]:
    """Key, signature and file sizes in bytes, after all five steps ran in directory."""
    def der(*args: str) -> bytes:
        done = subprocess.run([str(stack.openssl), *args, "-outform", "DER"],
                              env=stack.env(alg.only), capture_output=True)
        if done.returncode:
            raise BenchError(f"openssl {' '.join(args)} failed:\n{done.stderr.decode(errors='replace')}")
        return done.stdout

    public = der_children(der_children(der("pkey", "-in", f"{directory}/private.key", "-pubout"))[0][1])[1][1][1:]
    cert = der("x509", "-in", f"{directory}/certificate.crt")
    signature = der_children(der_children(cert)[0][1])[2][1][1:]
    return {
        "private_key": _private_key_size(der("pkey", "-in", f"{directory}/private.key"), len(public), alg),
        "public_key": len(public),
        "signature": len(signature),
        "certificate_der": len(cert),
        **{f"file_{step}": (directory / name).stat().st_size for step, name in FILES.items()},
    }


def der_children(data: bytes) -> list[tuple[int, bytes]]:
    """Split DER data into its (tag, content) elements."""
    out, i = [], 0
    while i < len(data):
        tag, length, i = data[i], data[i + 1], i + 2
        if length & 0x80:
            n = length & 0x7F
            length, i = int.from_bytes(data[i:i + n], "big"), i + n
        out.append((tag, data[i:i + length]))
        i += length
    return out


def _private_key_size(pkcs8: bytes, public: int, alg: Algorithm) -> int:
    key = der_children(der_children(pkcs8)[0][1])[2][1]
    if alg.provider == "oqsprovider":  # OCTET STRING holding private key || public key
        return len(der_children(key)[0][1]) - public
    if alg.family == "mldsa":          # SEQUENCE { seed, expanded key }
        return len(der_children(der_children(key)[0][1])[-1][1])
    if alg.family == "ecdsa":          # SEQUENCE { version, private key, public key }
        return len(der_children(der_children(key)[0][1])[1][1])
    if alg.family == "ed25519":        # OCTET STRING
        return len(der_children(key)[0][1])
    return len(key)
