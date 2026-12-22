// Answer a command's guest on Baton, the protocol in baton/protocol/README.md.
//
//   kimbap-baton [-n STATE] [-t SOCKET|-] CID LABEL COMMAND [ARG...]
//
// Listens on vsock port 4050 while COMMAND, a VMM that gives its guest the address
// CID, runs. A child without privileges answers that guest and closes every
// connection from elsewhere unread. STATE is the file kimbap-net -s keeps; without
// it the guest is told that it has no network.
//
// -t offers PowerOff and Reboot. Once the guest has committed to one, COMMAND has
// 15 s to end. Then it is stopped, through crosvm's control SOCKET if there is one.
// This program does not switch anything off: it exits with 40 for a power-off or
// 41 for a restart, for its caller to act on.
//
// Markers carry CLOCK_BOOTTIME, like kimbap-stamp: KIMBAP_BATON_UP with this
// host's boot ID, KIMBAP_BATON_EVENT for the first of each kind of thing that
// happens, KIMBAP_BATON_STATE with the totals, KIMBAP_TRANSITION for each step of a
// transition, and KIMBAP_BATON_FAILED. Otherwise exits with COMMAND's status, or 1
// when the service failed.
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/vm_sockets.h>
#include <poll.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <signal.h>
#include <sys/file.h>
#include <sys/pidfd.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define PORT 4050
#define SERVICE_ID 4050  // its own user and group, which own nothing
#define VERSION 1
#define HEADER 16
#define FRAME_MAX 4096
#define CONNECTIONS 4
#define DEADLINE 5.0  // for the rest of a frame, and for taking a reply
#ifndef COMMIT_LIMIT
#define COMMIT_LIMIT 30  // seconds from a prepared transition to its commit
#endif
#ifndef EXIT_LIMIT
#define EXIT_LIMIT 15  // and from there to the VMM's end
#endif
#define STATUS_POWER_OFF 40
#define STATUS_REBOOT 41

enum { GET_CAPABILITIES = 1, GET_NETWORK_STATE, POWER_OFF, REBOOT, ECHO };
enum { OK, UNSUPPORTED_VERSION, UNSUPPORTED, BAD_FRAME, BAD_REQUEST, UNAVAILABLE, BUSY, NOT_PREPARED };
enum { PREPARE = 1, COMMIT, CANCEL };
static uint64_t operations = 1u << GET_CAPABILITIES | 1u << GET_NETWORK_STATE | 1u << ECHO;

// Everything on the wire is little-endian, as is every machine this runs on.
_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "little-endian host");

struct header {
    uint32_t length;  // of what follows
    uint16_t version, op;
    uint32_t id;
    uint16_t status, flags;
};
_Static_assert(sizeof(struct header) == HEADER, "header layout");

struct capabilities {
    uint16_t version_min, version_max;
    uint32_t frame_max;
    uint64_t operations;
    uint8_t boot[16];
};
_Static_assert(sizeof(struct capabilities) == 32, "capabilities layout");

struct connection {
    int fd;
    size_t have;            // bytes of requests held
    size_t reply, sent;     // the reply's length and how much of it is out
    bool last;              // close once the reply is out
    double deadline;        // 0 while neither a frame nor a reply is under way
    uint8_t in[FRAME_MAX], out[FRAME_MAX];
};

static const char *label;
static uint8_t boot[16];
static int network = -1;  // the file kimbap-net keeps
static unsigned connections, requests, refused;

// The one transition there can be; op is 0 when there is none.
static struct { uint16_t op; uint32_t id; bool committed; double deadline; } transition;
static int decided = -1;  // where the service tells its parent of a commit

static double now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_BOOTTIME, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

__attribute__((format(printf, 2, 3)))
static void stamp(const char *marker, const char *format, ...)
{
    char text[160];
    va_list args;
    va_start(args, format);
    vsnprintf(text, sizeof(text), format, args);
    va_end(args);
    printf("%s\t%.6f\t%s\t%s\n", marker, now(), label, text);
    fflush(stdout);
}

