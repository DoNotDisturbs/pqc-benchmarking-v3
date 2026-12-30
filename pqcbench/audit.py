"""Prove that a built stack is what it claims to be.

Four independent checks:
  config   the liboqs build options
  source   the C code the compiler really saw: hand-written SIMD (SSE2 and up) may appear
           in a ref stack only in the AES, Rijndael and Keccak files
  code     the machine code in oqsprovider.so: vector instructions may appear in a
           ref stack only inside the symmetric primitives
  profile  where the CPU time of real operations goes, for every parameter set
"""
from __future__ import annotations

import bisect
import json
import os
import re
import shlex
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from . import registry
from .build import liboqs_defines, run_logged, say
from .config import LOGS, ROOT, BenchError, Stack

# Instruction classes, looked up in the disassembly of each function.
AES_NI = "aes"
VECTOR = "vector"      # AVX2 and wider
GFNI = "gfni"
PSHUFB = "pshufb"      # SSSE3 table lookups, the core of SSSE3 multivariate code
_CLASSES = [(AES_NI, re.compile(r"\bv?aes(enc|dec|keygen|imc)")),
            (GFNI, re.compile(r"\bv?gf2p8")),
            (VECTOR, re.compile(r"%[yz]mm")),
            (PSHUFB, re.compile(r"\bv?pshufb\b"))]


def build_profiler(stack: Stack) -> Path:
    """The profiler program, linked with this stack's OpenSSL."""
    src, exe = ROOT / "harness/profiler.c", stack.dir / "profiler"
    if not exe.exists() or exe.stat().st_mtime < src.stat().st_mtime:
        lib = stack.openssl_prefix / "lib"
        run_logged(["cc", "-O2", "-Wall", "-Wextra", f"-I{stack.openssl_prefix}/include", src, "-o", exe,
                    f"-L{lib}", "-lcrypto", f"-Wl,-rpath,{lib}"], LOGS / "harness.log")
    return exe


class Binary:
    """Function names and instruction classes of one ELF file."""

    def __init__(self, path: Path):
        self.path = path
        # .so files here are not stripped, so static functions are listed too.
        out = subprocess.run(["nm", "--defined-only", str(path)], capture_output=True, text=True).stdout
        if not out:
            out = subprocess.run(["nm", "-D", "--defined-only", str(path)], capture_output=True, text=True).stdout
        syms = sorted({(int(a, 16), n) for a, t, n in (x.split(maxsplit=2) for x in out.splitlines()
                                                       if x[0] != " ") if t in "tTwWi"})
        self.starts = [a for a, _ in syms]
        self.names = [n for _, n in syms]

    def function_at_offset(self, offset: int) -> str:
        """The function at a file offset, as /proc/<pid>/maps counts them."""
        seg = [s for s in _segments(self.path) if s[0] <= offset]
        i = bisect.bisect_right(self.starts, offset - seg[-1][0] + seg[-1][1]) - 1 if seg else -1
        return self.names[i] if i >= 0 else "?"

    def classes(self) -> dict[str, set[str]]:
        return _classes(self.path)


@cache
def _segments(path: Path) -> list[tuple[int, int]]:
    out = subprocess.run(["readelf", "-lW", str(path)], capture_output=True, text=True).stdout
    return sorted((int(p[1], 16), int(p[2], 16)) for p in map(str.split, out.splitlines()) if p and p[0] == "LOAD")


@cache
def _classes(path: Path) -> dict[str, set[str]]:
    """Function name -> instruction classes it uses."""
    keep = r"^[0-9a-f]+ <|aes(enc|dec|keygen|imc)|gf2p8|%[yz]mm|pshufb"
    dump = subprocess.Popen(["objdump", "-d", "--no-show-raw-insn", str(path)], stdout=subprocess.PIPE)
    grep = subprocess.Popen(["grep", "-E", keep], stdin=dump.stdout, stdout=subprocess.PIPE, text=True)
    found: dict[str, set[str]] = {}
    current: set[str] = set()
    for line in grep.stdout:
        if line[0] in "0123456789abcdef":
            current = found.setdefault(line[line.index("<") + 1:line.rindex(">")], set())
            continue
        for name, regex in _CLASSES:
            if regex.search(line):
                current.add(name)
    if dump.wait() or grep.wait():
        raise BenchError(f"cannot disassemble {path}")
    return found


