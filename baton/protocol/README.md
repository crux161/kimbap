# Baton v1 (experimental)

Baton is how KUMO and the Linux host under it talk about the machine they share. It runs over `virtio-vsock` and needs no network. The host listens at CID 2, port 4050. KUMO, at CID 3, connects.

**Who may connect.** The host accepts the one CID the VM was started with, for as long as that VM runs, and closes a connection from any other before reading from it. The host kernel drops packets whose source CID is not the VM's own, so a guest cannot borrow another one. A CID names the VM, not a program in it: inside KUMO, Sora decides who gets a connection.

## Frames

Both directions carry frames. Numbers are little-endian.

| Offset | Size | Field | Meaning |
| --- | --- | --- | --- |
| 0 | 4 | length | bytes after this field, 12 to 4092 |
| 4 | 2 | version | 1 |
| 6 | 2 | opcode | see below |
| 8 | 4 | id | chosen by the client, copied into the reply |
| 12 | 2 | status | 0 in a request |
| 14 | 2 | flags | bit 0 is set in a reply; the others are 0 |
| 16 | | body | |

A frame is at most 4096 bytes. These 16 bytes keep their place and meaning in every later version, so a host can refuse a version it does not know and still find the next frame.

The host answers the requests of a connection in order, one at a time, and reads no further while a reply is waiting to be sent. A client may send several requests at once. The bytes in flight are bounded by vsock's own credit.

**Deadlines.** A frame must arrive whole within 5 s of its first byte, and its reply must be taken within 5 s. Otherwise the host closes the connection. KUMO's client gives each request 5 s. A connection may stay idle between frames. The host serves at most four connections, and more wait to be accepted.

## Status

| Value | Name | Meaning | Connection |
| --- | --- | --- | --- |
| 0 | OK | | stays |
| 1 | UNSUPPORTED_VERSION | the body holds the lowest and highest version the host speaks, 2 bytes each | stays |
| 2 | UNSUPPORTED | the host does not offer this operation | stays |
| 3 | BAD_FRAME | the length is out of range, so the next frame cannot be found; opcode and id are 0 | closes |
| 4 | BAD_REQUEST | a status, a flag or a body that the operation does not have | stays |
| 5 | UNAVAILABLE | offered, but the host cannot answer now | stays |
| 6 | BUSY | another transition is under way | stays |
| 7 | NOT_PREPARED | there is no transition to commit or cancel; it may have expired | stays |

They are checked in this order: length, version, status and flags, opcode, body. A reply other than OK has an empty body, except for UNSUPPORTED_VERSION.

## Operations

| Opcode | Name | Request body | Reply body |
| --- | --- | --- | --- |
| 1 | GetCapabilities | empty | 32 bytes, below |
| 2 | GetNetworkState | empty | 16 bytes, below |
| 3 | PowerOff | 4 bytes, below | 4 bytes, below |
| 4 | Reboot | 4 bytes, below | 4 bytes, below |
| 5 | Echo | up to 4080 bytes | the same bytes |

GetCapabilities, GetNetworkState and Echo only read, so sending one again under the same id is harmless and is answered again.

**PowerOff** and **Reboot** switch the whole machine off or restart it: the host too, not only the VM. The host offers them only if it was started that way. It refuses them as UNSUPPORTED otherwise, and KUMO then switches off or resets just its VM. A transition takes two steps, so that KUMO stops its programs only when the host has agreed, and the host acts only when KUMO has flushed.

| Offset | Size | Request | OK reply |
| --- | --- | --- | --- |
| 0 | 2 | step: 1 prepare, 2 commit, 3 cancel | time limit in ms, 4 bytes |
| 2 | 2 | 0 | |

1. *Prepare.* The host agrees, and waits 30 s for the commit. The limit in the reply counts from the first prepare. If it passes, or the VM ends first, the host drops the transition, records that, and carries on.
2. KUMO stops whatever could write, and flushes.
3. *Commit.* From here on the host acts in any case. KUMO switches its VM off. If the VM has not ended after 15 s, the limit in this reply, the host stops it. Then PID 1 ends the host's processes, syncs, and powers off or restarts.

*Cancel* drops a prepared transition; its reply's limit is 0.

All steps of a transition carry the id of its prepare. The host knows a transition by its opcode and id, not by its connection, so a client that lost a reply can connect again and repeat the step. A repeated prepare or commit is acknowledged and does nothing more. There is one transition at a time: while it lasts, any other opcode or id is BUSY. So is cancelling after the commit.

**GetCapabilities**

| Offset | Size | Field |
| --- | --- | --- |
| 0 | 2 | lowest version the host speaks |
| 2 | 2 | highest version the host speaks |
| 4 | 4 | largest frame, in bytes |
| 8 | 8 | operations offered: bit *n* is opcode *n* |
| 16 | 16 | the host's boot ID (`/proc/sys/kernel/random/boot_id`), new at every host boot |

**GetNetworkState** reports separate facts, not one verdict. A guest network that does not exist is OK with all fields 0. UNAVAILABLE means the host lost track of it.

| Offset | Size | Field |
| --- | --- | --- |
| 0 | 4 | flags, below |
| 4 | 4 | the guest's address, in network order |
| 8 | 4 | the host's address on the guest's network, in network order |
| 12 | 1 | the subnet's prefix length |
| 13 | 3 | 0 |

| Flag | Meaning |
| --- | --- |
| 0 | the guest has a network |
| 1 | that network has carrier: a VMM is attached |
| 2 | the guest took its lease |
| 3 | an uplink is configured, so there is a way out |
| 4 | the uplink has carrier |
| 5 | the uplink's DNS server has answered since the network came up |

## Vectors

[vectors.txt](vectors.txt) holds one exchange per line: a name, the request, the reply, in hex. The exchanges after the line `transitions` are for a host that offers them, in that order. `{boot}` stands for the 16 bytes of the boot ID, and the network reply is the one for the state in the line starting with `state`. KUMO carries a copy, and `scripts/debug/baton-lab.py` checks that both are the same.
