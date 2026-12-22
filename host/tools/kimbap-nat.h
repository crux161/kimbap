// The routed guest network's packet rules, for kimbap-net: one nftables table, sent over nfnetlink
// as a single transaction. Written out by nft it would be:
//
//   table ip kimbap {
//     chain input {        # what the guest may ask of the host itself
//       type filter hook input priority 0; policy accept;
//       ct state established,related accept
//       iifname BRIDGE udp dport { 67, 53 } accept
//       iifname BRIDGE meta l4proto icmp accept
//       iifname BRIDGE drop
//     }
//     chain forward {      # what may cross: connections the guest opens, and their replies
//       type filter hook forward priority 0; policy drop;
//       ct state established,related accept
//       iifname BRIDGE oifname UPLINK ip saddr GUEST ct state new accept
//     }
//     chain postrouting {  # the uplink never sees the guest's address
//       type nat hook postrouting priority 100; policy accept;
//       oifname UPLINK ip saddr GUEST masquerade
//     }
//   }
//
// Packets that belong to no connection are neither "new" nor "established", so they are dropped
// and cannot leave with the guest's own address.
#include <linux/netfilter.h>
#include <linux/netfilter/nf_conntrack_common.h>
#include <linux/netfilter/nf_tables.h>
#include <linux/netfilter/nfnetlink.h>
#include <netinet/in.h>

#define NAT_TABLE "kimbap"

struct batch {
    size_t used, message;
    unsigned messages;
    _Alignas(4) char data[8192];
};

static void batch_put(struct batch *b, const void *data, size_t size)
{
    if (b->used + NLMSG_ALIGN(size) > sizeof(b->data))
        abort();
    memcpy(b->data + b->used, data, size);
    b->used += NLMSG_ALIGN(size);
}

static void begin_message(struct batch *b, uint16_t type, uint16_t flags)
{
    bool marker = type == NFNL_MSG_BATCH_BEGIN || type == NFNL_MSG_BATCH_END;
    struct nlmsghdr header = { .nlmsg_type = marker ? type : (uint16_t)(NFNL_SUBSYS_NFTABLES << 8 | type),
                               .nlmsg_flags = (uint16_t)(NLM_F_REQUEST | (marker ? 0 : NLM_F_ACK) | flags) };
    struct nfgenmsg family = { .nfgen_family = marker ? AF_UNSPEC : NFPROTO_IPV4, .version = NFNETLINK_V0,
                               .res_id = marker ? htons(NFNL_SUBSYS_NFTABLES) : 0 };
    b->message = b->used;
    b->messages += !marker;
    batch_put(b, &header, sizeof(header));
    batch_put(b, &family, sizeof(family));
}

static void end_message(struct batch *b)
{
    ((struct nlmsghdr *)(void *)(b->data + b->message))->nlmsg_len = (uint32_t)(b->used - b->message);
}

static void nft_attribute(struct batch *b, uint16_t type, const void *data, size_t size)
{
    struct nlattr header = { .nla_type = type, .nla_len = (uint16_t)(NLA_HDRLEN + size) };
    batch_put(b, &header, sizeof(header));
    batch_put(b, data, size);
}

static void nft_text(struct batch *b, uint16_t type, const char *text)
{
    nft_attribute(b, type, text, strlen(text) + 1);
}

static void nft_number(struct batch *b, uint16_t type, uint32_t value)
{
    value = htonl(value);
    nft_attribute(b, type, &value, sizeof(value));
}

static size_t open_nest(struct batch *b, uint16_t type)
{
    size_t at = b->used;
    nft_attribute(b, type | NLA_F_NESTED, "", 0);
    return at;
}

static void close_nest(struct batch *b, size_t at)
{
    ((struct nlattr *)(void *)(b->data + at))->nla_len = (uint16_t)(b->used - at);
}

struct expression {
    size_t element, data;
};

static struct expression open_expression(struct batch *b, const char *name)
{
    struct expression e = { .element = open_nest(b, NFTA_LIST_ELEM) };
    nft_text(b, NFTA_EXPR_NAME, name);
    e.data = open_nest(b, NFTA_EXPR_DATA);
    return e;
}

static void close_expression(struct batch *b, struct expression e)
{
    close_nest(b, e.data);
    close_nest(b, e.element);
}

static void nft_value(struct batch *b, uint16_t type, const void *value, size_t size)
{
    size_t data = open_nest(b, type);
    nft_attribute(b, NFTA_DATA_VALUE, value, size);
    close_nest(b, data);
}