@cache
def binary(path: Path) -> Binary:
    return Binary(path)


@dataclass
class Profile:
    algorithm: str
    # step ("k", "s", "v") -> (file name, function) -> samples
    steps: dict[str, Counter] = field(default_factory=lambda: {"k": Counter(), "s": Counter(), "v": Counter()})


def profile(stack: Stack, alg: registry.Algorithm, seconds: float = 0.5) -> Profile:
    """Sample key generation, signing and verification of one algorithm."""
    done = subprocess.run([str(stack.dir / "profiler"), alg.name, str(seconds)],
                          env=stack.env(alg.only), capture_output=True, text=True)
    if done.returncode:
        raise BenchError(f"{stack.name}: profiling {alg.name} failed:\n{done.stderr.strip()[-500:]}")
    maps, addresses = {}, []
    for line in done.stdout.splitlines():
        parts = line.split(maxsplit=5)
        if line.startswith("@"):
            addresses.append((parts[0][1], int(parts[1], 16)))
        elif "x" in parts[1]:
            lo, hi = (int(x, 16) for x in parts[0].split("-"))
            maps[lo] = (hi, int(parts[2], 16), parts[5] if len(parts) > 5 else "?")
    starts = sorted(maps)
    result = Profile(alg.name)
    for step, addr in addresses:
        i = bisect.bisect_right(starts, addr) - 1
        key = ("?", "?")
        if i >= 0 and addr < maps[starts[i]][0]:
            _, offset, path = maps[starts[i]]
            key = (path, "?")
            if path.startswith("/"):
                key = (Path(path).name, binary(Path(path)).function_at_offset(addr - starts[i] + offset))
        result.steps[step][key] += 1
    return result


def profile_all(stack: Stack, algorithms: list[registry.Algorithm], jobs: int) -> list[Profile]:
    build_profiler(stack)
    for path in (stack.modules / "oqsprovider.so", stack.openssl_prefix / "lib/libcrypto.so.4"):
        binary(path)  # fill the cache before the threads start
    with ThreadPoolExecutor(jobs) as pool:
        return list(pool.map(lambda a: profile(stack, a), algorithms))


# --- rules ------------------------------------------------------------------

# Optimized code of the candidates, as named in the liboqs build options.
OPTIMIZED = re.compile(r"^OQS_ENABLE_SIG_([a-z]+)_\w*?_(avx2|avx512|gfni|ssse3|amd64|bmi2?|broadwell|portable64|neon)$")

# Functions whose vector instructions belong to a symmetric primitive.
SYMMETRIC_VECTOR = re.compile(r"Keccak")

# Symmetric primitives in plain C: what a build without acceleration spends its time in.
# The names come from profiling such builds.
SOFTWARE_SYMMETRIC = re.compile(
    r"br_aes_ct64|^aes_(ecb|ctr)4x|_ct64_enc|_table_enc|rijndaelEncrypt|^_encrypt$"
    r"|rijndael\d+_encrypt_1block_ref|rijndael\d+_key_schedule_ref|aes128_set_key_ref"
    r"|faest_oqs_bf8_(inv|mul)|faest_oqs_(aes|rijndael)\d+_encrypt_block|generic_aes|shift_row")
PLAIN_KECCAK = re.compile(r"Keccak[PF]1600_(Permute|FastLoop)")

STEPS = {"k": "key generation", "s": "signing", "v": "verification"}

# Largest share of one step's CPU time that software symmetric code may take.
LIMIT = 0.03

