#!/usr/bin/env python3
"""Make the lab API hold exactly what intent.yaml says: its VLANs and its ACL.

    python3 sync.py intent.yaml --dry-run   # print the plan, change nothing
    python3 sync.py intent.yaml             # plan, apply, then read back and check

Configuration comes from the environment, never from this file:
    LAB_API_URL   (default http://api:8000)
    LAB_USERNAME, LAB_PASSWORD
"""
import argparse
import hashlib
import ipaddress
import json
import os
import random
import re
import sys
import time
import uuid

import requests
import yaml

API = os.environ.get("LAB_API_URL", "http://api:8000").rstrip("/")
MAX_TRIES = 6
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


# ---------------------------------------------------------------- reading the intent

def load_intent(path):
    """Read intent.yaml and check its rules. Stops with a message if a rule is broken."""
    with open(path) as f:
        intent = yaml.safe_load(f) or {}
    last4 = str(intent.get("student_id_last4", ""))
    if not re.fullmatch(r"\d{4}", last4):
        sys.exit("intent: student_id_last4 must be 4 digits")
    block = ipaddress.ip_network(f"10.{int(last4[2:])}.0.0/16")

    vlans = intent.get("vlans") or []
    ids = [v.get("id") for v in vlans]
    if len(vlans) < 6:
        sys.exit("intent: at least 6 VLANs are needed")
    if len(set(ids)) != len(ids):
        sys.exit("intent: a VLAN id is listed twice")
    for v in vlans:
        if not isinstance(v.get("id"), int) or not 2 <= v["id"] <= 4094:
            sys.exit(f"intent: VLAN id {v.get('id')} must be 2 to 4094")
        if not isinstance(v.get("name"), str) or not NAME_RE.match(v["name"]):
            sys.exit(f"intent: VLAN {v['id']} needs a name of 1 to 32 letters, digits, '-' or '_'")

    acl = intent.get("acl") or []
    if len(acl) < 4:
        sys.exit("intent: at least 4 ACL entries are needed")
    for e in acl:
        for f in ("src", "dst"):
            net = ipaddress.ip_network(e.get(f), strict=False)
            if not net.subnet_of(block):
                sys.exit(f"intent: {e.get(f)} is outside {block}")
        proto = e.get("protocol", "any")
        if proto not in ("tcp", "udp", "icmp", "any"):
            sys.exit(f"intent: protocol {proto} must be tcp, udp, icmp or any")
        if "port" in e and (proto not in ("tcp", "udp") or not 1 <= e["port"] <= 65535):
            sys.exit("intent: a port needs tcp or udp, and must be 1 to 65535")
    if not any(e.get("action") == "permit" for e in acl) or not any(e.get("action") == "deny" for e in acl):
        sys.exit("intent: the ACL needs at least one permit and one deny")
    if not any("port" in e for e in acl):
        sys.exit("intent: at least one ACL entry needs a port")
    return intent


def acl_key(e):
    """What makes two ACL entries the same entry. The API's id is not part of it."""
    return (e["action"], e["src"], e["dst"], e.get("protocol", "any"), e.get("port"), e.get("description", ""))


def acl_body(e):
    body = {"action": e["action"], "src": e["src"], "dst": e["dst"],
            "protocol": e.get("protocol", "any"), "description": e.get("description", "")}
    if e.get("port") is not None:
        body["port"] = e["port"]
    return body


# ---------------------------------------------------------------- talking to the API

class Client:
    """A logged-in session that retries only what is safe to retry."""

    def __init__(self):
        self.token = None
        self.requests = 0
        self.writes = 0

    def login(self):
        try:
            user, password = os.environ["LAB_USERNAME"], os.environ["LAB_PASSWORD"]
        except KeyError:
            sys.exit("Set LAB_USERNAME and LAB_PASSWORD in the environment first.")
        for attempt in range(1, MAX_TRIES + 1):
            try:
                self.requests += 1
                r = requests.post(f"{API}/api/v1/auth/token",
                                  json={"username": user, "password": password}, timeout=5)
            except (requests.ConnectionError, requests.Timeout):
                self.backoff(attempt, "login: no response")  # logging in changes nothing: safe to retry
                continue
            if r.status_code in (429, 503):
                self.wait(r, attempt)
                continue
            r.raise_for_status()
            self.token = r.json()["token"]
            print(f"  logged in as {user}")
            return
        sys.exit("could not log in")

    @staticmethod
    def backoff(attempt, why):
        delay = min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5)
        print(f"    {why}; retrying in {delay:.1f}s")
        time.sleep(delay)

    def wait(self, r, attempt):
        if r.status_code == 429:
            delay = float(r.headers.get("Retry-After", "1"))
            print(f"    429 too many requests; waiting {delay:.0f}s")
            time.sleep(delay)
        else:
            self.backoff(attempt, f"{r.status_code} from the API")

    def call(self, method, path, body=None, key=None):
        """Send one request and return the response once it is final.

        Retries a lost response only if the request is safe to repeat: GET, PUT and DELETE are
        idempotent, and a POST is only retried when it carries an Idempotency-Key.
        """
        if self.token is None:
            self.login()
        safe = method in ("GET", "PUT", "DELETE") or key is not None
        for attempt in range(1, MAX_TRIES + 1):
            headers = {"Authorization": f"Bearer {self.token}"}
            if key:
                headers["Idempotency-Key"] = key
            try:
                self.requests += 1
                if method != "GET":
                    self.writes += 1
                r = requests.request(method, f"{API}{path}", json=body, headers=headers, timeout=5)
            except (requests.ConnectionError, requests.Timeout):
                if not safe:
                    sys.exit(f"{method} {path}: no response, and it isn't safe to send again")
                self.backoff(attempt, f"{method} {path}: no response")
                continue
            if r.status_code == 401:
                print("    401: token expired, logging in again")
                self.login()
                continue
            if r.status_code in (429, 503):
                self.wait(r, attempt)
                continue
            return r
        sys.exit(f"{method} {path}: gave up after {MAX_TRIES} tries")


