"""Functional test of the built stacks: the workflow works, and forgeries are rejected."""
from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import registry
from .build import openssl, say
from .config import BenchError, Stack
from .measure import FILES, STEPS, key_sizes, step_args


def _pem(der: bytes, label: str) -> str:
    return f"-----BEGIN {label}-----\n{base64.encodebytes(der).decode()}-----END {label}-----\n"


def _flip(der: bytes, position: int) -> bytes:
    return der[:position] + bytes([der[position] ^ 1]) + der[position + 1:]


def _expect_rejection(stack: Stack, what: str, args: list[str], only: str) -> None:
    done = openssl(stack, *args, check=False, only=only)
    if done.returncode == 0:
        raise BenchError(f"{what} was ACCEPTED by openssl {args[0]}")
    if not re.search(r"signature failure|did not match|verif\w+ (failure|error)|bad signature", done.stderr, re.I):
        raise BenchError(f"{what} was rejected for another reason: {done.stderr.strip()[-300:]}")


def test_algorithm(stack: Stack, alg: registry.Algorithm) -> None:
    with tempfile.TemporaryDirectory(prefix="pqcbench-test-") as tmp:
        d = Path(tmp)
        for step in STEPS:
            openssl(stack, *step_args(step, alg, d), only=alg.only)
        sizes = key_sizes(stack, alg, d)

        def der(command: str, name: str) -> bytes:
            done = subprocess.run([str(stack.openssl), command, "-in", str(d / name), "-outform", "DER"],
                                  env=stack.env(alg.only), capture_output=True, check=True)
            return done.stdout

        # An ECDSA signature is two numbers; its middle is where the second one starts,
        # and a change there would only make it unreadable. So change the second number.
        half = sizes["signature"] // (4 if alg.family == "ecdsa" else 2)
        cert, csr = der("x509", FILES["cert"]), der("req", FILES["csr"])
        issuer = cert.index(b"mycompany.com")
        subject = cert.index(b"mycompany.com", issuer + 1)
        # The signature is the last element of both structures. The commands are the
        # ones that are measured, in a folder where one file is forged.
        for what, step, file, label, forged in (
                ("a certificate with a changed signature", "verify", "cert", "CERTIFICATE",
                 _flip(cert, len(cert) - half)),
                ("a certificate with changed content", "verify", "cert", "CERTIFICATE",
                 _flip(_flip(cert, issuer), subject)),
                ("a certificate request with a changed signature", "cert", "csr", "CERTIFICATE REQUEST",
                 _flip(csr, len(csr) - half))):
            (d / FILES[file]).write_text(_pem(forged, label))
            _expect_rejection(stack, what, step_args(step, alg, d), alg.only)


def test(stack: Stack, select: list[str] | None, jobs: int | None) -> bool:
    if not stack.info.exists():
        raise BenchError(f"{stack.name} is not built; run: bench.py setup {stack.name}")
    algorithms = registry.for_stack(stack, select)
    say(f"testing {stack.name} ({len(algorithms)} parameter sets)")

    def attempt(alg: registry.Algorithm) -> str | None:
        try:
            test_algorithm(stack, alg)
        except (BenchError, subprocess.CalledProcessError, ValueError) as err:
            return f"{alg.name}: {err}"
        return None

    with ThreadPoolExecutor(jobs or os.cpu_count() or 4) as pool:
        problems = [p for p in pool.map(attempt, algorithms) if p]
    for p in problems:
        print(f"    FAILED {p}")
    print(f"    {len(algorithms) - len(problems)} of {len(algorithms)} passed")
    return not problems
