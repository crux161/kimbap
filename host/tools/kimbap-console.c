// Drive a serving KUMO guest's console: COM1 through a VMM's stdin and stdout,
// or virtio-console through a host PTY.
//
//   kimbap-console [-e] [-l SECONDS PATTERNS] [-p FILE] [-x STEP LINE OUTPUT]... LABEL PASSWORD_FILE HOLD_SECONDS SOCKET|- COMMAND [ARG...]
//
// Starts COMMAND with pipes on stdin and stdout, logs in as root, runs a
// command, leaves the guest idle for HOLD_SECONDS, then runs it again. The
// guest's uptime is read on both sides of the idle time and compared with
// CLOCK_BOOTTIME. SOCKET is crosvm's control socket for a clean stop.
//
// With -x, the guest runs each LINE instead, and must print OUTPUT, on COM1 if
// OUTPUT starts with "com1:". With -e as well, the last LINE must end the guest:
// nothing stops COMMAND for 10 s.
//
// With -l, the guest then works for SECONDS, in rounds that use its disk, its
// network, Baton and both consoles. Each round writes 64 MiB and reads them back,
// both while a program in the background has the host echo LOAD_KIB over TCP. Each
// line of the file PATTERNS starts with a seed and the SHA-256 the guest must
// report for it; rounds take them in turn. The guest must also renew its lease. It
// needs -p, where FILE may be any file. Guest lines are printed only for a round
// that failed; the others get one KIMBAP_CONSOLE_LOAD line each.
//
// With -p, all of that happens on a PTY, whose path replaces each "@PTY@" in
// ARG, and COM1 is only read. The guest must then print its /media/DISK/DATA.TXT
// exactly as FILE has it, with no kernel log on the PTY, and COM1 must keep
// working while nothing reads the PTY.
//
// Markers carry CLOCK_BOOTTIME, like kimbap-stamp: KIMBAP_CONSOLE_SERIAL for
// each COM1 line, KIMBAP_CONSOLE_PTY for each PTY line, KIMBAP_CONSOLE_STEP for
// each check that passed, then KIMBAP_CONSOLE_READY or KIMBAP_CONSOLE_FAILED,
// and KIMBAP_CONSOLE_EXIT.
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
#include <termios.h>
#include <time.h>
#include <unistd.h>

// KUMO's shell prompt ends in U+27C1.
#define PROMPT "\xe2\x9f\x81"
#define LIVE "x86_64 MUREX userland online: Sora serving; console live."
// Guest and host clocks may differ by this share of the idle time. Replies
// arrive on 50 ms ticks, which is up to 0.5% of a 20 s hold.
#define CLOCK_TOLERANCE 0.01
#define LOAD_KIB "2048"
#define PATTERNS 16
#define RUNS 12

static const char *const crashes[] = {
    "TOWER: KERNEL PANIC", "x86: fatal exception", "MUREX userland ended",
};

// One of the guest's consoles and its whole transcript, always NUL-terminated.
struct console {
    const char *marker;
    int to_guest, from_guest;
    size_t used, printed;
    bool closed;
    char seen[1 << 20];
};
static struct console com1 = { .marker = "KIMBAP_CONSOLE_SERIAL" };
static struct console pty = { .marker = "KIMBAP_CONSOLE_PTY", .from_guest = -1 };
static struct console *terminal = &com1;  // where the checks type and read
static const char *label;
static bool quiet;       // do not print guest lines
static bool ends;        // the guest ends by itself
static bool pty_unread;  // leave the PTY alone, as an absent user would

static struct { const char *step, *line, *output; } runs[RUNS];
static int run_count;

static double load;  // seconds of work, or 0
static struct { char seed[24], digest[65]; } patterns[PATTERNS];
static int pattern_count, renewals;
static pid_t child;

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

static void print_lines(struct console *c)
{
    char *end;
    while ((end = memchr(c->seen + c->printed, '\n', c->used - c->printed)) != NULL) {
        size_t length = (size_t)(end - (c->seen + c->printed));
        while (length && c->seen[c->printed + length - 1] == '\r')
            length--;
        if (!quiet)
            printf("%s\t%.6f\t%s\t%.*s\n", c->marker, now(), label, (int)length, c->seen + c->printed);
        c->printed = (size_t)(end - c->seen) + 1;
    }
    fflush(stdout);
}

