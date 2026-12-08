# Week 8 — Give my intent a schema

Student ID ending **4982**. My block: `10.82.0.0/16`.

## What is here

| File | What it is |
|---|---|
| `wic2005-intent.yang` | My model, revision 2. Every rule from `intent.yaml`'s comments. |
| `old/wic2005-intent.yang` | Revision 1, kept to check that revision 2 is compatible. |
| `scratch/wic2005-intent.yang` | A deliberately breaking change, for `evidence/update.txt`. Not my real model. |
| `intent.yaml` | My intent (copied from Week 7). |
| `validate.py` | Turns `intent.yaml` into JSON for my model and asks yanglint. No rules in Python. |
| `sync.py` | Week 7's sync, now calling `validate()` first. An invalid intent stops before any request. |
| `tests/` | `good.yaml` and 22 `bad-*.yaml` files, each breaking one rule. |
| `evidence/` | `tests.txt`, `gate.txt`, `update.txt`. |

## How each rule is enforced

| Rule | YANG statement |
|---|---|
| VLAN ids 2 to 4094 | `range "2..4094"` on `vlan/id` |
| Each VLAN id once | `vlan` is a list keyed by `id`, so a repeated id is a duplicate key |
| At least 6 VLANs | `min-elements 6` on `vlan` |
| VLAN names: 1–32 letters, digits, `-`, `_` | `length "1..32"` and `pattern '[A-Za-z0-9_-]+'` on `name`, plus `mandatory true` |
| At least 4 ACL entries | `min-elements 4` on `acl` |
| Every entry has a description, and each is unique | `acl` is a list keyed by `description` |
| Addresses only from 10.82.0.0/16, with a prefix length | typedef `my-prefix`: `inet:ipv4-prefix` plus `pattern '10\.82\..*/(1[6-9]\|2[0-9]\|3[0-2])'` |
| At least one permit and one deny | `must "count(acl[action = 'permit']) >= 1"` and the same for `deny` |
| At least one entry with a port | `must "count(acl[port]) >= 1"` |
| Ports only on tcp or udp | `when "../protocol = 'tcp' or ../protocol = 'udp'"` on `port` |
| Ports 1 to 65535 | `uint16` with `range "1..65535"` |
| Protocol tcp, udp, icmp or any (default any) | `enumeration` with `default "any"` |

## Answers

### 1. Rules I could not express well in YANG

**Host bits.** `10.82.40.5/24` has host bits set (the network is `10.82.40.0/24`).
My model accepts it: `inet:ipv4-prefix` only checks the *form* `a.b.c.d/len`, not that the
bits after the prefix length are zero. The lab API rejects it with **422** ("dst must be a
network in CIDR form"), because it uses Python's `ip_network(strict=True)`. Checking this in
YANG would need a regular expression for every prefix length, which is very awkward.

**"My block" is done with a text pattern.** `10\.82\..*/(16–32)` works, but it compares text,
not addresses. It cannot say "inside 10.82.0.0/16" directly.

**Where these should live instead:** in the system that owns the meaning of an address, which
is the API (or the device). It already rejects host bits. A small check in the client is
also possible, but then the rule is no longer in the model, so I left it to the API.

### 2. A shared, class-wide model and "the owner's block"

One model for the whole class cannot hard-code `10.82.`. Instead, each intent would say who
owns it, and the model would calculate the block from that:
- keep `student-id-last4` as a leaf;
- add a `must` on `src` and `dst`, such as
  `starts-with(., concat('10.', number(substring(../../student-id-last4, 3, 2)), '.'))`.
  This builds `10.82.` from `4982` (the `number()` drops a leading zero, so `07` gives `10.7.`).

Another way is a list of owners and their blocks (for example from the course's
inventory), and a `leafref` from the intent to its owner. Then the rule follows the data,
not the module.

### 3. What would be `config false` in Week 7's API

Data the API reports but a client cannot set:
1. **The ACL entry `id`.** The API gives each new entry its id; a client cannot choose it.
2. **The devices list** (`/api/v1/devices`: name, site, model, `mgmt_ip`, `os_version`). It is
   read-only: POST gives 405.
3. **The audit log** (`/api/v1/lab/audit`: what changed, when, and the status).

Also the token's `expires_in` and `role`.

### 4. What the API could tell clients if it validated against my model

A 422 only says "this request is wrong" for one field, after the request is sent. With a
YANG model the API could:
- **publish the rules before any request** (the module itself), so clients can check data
  offline, as my `validate.py` does;
- report **every** problem with its exact **path**, like
  `/wic2005-intent:intent/acl[description='users-to-printer']/port`;
- check rules **across the whole intent** (at least 6 VLANs, at least one deny, unique
  descriptions), which a single POST cannot see;
- show which data is configuration and which is state.

### 5. Which G4 change breaks clients, and why mine does not

**Revision 2** (an optional `log` leaf with a default) breaks nobody. Old intents are still
valid, and my `sync.py` ignores fields it does not use.

**The breaking change in `scratch/`** makes `protocol` mandatory (and removes its default).
Any intent that leaves out `protocol` and relies on the default `any` would now be rejected,
so someone else's sync would stop at the model. **Mine would not break,** because every
entry in my `intent.yaml` lists its protocol, and my `sync.py` always sends `protocol` in its
POST bodies.

### 6. A measured value such as round-trip time

It is **state**, not configuration: the device measures it, and nobody sets it. In YANG it
is marked **`config false`**, for example:

```yang
leaf rtt-ms {
  config false;
  type uint32;
  units "milliseconds";
}
```

In NMDA, it is read from the **operational** datastore (`<operational>`), not from
`<running>` or `<intended>`.

## AI use

I used Claude (Anthropic) to help with this assignment. It:
- built my Week 7 `intent.yaml` and `sync.py`, which I had not done yet;
- drafted `wic2005-intent.yang`, `to_json()` in `validate.py`, and the change to `sync.py`;
- generated the test files and gave me the commands to collect the evidence;
- drafted these answers.

I ran every test and command myself in the `yanglab` container, checked the results, and can
explain each rule and each part of the code.