__attribute__((noreturn)) static void die(const char *what)
{
    stamp("KIMBAP_BATON_FAILED", "%s: %s", what, strerror(errno));
    exit(1);
}

// The first time something of a kind happens, say so.
static void event(unsigned kind, const char *what, unsigned value)
{
    static unsigned seen;
    if (seen & 1u << kind)
        return;
    seen |= 1u << kind;
    stamp("KIMBAP_BATON_EVENT", "%s %u", what, value);
}
enum { CONNECTED, STRANGER, ANSWERED, REFUSED, LATE };

// The guest's network as kimbap-net last wrote it. kimbap-net holds a lock on the file while it
// runs, so a file nobody holds is stale.
static int network_state(uint8_t body[16])
{
    uint8_t again[16];
    memset(body, 0, 16);
    if (network < 0)
        return OK;
    if (!flock(network, LOCK_SH | LOCK_NB)) {
        flock(network, LOCK_UN);
        return UNAVAILABLE;
    }
    // A write may be under way: take what reads the same twice.
    for (int tries = 0; tries < 10; tries++)
        if (pread(network, body, 16, 0) == 16 && pread(network, again, 16, 0) == 16 && !memcmp(body, again, 16))
            return OK;
    return UNAVAILABLE;
}

static const char *name_of(unsigned op)
{
    return op == POWER_OFF ? "poweroff" : "reboot";
}

static void stamp_transition(const char *what)
{
    stamp("KIMBAP_TRANSITION", "%s %s", name_of(transition.op), what);
}

// Take one step of a transition; `limit` gets the time the guest or the VMM has, in ms.
static int step(uint16_t op, uint32_t id, unsigned step, uint32_t *limit)
{
    bool same = transition.op == op && transition.id == id;
    if (transition.op && !same)
        return BUSY;
    if (!same && step != PREPARE)
        return NOT_PREPARED;
    if (transition.committed && step == CANCEL)
        return BUSY;
    if (step == CANCEL) {
        stamp_transition("cancelled");
        transition.op = 0;
        *limit = 0;
        return OK;
    }
    if (!same) {
        transition.op = op;
        transition.id = id;
        transition.deadline = now() + COMMIT_LIMIT;
        stamp_transition("prepared");
    } else if (step == COMMIT && !transition.committed) {
        // The parent knows before the guest does, so the guest cannot end unexpected.
        uint8_t code = (uint8_t)op;
        if (write(decided, &code, 1) != 1)
            return UNAVAILABLE;
        transition.committed = true;
        stamp_transition("committed");
    }
    *limit = (transition.committed ? EXIT_LIMIT : COMMIT_LIMIT) * 1000;
    return OK;
}

// Write the reply to the request `in`, whose length is in range, into `out`; returns its length.
static size_t answer(const uint8_t *in, uint8_t *out)
{
    struct header h;
    memcpy(&h, in, sizeof(h));
    const uint8_t *asked = in + HEADER;
    uint8_t *body = out + HEADER;
    size_t size = h.length + 4 - HEADER, reply = 0;
    int status;
    if (h.version != VERSION) {
        status = UNSUPPORTED_VERSION;
    } else if (h.status || h.flags) {
        status = BAD_REQUEST;
    } else if (h.op >= 32 || !(operations >> h.op & 1)) {
        status = UNSUPPORTED;
    } else if (h.op == ECHO) {
        status = OK;
        memcpy(body, asked, size);
        reply = size;
    } else if (h.op == POWER_OFF || h.op == REBOOT) {
        uint16_t asked_step[2] = { 0, 0 };
        if (size == sizeof(asked_step))
            memcpy(asked_step, asked, size);
        uint32_t limit = 0;
        status = asked_step[0] < PREPARE || asked_step[0] > CANCEL || asked_step[1]
                     ? BAD_REQUEST
                     : step(h.op, h.id, asked_step[0], &limit);
        if (status == OK) {
            memcpy(body, &limit, sizeof(limit));
            reply = sizeof(limit);
        }
    } else if (size) {
        status = BAD_REQUEST;
    } else if (h.op == GET_CAPABILITIES) {
        struct capabilities c = { VERSION, VERSION, FRAME_MAX, operations, { 0 } };
        memcpy(c.boot, boot, sizeof(boot));
        memcpy(body, &c, sizeof(c));
        status = OK;
        reply = sizeof(c);
    } else {
        status = network_state(body);
        reply = status == OK ? 16 : 0;
    }
    if (status == UNSUPPORTED_VERSION) {
        memcpy(body, (uint16_t[]){ VERSION, VERSION }, 4);
        reply = 4;
    }
    requests++;
    if (status == OK)
        event(ANSWERED, "answered operation", h.op);
    else {
        refused++;
        event(REFUSED, "refused a request with status", (unsigned)status);
    }
    struct header r = { (uint32_t)(HEADER - 4 + reply), VERSION, h.op, h.id, (uint16_t)status, 1 };
    memcpy(out, &r, sizeof(r));
    return HEADER + reply;
}

