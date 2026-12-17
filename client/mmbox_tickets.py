#!/usr/bin/env python3
"""mmbox tickets: what was asked and is not resolved yet (PROTOCOL.md, "Tickets").

A `task` or a `request` is a ticket. It bears the id of the message that opens it, the answers to it stay in it, and
it stays open until an agent or the user says it is resolved: no delay closes it. A ticket may be split into
sub-tickets (a specification, a task with several parts), MAX_DEPTH levels deep; a ticket of one's own, with no
message, is made with `ticket add`.

The registry is one file per computer (`tickets.json` in the machine profile's folder), shared by every box of the
computer and changed under that profile's lock:

    {"tickets": {<id>: {...}}, "msgs": {<message id>: <ticket id>}, "gone": {<id>: {"at": <time>, "for": [<anchor>]}}}

A ticket exchanged with another computer has a `peer` (the box of the other side): it is an *anchor*. Its whole tree
is told to that peer each time something in it changes (`tree_wire`), and what the peer tells is merged ticket by
ticket, the newest `updated` wins (`apply_wire`): a peer only ever touches the tree of a ticket it shares. A ticket
marked `private`, and what is under it, never leaves this computer.

This module is the registry and its rules only: it sends nothing and knows no box (mmbox.py does both)."""
from __future__ import annotations

import calendar
import json
import math
import os
import re
import time

FILE = "tickets.json"
STATES = ("open", "resolved")
MAX_DEPTH = 6  # levels in a tree, the root included
MAX_TREE = 300  # tickets in one tree
TITLE_MAX, NOTE_MAX, MSGS_MAX, BY_MAX = 200, 4000, 60, 120
KEEP_S = float(os.environ.get("MMBOX_TICKETS_KEEP_DAYS", "30")) * 86400  # a resolved tree, and what was removed: forgotten after
WIRE_FIELDS = ("id", "parent", "title", "note", "state", "kind", "opened", "born", "updated", "resolved_at", "resolved_by",
               "reopened_by", "made_by")
ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_.-]{5,63}")
KEEP = object()  # "leave this field as it is"


class Refused(ValueError):
    """What a ticket command cannot do, said to whoever asked."""


# ---------------------------------------------------------------- the file
def load(store) -> dict:
    """The registry (never None, every part present). An unreadable file is set aside, not fatal: tickets must never
    stop a message."""
    p = store.path(FILE)
    reg = None
    if p.exists():
        try:
            reg = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            try:
                p.replace(p.with_name(f"{p.name}.corrupt-{int(time.time())}"))
            except OSError:
                pass
    if not isinstance(reg, dict):
        reg = {}
    for k in ("tickets", "msgs", "gone"):
        if not isinstance(reg.get(k), dict):
            reg[k] = {}
    return reg


def change(store, fn):
    """Read, change in place and write the registry under the store's lock: no lost update. What `fn` returns."""
    with store.locked():
        reg = load(store)
        out = fn(reg)
        prune(reg)
        store.save(FILE, reg)
    return out


# ---------------------------------------------------------------- small things
def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def short(tid) -> str:
    return "#" + str(tid)[-6:]


def clean(text, size: int) -> str:
    """One line of text: no control character, no line break, cut at `size`."""
    return " ".join("".join(c if c >= " " and c != "\x7f" else " " for c in str(text or "")).split())[:size]


def clean_note(text) -> str:
    s = "".join(c for c in str(text or "").replace("\r\n", "\n") if c >= " " or c in "\n\t")
    return s.strip("\n")[:NOTE_MAX]


def touch(t: dict, at: float | None = None) -> None:
    """A change made here: `updated` only ever grows, whatever this computer's clock says."""
    t["updated"] = round(max(at or time.time(), float(t.get("updated") or 0) + 0.001), 3)


def ago(sec: float) -> str:
    sec = max(0.0, sec)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if sec >= size:
            return f"{sec / size:.0f} {unit}"
    return "a moment"


