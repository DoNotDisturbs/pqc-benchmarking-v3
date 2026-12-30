/*
 * Runs commands one at a time on a fixed CPU and measures each one.
 *
 *   launcher CPU STDERR_FILE
 *
 * Reads one command per line from standard input, arguments separated by the ASCII
 * unit separator (0x1f). Leading NAME=VALUE arguments are added to its environment.
 * The next argument is the full path of the program; it is started directly, without
 * a shell. Its standard output is discarded and its standard error goes to STDERR_FILE.
 *
 * Writes one JSON object per command:
 *   status            exit code, or 128 + signal number
 *   wall_ns           from just before exec until the exit was seen
 *   user_us, sys_us   CPU time. The kernel measures the sum exactly but estimates
 *                     how it divides into user and system time
 *   maxrss_kb         peak resident memory
 *   nivcsw            involuntary context switches: other work ran on this CPU
 *   cycles_user, cycles_kernel, instructions_user, instructions_kernel
 *                     hardware counters from exec to exit, null if not available
 *
 * This program is deliberately small: Linux counts the memory of the process that
 * calls exec into the peak memory of the new program.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/perf_event.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAX_ARGS 64

enum { CYCLES_USER, CYCLES_KERNEL, INSTRUCTIONS_USER, INSTRUCTIONS_KERNEL, COUNTERS };
static const char *const counter_names[COUNTERS] = {
    "cycles_user", "cycles_kernel", "instructions_user", "instructions_kernel"
};

/* What the child already used up when it calls exec; shared between the processes. */
struct before {
    int64_t time_ns;
    struct rusage usage;
};

static void fail(const char *what) {
    fprintf(stderr, "launcher: %s: %s\n", what, strerror(errno));
    exit(1);
}

static int64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static long long micros(struct timeval t) {
    return (long long)t.tv_sec * 1000000 + t.tv_usec;
}

/* Is cpu in a kernel CPU list such as "0-11,16"? */
static int in_cpu_list(const char *list, int cpu) {
    while (*list) {
        char *end;
        long lo = strtol(list, &end, 10), hi = lo;
        if (end == list) {
            break;
        }
        if (*end == '-') {
            hi = strtol(end + 1, &end, 10);
        }
        if (cpu >= lo && cpu <= hi) {
            return 1;
        }
        list = *end == ',' ? end + 1 : end;
    }
    return 0;
}

static int read_file(const char *dir, const char *name, char *buf, size_t size) {
    char path[256];
    snprintf(path, sizeof path, "/sys/bus/event_source/devices/%s/%s", dir, name);
    FILE *f = fopen(path, "r");
    int ok = f != NULL && fgets(buf, (int)size, f) != NULL;
    if (f != NULL) {
        fclose(f);
    }
    return ok;
}

/*
 * On CPUs with two kinds of cores, each kind has its own counters, and the generic
 * events must name the kind in the upper half of "config". Returns 0 elsewhere.
 */
static uint64_t core_type(int cpu) {
    static const char *const kinds[] = {"cpu_core", "cpu_atom"};
    char buf[256];
    for (size_t i = 0; i < sizeof kinds / sizeof *kinds; i++) {
        if (read_file(kinds[i], "cpus", buf, sizeof buf) && in_cpu_list(buf, cpu)
                && read_file(kinds[i], "type", buf, sizeof buf)) {
            return strtoull(buf, NULL, 10) << 32;
        }
    }
    return 0;
}

/* Counts for one process and its children, starting when it calls exec. */
static int open_counter(pid_t pid, int which, uint64_t type) {
    struct perf_event_attr a;
    memset(&a, 0, sizeof a);
    a.size = sizeof a;
    a.type = PERF_TYPE_HARDWARE;
    a.config = type | (which == CYCLES_USER || which == CYCLES_KERNEL ? PERF_COUNT_HW_CPU_CYCLES
                       : PERF_COUNT_HW_INSTRUCTIONS);
    a.disabled = 1;
    a.enable_on_exec = 1;
    a.inherit = 1;
    a.exclude_hv = 1;
    a.exclude_kernel = which == CYCLES_USER || which == INSTRUCTIONS_USER;
    a.exclude_user = !a.exclude_kernel;
    a.read_format = PERF_FORMAT_TOTAL_TIME_ENABLED | PERF_FORMAT_TOTAL_TIME_RUNNING;
    return (int)syscall(SYS_perf_event_open, &a, pid, -1, -1, PERF_FLAG_FD_CLOEXEC);
}