static void hang_up(struct connection *c)
{
    close(c->fd);
    c->fd = -1;
}

// Answer the first request held, if it is whole and nothing is being sent.
static void next(struct connection *c)
{
    uint32_t length;
    if (c->reply)
        return;
    c->deadline = c->have ? c->deadline : 0;
    if (c->have < sizeof(length))
        return;
    memcpy(&length, c->in, sizeof(length));
    size_t whole = (size_t)length + 4;
    if (length < HEADER - 4 || length > FRAME_MAX - 4) {
        struct header r = { HEADER - 4, VERSION, 0, 0, BAD_FRAME, 1 };
        memcpy(c->out, &r, sizeof(r));
        c->reply = HEADER;
        c->last = true;
        refused++;
        event(REFUSED, "refused a request with status", BAD_FRAME);
    } else if (c->have >= whole) {
        c->reply = answer(c->in, c->out);
        c->have -= whole;
        memmove(c->in, c->in + whole, c->have);
    } else {
        return;
    }
    c->sent = 0;
    c->deadline = now() + DEADLINE;
}

// Move what can be moved; false when the connection is over.
static bool serve(struct connection *c)
{
    // While a reply waits nothing more is read, so a guest that does not listen stops itself.
    if (!c->reply) {
        ssize_t n = recv(c->fd, c->in + c->have, sizeof(c->in) - c->have, MSG_DONTWAIT);
        if (n <= 0)
            return n < 0 && errno == EAGAIN;
        if (!c->have)
            c->deadline = now() + DEADLINE;
        c->have += (size_t)n;
        next(c);
    }
    while (c->reply) {
        ssize_t n = send(c->fd, c->out + c->sent, c->reply - c->sent, MSG_DONTWAIT | MSG_NOSIGNAL);
        if (n < 0)
            return errno == EAGAIN;
        c->sent += (size_t)n;
        if (c->sent < c->reply)
            continue;
        if (c->last)
            return false;
        c->reply = 0;
        // What is left is the start of another frame, whose time starts now.
        c->deadline = now() + DEADLINE;
        next(c);
    }
    return true;
}

static void welcome(int listener, unsigned guest, struct connection *all)
{
    struct sockaddr_vm peer;
    socklen_t size = sizeof(peer);
    int fd = accept4(listener, (struct sockaddr *)&peer, &size, SOCK_CLOEXEC | SOCK_NONBLOCK);
    if (fd < 0)
        return;
    if (peer.svm_cid != guest) {
        event(STRANGER, "refused a connection from CID", peer.svm_cid);
        refused++;
        close(fd);
        return;
    }
    connections++;
    event(CONNECTED, "connection from CID", peer.svm_cid);
    for (size_t i = 0; i < CONNECTIONS; i++)
        if (all[i].fd < 0) {
            all[i].fd = fd;
            all[i].have = all[i].reply = 0;
            all[i].last = false;
            all[i].deadline = 0;
            return;
        }
    close(fd);  // not reached: the listener is polled only while there is room
}

