// Give a command's guest a private network: a bridge, a TAP and the services on it.
//
//   kimbap-net [-e] [-l SECONDS] [-n NAME=ADDRESS] [-s STATE] [-u UPLINK -r RESOLVER] LABEL COMMAND [ARG...]
//
// Makes the bridge kimbap0 at 10.77.0.1/24 with one TAP port, then runs COMMAND
// with each "@TAP@" in ARG replaced by the TAP's file descriptor and "@MAC@" by
// the guest's address. While COMMAND runs, a child without privileges answers
// the guest: DHCP (always 10.77.0.2, to that MAC only) and DNS (host.kimbap
// only). The interfaces go away with the TAP when COMMAND ends.
//
// Without -u the network ends at the bridge: nothing is forwarded, the lease
// names no router, and DNS refuses names it does not own.
//
// With -u the guest also reaches what the host reaches through the interface
// UPLINK, which must already be up and have an address. The host then forwards
// connections the guest opens, behind its own address (kimbap-nat.h has the
// rules). Nothing on the uplink can open a connection to the guest, and the
// guest gets only DHCP, DNS and ping from the host itself. The lease names the
// host as router, and DNS passes other names on to RESOLVER over UDP. Names
// under .kimbap stay here. IPv4 only.
//
// -n answers one more local name, such as peer.kimbap=192.0.2.1.
//
// -s keeps the state of the network in the file STATE, as Baton's GetNetworkState
// reports it (baton/protocol/README.md), and holds a lock on it while that is true.
//
// -l makes the lease shorter than an hour, so that the guest renews it more often.
//
// With -e, for tests and without -u, there is also a TCP echo server on port 7, and success
// needs the guest to take a lease, look host.kimbap up and finish an echo within
// 15 s of its first DHCP request.
//
// Markers carry CLOCK_BOOTTIME, like kimbap-stamp: KIMBAP_NET_UP, one
// KIMBAP_NET_EVENT for each kind of thing the guest does, KIMBAP_NET_STATE, and
// with -e KIMBAP_NET_READY or KIMBAP_NET_FAILED. Exits with COMMAND's status, or
// 1 when the network failed.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/if_tun.h>
#include <linux/rtnetlink.h>
#include <net/if.h>
#include <poll.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "kimbap-nat.h"

#define BRIDGE "kimbap0"
#define TAP "kimbap-tap0"
#define HOST_IP 0x0a4d0001u   // 10.77.0.1
#define GUEST_IP 0x0a4d0002u  // 10.77.0.2
#define PREFIX 24
#define MTU 1500
#define GUEST_MAC "52:54:00:4b:4d:02"
#define NAME "\4host\6kimbap"
#define ECHO_PORT 7
#define READY_SECONDS 15.0
#define NOBODY 65534
#define DNS_MAX 1472     // the largest datagram the guest's MTU takes whole
#define LOOKUPS 16       // passed on at once; the oldest gives way
#define LOOKUP_SECONDS 10.0

static const uint8_t host_mac[6] = { 0x52, 0x54, 0x00, 0x4b, 0x4d, 0x01 };
static const uint8_t guest_mac[6] = { 0x52, 0x54, 0x00, 0x4b, 0x4d, 0x02 };
static const char *label;
static const char *uplink;   // NULL for a network that ends at the bridge
static uint32_t resolver;    // where the uplink's DNS server is
static struct in_addr extra;  // what -n names, and its name in DNS form
static uint8_t extra_name[256];
static uint32_t lease_seconds = 3600;
static bool made;            // this process owns the bridge and the rules
static int published = -1;   // what -s names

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

static void remove_network(void);

__attribute__((noreturn)) static void die(const char *what)
{
    stamp("KIMBAP_NET_FAILED", "%s: %s", what, strerror(errno));
    if (made) {
        made = false;
        remove_network();
    }
    exit(1);
}

// --- interfaces ---

struct request {
    struct nlmsghdr header;
    char body[256];
};

static void put(struct request *r, const void *data, size_t size)
{
    size_t at = NLMSG_ALIGN(r->header.nlmsg_len);
    if (at + size > sizeof(*r))
        abort();
    memcpy((char *)r + at, data, size);
    r->header.nlmsg_len = (uint32_t)(at + size);
}

