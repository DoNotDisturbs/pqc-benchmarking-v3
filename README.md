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

HAWK was withdrawn and is not included. Baselines are ML-DSA, SLH-DSA, RSA-2048, ECDSA with P-256 and Ed25519 (all from OpenSSL), and Falcon (from liboqs).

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

The baselines run once per profile, in the `round3` builds. What the two profiles mean for them:

| Baseline | `ref` | `native` |
|---|---|---|
| ML-DSA | OpenSSL's portable C | OpenSSL with its AVX2 NTT |
| Falcon | PQClean's portable C | PQClean's AVX2 code |
| SLH-DSA, Ed25519 | same as `native` | OpenSSL as released; it has only portable C for them, besides the hash functions |
| RSA-2048, ECDSA P-256 | same as `native` | OpenSSL as released, with its assembly arithmetic |

RSA and ECDSA have no reference implementation comparable to a NIST submission, and no one deploys them without the assembly. A version slowed down on purpose would make the candidates look better than they are. So they are one fixed yardstick, shown in both profiles, and must not be described as reference code.

ML-DSA and SLH-DSA come from OpenSSL although liboqs has them too. OpenSSL 4 always uses its own ML-DSA, even when asked for the one of oqs-provider, because both have the same identifiers. The SLH-DSA of liboqs computes SHA-2 in plain C, which breaks the rule above and makes signing more than 3 times slower. The ML-DSA of liboqs is faster than that of OpenSSL, but by only about 0.1 ms per signature.

The candidates' builds exist for `round2` and `round3`. Because symmetric primitives are fast in both, `ref` and `native` differ only in the candidate's own code. `audit` checks this in four ways: the build options, the C code after preprocessing (hand-written SIMD in `ref` only in AES, Rijndael and Keccak files), the machine code, and a profile of real operations of every parameter set.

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
- **SNOVA Round 2 `native` signing is not constant-time.** It is the AVX2 code of the submission package, which looks up tables at positions that depend on the secret key. The authors later replaced it in their liboqs version with constant-time code that takes up to 2.5 times as long to sign. This project measures what was submitted, so it uses the faster code. The Round 3 package describes its signing code as constant-time (not checked here). Part of the difference between the rounds can therefore be the price of that protection.
- **QR-UOV Round 3 `native`** fills two lookup tables of 1 MB each the first time a process uses it, which takes about 3 ms (11 million cycles). This is the authors' design. Every `openssl` command is a new process, so every key generation, signature and verification pays it, and the smallest sets are slower than `ref` here although the algorithm itself is several times faster. A long-running server would pay it once.
- **MAYO and MQOM** have no separate reference code; `ref` is the authors' portable C.
- **SHA-3 is not equally fast everywhere.** liboqs uses AVX2, OpenSSL scalar assembly, so ML-DSA and SLH-DSA-SHAKE gain less from acceleration than the candidates.
- **SLH-DSA** in OpenSSL computes one hash at a time. The SPHINCS+ team's AVX2 code, which computes several at once, is in neither OpenSSL nor liboqs and is not measured.
- **ECDSA signatures** vary between 70 and 72 bytes because of their encoding; `sizes.json` has the size of one of them.
- **AVX-512** code runs only on CPUs that have it. The session's manifest records the CPU.
- MQOM names of Round 2 end in `r3` or `r5`. That is the number of rounds, not the security level.

## Which version of each candidate

The code is what the authors submitted to NIST, not their newest work, so that both rounds are fixed and citable. Newer upstream versions of FAEST, MAYO, MQOM, SNOVA and UOV exist and can be faster. Differences from the packages on NIST's website:

| Candidate | Difference |
|---|---|
| MQOM Round 2 | v2.1 (36 sets), while NIST's page has v2.0 (24 sets); signatures differ between the two |
| UOV Round 2 | the authors' GitHub code; same output as the package |
| SNOVA Round 2 | `native` is the package's AVX2 code; `ref` is compiled from the authors' liboqs version on GitHub; same output as the package |
| SNOVA Round 3 | `native` is the package's GFNI code; `ref` is the authors' GitHub code (v3.1); same output as the package |

Output was compared with the submissions' known-answer tests, 100 records per parameter set.

### Are all parameter sets included?

Yes: every set that a submission proposes and ships code for, in both rounds. The names and the key and signature sizes were compared with the tables of the 16 specifications. The only differences are single bytes for three QR-UOV sizes (with AES and with SHAKE), because the Round 2 specification rounds down.

The specifications also mention the variants below. They are not measured, because the packages have no ready-made build or test vectors for them:

| Specification | Not included |
|---|---|
| MAYO, both rounds | Table 2.2, additional parameter sets |
| MQOM, both rounds | the VOLEitH variant and (Round 3) the "non-optimized" variant, shown for comparison |
| QR-UOV Round 3 | Appendix C, expanded keys; the signing countermeasure of Table 15 |
| SDitH, both rounds | Section 6: F256, TCitH and (Round 3) "simple" variants |
| SNOVA Round 3 | Table 6, alternative parameter sets |
| SQIsign Round 3 | Table 20, alternative primes |
| UOV, both rounds | public-key expansion with 4-round AES |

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