static void take_from(struct console *c)
{
    ssize_t n = read(c->from_guest, c->seen + c->used, sizeof(c->seen) - 1 - c->used);
    if (n <= 0) {
        c->closed = true;
        return;
    }
    // Guest NULs would hide the rest of the transcript from strstr.
    for (ssize_t i = 0; i < n; i++)
        if (!c->seen[c->used + (size_t)i])
            c->seen[c->used + (size_t)i] = ' ';
    c->used += (size_t)n;
    c->seen[c->used] = 0;
    print_lines(c);
}

// Take guest output for at most `seconds`; false once the guest side closed or
// a transcript is full.
static bool take(double seconds)
{
    struct console *const all[] = { &com1, &pty };
    struct pollfd fds[2];
    for (int i = 0; i < 2; i++) {
        if (all[i]->closed || all[i]->used >= sizeof(all[i]->seen) - 1)
            return false;
        fds[i] = (struct pollfd){ .fd = all[i]->from_guest, .events = POLLIN };
    }
    if (pty_unread)
        fds[1].fd = -1;  // poll skips it
    if (poll(fds, 2, seconds > 0 ? (int)(seconds * 1000) + 1 : 0) > 0)
        for (int i = 0; i < 2; i++)
            if (fds[i].revents)
                take_from(all[i]);
    return !com1.closed && !pty.closed;
}

static bool expect_on(struct console *c, const char *wanted, size_t start, double seconds)
{
    double end = now() + seconds;
    while (!strstr(c->seen + start, wanted)) {
        double left = end - now();
        if (left <= 0 || !take(left < 0.1 ? left : 0.1))
            return strstr(c->seen + start, wanted) != NULL;
    }
    return true;
}

static bool expect(const char *wanted, size_t start, double seconds)
{
    return expect_on(terminal, wanted, start, seconds);
}

static void idle(double seconds)
{
    for (double end = now() + seconds; now() < end && take(0.1);)
        ;
}

// Type one line; returns where its echo and output start in the transcript.
static size_t type_on(struct console *c, const char *line)
{
    char out[256];
    size_t start = c->used;
    int length = snprintf(out, sizeof(out), "%s\r", line);
    if (length < 0 || (size_t)length >= sizeof(out) || write(c->to_guest, out, (size_t)length) != length)
        c->closed = true;
    return start;
}

static size_t type(const char *line)
{
    return type_on(terminal, line);
}

// Type `line` and wait for `output`, or for what follows "com1:" there.
static bool answers(const char *line, const char *output)
{
    size_t log = com1.used, start = type(line);
    if (strncmp(output, "com1:", 5) == 0)
        return expect_on(&com1, output + 5, log, 120);
    return expect(output, start, 120);
}