static void attribute(struct request *r, unsigned short type, const void *data, size_t size)
{
    struct rtattr header = { .rta_type = type, .rta_len = (unsigned short)RTA_LENGTH(size) };
    put(r, &header, sizeof(header));
    put(r, data, size);
}

static void configure(int route, struct request *r, const char *what)
{
    char answer[1024];
    r->header.nlmsg_flags |= NLM_F_REQUEST | NLM_F_ACK;
    if (send(route, r, r->header.nlmsg_len, 0) < 0)
        die(what);
    ssize_t n = recv(route, answer, sizeof(answer), 0);
    const struct nlmsghdr *header = (const void *)answer;
    if (n < (ssize_t)NLMSG_LENGTH(sizeof(struct nlmsgerr)) || header->nlmsg_type != NLMSG_ERROR) {
        errno = EPROTO;
        die(what);
    }
    errno = -((const struct nlmsgerr *)NLMSG_DATA(header))->error;
    if (errno)
        die(what);
}

static struct request link_request(int index, bool up)
{
    struct request r = { .header = { .nlmsg_len = NLMSG_HDRLEN, .nlmsg_type = RTM_NEWLINK } };
    struct ifinfomsg link = { .ifi_index = index, .ifi_flags = up ? IFF_UP : 0, .ifi_change = up ? IFF_UP : 0 };
    uint32_t mtu = MTU;
    put(&r, &link, sizeof(link));
    attribute(&r, IFLA_MTU, &mtu, sizeof(mtu));
    return r;
}

static int make_network(void)
{
    int route = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_ROUTE);
    if (route < 0)
        die("rtnetlink");

    // The bridge outlives nothing: it is made here and removed in remove_network.
    struct request r = link_request(0, true);
    r.header.nlmsg_flags = NLM_F_CREATE | NLM_F_EXCL;
    attribute(&r, IFLA_IFNAME, BRIDGE, sizeof(BRIDGE));
    attribute(&r, IFLA_ADDRESS, host_mac, sizeof(host_mac));
    struct { struct rtattr kind; char name[8]; } info = { { RTA_LENGTH(7), IFLA_INFO_KIND }, "bridge" };
    attribute(&r, IFLA_LINKINFO, &info, sizeof(info));
    configure(route, &r, "bridge");
    made = true;
    int bridge = (int)if_nametoindex(BRIDGE);

    uint32_t address = htonl(HOST_IP);
    r = (struct request){ .header = { .nlmsg_len = NLMSG_HDRLEN, .nlmsg_type = RTM_NEWADDR,
                                      .nlmsg_flags = NLM_F_CREATE | NLM_F_EXCL } };
    struct ifaddrmsg subnet = { .ifa_family = AF_INET, .ifa_prefixlen = PREFIX, .ifa_index = (unsigned)bridge };
    put(&r, &subnet, sizeof(subnet));
    attribute(&r, IFA_LOCAL, &address, sizeof(address));
    attribute(&r, IFA_ADDRESS, &address, sizeof(address));
    configure(route, &r, "bridge address");

    // crosvm needs exactly these flags. No close-on-exec: COMMAND inherits it.
    int tap = open("/dev/net/tun", O_RDWR | O_NONBLOCK);
    struct ifreq device = { .ifr_flags = IFF_TAP | IFF_NO_PI | IFF_VNET_HDR };
    strcpy(device.ifr_name, TAP);
    if (tap < 0 || ioctl(tap, TUNSETIFF, &device))
        die("tap");
    r = link_request((int)if_nametoindex(TAP), true);
    attribute(&r, IFLA_MASTER, &bridge, sizeof(bridge));
    configure(route, &r, "tap port");
    close(route);
    return tap;
}

// Let packets that arrive on an interface be forwarded.
static bool forward(const char *interface, bool on)
{
    char path[64 + IFNAMSIZ];
    snprintf(path, sizeof(path), "/proc/sys/net/ipv4/conf/%s/forwarding", interface);
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    bool done = fd >= 0 && write(fd, on ? "1" : "0", 1) == 1;
    if (fd >= 0)
        close(fd);
    return done;
}

