// Drive a serving KUMO guest's console: COM1 through a VMM's stdin and stdout,
// or virtio-console through a host PTY.
//
//   kimbap-console [-e] [-p FILE] [-x STEP LINE OUTPUT]... LABEL PASSWORD_FILE HOLD_SECONDS SOCKET|- COMMAND [ARG...]
//
// Starts COMMAND with pipes on stdin and stdout, logs in as root, runs a
// command, leaves the guest idle for HOLD_SECONDS, then runs it again. The
// guest's uptime is read on both sides of the idle time and compared with
// CLOCK_BOOTTIME. SOCKET is crosvm's control socket for a clean stop.
//
// With -x, the guest runs each LINE instead, and must print OUTPUT. With -e as
// well, the last LINE must end the guest: nothing stops COMMAND for 10 s.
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

static const char *run_checks(const char *password, double hold, const char *text)
{
    double guest[2], host[2], end;
    char clock[96];

#define STEP(name, ok) do { if (!(ok)) return name; stamp("KIMBAP_CONSOLE_STEP", name); } while (0)
    STEP("serving", expect_on(&com1, LIVE, 0, 60));
    STEP("login-prompt", expect("login: ", 0, 20));
    STEP("password-prompt", expect("Password: ", type("root"), 10));
    STEP("shell", expect(PROMPT, type(password), 20));
    STEP("password-not-echoed", !strstr(com1.seen, password) && !strstr(pty.seen, password));
    for (int i = 0; i < run_count; i++)
        STEP(runs[i].step, expect(runs[i].output, type(runs[i].line), 120));
    if (ends) {
        idle(10);
        STEP("ended", com1.closed);
    }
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
    snprintf(clock, sizeof(clock), "guest %.3f s, host %.3f s, ratio %.5f", passed, real, passed / real);
    stamp("KIMBAP_CONSOLE_CLOCK", clock);
    STEP("clock", passed > real * (1 - CLOCK_TOLERANCE) && passed < real * (1 + CLOCK_TOLERANCE));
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

static void stop_guest(pid_t child, const char *socket)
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
    while (argc > 4 && strcmp(argv[1], "-x") == 0 && run_count < 8) {
        runs[run_count].step = argv[2];
        runs[run_count].line = argv[3];
        runs[run_count++].output = argv[4];
        argc -= 4;
        argv += 4;
    }
    if (argc < 6) {
        fprintf(stderr, "usage: kimbap-console [-e] [-p FILE] [-x STEP LINE OUTPUT]... LABEL PASSWORD_FILE HOLD_SECONDS SOCKET|- COMMAND [ARG...]\n");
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
    com1.to_guest = in[1];
    com1.from_guest = out[0];

    stamp("KIMBAP_CONSOLE_LAUNCH", NULL);
    const char *failed = run_checks(password, atof(argv[3]), wanted);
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