// Go on with the rule only if register 1 compares so with `value`.
static void compare(struct batch *b, uint32_t operation, const void *value, size_t size)
{
    struct expression e = open_expression(b, "cmp");
    nft_number(b, NFTA_CMP_SREG, NFT_REG_1);
    nft_number(b, NFTA_CMP_OP, operation);
    nft_value(b, NFTA_CMP_DATA, value, size);
    close_expression(b, e);
}

static void match_meta(struct batch *b, uint32_t key, const void *value, size_t size)
{
    struct expression e = open_expression(b, "meta");
    nft_number(b, NFTA_META_DREG, NFT_REG_1);
    nft_number(b, NFTA_META_KEY, key);
    close_expression(b, e);
    compare(b, NFT_CMP_EQ, value, size);
}

static void match_interface(struct batch *b, uint32_t key, const char *name)
{
    char padded[IFNAMSIZ] = { 0 };
    memcpy(padded, name, strlen(name));
    match_meta(b, key, padded, sizeof(padded));
}

static void match_payload(struct batch *b, uint32_t base, uint32_t offset, const void *value, size_t size)
{
    struct expression e = open_expression(b, "payload");
    nft_number(b, NFTA_PAYLOAD_DREG, NFT_REG_1);
    nft_number(b, NFTA_PAYLOAD_BASE, base);
    nft_number(b, NFTA_PAYLOAD_OFFSET, offset);
    nft_number(b, NFTA_PAYLOAD_LEN, (uint32_t)size);
    close_expression(b, e);
    compare(b, NFT_CMP_EQ, value, size);
}

static void match_state(struct batch *b, uint32_t states)
{
    static const uint32_t none = 0;
    struct expression e = open_expression(b, "ct");
    nft_number(b, NFTA_CT_DREG, NFT_REG_1);
    nft_number(b, NFTA_CT_KEY, NFT_CT_STATE);
    close_expression(b, e);
    e = open_expression(b, "bitwise");
    nft_number(b, NFTA_BITWISE_SREG, NFT_REG_1);
    nft_number(b, NFTA_BITWISE_DREG, NFT_REG_1);
    nft_number(b, NFTA_BITWISE_LEN, sizeof(states));
    nft_value(b, NFTA_BITWISE_MASK, &states, sizeof(states));
    nft_value(b, NFTA_BITWISE_XOR, &none, sizeof(none));
    close_expression(b, e);
    compare(b, NFT_CMP_NEQ, &none, sizeof(none));
}

static void match_guest(struct batch *b, uint32_t guest)
{
    guest = htonl(guest);
    match_payload(b, NFT_PAYLOAD_NETWORK_HEADER, 12, &guest, sizeof(guest));
}

static void verdict(struct batch *b, uint32_t code)
{
    struct expression e = open_expression(b, "immediate");
    nft_number(b, NFTA_IMMEDIATE_DREG, NFT_REG_VERDICT);
    size_t data = open_nest(b, NFTA_IMMEDIATE_DATA), inner = open_nest(b, NFTA_DATA_VERDICT);
    nft_number(b, NFTA_VERDICT_CODE, code);
    close_nest(b, inner);
    close_nest(b, data);
    close_expression(b, e);
}

static void add_chain(struct batch *b, const char *name, const char *type, uint32_t hook, int32_t priority,
                      uint32_t policy)
{
    begin_message(b, NFT_MSG_NEWCHAIN, NLM_F_CREATE);
    nft_text(b, NFTA_CHAIN_TABLE, NAT_TABLE);
    nft_text(b, NFTA_CHAIN_NAME, name);
    nft_text(b, NFTA_CHAIN_TYPE, type);
    nft_number(b, NFTA_CHAIN_POLICY, policy);
    size_t nest = open_nest(b, NFTA_CHAIN_HOOK);
    nft_number(b, NFTA_HOOK_HOOKNUM, hook);
    nft_number(b, NFTA_HOOK_PRIORITY, (uint32_t)priority);
    close_nest(b, nest);
    end_message(b);
}

static size_t begin_rule(struct batch *b, const char *chain)
{
    begin_message(b, NFT_MSG_NEWRULE, NLM_F_CREATE | NLM_F_APPEND);
    nft_text(b, NFTA_RULE_TABLE, NAT_TABLE);
    nft_text(b, NFTA_RULE_CHAIN, chain);
    return open_nest(b, NFTA_RULE_EXPRESSIONS);
}

static void end_rule(struct batch *b, size_t expressions)
{
    close_nest(b, expressions);
    end_message(b);
}

static void add_table(struct batch *b, uint16_t type)
{
    begin_message(b, type, type == NFT_MSG_NEWTABLE ? NLM_F_CREATE : 0);
    nft_text(b, NFTA_TABLE_NAME, NAT_TABLE);
    end_message(b);
}