// `uptime` answers "uptime 7.655 s"; the echo of the typing has no number.
static bool guest_uptime(double *guest, double *host)
{
    size_t start = type("uptime");
    double end = now() + 10;
    while (now() < end) {
        for (const char *at = terminal->seen + start; (at = strstr(at, "uptime ")) != NULL; at += 7) {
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

static bool clocks_agree(const double *guest, const double *host)
{
    double passed = guest[1] - guest[0], real = host[1] - host[0];
    char text[96];
    snprintf(text, sizeof(text), "guest %.3f s, host %.3f s, ratio %.5f", passed, real, passed / real);
    stamp("KIMBAP_CONSOLE_CLOCK", text);
    return passed > real * (1 - CLOCK_TOLERANCE) && passed < real * (1 + CLOCK_TOLERANCE);
}

static bool echo_on(struct console *c, const char *token)
{
    char line[64], output[64];
    snprintf(line, sizeof(line), "echo %s", token);
    // The command's own line: the echo of the typing starts with a prompt, and
    // on COM1 the kernel log can land inside it.
    snprintf(output, sizeof(output), "\n%s\r", token);
    return expect_on(c, output, type_on(c, line), 10);
}

static bool echo_round_trip(const char *token)
{
    return echo_on(terminal, token);
}

// `cat` must print the file as `text` has it, each newline as CR LF.
static bool file_read_back(const char *text)
{
    size_t start = type("cat /media/DISK/DATA.TXT");
    if (!expect("\n", start, 10))
        return false;
    const char *at = strchr(terminal->seen + start, '\n') + 1;
    for (; *text; text++) {
        if (*text == '\n') {
            if (!expect("\r\n", (size_t)(at - terminal->seen), 10) || at[0] != '\r' || at[1] != '\n')
                return false;
            at += 2;
        } else {
            while (!*at)
                if (!take(1) && !*at)
                    return false;
            if (*at++ != *text)
                return false;
        }
    }
    return true;
}

static const char *crash_report(void)
{
    for (size_t i = 0; i < sizeof(crashes) / sizeof(crashes[0]); i++)
        if (strstr(com1.seen, crashes[i]))
            return "crash-report";
    return NULL;
}

// Start the next round with empty transcripts. A line that has not ended stays.
static const char *forget(void)
{
    struct console *const all[] = { &com1, &pty };
    const char *crash = crash_report();
    if (crash)
        return crash;
    if (strstr(com1.seen, "request stalled"))
        return "disk-stalled";
    if (strstr(com1.seen, "netstack: dhcp lease expired"))
        return "lease-expired";
    for (const char *at = com1.seen; (at = strstr(at, "netstack: dhcp renewed")) != NULL && at < com1.seen + com1.printed; at++)
        renewals++;
    for (int i = 0; i < 2; i++) {
        all[i]->used -= all[i]->printed;
        memmove(all[i]->seen, all[i]->seen + all[i]->printed, all[i]->used + 1);
        all[i]->printed = 0;
    }
    return NULL;
}

// The number of KiB that `file` gives for `key`, in MiB.
static double mib(const char *file, const char *key)
{
    char line[128];
    long kib = 0;
    FILE *status = fopen(file, "r");
    while (status && fgets(line, sizeof(line), status))
        if (strncmp(line, key, strlen(key)) == 0)
            kib = atol(line + strlen(key));
    if (status)
        fclose(status);
    return (double)kib / 1024;
}

// Run `line` while a program in the background uses the network, and require
// `output` from the one and success from the other.
static bool with_network(const char *line, const char *output)
{
    return expect("bg: started netprobe", type("bg net netprobe reach host.kimbap 7 " LOAD_KIB), 10) &&
           expect(output, type(line), 60) &&
           expect("netprobe: reach PASS", type("wait"), 30) &&
           expect("wait: background job finished", 0, 10);
}

static const char *run_round(int number, char *summary, size_t size)
{
    char line[64], output[128], status[32];
    double start = now(), filled, summed;
    const char *digest = patterns[number % pattern_count].digest;

    snprintf(line, sizeof(line), "media redoxprobe fill %s", patterns[number % pattern_count].seed);
    snprintf(output, sizeof(output), "REDOXPROBE FILL PASS sha256=%s", digest);
    if (!with_network(line, output))
        return "load-fill";
    filled = now();
    const char *failed = forget();
    if (failed)
        return failed;
    snprintf(output, sizeof(output), "REDOXPROBE SUM PASS sha256=%s", digest);
    if (!with_network("media redoxprobe sum", output))
        return "load-sum";
    summed = now();
    if (!expect("baton: check PASS", type("baton check"), 30))
        return "load-baton";
    snprintf(line, sizeof(line), "kimbap-round-%d", number);
    if (!echo_round_trip(line))
        return "load-echo";
    snprintf(line, sizeof(line), "kimbap-com1-%d", number);
    if (!echo_on(&com1, line))
        return "load-com1";
    snprintf(status, sizeof(status), "/proc/%d/status", (int)child);
    // The guest's RAM is the VMM's shared memory: what KUMO has ever touched. It must level off.
    snprintf(summary, size, "round %d write %.2f s read %.2f s all %.2f s, guest RAM %.1f MiB, host free %.0f MiB",
             number + 1, filled - start, summed - filled, now() - start, mib(status, "RssShmem:"),
             mib("/proc/meminfo", "MemAvailable:"));
    return forget();
}

static const char *run_load(void)
{
    char text[128];
    double end = now() + load;
    int rounds = 0;
    quiet = true;
    // The last round begins before the end, so the work lasts at least that long.
    for (; now() < end; rounds++) {
        const char *failed = run_round(rounds, text, sizeof(text));
        if (failed) {
            idle(1);
            quiet = false;
            com1.printed = pty.printed = 0;
            print_lines(&com1);
            print_lines(&pty);
            return failed;
        }
        stamp("KIMBAP_CONSOLE_LOAD", text);
    }
    quiet = false;
    snprintf(text, sizeof(text), "done: %d rounds in %.3f s, %d lease renewals", rounds, now() - (end - load), renewals);
    stamp("KIMBAP_CONSOLE_LOAD", text);
    return renewals ? NULL : "lease-renewed";
}

static const char *run_checks(const char *password, double hold, const char *text)
{
    double guest[2], host[2], end;

#define STEP(name, ok) do { if (!(ok)) return name; stamp("KIMBAP_CONSOLE_STEP", name); } while (0)
    STEP("serving", expect_on(&com1, LIVE, 0, 60));
    STEP("login-prompt", expect("login: ", 0, 20));
    STEP("password-prompt", expect("Password: ", type("root"), 10));
    STEP("shell", expect(PROMPT, type(password), 20));
    STEP("password-not-echoed", !strstr(com1.seen, password) && !strstr(pty.seen, password));
    for (int i = 0; i < run_count; i++)
        STEP(runs[i].step, answers(runs[i].line, runs[i].output));
    if (ends) {
        idle(10);
        STEP("ended", com1.closed);
    }
    if (run_count && !load)
        return crash_report();
    if (load) {
        STEP("uptime", guest_uptime(&guest[0], &host[0]));
        const char *failed = run_load();
        if (failed)
            return failed;
        STEP("load", true);
        STEP("uptime-after-load", guest_uptime(&guest[1], &host[1]));
        STEP("clock", clocks_agree(guest, host));
        return crash_report();
    }
    STEP("echo", echo_round_trip("kimbap-before-idle"));
    STEP("uptime", guest_uptime(&guest[0], &host[0]));
    for (end = now() + hold; now() < end;)
        if (!take(0.1))
            return "idle";
    STEP("echo-after-idle", echo_round_trip("kimbap-after-idle"));
    STEP("uptime-after-idle", guest_uptime(&guest[1], &host[1]));
    STEP("clock", clocks_agree(guest, host));
    if (terminal == &pty) {
        const char *mounted = "mounted on /media/DISK (fat32)";
        STEP("disk-mounted", expect_on(&com1, mounted, 0, 20));
        idle(0.5);
        quiet = true;
        bool same = file_read_back(text);
        idle(0.5);
        quiet = false;
        STEP("file-read-back", same);
        STEP("log-only-on-com1", strstr(com1.seen, "virtio:") && !strstr(pty.seen, "virtio:"));
        STEP("com1-shares-session", echo_on(&com1, "kimbap-com1") &&
             expect("\nkimbap-com1\r", 0, 5));
        // The PTY alone holds about one such file for a reader. Print it until
        // nothing more fits: KUMO must notice, say so on COM1 and carry on there.
        char last[80];  // the file's last line, as the guest prints it
        size_t length = strlen(text) - 1, start = com1.used;
        while (length && text[length - 1] != '\n')
            length--;
        snprintf(last, sizeof(last), "%.*s\r\n", (int)strcspn(text + length, "\n"), text + length);
        bool noticed = false;
        pty_unread = quiet = true;
        for (int i = 0; i < 4 && !noticed; i++) {
            size_t file = type_on(&com1, "cat /media/DISK/DATA.TXT");
            if (!expect_on(&com1, last, file, 20))
                break;
            noticed = strstr(com1.seen + start, "the host is not reading the console") != NULL;
        }
        quiet = false;
        STEP("unread-pty-noticed", noticed);
        STEP("com1-while-pty-unread", echo_on(&com1, "kimbap-unread"));
        pty_unread = false;
        quiet = true;
        idle(1);
        quiet = false;
        STEP("pty-read-again", echo_round_trip("kimbap-reread"));
    }
#undef STEP
    return crash_report();
}

static void stop_guest(const char *socket)
{
    pty_unread = false;  // a VMM blocked on the PTY could not stop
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
            idle(5);
    }
    if (!com1.closed)
        kill(child, SIGTERM);
}

// Open the host's end of a new PTY, and put its path in `path`. The guest's end
// stays open here too, so the PTY outlives the VMM.
static int open_pty(char *path, size_t size)
{
    struct termios mode;
    int host = posix_openpt(O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (host < 0 || grantpt(host) || unlockpt(host) || ptsname_r(host, path, size))
        return -1;
    int guest = open(path, O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (guest < 0 || tcgetattr(guest, &mode))
        return -1;
    cfmakeraw(&mode);  // KUMO does its own echo and line editing
    return tcsetattr(guest, TCSANOW, &mode) ? -1 : host;
}

// `argument` with each "@PTY@" replaced by `path`.
static char *with_path(char *argument, const char *path)
{
    for (char *at; (at = strstr(argument, "@PTY@")) != NULL;) {
        char *longer;
        if (asprintf(&longer, "%.*s%s%s", (int)(at - argument), argument, path, at + 5) < 0)
            exit(2);
        argument = longer;
    }
    return argument;
}

static char *read_file(const char *path)
{
    char *text = calloc(1, sizeof(com1.seen));
    FILE *file = fopen(path, "r");
    size_t length = file && text ? fread(text, 1, sizeof(com1.seen) - 1, file) : 0;
    if (file)
        fclose(file);
    return length ? text : NULL;
}

int main(int argc, char **argv)
{
    char password[128] = "", text[32];
    char path[64], *wanted = NULL;
    int in[2], out[2], status;

    if (argc > 1 && strcmp(argv[1], "-e") == 0) {
        ends = true;
        argc--;
        argv++;
    }
    if (argc > 3 && strcmp(argv[1], "-l") == 0) {
        char line[160];
        FILE *file = fopen(argv[3], "r");
        load = atof(argv[2]);
        while (file && pattern_count < PATTERNS && fgets(line, sizeof(line), file))
            pattern_count += sscanf(line, "%23s %64s", patterns[pattern_count].seed, patterns[pattern_count].digest) == 2;
        if (file)
            fclose(file);
        if (load <= 0 || pattern_count < 2) {
            fprintf(stderr, "kimbap-console: -l needs a time and at least two patterns\n");
            return 2;
        }
        argc -= 3;
        argv += 3;
    }
    if (argc > 2 && strcmp(argv[1], "-p") == 0) {
        wanted = read_file(argv[2]);
        pty.from_guest = pty.to_guest = open_pty(path, sizeof(path));
        if (!wanted || pty.from_guest < 0) {
            perror(wanted ? "kimbap-console: PTY" : argv[2]);
            return 2;
        }
        terminal = &pty;
        argc -= 2;
        argv += 2;
    }
    while (argc > 4 && strcmp(argv[1], "-x") == 0 && run_count < RUNS) {
        runs[run_count].step = argv[2];
        runs[run_count].line = argv[3];
        runs[run_count++].output = argv[4];
        argc -= 4;
        argv += 4;
    }
    if (argc < 6 || (load && terminal != &pty)) {
        fprintf(stderr, "usage: kimbap-console [-e] [-l SECONDS PATTERNS] [-p FILE] [-x STEP LINE OUTPUT]... LABEL PASSWORD_FILE HOLD_SECONDS SOCKET|- COMMAND [ARG...]\n");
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

    for (int i = 5; wanted && i < argc; i++)
        argv[i] = with_path(argv[i], path);

    fflush(stdout);
    child = fork();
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
    com1.to_guest = in[1];
    com1.from_guest = out[0];

    stamp("KIMBAP_CONSOLE_LAUNCH", NULL);
    const char *failed = run_checks(password, atof(argv[3]), wanted);
    if (failed)
        stamp("KIMBAP_CONSOLE_FAILED", failed);
    else
        stamp("KIMBAP_CONSOLE_READY", NULL);

    stop_guest(argv[4]);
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