// Serve until `parent` closes.
static void run(int parent, int listener, unsigned guest)
{
    static struct connection all[CONNECTIONS];
    for (size_t i = 0; i < CONNECTIONS; i++)
        all[i].fd = -1;
    for (;;) {
        struct pollfd fds[2 + CONNECTIONS] = { { .fd = parent }, { .fd = -1, .events = POLLIN } };
        double soonest = transition.op && !transition.committed ? transition.deadline : 0;
        for (size_t i = 0; i < CONNECTIONS; i++) {
            fds[2 + i].fd = all[i].fd;
            fds[2 + i].events = all[i].reply ? POLLOUT : POLLIN;
            if (all[i].fd < 0)
                fds[1].fd = listener;
            else if (all[i].deadline && (!soonest || all[i].deadline < soonest))
                soonest = all[i].deadline;
        }
        double left = soonest - now();
        if (poll(fds, 2 + CONNECTIONS, !soonest ? -1 : left > 0 ? (int)(left * 1000) + 1 : 0) < 0 && errno != EINTR)
            die("poll");
        if (fds[0].revents)
            break;
        if (transition.op && !transition.committed && now() > transition.deadline) {
            stamp_transition("expired: the guest did not commit");
            transition.op = 0;
        }
        for (size_t i = 0; i < CONNECTIONS; i++) {
            if (all[i].fd < 0)
                continue;
            if (fds[2 + i].revents && !serve(&all[i])) {
                hang_up(&all[i]);
            } else if (all[i].deadline && now() > all[i].deadline) {
                refused++;
                event(LATE, "closed a connection that took too long, bytes held", (unsigned)all[i].have);
                hang_up(&all[i]);
            }
        }
        if (fds[1].revents)
            welcome(listener, guest, all);
    }
    if (transition.op && !transition.committed)
        stamp_transition("dropped: the guest ended without committing");
    stamp("KIMBAP_BATON_STATE", "%u connections, %u requests, %u refused", connections, requests, refused);
}

// This boot's ID as 16 bytes, and as the kernel writes it.
static void read_boot(char text[37])
{
    int fd = open("/proc/sys/kernel/random/boot_id", O_RDONLY | O_CLOEXEC);
    if (fd < 0 || read(fd, text, 36) != 36)
        die("boot ID");
    close(fd);
    text[36] = 0;
    for (int i = 0, at = 0; i < 16; i++, at += 2) {
        at += text[at] == '-';
        if (sscanf(text + at, "%2hhx", &boot[i]) != 1)
            die("boot ID");
    }
}

