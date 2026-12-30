# PQC signatures in X.509: NIST Round 2 vs Round 3

This project measures the additional post-quantum signature candidates of NIST's Round 3 in a real certificate workflow, driven through the OpenSSL command line. Every candidate is measured in its Round 2 and its Round 3 version, and each of those as reference code and as optimized code.

| Candidate | Round 2 sets | Round 3 sets |
|---|---:|---:|
| FAEST | 12 | 12 |
| MAYO | 4 | 4 |
| MQOM | 36 | 18 |
| QR-UOV | 24 | 30 |
| SDitH | 6 | 12 |
| SNOVA | 44 | 18 |
| SQIsign | 3 | 3 |
| UOV | 12 | 12 |
| **Total** | **141** | **109** |

HAWK was withdrawn and is not included. ML-DSA, SLH-DSA, RSA-2048 (all from OpenSSL) and Falcon (from liboqs) are measured as baselines.

## Quick start

You need x86-64 Linux with AES-NI and AVX2, Python 3.11 or newer, and `git perl make cmake ninja gcc`. There are no Python packages to install.

```bash
./bench.py setup            # fetch and build everything (a few minutes)
./bench.py test             # run the workflow once per algorithm; forgeries must be rejected
./bench.py audit            # check that each build contains and runs the code it should
./bench.py doctor --fix     # prepare the computer; asks before every change
./bench.py run              # measure: 1000 runs of everything
./bench.py report           # tables of the newest session
./bench.py doctor --restore # put the computer's settings back
```

`./bench.py` without arguments opens a menu for the same actions. `./bench.py COMMAND --help` lists the options.

Smaller runs, and continuing one that was stopped with Ctrl-C or by a crash:

```bash
./bench.py run round3-ref -a mayo -a 'faest128*' -n 100 --name first-look
./bench.py run --resume first-look
```

## What is measured

One iteration runs five `openssl` commands. Each is a new process, so program start is included.

| Step | Command | Cryptographic work |
|---|---|---|
| private | `genpkey` | one key generation |
| public | `pkey -pubout` | none: reads and writes the key |
| csr | `req -new` | one signature |
| cert | `x509 -req` | one verification (of the request) and one signature |
| verify | `verify -check_ss_sig` | one verification |

`-check_ss_sig` is essential. Without it OpenSSL does not check the signature of a self-signed certificate, and even a corrupted one is reported as `OK`. **Verification times from earlier versions of this project did not include a verification and cannot be compared with these.**

For every command, [harness/launcher.c](harness/launcher.c) records wall-clock time, CPU time, peak memory, and CPU cycles and instructions in user and kernel mode. The command runs on one fixed core, files are kept in memory, and algorithms take turns in shuffled order, so that slow changes such as temperature affect all of them alike.

## The four builds

| | `ref` | `native` |
|---|---|---|
| Candidate code | the authors' reference code, compiled for `x86-64-v2` | the authors' optimized code for this CPU |
| AES, SHA-2, SHA-3/SHAKE | hardware accelerated | hardware accelerated |
| ML-DSA in OpenSSL | without the AVX2 NTT | as released |

Each exists for `round2` and `round3`. Because symmetric primitives are fast in both, `ref` and `native` differ only in the candidate's own code. `audit` checks this in four ways: the build options, the C code after preprocessing (hand-written SIMD in `ref` only in AES, Rijndael and Keccak files), the machine code, and a profile of real operations of every parameter set.

Everything is built from pinned sources listed in [config/stacks.toml](config/stacks.toml), using forks of [liboqs](https://github.com/DoNotDisturbs/liboqs) and [oqs-provider](https://github.com/DoNotDisturbs/oqs-provider). To build from local clones, set their `url` in `config/local.toml`, which git ignores.

While one algorithm is measured, oqs-provider registers only that algorithm ([patches/oqs-provider-only.patch](patches/oqs-provider-only.patch)). OpenSSL gets slower with every registered algorithm, and the Round 2 provider has more of them. Without the patch, even ML-DSA, whose code is identical in both, took 30% longer in the Round 2 build.

## Results

```
_results/<session>/
  manifest.json                      machine, settings, commits, commands, algorithms
  sizes.json                         key, signature, certificate and file sizes
  samples/<stack>/<algorithm>.jsonl  every single measurement
  report/                            written by "bench.py report"
    report.md  summary.csv  sizes.csv  rounds.csv
```

A counter that is not available is stored as `null`, never as 0. `nivcsw` counts short interruptions by the operating system; one to three per command are normal on every core. A session cannot be continued after a rebuild or after the computer's settings changed, so one session never mixes different conditions.

## Limits to keep in mind

- **OpenSSL's own cost.** Starting `openssl` and handling keys takes about 2 ms, more than many schemes need for a signature. The report lists this cost for each build. A small gap of about 0.1 ms between the Round 2 and Round 3 builds remains.
- **FAEST `ref`** uses AES-NI code the authors published after Round 2: that of their Round 3 package, and for the one-way function of FAEST-EM-192 and FAEST-EM-256 that of faest-ref v3.0.3. GCC's vector types, which the authors use for field arithmetic, are turned off, so everything except AES and Rijndael is plain C.
- **SNOVA_V_S (Round 3) `native`** signs about 1.7 times slower than the separate GFNI code in the submission package. The liboqs fork uses the authors' SNOVA v3.1 from GitHub, where their own speed test shows the same. The other SNOVA sets are within about 10%.
- **QR-UOV Round 3 `native`** fills two lookup tables of 1 MB each the first time a process uses it, which takes about 3 ms (11 million cycles). This is the authors' design. Every `openssl` command is a new process, so every key generation, signature and verification pays it, and the smallest sets are slower than `ref` here although the algorithm itself is several times faster. A long-running server would pay it once.
- **MAYO and MQOM** have no separate reference code; `ref` is the authors' portable C.
- **SHA-3 is not equally fast everywhere.** liboqs uses AVX2, OpenSSL scalar assembly, so ML-DSA and SLH-DSA-SHAKE gain less from acceleration than the candidates.
- **AVX-512** code runs only on CPUs that have it. The session's manifest records the CPU.
- MQOM names of Round 2 end in `r3` or `r5`. That is the number of rounds, not the security level.

## Which version of each candidate

The code is what the authors submitted to NIST, not their newest work, so that both rounds are fixed and citable. Newer upstream versions of FAEST, MAYO, MQOM, SNOVA and UOV exist and can be faster. Differences from the packages on NIST's website:

| Candidate | Difference |
|---|---|
| MQOM Round 2 | v2.1 (36 sets), while NIST's page has v2.0 (24 sets); signatures differ between the two |
| UOV Round 2 | the authors' GitHub code; same output as the package |
| SNOVA Round 3 | the authors' GitHub code (v3.1); same output as the package |

Output was compared with the submissions' known-answer tests, 100 records per parameter set.

## Layout

| Path | Contents |
|---|---|
| [bench.py](bench.py), [pqcbench/](pqcbench/) | the command-line tool |
| [harness/](harness/) | launcher for measuring, profiler for `audit` |
| [config/](config/) | what to build and which algorithms to measure |
| [patches/](patches/) | the changes made to OpenSSL and oqs-provider |
| `_build/`, `_results/` | builds and measurements, ignored by git |

## License

See [LICENSE.md](LICENSE.md).
