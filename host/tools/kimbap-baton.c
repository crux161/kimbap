// Answer a command's guest on Baton, the protocol in baton/protocol/README.md.
//
//   kimbap-baton [-n STATE] CID LABEL COMMAND [ARG...]
//
// Listens on vsock port 4050 while COMMAND, a VMM that gives its guest the address
// CID, runs. A child without privileges answers that guest and closes every
// connection from elsewhere unread. STATE is the file kimbap-net -s keeps; without
// it the guest is told that it has no network.
//
// Markers carry CLOCK_BOOTTIME, like kimbap-stamp: KIMBAP_BATON_UP with this
// host's boot ID, KIMBAP_BATON_EVENT for the first of each kind of thing that
// happens, KIMBAP_BATON_STATE with the totals, and KIMBAP_BATON_FAILED. Exits with
// COMMAND's status, or 1 when the service failed.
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
#include <sys/file.h>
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

enum { GET_CAPABILITIES = 1, GET_NETWORK_STATE, POWER_OFF, REBOOT, ECHO };
enum { OK, UNSUPPORTED_VERSION, UNSUPPORTED, BAD_FRAME, BAD_REQUEST, UNAVAILABLE };
#define OPERATIONS (1u << GET_CAPABILITIES | 1u << GET_NETWORK_STATE | 1u << ECHO)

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
    } else if (h.op >= 32 || !(OPERATIONS >> h.op & 1)) {
        status = UNSUPPORTED;
    } else if (h.op == ECHO) {
        status = OK;
        memcpy(body, asked, size);
        reply = size;
    } else if (size) {
        status = BAD_REQUEST;
    } else if (h.op == GET_CAPABILITIES) {
        struct capabilities c = { VERSION, VERSION, FRAME_MAX, OPERATIONS, { 0 } };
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
        double soonest = 0;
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

int main(int argc, char **argv)
{
    const char *state = NULL;
    char *end = NULL, text[37];
    bool valid = true;
    for (int option; (option = getopt(argc, argv, "+n:")) != -1;) {
        valid &= option == 'n';
        state = optarg;
    }
    unsigned long guest = valid && argc - optind >= 3 ? strtoul(argv[optind], &end, 10) : 0;
    // 0 to 2 and all ones name no guest.
    if (!end || *end || guest < 3 || guest >= UINT32_MAX) {
        fprintf(stderr, "usage: kimbap-baton [-n STATE] CID LABEL COMMAND [ARG...]\n");
        return 2;
    }
    label = argv[optind + 1];
    if (state && (network = open(state, O_RDONLY | O_CLOEXEC)) < 0)
        die(state);
    read_boot(text);

    int ends[2], status, served, listener = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    struct sockaddr_vm address = { .svm_family = AF_VSOCK, .svm_port = PORT, .svm_cid = VMADDR_CID_HOST };
    if (listener < 0 || bind(listener, (struct sockaddr *)&address, sizeof(address)) || listen(listener, CONNECTIONS))
        die("vsock port 4050");
    if (pipe2(ends, O_CLOEXEC))
        die("pipe");
    pid_t service = fork();
    if (service == 0) {
        close(ends[1]);
        drop_privileges();
        run(ends[0], listener, (unsigned)guest);
        exit(0);
    }
    if (service < 0)
        die("fork");
    close(ends[0]);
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
    waitpid(child, &status, 0);
    close(ends[1]);
    waitpid(service, &served, 0);
    if (!WIFEXITED(served) || WEXITSTATUS(served)) {
        stamp("KIMBAP_BATON_FAILED", "the service died");
        return 1;
    }
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}
