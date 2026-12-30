/*
 * Shows where the CPU time of one signature algorithm goes, for "bench.py audit".
 * Not used for benchmarking.
 *
 *   profiler ALGORITHM SECONDS
 *
 * Repeats key generation, signing and verification through OpenSSL, each for the
 * given CPU time, and records the current instruction address once per millisecond.
 * This needs no privileges, unlike perf. ALGORITHM is an OpenSSL name,
 * RSA-<bits> or ECDSA-P<bits>.
 *
 * Output: one line "@k <address>", "@s ..." or "@v ..." per sample, then a copy of
 * /proc/self/maps to translate addresses into functions.
 */
#define _GNU_SOURCE
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <time.h>
#include <ucontext.h>

#include <openssl/err.h>
#include <openssl/evp.h>

#define MAX_SAMPLES 200000

static struct { uintptr_t address; char step; } samples[MAX_SAMPLES];
static volatile sig_atomic_t count;
static volatile sig_atomic_t step;

static void on_sample(int sig, siginfo_t *info, void *context) {
    (void)sig;
    (void)info;
    if (step && count < MAX_SAMPLES) {
        samples[count].address = (uintptr_t)((ucontext_t *)context)->uc_mcontext.gregs[REG_RIP];
        samples[count].step = (char)step;
        count++;
    }
}

static void die(const char *what) {
    fprintf(stderr, "%s failed\n", what);
    ERR_print_errors_fp(stderr);
    exit(1);
}

static double cpu_seconds(void) {
    struct timespec t;
    clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

static EVP_PKEY *keygen(const char *name) {
    EVP_PKEY *key;
    if (strncmp(name, "RSA-", 4) == 0) {
        key = EVP_PKEY_Q_keygen(NULL, NULL, "RSA", (size_t)atoi(name + 4));
    } else if (strncmp(name, "ECDSA-P", 7) == 0) {
        char curve[16];
        snprintf(curve, sizeof curve, "P-%s", name + 7);
        key = EVP_PKEY_Q_keygen(NULL, NULL, "EC", curve);
    } else {
        key = EVP_PKEY_Q_keygen(NULL, NULL, name);
    }
    if (key == NULL) {
        die("key generation");
    }
    return key;
}

static void sign(EVP_PKEY *key, const unsigned char *msg, size_t len, unsigned char **sig, size_t *sig_len) {
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    size_t need = 0;
    if (ctx == NULL || EVP_DigestSignInit_ex(ctx, NULL, NULL, NULL, NULL, key, NULL) <= 0
            || EVP_DigestSign(ctx, NULL, &need, msg, len) <= 0
            || (*sig = OPENSSL_realloc(*sig, need)) == NULL
            || (*sig_len = need, EVP_DigestSign(ctx, *sig, sig_len, msg, len)) <= 0) {
        die("signing");
    }
    EVP_MD_CTX_free(ctx);
}

static void verify(EVP_PKEY *key, const unsigned char *msg, size_t len, const unsigned char *sig, size_t sig_len) {
    EVP_MD_CTX *ctx = EVP_MD_CTX_new();
    if (ctx == NULL || EVP_DigestVerifyInit_ex(ctx, NULL, NULL, NULL, NULL, key, NULL) <= 0
            || EVP_DigestVerify(ctx, sig, sig_len, msg, len) != 1) {
        die("verification");
    }
    EVP_MD_CTX_free(ctx);
}

int main(int argc, char **argv) {
    static const unsigned char msg[300] = "about the size of the data signed in a certificate request";
    unsigned char *sig = NULL;
    size_t sig_len = 0;
    if (argc != 3) {
        fprintf(stderr, "usage: %s ALGORITHM SECONDS\n", argv[0]);
        return 2;
    }
    const double seconds = atof(argv[2]);
    EVP_PKEY *key = keygen(argv[1]); /* also loads the providers, before sampling */

    struct sigaction sa = {.sa_sigaction = on_sample, .sa_flags = SA_SIGINFO | SA_RESTART};
    sigaction(SIGPROF, &sa, NULL);
    struct itimerval timer = {{0, 1000}, {0, 1000}};
    setitimer(ITIMER_PROF, &timer, NULL);

    double end = cpu_seconds() + seconds;
    step = 'k';
    do {
        EVP_PKEY_free(key);
        key = keygen(argv[1]);
    } while (cpu_seconds() < end);
    step = 's';
    end = cpu_seconds() + seconds;
    do {
        sign(key, msg, sizeof msg, &sig, &sig_len);
    } while (cpu_seconds() < end);
    step = 'v';
    end = cpu_seconds() + seconds;
    do {
        verify(key, msg, sizeof msg, sig, sig_len);
    } while (cpu_seconds() < end);
    step = 0;

    for (int i = 0; i < count; i++) {
        printf("@%c %lx\n", samples[i].step, (unsigned long)samples[i].address);
    }
    FILE *maps = fopen("/proc/self/maps", "r");
    char line[4096];
    while (maps != NULL && fgets(line, sizeof line, maps) != NULL) {
        fputs(line, stdout);
    }
    return 0;
}
