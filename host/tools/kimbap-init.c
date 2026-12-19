// Phase 1 PID 1. Runs the startup script as a child and reaps every process,
// including orphans. When startup ends, a console shell takes over; a failed
// startup is reported first, so recovery is always the same bounded path.
// SIGTERM/SIGUSR2 power off and SIGINT (Ctrl-Alt-Del)/SIGUSR1 reboot: all
// processes get SIGTERM, then SIGKILL after a grace period, then sync.
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/reboot.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define BUSYBOX "/bin/busybox"
#define STARTUP "/etc/kimbap/startup"
#define GRACE_SECONDS 3
// A shell that exits within this many seconds counts toward the restart limit.
#define SHELL_MIN_SECONDS 2
#define SHELL_FAST_EXIT_LIMIT 5

static volatile sig_atomic_t requested;

static void on_signal(int signal)
{
    if (!requested)
        requested = signal;
}

static double boottime(void)
{
    struct timespec now;
    clock_gettime(CLOCK_BOOTTIME, &now);
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

// pivot_root(2) refuses the initramfs rootfs mount, and Minijail pivots into
// each crosvm jail. Move a recursive bind of / over / and chroot into it, so
// the root becomes an ordinary mount without copying the archive.
static void leave_rootfs(void)
{
    const char *step = "mkdir";
    if (mkdir("/.kimbap-root", 0700) == 0 || errno == EEXIST) {
        step = "bind";
        if (mount("/", "/.kimbap-root", NULL, MS_BIND | MS_REC, NULL) == 0) {
            step = "move";
            if (chdir("/.kimbap-root") == 0 && mount(".", "/", NULL, MS_MOVE, NULL) == 0) {
                step = "chroot";
                if (chroot(".") == 0 && chdir("/") == 0) {
                    rmdir("/.kimbap-root");
                    return;
                }
            }
        }
    }
    dprintf(STDOUT_FILENO, "KIMBAP_INIT_ROOT_FAILED\t%s\t%s\n", step, strerror(errno));
}

static pid_t spawn(char *const argv[], int controlling_tty)
{
    pid_t pid = fork();
    if (pid != 0)
        return pid;
    sigset_t none;
    sigemptyset(&none);
    for (int s = 1; s < NSIG; s++)
        signal(s, SIG_DFL);
    sigprocmask(SIG_SETMASK, &none, NULL);
    setsid();
    if (controlling_tty)
        ioctl(STDIN_FILENO, TIOCSCTTY, 0);
    execv(BUSYBOX, argv);
    dprintf(STDOUT_FILENO, "KIMBAP_INIT_EXEC_FAILED\t%s\t%s\n", argv[0], strerror(errno));
    _exit(127);
}

static void shutdown_and_exit(int signal)
{
    int command = (signal == SIGINT || signal == SIGUSR1) ? RB_AUTOBOOT : RB_POWER_OFF;
    dprintf(STDOUT_FILENO, "KIMBAP_INIT_SHUTDOWN\t%.6f\t%s\t%d\n", boottime(),
            command == RB_AUTOBOOT ? "reboot" : "poweroff", signal);
    kill(-1, SIGTERM);
    double deadline = boottime() + GRACE_SECONDS;
    while (boottime() < deadline) {
        while (waitpid(-1, NULL, WNOHANG) > 0)
            ;
        if (kill(-1, 0) < 0 && errno == ESRCH)
            break;
        usleep(20000);
    }
    kill(-1, SIGKILL);
    while (waitpid(-1, NULL, WNOHANG) > 0)
        ;
    sync();
    reboot(command);
    _exit(1);
}

int main(void)
{
    if (getpid() != 1) {
        fprintf(stderr, "kimbap-init must run as PID 1\n");
        return 2;
    }
    int console = open("/dev/console", O_RDWR | O_NOCTTY);
    if (console >= 0) {
        dup2(console, STDIN_FILENO);
        dup2(console, STDOUT_FILENO);
        dup2(console, STDERR_FILENO);
        if (console > STDERR_FILENO)
            close(console);
    }

    leave_rootfs();

    // SIGCHLD stays blocked so sigtimedwait can collect it. The shutdown
    // signals are unblocked only while waiting; a request that lands just
    // before the wait is seen within one tick.
    int handled[] = {SIGTERM, SIGUSR2, SIGINT, SIGUSR1};
    struct sigaction action = {.sa_handler = on_signal};
    sigemptyset(&action.sa_mask);
    sigset_t working, waiting, child;
    sigemptyset(&working);
    sigemptyset(&child);
    sigaddset(&child, SIGCHLD);
    sigaddset(&working, SIGCHLD);
    for (unsigned i = 0; i < sizeof handled / sizeof handled[0]; i++) {
        sigaction(handled[i], &action, NULL);
        sigaddset(&working, handled[i]);
    }
    waiting = child;
    sigprocmask(SIG_SETMASK, &working, NULL);
    // Deliver Ctrl-Alt-Del to PID 1 as SIGINT instead of an immediate reboot.
    reboot(RB_DISABLE_CAD);

    pid_t startup = spawn((char *[]){"sh", STARTUP, NULL}, 0);
    pid_t shell = 0;
    double shell_started = 0;
    int fast_exits = 0;
    for (;;) {
        if (requested)
            shutdown_and_exit(requested);
        int status;
        pid_t pid;
        while ((pid = waitpid(-1, &status, WNOHANG)) > 0) {
            if (pid == startup) {
                startup = 0;
                if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
                    int code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
                    dprintf(STDOUT_FILENO, "KIMBAP_STARTUP_FAILED\t%.6f\t%d\n", boottime(), code);
                }
            } else if (pid == shell) {
                shell = 0;
                fast_exits = boottime() - shell_started < SHELL_MIN_SECONDS ? fast_exits + 1 : 0;
            }
        }
        if (startup <= 0 && shell <= 0) {
            if (fast_exits >= SHELL_FAST_EXIT_LIMIT) {
                dprintf(STDOUT_FILENO, "KIMBAP_INIT_SHELL_FAILING\t%.6f\t%d\n", boottime(), fast_exits);
                shutdown_and_exit(SIGTERM);
            }
            dprintf(STDOUT_FILENO, "Kimbap Phase 1 console. Run /bin/busybox poweroff -f to power off.\n");
            shell_started = boottime();
            shell = spawn((char *[]){"sh", NULL}, 1);
            continue;
        }
        struct timespec tick = {.tv_sec = 1};
        sigprocmask(SIG_SETMASK, &waiting, NULL);
        sigtimedwait(&child, NULL, &tick);
        sigprocmask(SIG_SETMASK, &working, NULL);
    }
}