static void drop_privileges(void)
{
    if (chroot("/var/empty") || chdir("/") || setgroups(0, NULL) || setresgid(SERVICE_ID, SERVICE_ID, SERVICE_ID) ||
        setresuid(SERVICE_ID, SERVICE_ID, SERVICE_ID) || prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
        die("drop privileges");
}

// Wait until `pid` ends, for at most `seconds`; forever if that is negative.
static bool ended(pid_t pid, int *status, double seconds)
{
    int fd = pidfd_open(pid, 0);
    struct pollfd wait = { .fd = fd, .events = POLLIN };
    if (fd < 0)
        die("pidfd");
    int ready = poll(&wait, 1, seconds < 0 ? -1 : (int)(seconds * 1000));
    close(fd);
    return ready > 0 && waitpid(pid, status, 0) == pid;
}

// End a VMM that outlived its guest's commit.
static void stop(pid_t child, const char *socket, int *status)
{
    if (strcmp(socket, "-")) {
        int ignored;
        pid_t stopper = fork();
        if (stopper == 0) {
            execl("/bin/crosvm", "crosvm", "--no-syslog", "stop", socket, (char *)NULL);
            _exit(127);
        }
        if (stopper > 0 && !ended(stopper, &ignored, 5)) {
            kill(stopper, SIGKILL);
            waitpid(stopper, &ignored, 0);
        }
        if (ended(child, status, 5))
            return;
    }
    kill(child, SIGTERM);
    if (ended(child, status, 5))
        return;
    kill(child, SIGKILL);
    waitpid(child, status, 0);
}

int main(int argc, char **argv)
{
    const char *state = NULL, *socket_path = NULL;
    char *end = NULL, text[37];
    bool valid = true;
    for (int option; (option = getopt(argc, argv, "+n:t:")) != -1;) {
        if (option == 'n')
            state = optarg;
        else if (option == 't')
            socket_path = optarg;
        else
            valid = false;
    }
    unsigned long guest = valid && argc - optind >= 3 ? strtoul(argv[optind], &end, 10) : 0;
    // 0 to 2 and all ones name no guest.
    if (!end || *end || guest < 3 || guest >= UINT32_MAX) {
        fprintf(stderr, "usage: kimbap-baton [-n STATE] [-t SOCKET|-] CID LABEL COMMAND [ARG...]\n");
        return 2;
    }
    label = argv[optind + 1];
    if (socket_path)
        operations |= 1u << POWER_OFF | 1u << REBOOT;
    if (state && (network = open(state, O_RDONLY | O_CLOEXEC)) < 0)
        die(state);
    read_boot(text);

    int ends[2], news[2], status, served, listener = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    struct sockaddr_vm address = { .svm_family = AF_VSOCK, .svm_port = PORT, .svm_cid = VMADDR_CID_HOST };
    if (listener < 0 || bind(listener, (struct sockaddr *)&address, sizeof(address)) || listen(listener, CONNECTIONS))
        die("vsock port 4050");
    if (pipe2(ends, O_CLOEXEC) || pipe2(news, O_CLOEXEC))
        die("pipe");
    pid_t service = fork();
    if (service == 0) {
        close(ends[1]);
        close(news[0]);
        decided = news[1];
        drop_privileges();
        run(ends[0], listener, (unsigned)guest);
        exit(0);
    }
    if (service < 0)
        die("fork");
    close(ends[0]);
    close(news[1]);
    close(listener);
    stamp("KIMBAP_BATON_UP", "cid %lu port %d boot %s", guest, PORT, text);

    pid_t child = fork();
    if (child < 0)
        die("fork");
    if (child == 0) {
        execvp(argv[optind + 2], argv + optind + 2);
        perror(argv[optind + 2]);
        _exit(127);
    }
    // Until the guest commits, only COMMAND's end matters. The pipe also closes when the service
    // dies, and then the guest runs on.
    uint8_t code = 0;
    int guest_end = pidfd_open(child, 0);
    if (guest_end < 0)
        die("pidfd");
    struct pollfd either[] = { { .fd = guest_end, .events = POLLIN }, { .fd = news[0], .events = POLLIN } };
    while (poll(either, 2, -1) < 0 && errno == EINTR)
        ;
    if (read(news[0], &code, either[1].revents ? 1 : 0) == 1) {
        transition.op = code;
        if (ended(child, &status, EXIT_LIMIT)) {
            stamp_transition("guest ended");
        } else {
            stamp_transition("guest did not end: stopping it");
            stop(child, socket_path, &status);
        }
    } else {
        waitpid(child, &status, 0);
        // A commit can arrive together with the end.
        fcntl(news[0], F_SETFL, O_NONBLOCK);
        if (read(news[0], &code, 1) == 1) {
            transition.op = code;
            stamp_transition("guest ended");
        }
    }
    close(ends[1]);
    waitpid(service, &served, 0);
    if (!WIFEXITED(served) || WEXITSTATUS(served)) {
        stamp("KIMBAP_BATON_FAILED", "the service died");
        if (!code)
            return 1;
    }
    if (code)
        return code == POWER_OFF ? STATUS_POWER_OFF : STATUS_REBOOT;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}