// The uplink's address, or 0.
static uint32_t address_of(const char *interface)
{
    struct ifreq device = { 0 };
    int any = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    strcpy(device.ifr_name, interface);
    bool found = any >= 0 && !ioctl(any, SIOCGIFADDR, &device);
    close(any);
    return found ? ntohl(((struct sockaddr_in *)(void *)&device.ifr_addr)->sin_addr.s_addr) : 0;
}

// Join the bridge to the uplink. The rules come first, so nothing is ever forwarded without them.
static void route_network(void)
{
    uint32_t address = address_of(uplink);
    if (!address) {
        errno = EADDRNOTAVAIL;
        die(uplink);
    }
    if ((address ^ HOST_IP) >> (32 - PREFIX) == 0) {
        errno = EADDRINUSE;
        die("the uplink is in the guest's subnet");
    }
    if (!add_nat(BRIDGE, uplink, GUEST_IP))
        die("nat");
    if (!forward(BRIDGE, true) || !forward(uplink, true))
        die("forwarding");
}

static void remove_network(void)
{
    if (uplink) {
        forward(uplink, false);
        forward(BRIDGE, false);
    }
    int route = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_ROUTE);
    struct request r = { .header = { .nlmsg_len = NLMSG_HDRLEN, .nlmsg_type = RTM_DELLINK } };
    struct ifinfomsg link = { .ifi_index = (int)if_nametoindex(BRIDGE) };
    put(&r, &link, sizeof(link));
    configure(route, &r, "remove bridge");
    close(route);
    // Last, so that no packet is ever forwarded without the rules.
    if (uplink && !remove_nat() && errno != ENOENT)
        die("remove nat");
}

// Whether an interface is up and has carrier.
static bool carrier(const char *name)
{
    struct ifreq device = { 0 };
    int any = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    strcpy(device.ifr_name, name);
    bool on = any >= 0 && !ioctl(any, SIOCGIFFLAGS, &device) &&
              (device.ifr_flags & (IFF_UP | IFF_RUNNING)) == (IFF_UP | IFF_RUNNING);
    close(any);
    return on;
}

// --- services, without privileges ---

static double first_request, leased, looked_up, echoed, resolved;
static size_t echo_bytes;

// Baton's GetNetworkState reply, in the file for -s.
static void publish(void)
{
    static uint8_t last[16];
    enum { PRESENT = 1, CARRIER = 2, LEASED = 4, UPLINK = 8, UPLINK_CARRIER = 16, RESOLVER = 32 };
    if (published < 0)
        return;
    struct { uint32_t flags, guest, host; uint8_t prefix, zero[3]; } body = {
        PRESENT, htonl(GUEST_IP), htonl(HOST_IP), PREFIX, { 0 } };
    _Static_assert(sizeof(body) == sizeof(last), "state layout");
    body.flags |= (carrier(BRIDGE) ? CARRIER : 0) | (leased ? LEASED : 0) | (resolved ? RESOLVER : 0);
    if (uplink)
        body.flags |= UPLINK | (carrier(uplink) ? UPLINK_CARRIER : 0);
    if (!memcmp(&body, last, sizeof(last)))
        return;
    if (pwrite(published, &body, sizeof(body), 0) != sizeof(body))
        die("state file");
    memcpy(last, &body, sizeof(last));
}

// Separate facts: which uplink is configured and whether it has carrier, whether its resolver has
// ever answered, whether a VMM is on the bridge, and whether its guest has taken its address.
static void state(void)
{
    char outside[IFNAMSIZ + 40] = "none";
    if (uplink)
        snprintf(outside, sizeof(outside), "%s carrier %s resolver %s", uplink, carrier(uplink) ? "on" : "off",
                 resolved ? "answered" : "silent");
    stamp("KIMBAP_NET_STATE", "uplink %s, carrier %s, guest %s", outside, carrier(BRIDGE) ? "on" : "off",
          leased ? "leased" : "silent");
}

// The first time something happens, say so.
static void event(double *when, const char *what)
{
    if (*when)
        return;
    *when = now();
    stamp("KIMBAP_NET_EVENT", "%s", what);
}