/* The count, or -1 if it is missing or covers only part of the run. */
static int64_t read_counter(int fd) {
    struct { uint64_t value, enabled, running; } r;
    if (fd < 0 || read(fd, &r, sizeof r) != (ssize_t)sizeof r || r.running == 0 || r.running != r.enabled) {
        return -1;
    }
    return (int64_t)r.value;
}

static void run(char **argv, int cpu, uint64_t type, const char *err_path, struct before *before) {
    int gate[2];
    if (pipe2(gate, O_CLOEXEC) != 0) {
        fail("pipe");
    }
    pid_t pid = fork();
    if (pid < 0) {
        fail("fork");
    }
    if (pid == 0) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET(cpu, &set);
        int in = open("/dev/null", O_RDWR | O_CLOEXEC);
        int err = open(err_path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
        char go;
        close(gate[1]);
        for (; argv[0] != NULL && argv[0][0] != '/'; argv++) {
            putenv(argv[0]);
        }
        if (argv[0] == NULL) {
            _exit(126);
        }
        if (sched_setaffinity(0, sizeof set, &set) != 0 || in < 0 || err < 0 || dup2(in, 0) < 0 || dup2(in, 1) < 0
                || read(gate[0], &go, 1) != 1 || dup2(err, 2) < 0) {
            _exit(126);
        }
        getrusage(RUSAGE_SELF, &before->usage);
        before->time_ns = now_ns();
        execv(argv[0], argv);
        dprintf(2, "cannot start %s: %s\n", argv[0], strerror(errno));
        _exit(127);
    }
    close(gate[0]);
    int fds[COUNTERS];
    for (int i = 0; i < COUNTERS; i++) {
        fds[i] = open_counter(pid, i, type);
    }
    memset(before, 0, sizeof *before);
    if (write(gate[1], "", 1) != 1) {
        fail("write");
    }
    int status;
    struct rusage u;
    while (wait4(pid, &status, 0, &u) < 0) {
        if (errno != EINTR) {
            fail("wait4");
        }
    }
    int64_t wall = now_ns() - before->time_ns;
    const struct rusage *b = &before->usage;
    close(gate[1]);
    printf("{\"status\":%d,\"wall_ns\":%lld,\"user_us\":%lld,\"sys_us\":%lld,\"maxrss_kb\":%ld,\"nivcsw\":%ld",
           WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status), (long long)wall,
           micros(u.ru_utime) - micros(b->ru_utime), micros(u.ru_stime) - micros(b->ru_stime),
           u.ru_maxrss, u.ru_nivcsw - b->ru_nivcsw);
    for (int i = 0; i < COUNTERS; i++) {
        int64_t v = read_counter(fds[i]);
        if (v < 0) {
            printf(",\"%s\":null", counter_names[i]);
        } else {
            printf(",\"%s\":%lld", counter_names[i], (long long)v);
        }
        if (fds[i] >= 0) {
            close(fds[i]);
        }
    }
    puts("}");
    fflush(stdout);
}

int main(int argc, char **argv) {
    if (argc != 3) {
        fprintf(stderr, "usage: %s CPU STDERR_FILE\n", argv[0]);
        return 2;
    }
    const int cpu = atoi(argv[1]);
    const uint64_t type = core_type(cpu);
    struct before *before = mmap(NULL, sizeof *before, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (before == MAP_FAILED) {
        fail("mmap");
    }
    char *line = NULL;
    size_t cap = 0;
    ssize_t len;
    while ((len = getline(&line, &cap, stdin)) > 0) {
        char *args[MAX_ARGS + 1];
        int n = 0;
        line[strcspn(line, "\n")] = '\0';
        for (char *rest = line, *arg; n < MAX_ARGS && (arg = strsep(&rest, "\x1f")) != NULL;) {
            args[n++] = arg;
        }
        args[n] = NULL;
        run(args, cpu, type, argv[2], before);
    }
    return 0;
}