def stamp(s) -> float:
    try:
        return float(calendar.timegm(time.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        return 0.0


def born(t: dict) -> tuple:
    """The order of the tickets of one parent: as they were made."""
    return (float(t.get("born") or 0) or stamp(t.get("opened")), t["id"])


# ---------------------------------------------------------------- the tree
def find(reg: dict, key) -> dict:
    """A ticket by its id, by the id of a message in it, or by the end of its id (`#k3j2la`, at least 4 characters)."""
    ts, k = reg["tickets"], str(key or "").strip()
    if k in ts:
        return ts[k]
    if reg["msgs"].get(k) in ts:
        return ts[reg["msgs"][k]]
    s = k.lstrip("#").lower()
    if len(s) >= 4:
        hits = [t for i, t in ts.items() if i.lower().endswith(s)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise Refused(f"{key}: several tickets end that way ({', '.join(sorted(t['id'] for t in hits)[:6])}): give more of the id")
    raise Refused(f"{key}: no such ticket (`mmbox.py tickets --all` lists them)")


def children(reg: dict) -> dict:
    """parent id -> its sub-tickets, oldest first (None: the roots, and the tickets whose parent is gone)."""
    idx: dict = {}
    ts = reg["tickets"]
    for t in ts.values():
        idx.setdefault(t.get("parent") if t.get("parent") in ts else None, []).append(t)
    for v in idx.values():
        v.sort(key=born)
    return idx


def chain(reg: dict, t: dict) -> list[dict]:
    """`t`, its parent, and so on up to its root (a loop in the file is cut)."""
    out, seen = [], set()
    while t and t["id"] not in seen:
        out.append(t)
        seen.add(t["id"])
        t = reg["tickets"].get(t.get("parent") or "")
    return out


def root_of(reg: dict, t: dict) -> dict:
    return chain(reg, t)[-1]


def subtree(reg: dict, t: dict, idx: dict | None = None) -> list[dict]:
    """`t` and everything under it, parents before children."""
    idx = idx if idx is not None else children(reg)
    out, todo, seen = [], [t], set()
    while todo:
        x = todo.pop()
        if x["id"] in seen:
            continue
        seen.add(x["id"])
        out.append(x)
        todo.extend(reversed(idx.get(x["id"], [])))
    return out


def height(reg: dict, t: dict, idx: dict | None = None) -> int:
    """Levels in `t`'s own tree, itself included."""
    idx = idx if idx is not None else children(reg)
    best, todo = 1, [(t, 1)]
    seen = set()
    while todo:
        x, d = todo.pop()
        if x["id"] in seen:
            continue
        seen.add(x["id"])
        best = max(best, d)
        todo.extend((c, d + 1) for c in idx.get(x["id"], []))
    return best


def anchors(reg: dict, t: dict) -> list[str]:
    """The tickets, from `t` up to its root, that are exchanged with another computer: the trees to tell again when
    `t` changes. A private ticket hides itself and what is under it from the anchors above it."""
    out = []
    for x in chain(reg, t):
        if x.get("peer"):
            out.append(x["id"])
        if x.get("private"):
            break
    return out


def direction(reg: dict, t: dict) -> str:
    """`out`: asked of another computer; `in`: owed to another computer; `local`: neither (this computer's own).
    A sub-ticket takes it from the nearest ticket above it that is exchanged."""
    for x in chain(reg, t):
        if x.get("peer"):
            return "out" if x.get("asker") else "in"
    return "local"


# ---------------------------------------------------------------- changes (each returns the tickets it changed)
def _reopen_up(reg: dict, t: dict | None, by: str | None) -> list[dict]:
    out = []
    for x in chain(reg, t) if t else []:  # an open ticket is never under a resolved one
        if x.get("state") == "resolved":
            x.update(state="open", resolved_at=None, resolved_by=None, reopened_by=clean(by, BY_MAX) or None)
            touch(x)
            out.append(x)
    return out


def _room(reg: dict, parent: dict, levels: int = 1, more: int = 1) -> None:
    if len(chain(reg, parent)) + levels > MAX_DEPTH:
        raise Refused(f"{short(parent['id'])} is too deep for that: a tree has {MAX_DEPTH} levels at most")
    if len(subtree(reg, root_of(reg, parent))) + more > MAX_TREE:
        raise Refused(f"the tree of {short(root_of(reg, parent)['id'])} has {MAX_TREE} tickets already")


def open_ticket(reg: dict, tid: str, title, *, kind: str = "task", asker: str | None = None, owner: str | None = None,
                peer: str | None = None, peer_name: str | None = None, project: str | None = None,
                parent: str | None = None, note="", private: bool = False, origin: str = "here",
                opened: str | None = None, enclosure: str | None = None, by: str | None = None) -> list[dict]:
    """A new ticket (first of the list returned, then the tickets above it that it reopened); [] when it exists
    already. An unknown `parent` is ignored: the ticket is a root."""
    ts = reg["tickets"]
    if tid in ts:
        return []
    if not ID_RE.fullmatch(str(tid)):
        raise Refused(f"{tid!r} is no ticket id")
    par = ts.get(parent or "")
    if par:
        _room(reg, par)
    t = {"id": tid, "parent": par["id"] if par else None, "title": clean(title, TITLE_MAX) or "(no title)",
         "note": clean_note(note), "state": "open", "kind": kind if kind in ("task", "request", "local") else "task",
         "asker": asker, "owner": owner, "peer": peer, "peer_name": clean(peer_name, 80) or None,
         "project": project or (par or {}).get("project"), "opened": opened or iso_now(), "updated": 0.0,
         "resolved_at": None, "resolved_by": None, "msgs": [], "origin": origin, "made_by": clean(by, BY_MAX) or None,
         "born": round(max([time.time()] + [float(x.get("born") or 0) + 0.001 for x in ts.values()
                                            if x.get("parent") == (par["id"] if par else None)]), 6)}
    if private:
        t["private"] = True
    if enclosure:
        t["enclosure"] = enclosure
    touch(t)
    ts[tid] = t
    reg["gone"].pop(tid, None)
    return [t] + _reopen_up(reg, par, by)


def add_message(reg: dict, t: dict, msg_id: str) -> None:
    """A message of the ticket (the one that opens it, an answer in it): `find` and `--re` reach the ticket by it."""
    if not msg_id or reg["msgs"].get(msg_id) == t["id"]:
        return
    reg["msgs"][msg_id] = t["id"]
    t.setdefault("msgs", []).append(msg_id)
    for old in t["msgs"][:-MSGS_MAX]:
        if reg["msgs"].get(old) == t["id"] and old != t["id"]:
            reg["msgs"].pop(old, None)
    t["msgs"] = t["msgs"][-MSGS_MAX:]
    t["last"] = iso_now()


def of_message(reg: dict, msg_id) -> dict | None:
    return reg["tickets"].get(reg["msgs"].get(str(msg_id or "")) or "") or reg["tickets"].get(str(msg_id or ""))


def resolve(reg: dict, t: dict, by, with_children: bool = False, note=None) -> list[dict]:
    """Resolved by `by`. Its open sub-tickets must be resolved first, or go with it (`with_children`)."""
    if t["state"] == "resolved":
        return []
    below = [x for x in subtree(reg, t)[1:] if x["state"] == "open"]
    if below and not with_children:
        raise Refused(f"{short(t['id'])} has {len(below)} open sub-ticket(s) ("
                      + ", ".join(short(x["id"]) for x in below[:6]) + ("…" if len(below) > 6 else "")
                      + "): resolve them first, or all of them at once with --with-children")
    out = []
    for x in [*reversed(below), t]:
        x.update(state="resolved", resolved_at=iso_now(), resolved_by=clean(by, BY_MAX) or "?")
        x.pop("reopened_by", None)
        touch(x)
        out.append(x)
    if note and clean_note(note):
        t["note"] = clean_note((t.get("note") + "\n\n" if t.get("note") else "") + clean_note(note))
    return out


def reopen(reg: dict, t: dict, by=None) -> list[dict]:
    """Open again, with every resolved ticket above it."""
    return _reopen_up(reg, t, by)


def edit(reg: dict, t: dict, title=None, note=None, parent=KEEP, by=None) -> list[dict]:
    """A new title, a new note, another parent (None: a root). A ticket shared with another computer moves only
    inside the tree it is shared in."""
    out, changed = [], False
    if title is not None:
        new = clean(title, TITLE_MAX)
        if not new:
            raise Refused("a ticket needs a title")
        changed, t["title"] = changed or new != t["title"], new
    if note is not None:
        new = clean_note(note)
        changed, t["note"] = changed or new != t.get("note"), new
    if parent is not KEEP and (parent["id"] if parent else None) != t.get("parent"):
        if parent:
            if parent["id"] in {x["id"] for x in subtree(reg, t)}:
                raise Refused("a ticket cannot go under itself or one of its sub-tickets")
            _room(reg, parent, height(reg, t), len(subtree(reg, t)))
        before = anchors(reg, reg["tickets"][t["parent"]]) if t.get("parent") in reg["tickets"] else []
        after = anchors(reg, parent) if parent else []
        lost = [a for a in before if a not in after]
        if lost and not t.get("private"):
            raise Refused(f"{short(t['id'])} is shared with another computer under {short(lost[0])}: it moves only "
                          f"inside that tree (or remove it there and add it elsewhere)")
        t["parent"], changed = (parent["id"] if parent else None), True
        if parent and t["state"] == "open":
            out += _reopen_up(reg, parent, by)
    if changed:
        touch(t)
        out.insert(0, t)
    return out


def take(reg: dict, t: dict, profile: str) -> list[dict]:
    """`profile` handles it from now on (its session closed, or another one does the work)."""
    if t.get("owner") == profile:
        return []
    t["owner"] = profile
    return [t]  # who handles it here is this computer's own matter: not told, `updated` unchanged


def remove(reg: dict, t: dict, force: bool = False) -> tuple[list[str], list[str]]:
    """`t` and its sub-tickets forgotten. Returns (the ids removed, the anchors above `t` to tell). An open ticket
    needs `force`: removing is not resolving."""
    sub = subtree(reg, t)
    still = [x for x in sub if x["state"] == "open"]
    if still and not force:
        raise Refused(f"{short(t['id'])} is open" + (f", with {len(still) - 1} open sub-ticket(s)" if len(still) > 1 else "")
                      + ": resolve it first, or remove it anyway with --force")
    gone = {x["id"] for x in sub}
    tell = [a for a in anchors(reg, t) if a != t["id"]]
    at = round(time.time(), 3)
    for x in sub:
        reg["tickets"].pop(x["id"], None)
        reg["gone"][x["id"]] = {"at": max(at, float(x.get("updated") or 0) + 0.001), "for": tell}
    for m in [m for m, i in reg["msgs"].items() if i in gone]:
        reg["msgs"].pop(m, None)
    return sorted(gone), tell


def prune(reg: dict, now: float | None = None) -> int:
    """Forget the trees wholly resolved for KEEP_S, the old tombstones and the message ids that lead nowhere. An open
    ticket is never forgotten."""
    now, n = now or time.time(), 0
    idx = children(reg)
    for r in list(idx.get(None, [])):
        sub = subtree(reg, r, idx)
        if all(x["state"] == "resolved" for x in sub) and now - max(float(x.get("updated") or 0) for x in sub) > KEEP_S:
            for x in sub:
                reg["tickets"].pop(x["id"], None)
                n += 1
    for i in [i for i, g in reg["gone"].items() if now - float((g or {}).get("at") or 0) > KEEP_S]:
        reg["gone"].pop(i, None)
    if n:
        for m in [m for m, i in reg["msgs"].items() if i not in reg["tickets"]]:
            reg["msgs"].pop(m, None)
    return n


# ---------------------------------------------------------------- told to the other computer
def tree_wire(reg: dict, anchor: dict) -> dict:
    """What the peer of `anchor` is told: the whole tree under it (private parts left out), and what was removed
    from it. The anchor's own parent is this computer's matter: never told."""
    idx, out = children(reg), []

    def walk(x, top):
        if x.get("private") and not top:
            return
        out.append({**{k: x.get(k) for k in WIRE_FIELDS}, **({"parent": None} if top else {})})
        for c in idx.get(x["id"], []):
            walk(c, False)
    walk(anchor, True)
    gone = {i: g["at"] for i, g in reg["gone"].items() if anchor["id"] in ((g or {}).get("for") or [])}
    return {"anchor": anchor["id"], "tree": out[:MAX_TREE], "gone": gone}


def _num(v, cap: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return min(f, cap) if math.isfinite(f) and f > 0 else 0.0


def apply_wire(reg: dict, wire, by: str) -> tuple[dict | None, list[dict], bool]:
    """Merge what the peer of an anchor told (`tree_wire` there) into the tree of that anchor here: ticket by ticket,
    the newest `updated` wins. Only that tree is touched: a ticket of another tree named in the wire is left alone.
    Returns (the anchor, or None when this computer has no such ticket; what changed, as {"what", "id", "title"};
    whether this computer corrected something the peer must be told back). The caller checks first that the sender
    is the anchor's peer."""
    ts = reg["tickets"]
    wire = wire if isinstance(wire, dict) else {}
    a = ts.get(str(wire.get("anchor") or ""))
    if not a:
        return None, [], False
    cap = time.time() + 300  # a clock ahead does not win for ever
    inside = {x["id"] for x in subtree(reg, a)}
    changes: list[dict] = []
    say = lambda what, x, **more: changes.append({"what": what, "id": x["id"], "title": x.get("title"), **more})
    gone = wire.get("gone") if isinstance(wire.get("gone"), dict) else {}
    for gid, at in list(gone.items())[:MAX_TREE]:
        x = ts.get(str(gid))
        if not x or x["id"] == a["id"] or x["id"] not in inside or float(x.get("updated") or 0) > _num(at, cap):
            continue
        say("removed", x)
        tell = [i for i in anchors(reg, x) if i != a["id"] and i != x["id"]]
        for y in subtree(reg, x):
            ts.pop(y["id"], None)
            inside.discard(y["id"])
            reg["gone"][y["id"]] = {"at": _num(at, cap), "for": tell}
    entries = [e for e in (wire.get("tree") if isinstance(wire.get("tree"), list) else [])
               if isinstance(e, dict) and isinstance(e.get("id"), str) and ID_RE.fullmatch(e["id"])][:MAX_TREE]

    def merge(x: dict, e: dict, top: bool) -> None:
        up = _num(e.get("updated"), cap)
        if up <= float(x.get("updated") or 0):
            return
        title = clean(e.get("title"), TITLE_MAX)
        if title and title != x.get("title"):
            x["title"] = title
            say("renamed", x)
        if isinstance(e.get("note"), str) and clean_note(e["note"]) != (x.get("note") or ""):
            x["note"] = clean_note(e["note"])
            say("noted", x)
        if e.get("state") in STATES and e["state"] != x.get("state"):
            x["state"] = e["state"]
            x["resolved_at"] = (str(e.get("resolved_at") or "")[:20] or iso_now()) if e["state"] == "resolved" else None
            x["resolved_by"] = (clean(e.get("resolved_by"), BY_MAX) or clean(by, BY_MAX)) if e["state"] == "resolved" else None
            x["reopened_by"] = None if e["state"] == "resolved" else clean(e.get("reopened_by"), BY_MAX) or clean(by, BY_MAX)
            say("resolved" if e["state"] == "resolved" else "reopened", x, by=x["resolved_by"] or x["reopened_by"])
        par = e.get("parent")
        if not top and par != x.get("parent") and par in inside and par not in {y["id"] for y in subtree(reg, x)} \
                and len(chain(reg, ts[par])) + height(reg, x) <= MAX_DEPTH:
            x["parent"] = par
            say("moved", x)
        x["updated"] = up

    pending = entries
    while pending:
        rest = []
        for e in pending:
            eid = e["id"]
            if eid == a["id"]:
                merge(a, e, True)
            elif eid in ts:
                if eid in inside:
                    merge(ts[eid], e, False)
            elif float((reg["gone"].get(eid) or {}).get("at") or 0) >= _num(e.get("updated"), cap):
                continue  # removed here since
            elif e.get("parent") not in inside:
                rest.append(e)  # its parent comes later in the list, or is not of this tree
            elif len(chain(reg, ts[e["parent"]])) < MAX_DEPTH and len(inside) < MAX_TREE:
                state = e.get("state") if e.get("state") in STATES else "open"
                ts[eid] = {"id": eid, "parent": e["parent"], "title": clean(e.get("title"), TITLE_MAX) or "(no title)",
                           "note": clean_note(e.get("note")), "state": state,
                           "kind": e.get("kind") if e.get("kind") in ("task", "request", "local") else "task",
                           "asker": None, "owner": None, "peer": None, "peer_name": None, "project": a.get("project"),
                           "opened": str(e.get("opened") or iso_now())[:20], "updated": _num(e.get("updated"), cap),
                           "born": _num(e.get("born"), cap) or stamp(e.get("opened")) or time.time(),
                           "resolved_at": (str(e.get("resolved_at") or "")[:20] or iso_now()) if state == "resolved" else None,
                           "resolved_by": (clean(e.get("resolved_by"), BY_MAX) or clean(by, BY_MAX)) if state == "resolved" else None,
                           "msgs": [], "origin": "peer", "made_by": clean(e.get("made_by"), BY_MAX) or clean(by, BY_MAX)}
                reg["gone"].pop(eid, None)
                inside.add(eid)
                say("added", ts[eid], under=e["parent"])
        if len(rest) == len(pending):
            break
        pending = rest
    back = False
    for x in [ts[i] for i in inside if i in ts]:  # what the merge left open under a resolved ticket: that one reopens
        if x.get("state") == "open" and x.get("parent") in ts:
            for y in _reopen_up(reg, ts[x["parent"]], by):
                back = True
                if not any(c["id"] == y["id"] and c["what"] == "reopened" for c in changes):
                    say("reopened", y, by="its open sub-ticket")
    return a, changes, back


# ---------------------------------------------------------------- lists
def view(reg: dict) -> list[dict]:
    """Every ticket, each tree in one piece (parents before children; open roots first, then the newest), with what a
    list shows: short id, depth, root, direction, and how many of its sub-tickets are resolved."""
    idx, out = children(reg), []
    roots = sorted(idx.get(None, []), key=born, reverse=True)
    roots.sort(key=lambda t: t.get("state") != "open")

    def walk(t, depth, root, way, shared, hidden):
        if t.get("peer"):  # exchanged with that box: its tree is shared with it
            way, shared, hidden = ("out" if t.get("asker") else "in"), t.get("peer_name") or t.get("peer"), False
        elif t.get("private"):
            hidden = True
        sub = subtree(reg, t, idx)[1:]
        out.append({**t, "short": short(t["id"]), "depth": depth, "root": root, "dir": way,
                    "shared_with": None if hidden else shared, "kids": len(idx.get(t["id"], [])),
                    "sub": len(sub), "sub_open": sum(1 for x in sub if x.get("state") == "open")})
        for c in idx.get(t["id"], []):
            walk(c, depth + 1, root, way, shared, hidden)
    for r in roots:
        walk(r, 0, r["id"], "local", None, False)
    return out


def mine(rows: list[dict], profile: str | None) -> list[dict]:
    """The open tickets of a session (it handles them, or asked for them), topmost only: a sub-ticket of a ticket
    already listed is not counted twice."""
    own = lambda t: profile and profile in (t.get("owner"), t.get("asker"))
    by_id = {t["id"]: t for t in rows}
    return [t for t in rows if t.get("state") == "open" and own(t) and not own(by_id.get(t.get("parent") or "") or {})]


def who(t: dict) -> str:
    """One ticket's parties, as a list says them."""
    if t.get("peer"):
        return (f"asked of {t.get('peer_name') or t['peer']}" + (f" by {t['asker']}" if t.get("asker") else "")
                if t.get("asker") else
                f"owed to {t.get('peer_name') or t['peer']}"
                + (f" · enclosure of {t['enclosure']}" if t.get("enclosure") else f" · handled by {t['owner']}" if t.get("owner") else " · nobody handles it"))
    if t.get("origin") == "peer":
        return "written by the other computer"
    if t.get("asker") and t.get("owner") and t["asker"] != t["owner"]:
        return f"asked by {t['asker']} of {t['owner']}"
    return f"of {t.get('owner') or t.get('asker') or 'nobody'}"


def render(rows: list[dict], now: float | None = None) -> list[str]:
    """The trees as text, one line per ticket."""
    now, out = now or time.time(), []
    for t in rows:
        done = t.get("state") == "resolved"
        line = f"{'  ' * t['depth']}[{'x' if done else ' '}] {t['short']}  {t.get('title')}"
        bits = [who(t)] if t["depth"] == 0 or t.get("peer") else \
            [f"handled by {t['owner']}"] if t.get("owner") and t.get("origin") != "peer" else []
        if t["depth"] == 0 and t.get("project"):
            bits.append(f"project {t['project']}")
        if t.get("kind") in ("task", "request") and (t["depth"] == 0 or t.get("peer")):
            bits.append(t["kind"])
        if t.get("private"):
            bits.append("private")
        if done:
            bits.append(f"resolved {ago(now - stamp(t.get('resolved_at')))} ago by {t.get('resolved_by') or '?'}")
        else:
            bits.append(f"open for {ago(now - stamp(t.get('opened')))}")
            if t.get("sub"):
                bits.append(f"{t['sub'] - t['sub_open']}/{t['sub']} sub-tickets resolved"
                            + (": all done, resolve it" if not t["sub_open"] else ""))
        out.append(line + " — " + " · ".join(bits))
    return out