static int listen_on(int type, uint16_t port)
{
    int on = 1, fd = socket(AF_INET, type | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    struct sockaddr_in address = { .sin_family = AF_INET, .sin_port = htons(port) };
    // Bound to the bridge and not to its address: DHCP arrives as broadcast.
    if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof(on)) ||
        setsockopt(fd, SOL_SOCKET, SO_BINDTODEVICE, BRIDGE, sizeof(BRIDGE)) ||
        setsockopt(fd, SOL_SOCKET, SO_BROADCAST, &on, sizeof(on)) ||
        bind(fd, (struct sockaddr *)&address, sizeof(address)) || (type == SOCK_STREAM && listen(fd, 4)))
        die("service socket");
    return fd;
}

enum { DISCOVER = 1, OFFER, REQUEST, DECLINE, ACK, NAK };

// The value of DHCP option `code` in `packet`, when it is `size` bytes long.
static const uint8_t *option(const uint8_t *packet, size_t length, uint8_t code, uint8_t size)
{
    for (size_t at = 240; at < length && packet[at] != 255;) {
        if (packet[at] == 0) {
            at++;
            continue;
        }
        if (at + 2 > length || at + 2 + packet[at + 1] > length)
            return NULL;
        if (packet[at] == code)
            return packet[at + 1] == size ? packet + at + 2 : NULL;
        at += 2u + packet[at + 1];
    }
    return NULL;
}

static uint32_t address_at(const uint8_t *at)
{
    uint32_t address;
    memcpy(&address, at, sizeof(address));
    return ntohl(address);
}

static size_t add_option(uint8_t *reply, size_t at, uint8_t code, uint32_t value)
{
    value = htonl(value);
    reply[at] = code;
    reply[at + 1] = sizeof(value);
    memcpy(reply + at + 2, &value, sizeof(value));
    return at + 2 + sizeof(value);
}

static void serve_dhcp(int fd)
{
    uint8_t in[1500], out[300] = { 2, 1, 6 };
    ssize_t n = recv(fd, in, sizeof(in), 0);
    static const uint8_t cookie[4] = { 99, 130, 83, 99 };
    if (n < 240 || in[0] != 1 || in[1] != 1 || in[2] != 6 || memcmp(in + 236, cookie, 4) ||
        memcmp(in + 28, guest_mac, 6))
        return;
    const uint8_t *kind = option(in, (size_t)n, 53, 1), *server = option(in, (size_t)n, 54, 4);
    const uint8_t *asked = option(in, (size_t)n, 50, 4);
    if (!kind || (*kind != DISCOVER && *kind != REQUEST) || (server && address_at(server) != HOST_IP))
        return;
    event(&first_request, "first DHCP request");
    // A renewal names its address in ciaddr instead of option 50.
    uint32_t current = address_at(in + 12), wanted = asked ? address_at(asked) : current;
    uint8_t answer = *kind == DISCOVER ? OFFER : wanted == GUEST_IP ? ACK : NAK;

    memcpy(out + 4, in + 4, 4);    // transaction
    memcpy(out + 10, in + 10, 2);  // flags
    memcpy(out + 28, in + 28, 6);
    memcpy(out + 236, cookie, 4);
    memcpy(out + 240, (uint8_t[]){ 53, 1, answer }, 3);
    size_t at = add_option(out, 243, 54, HOST_IP);
    if (answer != NAK) {
        uint32_t yours = htonl(GUEST_IP);
        memcpy(out + 16, &yours, sizeof(yours));
        at = add_option(out, at, 51, lease_seconds);
        at = add_option(out, at, 1, ~0u << (32 - PREFIX));
        at = add_option(out, at, 6, HOST_IP);
        if (uplink)
            at = add_option(out, at, 3, HOST_IP);
    }
    out[at] = 255;
    struct sockaddr_in to = { .sin_family = AF_INET, .sin_port = htons(68),
                              .sin_addr.s_addr = htonl(current == GUEST_IP && answer != NAK ? current : INADDR_BROADCAST) };
    if (sendto(fd, out, sizeof(out), 0, (struct sockaddr *)&to, sizeof(to)) == sizeof(out) && answer == ACK &&
        !leased) {
        event(&leased, "lease 10.77.0.2/24");
        state();
    }
}

// A guest's question on its way to the uplink's resolver.
struct lookup {
    int fd;  // its own socket, so its own source port
    double asked;
    struct sockaddr_in from;
    uint8_t guest_id[2], id[2];
    size_t question;  // where the question ends, counted from the start of the message
    uint8_t message[512];
};

static struct lookup lookups[LOOKUPS];