# Hand-written SIMD in preprocessed C: intrinsics, compiler built-ins and vector types.
# Plain C that the compiler vectorizes by itself is not hand-written and is allowed.
SIMD_SOURCE = re.compile(r"\b_mm(?:256|512)?_\w+|__builtin_ia32_\w+|vector_size|\b__m(?:128|256|512)i?\b")
# owf.c is the AES one-way function of FAEST; sdith_prng_private.h builds AES input blocks.
SYMMETRIC_FILE = re.compile(r"aes|rijndael|keccak|qruov_oqs_evp|^owf\.c$|^sdith_prng_private\.h$", re.I)


def is_vector_algorithm_code(function: str, classes: set[str]) -> bool:
    """Vector code outside the symmetric primitives, which a ref stack must not run."""
    return not SYMMETRIC_VECTOR.search(function) and not {VECTOR, GFNI}.isdisjoint(classes)


def is_software_symmetric(function: str, classes: set[str]) -> bool:
    if SOFTWARE_SYMMETRIC.search(function):
        return AES_NI not in classes
    # "_KeccakP1600_..." with a leading underscore are thin wrappers around the assembly.
    return bool(PLAIN_KECCAK.search(function)) and not function.startswith("_") and VECTOR not in classes


def software_share(samples: Counter, classes: dict[str, set[str]], module: str = "oqsprovider.so") -> float:
    slow = sum(n for (file, fn), n in samples.items()
               if file == module and is_software_symmetric(fn, classes.get(fn, set())))
    return slow / max(sum(samples.values()), 1)


def check_config(stack: Stack) -> list[str]:
    defines = liboqs_defines(stack)
    families = {a.family for a in registry.candidates(stack.round)}
    optimized = Counter(m[1] for m in map(OPTIMIZED.match, defines) if m and m[1] in families)
    problems = []
    if "OQS_ENABLE_SHA3_xkcp_low_avx2" not in defines or "OQS_USE_AES_INSTRUCTIONS" not in defines:
        problems.append("AES-NI or AVX2 Keccak is not enabled in liboqs")
    if stack.profile == "ref":
        problems += [f"optimized {f} code is enabled ({n} variants)" for f, n in optimized.items()]
        problems += [f"{d} is enabled" for d in ("OQS_USE_SSSE3_INSTRUCTIONS", "OQS_USE_AVX2_INSTRUCTIONS",
                                                 "OQS_USE_GFNI_INSTRUCTIONS") if d in defines]
    return problems


def check_code(stack: Stack) -> list[str]:
    if stack.profile != "ref":
        return []
    bad = [f for f, c in _classes(stack.modules / "oqsprovider.so").items()
           if is_vector_algorithm_code(f, c)]
    if not bad:
        return []
    return [f"{len(bad)} functions outside the symmetric primitives use AVX2 or GFNI, for example {bad[0]}"]


