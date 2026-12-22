// Drive a serving KUMO guest's COM1 through a VMM's stdin and stdout.
//
//   kimbap-console [-x STEP LINE OUTPUT]... LABEL PASSWORD_FILE HOLD_SECONDS SOCKET|- COMMAND [ARG...]
//
// Starts COMMAND with pipes on stdin and stdout, logs in as root, runs a
// command, leaves the guest idle for HOLD_SECONDS, then runs it again. The
// guest's uptime is read on both sides of the idle time and compared with
// CLOCK_BOOTTIME. SOCKET is crosvm's control socket for a clean stop.
//
// With -x, the guest runs each LINE instead, and must print OUTPUT.
//
// Markers carry CLOCK_BOOTTIME, like kimbap-stamp: KIMBAP_CONSOLE_SERIAL for
// each guest line, KIMBAP_CONSOLE_STEP for each check that passed, then
// KIMBAP_CONSOLE_READY or KIMBAP_CONSOLE_FAILED, and KIMBAP_CONSOLE_EXIT.
#define _GNU_SOURCE
#include <ctype.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

// KUMO's shell prompt ends in U+27C1.
#define PROMPT "\xe2\x9f\x81"
#define LIVE "x86_64 MUREX userland online: Sora serving; console live."
// Guest and host clocks may differ by this share of the idle time. Replies
// arrive on 50 ms ticks, which is up to 0.5% of a 20 s hold.
#define CLOCK_TOLERANCE 0.01

static const char *const crashes[] = {
    "TOWER: KERNEL PANIC", "x86: fatal exception", "MUREX userland ended",
};

static char seen[1 << 20];  // the whole transcript, always NUL-terminated
static size_t used, printed;
static const char *label;
static int to_guest, from_guest;
static bool closed;

static struct { const char *step, *line, *output; } runs[8];
static int run_count;

static double now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_BOOTTIME, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

static void stamp(const char *marker, const char *text)
{
    printf("%s\t%.6f\t%s", marker, now(), label);
    if (text)
        printf("\t%s", text);
    printf("\n");
    fflush(stdout);
}

static void print_lines(void)
{
    char *end;
    while ((end = memchr(seen + printed, '\n', used - printed)) != NULL) {
        size_t length = (size_t)(end - (seen + printed));
        while (length && seen[printed + length - 1] == '\r')
            length--;
        printf("KIMBAP_CONSOLE_SERIAL\t%.6f\t%s\t%.*s\n", now(), label, (int)length, seen + printed);
        printed = (size_t)(end - seen) + 1;
    }
    fflush(stdout);
}

// Take guest output for at most `seconds`; false once the guest side closed.
static bool take(double seconds)
{
    struct pollfd fd = { .fd = from_guest, .events = POLLIN };
    if (closed || used >= sizeof(seen) - 1)
        return false;
    int ready = poll(&fd, 1, seconds > 0 ? (int)(seconds * 1000) + 1 : 0);
    if (ready <= 0)
        return true;
    ssize_t n = read(from_guest, seen + used, sizeof(seen) - 1 - used);
    if (n <= 0) {
        closed = true;
        return false;
    }
    // Guest NULs would hide the rest of the transcript from strstr.
    for (ssize_t i = 0; i < n; i++)
        if (!seen[used + (size_t)i])
            seen[used + (size_t)i] = ' ';
    used += (size_t)n;
    seen[used] = 0;
    print_lines();
    return true;
}

static bool expect(const char *wanted, int count, size_t start, double seconds)
{
    double end = now() + seconds;
    for (;;) {
        const char *at = seen + start;
        int found = 0;
        while (found < count && (at = strstr(at, wanted)) != NULL) {
            found++;
            at += strlen(wanted);
        }
        if (found == count)
            return true;
        double left = end - now();
        if (left <= 0 || !take(left < 0.1 ? left : 0.1))
            return false;
    }
}

// Type one line; returns where its echo and output start in the transcript.
static size_t type(const char *line)
{
    char out[256];
    size_t start = used;
    int length = snprintf(out, sizeof(out), "%s\r", line);
    if (length < 0 || (size_t)length >= sizeof(out) || write(to_guest, out, (size_t)length) != length)
        closed = true;
    return start;
}

// `uptime` answers "uptime 7.655 s"; the echo of the typing has no number.
static bool guest_uptime(double *guest, double *host)
{
    size_t start = type("uptime");
    double end = now() + 10;
    while (now() < end) {
        for (const char *at = seen + start; (at = strstr(at, "uptime ")) != NULL; at += 7) {
            char *rest;
            if (isdigit((unsigned char)at[7])) {
                *guest = strtod(at + 7, &rest);
                if (strncmp(rest, " s", 2) == 0) {
                    *host = now();
                    return true;
                }
            }
        }
        if (!take(0.05))
            return false;
    }
    return false;
}

static bool echo_round_trip(const char *token)
{
    char line[64];
    snprintf(line, sizeof(line), "echo %s", token);
    // Once as the echo of the typing, once as the command's output.
    return expect(token, 2, type(line), 10);
}