static void end_lookup(struct lookup *l)
{
    close(l->fd);
    l->fd = -1;
}

// Pass a question on under an identifier and port of our own.
static bool pass_on(const uint8_t *message, size_t size, size_t question, const struct sockaddr_in *from)
{
    struct lookup *l = &lookups[0];
    for (size_t i = 1; i < LOOKUPS && l->fd >= 0; i++)
        if (lookups[i].fd < 0 || lookups[i].asked < l->asked)
            l = &lookups[i];
    if (l->fd >= 0)
        end_lookup(l);
    struct sockaddr_in to = { .sin_family = AF_INET, .sin_port = htons(53), .sin_addr.s_addr = htonl(resolver) };
    l->fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (l->fd < 0)
        return false;
    memcpy(l->message, message, size);
    memcpy(l->guest_id, message, 2);
    l->asked = now();
    l->from = *from;
    l->question = question;
    if (getrandom(l->id, 2, 0) != 2 || connect(l->fd, (struct sockaddr *)&to, sizeof(to))) {
        end_lookup(l);
        return false;
    }
    memcpy(l->message, l->id, 2);
    if (send(l->fd, l->message, size, 0) != (ssize_t)size) {
        end_lookup(l);
        return false;
    }
    return true;
}

// Give the guest the resolver's answer, if that is what arrived: right identifier, same question.
static void pass_back(int dns, struct lookup *l)
{
    uint8_t reply[DNS_MAX + 1];
    ssize_t n = recv(l->fd, reply, sizeof(reply), 0);
    if (n < 0) {
        // Nothing yet, or the resolver's host refused: the guest asks again by itself.
        if (errno != EAGAIN)
            end_lookup(l);
        return;
    }
    if ((size_t)n < l->question || n > DNS_MAX || memcmp(reply, l->id, 2) || !(reply[2] & 0x80) ||
        memcmp(reply + 4, l->message + 4, 2) || memcmp(reply + 12, l->message + 12, l->question - 12))
        return;
    memcpy(reply, l->guest_id, 2);
    sendto(dns, reply, (size_t)n, 0, (struct sockaddr *)&l->from, sizeof(l->from));
    end_lookup(l);
    if (!resolved) {
        event(&resolved, "resolver answered");
        state();
    }
}

static void serve_dns(int fd)
{
    uint8_t message[512 + 16];
    struct sockaddr_in from;
    socklen_t size = sizeof(from);
    ssize_t n = recvfrom(fd, message, 512, 0, (struct sockaddr *)&from, &size);
    // One question, and not a reply to one.
    if (n < 12 || message[2] & 0x80 || message[4] || message[5] != 1)
        return;
    size_t at = 12, last = 12;
    while (at < (size_t)n && message[at] && message[at] < 64) {
        last = at;
        at += 1u + message[at];
    }
    size_t end = at + 5, name = at + 1 - 12;
    if (end > (size_t)n || message[at])
        return;
    bool host = name == sizeof(NAME) && !strcasecmp((char *)message + 12, NAME);
    bool other = extra.s_addr && name == strlen((char *)extra_name) + 1 &&
                 !strcasecmp((char *)message + 12, (char *)extra_name);
    bool local = at - last == 7 && !strcasecmp((char *)message + last, "\6kimbap");
    int code = host || other ? 0 : 5;  // 5 is REFUSED
    if (uplink && !host && !other && !local) {
        if (pass_on(message, (size_t)n, end, &from))
            return;
        code = 2;  // SERVFAIL
    }
    bool address = !code && !memcmp(message + at + 1, "\0\1\0\1", 4);
    // Response, authoritative for our names.
    message[2] = (uint8_t)(0x80 | (code ? 0 : 4) | (message[2] & 0x79));
    message[3] = (uint8_t)code;
    memset(message + 6, 0, 6);
    if (address) {
        uint32_t ours = host ? htonl(HOST_IP) : extra.s_addr;
        message[7] = 1;
        // A pointer to the question's name, type A, class IN, 60 s, 4 bytes.
        memcpy(message + end, "\xc0\x0c\0\1\0\1\0\0\0\x3c\0\4", 12);
        memcpy(message + end + 12, &ours, 4);
        end += 16;
    }
    if (sendto(fd, message, end, 0, (struct sockaddr *)&from, size) == (ssize_t)end && address && host)
        event(&looked_up, "looked up host.kimbap");
}