def _simd_files(entry: dict) -> set[str]:
    """Names of the project files in one translation unit that contain hand-written SIMD."""
    name = Path(entry["file"]).name
    if name.endswith((".S", ".s")):
        return {name}
    cmd = shlex.split(entry["command"])
    i = cmd.index("-o")
    cmd = ["-E" if a == "-c" else a for a in cmd[:i] + cmd[i + 2:]]
    done = subprocess.run(cmd, cwd=entry["directory"], capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise BenchError(f"cannot preprocess {entry['file']}:\n{done.stderr[-500:]}")
    current, system, found = name, False, set()
    for line in done.stdout.splitlines():
        if line.startswith("# "):
            parts = line.split('"')
            current, system = Path(parts[1]).name, " 3" in parts[2]
        elif not system and SIMD_SOURCE.search(line):
            found.add(current)
    return found


def check_source(stack: Stack, jobs: int) -> tuple[list[str], list[str]]:
    """Problems, and the symmetric files that do use SIMD."""
    if stack.profile != "ref":
        return [], []
    families = "|".join({a.family for a in registry.candidates(stack.round)})
    database = json.loads((stack.dir / "liboqs/compile_commands.json").read_text())
    entries = list({e["file"]: e for e in database if re.search(rf"/src/sig/({families})/", e["file"])}.values())
    if not entries:
        raise BenchError(f"{stack.name}: no source files of the candidates in compile_commands.json")
    where: dict[str, str] = {}
    with ThreadPoolExecutor(jobs) as pool:
        for entry, files in zip(entries, pool.map(_simd_files, entries)):
            where.update(dict.fromkeys(files, entry["file"]))
    bad = sorted(f for f in where if not SYMMETRIC_FILE.search(f))
    return ([f"{f} has hand-written SIMD or assembly (compiled in {where[f]})" for f in bad],
            [f"{len(entries)} source files read, SIMD only in: {', '.join(sorted(where.keys() - set(bad)))}"])


def check_profiles(stack: Stack, profiles: list[Profile]) -> list[str]:
    provider = _classes(stack.modules / "oqsprovider.so")
    families = {a.name: a for a in registry.for_stack(stack)}
    problems = []
    for p in profiles:
        alg = families[p.algorithm]
        for step, samples in p.steps.items():
            share = software_share(samples, provider)
            if share > LIMIT:
                problems.append(f"{p.algorithm}: {share:.0%} of {STEPS[step]} is software AES or Keccak")
            if stack.profile == "ref":
                problems += [f"{p.algorithm}: {fn} ran, which is AVX2 or GFNI code" for file, fn in samples
                             if file == "oqsprovider.so" and is_vector_algorithm_code(fn, provider.get(fn, set()))]
        ntt = any(re.fullmatch(r"ml_dsa_poly_ntt\w*_avx2", fn) for c in p.steps.values() for _, fn in c)
        if alg.family == "mldsa" and ntt != (stack.profile == "native"):
            problems.append(f"{p.algorithm}: OpenSSL's AVX2 NTT is {'used' if ntt else 'not used'}")
    return problems


def optimized_share(p: Profile, classes: dict[str, set[str]]) -> float:
    """Largest share, over the three steps, of the candidate's own optimized code."""
    def optimized(file: str, fn: str) -> bool:
        if file != "oqsprovider.so" or AES_NI in classes.get(fn, ()):
            return False
        return is_vector_algorithm_code(fn, classes.get(fn, set())) or (
            bool(re.search(r"avx|gfni|broadwell", fn)) and not SYMMETRIC_VECTOR.search(fn))
    return max(sum(n for key, n in c.items() if optimized(*key)) / max(sum(c.values()), 1) for c in p.steps.values())


def audit(stack: Stack, select: list[str] | None, jobs: int | None) -> bool:
    if not stack.info.exists():
        raise BenchError(f"{stack.name} is not built; run: bench.py setup {stack.name}")
    algorithms = registry.for_stack(stack, select)
    if not algorithms:
        raise BenchError(f"no algorithm of {stack.name} matches {' '.join(select or [])}")
    say(f"auditing {stack.name} ({len(algorithms)} parameter sets)")
    profiles = profile_all(stack, algorithms, jobs or os.cpu_count() or 4)
    problems = check_profiles(stack, profiles)
    if stack.profile == "native":
        provider = _classes(stack.modules / "oqsprovider.so")
        by_name = {p.algorithm: p for p in profiles}
        problems += [f"{a.name}: no optimized code of {a.label} was seen running" for a in algorithms
                     if not a.baseline and optimized_share(by_name[a.name], provider) < 0.02]
    source, notes = check_source(stack, jobs or os.cpu_count() or 4)
    results = {"config": check_config(stack), "source": source, "code": check_code(stack), "profile": problems}
    for name, found in results.items():
        print(f"    {name:8} {'ok' if not found else 'FAILED'}")
        for line in found:
            print(f"      - {line}")
    for line in notes:
        print(f"    note     {line}")
    report = stack.dir / "audit.json"
    report.write_text(json.dumps({
        "stack": json.loads(stack.info.read_text()), "problems": results, "notes": notes,
        "profiles": {p.algorithm: {STEPS[s]: [[f"{file}:{fn}", n] for (file, fn), n in c.most_common(25)]
                                   for s, c in p.steps.items()} for p in profiles},
    }, indent=1) + "\n")
    print(f"    details: {report.relative_to(ROOT)}")
    return not any(results.values())