static const char *crash_report(void)
{
    for (size_t i = 0; i < sizeof(crashes) / sizeof(crashes[0]); i++)
        if (strstr(seen, crashes[i]))
            return "crash-report";
    return NULL;
}

static const char *run_checks(const char *password, double hold)
{
    double guest[2], host[2], end;
    char text[96];

#define STEP(name, ok) do { if (!(ok)) return name; stamp("KIMBAP_CONSOLE_STEP", name); } while (0)
    STEP("serving", expect(LIVE, 1, 0, 60));
    STEP("login-prompt", expect("login: ", 1, 0, 20));
    STEP("password-prompt", expect("Password: ", 1, type("root"), 10));
    STEP("shell", expect(PROMPT, 1, type(password), 20));
    STEP("password-not-echoed", strstr(seen, password) == NULL);
    for (int i = 0; i < run_count; i++)
        STEP(runs[i].step, expect(runs[i].output, 1, type(runs[i].line), 120));
    if (run_count)
        return crash_report();
    STEP("echo", echo_round_trip("kimbap-before-idle"));
    STEP("uptime", guest_uptime(&guest[0], &host[0]));
    for (end = now() + hold; now() < end;)
        if (!take(0.1))
            return "idle";
    STEP("echo-after-idle", echo_round_trip("kimbap-after-idle"));
    STEP("uptime-after-idle", guest_uptime(&guest[1], &host[1]));
    double passed = guest[1] - guest[0], real = host[1] - host[0];
    snprintf(text, sizeof(text), "guest %.3f s, host %.3f s, ratio %.5f", passed, real, passed / real);
    stamp("KIMBAP_CONSOLE_CLOCK", text);
    STEP("clock", passed > real * (1 - CLOCK_TOLERANCE) && passed < real * (1 + CLOCK_TOLERANCE));
#undef STEP
    return crash_report();
}

static void stop_guest(pid_t child, const char *socket)
{
    if (strcmp(socket, "-") != 0) {
        pid_t stopper = fork();
        if (stopper == 0) {
            int null = open("/dev/null", O_RDWR);
            dup2(null, 1);
            dup2(null, 2);
            execl("/bin/crosvm", "crosvm", "--no-syslog", "stop", socket, (char *)NULL);
            _exit(127);
        }
        int status;
        if (stopper > 0 && waitpid(stopper, &status, 0) == stopper && status == 0)
            for (double end = now() + 5; now() < end && take(0.1);)
                ;
    }
    if (!closed)
        kill(child, SIGTERM);
}

int main(int argc, char **argv)
{
    char password[128] = "", text[32];
    int in[2], out[2], status;

    while (argc > 4 && strcmp(argv[1], "-x") == 0 && run_count < 8) {
        runs[run_count].step = argv[2];
        runs[run_count].line = argv[3];
        runs[run_count++].output = argv[4];
        argc -= 4;
        argv += 4;
    }
    if (argc < 6) {
        fprintf(stderr, "usage: kimbap-console [-x STEP LINE OUTPUT]... LABEL PASSWORD_FILE HOLD_SECONDS SOCKET|- COMMAND [ARG...]\n");
        return 2;
    }
    label = argv[1];
    FILE *file = fopen(argv[2], "r");
    if (!file || !fgets(password, sizeof(password), file)) {
        perror(argv[2]);
        return 2;
    }
    fclose(file);
    password[strcspn(password, "\r\n")] = 0;
    if (!password[0] || pipe2(in, O_CLOEXEC) || pipe2(out, O_CLOEXEC)) {
        fprintf(stderr, "kimbap-console: no password or no pipes\n");
        return 2;
    }

    fflush(stdout);
    pid_t child = fork();
    if (child < 0) {
        perror("fork");
        return 2;
    }
    if (child == 0) {
        dup2(in[0], 0);
        dup2(out[1], 1);
        execvp(argv[5], argv + 5);
        perror(argv[5]);
        _exit(127);
    }
    signal(SIGPIPE, SIG_IGN);  // after the fork, so the guest keeps the default
    close(in[0]);
    close(out[1]);
    to_guest = in[1];
    from_guest = out[0];

    stamp("KIMBAP_CONSOLE_LAUNCH", NULL);
    const char *failed = run_checks(password, atof(argv[3]));
    if (failed)
        stamp("KIMBAP_CONSOLE_FAILED", failed);
    else
        stamp("KIMBAP_CONSOLE_READY", NULL);

    stop_guest(child, argv[4]);
    // SIGTERM should be enough; a guest that ignores it for 5 s is killed.
    double end = now() + 5;
    while (waitpid(child, &status, WNOHANG) == 0) {
        if (now() > end)
            kill(child, SIGKILL);
        usleep(20000);
    }
    if (WIFEXITED(status))
        snprintf(text, sizeof(text), "%d", WEXITSTATUS(status));
    else
        snprintf(text, sizeof(text), "signal %d", WTERMSIG(status));
    stamp("KIMBAP_CONSOLE_EXIT", text);
    return failed ? 1 : 0;
}