struct echo {
    int fd;
    size_t from, to, total;
    char held[65536];
};

// Pass bytes back; false when the connection is done.
static bool serve_echo(struct echo *e)
{
    if (e->from == e->to) {
        ssize_t n = recv(e->fd, e->held, sizeof(e->held), 0);
        if (n < 0)
            return errno == EAGAIN;
        if (n == 0) {
            if (e->total) {
                if (!echoed)
                    echo_bytes = e->total;
                event(&echoed, "echo finished");
            }
            return false;
        }
        e->from = 0;
        e->to = (size_t)n;
    }
    ssize_t n = send(e->fd, e->held + e->from, e->to - e->from, MSG_NOSIGNAL);
    if (n < 0)
        return errno == EAGAIN;
    e->from += (size_t)n;
    e->total += (size_t)n;
    return true;
}

static void drop_privileges(void)
{
    if (chroot("/var/empty") || chdir("/") || setgroups(0, NULL) || setresgid(NOBODY, NOBODY, NOBODY) ||
        setresuid(NOBODY, NOBODY, NOBODY) || prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
        die("drop privileges");
}

// Serve until `parent` closes; returns whether the test, if any, succeeded.
static bool serve(int parent, bool test, int dhcp, int dns, int listener)
{
    static struct echo echoes[4];
    for (size_t i = 0; i < 4; i++)
        echoes[i].fd = -1;
    for (size_t i = 0; i < LOOKUPS; i++)
        lookups[i].fd = -1;
    bool outside = uplink && carrier(uplink);
    for (;;) {
        struct pollfd fds[8 + LOOKUPS] = { { .fd = parent }, { .fd = dhcp, .events = POLLIN },
                                 { .fd = dns, .events = POLLIN }, { .fd = -1, .events = POLLIN } };
        for (size_t i = 0; i < 4; i++) {
            fds[4 + i].fd = echoes[i].fd;
            fds[4 + i].events = echoes[i].from == echoes[i].to ? POLLIN : POLLOUT;
            if (echoes[i].fd < 0)
                fds[3].fd = listener;  // room for one more
        }
        for (size_t i = 0; i < LOOKUPS; i++) {
            fds[8 + i].fd = lookups[i].fd;
            fds[8 + i].events = POLLIN;
        }
        // Look once a second for a cable that was pulled and for lookups nobody answered.
        publish();
        if (poll(fds, 8 + LOOKUPS, uplink || published >= 0 ? 1000 : -1) < 0) {
            if (errno != EINTR)
                die("poll");
            continue;
        }
        if (fds[0].revents)
            break;
        if (fds[1].revents)
            serve_dhcp(dhcp);
        for (size_t i = 0; i < LOOKUPS; i++) {
            if (fds[8 + i].revents)
                pass_back(dns, &lookups[i]);
            if (lookups[i].fd >= 0 && now() - lookups[i].asked > LOOKUP_SECONDS)
                end_lookup(&lookups[i]);
        }
        if (fds[2].revents)
            serve_dns(dns);
        if (uplink && carrier(uplink) != outside) {
            outside = !outside;
            state();
        }
        for (size_t i = 0; i < 4; i++)
            if (fds[4 + i].revents && !serve_echo(&echoes[i])) {
                close(echoes[i].fd);
                echoes[i].fd = -1;
            }
        for (size_t i = 0; fds[3].revents && i < 4; i++)
            if (echoes[i].fd < 0) {
                echoes[i].from = echoes[i].to = echoes[i].total = 0;
                echoes[i].fd = accept4(listener, NULL, NULL, SOCK_CLOEXEC | SOCK_NONBLOCK);
                break;
            }
    }
    state();
    if (!test)
        return true;
    const char *missing = !first_request ? "no DHCP request" : !leased ? "no lease"
        : !looked_up ? "no DNS lookup" : !echoed ? "no finished echo"
        : echoed - first_request > READY_SECONDS ? "too slow" : NULL;
    if (missing) {
        stamp("KIMBAP_NET_FAILED", "%s", missing);
        return false;
    }
    stamp("KIMBAP_NET_READY", "lease %.3f s, lookup %.3f s, %zu bytes echoed by %.3f s", leased - first_request,
          looked_up - first_request, echo_bytes, echoed - first_request);
    return true;
}

// `argument` with each `from` replaced by `to`.
static char *replaced(char *argument, const char *from, const char *to)
{
    for (char *at; (at = strstr(argument, from)) != NULL;) {
        char *longer;
        if (asprintf(&longer, "%.*s%s%s", (int)(at - argument), argument, to, at + strlen(from)) < 0)
            exit(1);
        argument = longer;
    }
    return argument;
}

// Take "peer.kimbap=192.0.2.1" for -n.
static bool name_host(char *text)
{
    char *equals = strchr(text, '=');
    size_t at = 0;
    if (!equals || equals - text > 250 || inet_pton(AF_INET, equals + 1, &extra) != 1)
        return false;
    *equals = 0;
    for (char *part = strtok(text, "."); part; part = strtok(NULL, ".")) {
        size_t size = strlen(part);
        if (size > 63)
            return false;
        extra_name[at] = (uint8_t)size;
        memcpy(extra_name + at + 1, part, size);
        at += 1 + size;
    }
    return at > 0;
}

int main(int argc, char **argv)
{
    bool test = false, valid = true;
    const char *state_file = NULL;
    struct in_addr server = { 0 };
    for (int option; (option = getopt(argc, argv, "+el:n:s:u:r:")) != -1;)
        if (option == 'e')
            test = true;
        else if (option == 'l')
            valid &= (lease_seconds = (uint32_t)strtoul(optarg, NULL, 10)) >= 10;
        else if (option == 'n')
            valid &= name_host(optarg);
        else if (option == 's')
            state_file = optarg;
        else if (option == 'u')
            uplink = optarg;
        else
            valid &= option == 'r' && inet_pton(AF_INET, optarg, &server) == 1;
    resolver = ntohl(server.s_addr);
    if (!valid || argc - optind < 2 || !uplink != !resolver || (uplink && (test || strlen(uplink) >= IFNAMSIZ))) {
        fprintf(stderr, "usage: kimbap-net [-e] [-l SECONDS] [-n NAME=ADDRESS] [-s STATE] [-u UPLINK -r RESOLVER] LABEL COMMAND [ARG...]\n");
        return 2;
    }
    argc -= optind - 1;
    argv += optind - 1;
    label = argv[1];

    char descriptor[16];
    int ends[2], status, served, tap = make_network();
    snprintf(descriptor, sizeof(descriptor), "%d", tap);
    int dhcp = listen_on(SOCK_DGRAM, 67), dns = listen_on(SOCK_DGRAM, 53);
    int listener = test ? listen_on(SOCK_STREAM, ECHO_PORT) : -1;
    if (pipe2(ends, O_CLOEXEC))
        die("pipe");
    if (uplink)
        route_network();
    if (state_file) {
        published = open(state_file, O_RDWR | O_CREAT | O_CLOEXEC, 0644);
        if (published < 0 || flock(published, LOCK_EX | LOCK_NB))
            die(state_file);
        publish();
    }
    pid_t services = fork();
    if (services == 0) {
        made = false;
        close(ends[1]);
        close(tap);
        drop_privileges();
        exit(!serve(ends[0], test, dhcp, dns, listener));
    }
    if (services < 0)
        die("fork");
    close(ends[0]);
    // The services alone hold the lock now.
    if (published >= 0)
        close(published);
    stamp("KIMBAP_NET_UP", BRIDGE " 10.77.0.1/24 mtu %d guest " GUEST_MAC, MTU);

    pid_t child = fork();
    if (child < 0)
        die("fork");
    if (child == 0) {
        made = false;
        for (int i = 2; i < argc; i++)
            argv[i] = replaced(replaced(argv[i], "@TAP@", descriptor), "@MAC@", GUEST_MAC);
        execvp(argv[2], argv + 2);
        perror(argv[2]);
        _exit(127);
    }
    // The VMM alone holds the TAP now, so the bridge loses its carrier with the VMM.
    close(tap);
    waitpid(child, &status, 0);
    close(ends[1]);
    waitpid(services, &served, 0);
    made = false;
    remove_network();
    if (!WIFEXITED(served) || WEXITSTATUS(served))
        return 1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}