// Send the batch as one transaction. False with errno set when the kernel refused any of it, and
// then none of it applies.
static bool commit(struct batch *b)
{
    begin_message(b, NFNL_MSG_BATCH_END, 0);
    end_message(b);
    int fd = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_NETFILTER);
    if (fd < 0)
        return false;
    int problem = send(fd, b->data, b->used, 0) < 0 ? errno : 0;
    // The kernel has answered by the time send returns: every message is acknowledged.
    unsigned accepted = 0;
    _Alignas(4) char answer[16384];
    for (ssize_t n; !problem && (n = recv(fd, answer, sizeof(answer), MSG_DONTWAIT)) > 0;) {
        const struct nlmsghdr *header = (const void *)answer;
        for (; NLMSG_OK(header, n); header = NLMSG_NEXT(header, n))
            if (header->nlmsg_type == NLMSG_ERROR) {
                problem = problem ? problem : -((const struct nlmsgerr *)NLMSG_DATA(header))->error;
                accepted++;
            }
    }
    close(fd);
    errno = problem ? problem : EPROTO;
    return !problem && accepted == b->messages;
}

static bool add_nat(const char *bridge, const char *uplink, uint32_t guest)
{
    static struct batch b;
    static const uint8_t udp = IPPROTO_UDP, icmp = IPPROTO_ICMP;
    const uint16_t services[] = { htons(67), htons(53) };
    const uint32_t replies = NF_CT_STATE_BIT(IP_CT_ESTABLISHED) | NF_CT_STATE_BIT(IP_CT_RELATED);
    size_t rule;

    b.used = b.messages = 0;
    begin_message(&b, NFNL_MSG_BATCH_BEGIN, 0);
    end_message(&b);
    // Replaces whatever a killed kimbap-net left behind.
    add_table(&b, NFT_MSG_NEWTABLE);
    add_table(&b, NFT_MSG_DELTABLE);
    add_table(&b, NFT_MSG_NEWTABLE);

    add_chain(&b, "input", "filter", NF_INET_LOCAL_IN, 0, NF_ACCEPT);
    rule = begin_rule(&b, "input");
    match_state(&b, replies);
    verdict(&b, NF_ACCEPT);
    end_rule(&b, rule);
    for (size_t i = 0; i < 2; i++) {
        rule = begin_rule(&b, "input");
        match_interface(&b, NFT_META_IIFNAME, bridge);
        match_meta(&b, NFT_META_L4PROTO, &udp, sizeof(udp));
        match_payload(&b, NFT_PAYLOAD_TRANSPORT_HEADER, 2, &services[i], sizeof(services[i]));
        verdict(&b, NF_ACCEPT);
        end_rule(&b, rule);
    }
    rule = begin_rule(&b, "input");
    match_interface(&b, NFT_META_IIFNAME, bridge);
    match_meta(&b, NFT_META_L4PROTO, &icmp, sizeof(icmp));
    verdict(&b, NF_ACCEPT);
    end_rule(&b, rule);
    rule = begin_rule(&b, "input");
    match_interface(&b, NFT_META_IIFNAME, bridge);
    verdict(&b, NF_DROP);
    end_rule(&b, rule);

    add_chain(&b, "forward", "filter", NF_INET_FORWARD, 0, NF_DROP);
    rule = begin_rule(&b, "forward");
    match_state(&b, replies);
    verdict(&b, NF_ACCEPT);
    end_rule(&b, rule);
    rule = begin_rule(&b, "forward");
    match_interface(&b, NFT_META_IIFNAME, bridge);
    match_interface(&b, NFT_META_OIFNAME, uplink);
    match_guest(&b, guest);
    match_state(&b, NF_CT_STATE_BIT(IP_CT_NEW));
    verdict(&b, NF_ACCEPT);
    end_rule(&b, rule);

    add_chain(&b, "postrouting", "nat", NF_INET_POST_ROUTING, 100, NF_ACCEPT);
    rule = begin_rule(&b, "postrouting");
    match_interface(&b, NFT_META_OIFNAME, uplink);
    match_guest(&b, guest);
    close_expression(&b, open_expression(&b, "masq"));
    end_rule(&b, rule);
    return commit(&b);
}

static bool remove_nat(void)
{
    static struct batch b;
    b.used = b.messages = 0;
    begin_message(&b, NFNL_MSG_BATCH_BEGIN, 0);
    end_message(&b);
    add_table(&b, NFT_MSG_DELTABLE);
    return commit(&b);
}