# ---------------------------------------------------------------- plan, apply, verify

def read_state(c):
    vlans = c.call("GET", "/api/v1/vlans")
    vlans.raise_for_status()
    acl = c.call("GET", "/api/v1/acl/entries")
    acl.raise_for_status()
    return ({v["id"]: v["name"] for v in vlans.json()["items"]}, acl.json()["items"])


def make_plan(intent, vlans_now, acl_now):
    """A list of (description, method, path, body, key) steps."""
    plan = []
    want_vlans = {v["id"]: v["name"] for v in intent["vlans"]}
    for vid, name in sorted(want_vlans.items()):
        if vid not in vlans_now:
            plan.append((f"create VLAN {vid} {name}", "PUT", f"/api/v1/vlans/{vid}", {"name": name}, None))
        elif vlans_now[vid] != name:
            plan.append((f"rename VLAN {vid} {vlans_now[vid]} -> {name}", "PUT", f"/api/v1/vlans/{vid}",
                         {"name": name}, None))
    for vid in sorted(vlans_now):
        if vid != 1 and vid not in want_vlans:
            plan.append((f"delete VLAN {vid} {vlans_now[vid]}", "DELETE", f"/api/v1/vlans/{vid}", None, None))

    # ACL entries can't be changed in place (no PUT): delete what doesn't match, add what's missing.
    wanted = [acl_key(e) for e in intent["acl"]]
    unmatched = list(wanted)
    for e in acl_now:
        k = acl_key(e)
        if k in unmatched:
            unmatched.remove(k)  # keep one matching entry for each wanted one; extra copies are deleted
        else:
            plan.append((f"delete ACL entry {e['id']} ({e.get('description', '')})", "DELETE",
                         f"/api/v1/acl/entries/{e['id']}", None, None))
    run = uuid.uuid4().hex[:8]  # new for every run, the same for every retry within this run
    for e in intent["acl"]:
        k = acl_key(e)
        if k in unmatched:
            unmatched.remove(k)
            digest = hashlib.sha256(json.dumps(acl_body(e), sort_keys=True).encode()).hexdigest()[:16]
            plan.append((f"add ACL entry {e['description']}", "POST", "/api/v1/acl/entries", acl_body(e),
                         f"sync-{run}-{digest}"))
    return plan


def matches(intent, vlans_now, acl_now):
    want_vlans = {1: vlans_now.get(1)} | {v["id"]: v["name"] for v in intent["vlans"]}
    return vlans_now == want_vlans and sorted(map(acl_key, acl_now), key=str) == sorted(
        (acl_key(e) for e in intent["acl"]), key=str)


def main():
    ap = argparse.ArgumentParser(description="Make the lab API match intent.yaml.")
    ap.add_argument("intent")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and change nothing")
    a = ap.parse_args()

    intent = load_intent(a.intent)
    c = Client()
    print(f"Reading the current state from {API}")
    vlans_now, acl_now = read_state(c)
    plan = make_plan(intent, vlans_now, acl_now)

    print(f"Plan: {len(plan)} change(s)")
    for step in plan:
        print(f"  - {step[0]}")
    if a.dry_run or not plan:
        print("Dry run: nothing was changed." if a.dry_run else "Nothing to do: the API already matches.")
        return 0

    print("Applying")
    for what, method, path, body, key in plan:
        r = c.call(method, path, body, key)
        if method == "DELETE" and r.status_code == 404:
            r.status_code = 204  # already gone, e.g. a retry after a lost response: that's the goal
        if not r.ok:
            sys.exit(f"  {what}: {r.status_code} {r.text.strip()}")
        replay = " (replayed)" if r.headers.get("Idempotent-Replayed") else ""
        print(f"  {r.status_code} {what}{replay}")

    vlans_now, acl_now = read_state(c)
    if matches(intent, vlans_now, acl_now):
        print(f"Verified: the API matches {a.intent} ({c.requests} requests sent).")
        return 0
    print("NOT matched: the API differs from the intent after applying the plan.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
