"""Enclosures: where the requests of a confined person run (client/PROTOCOL.md, "People", confined).

A person (another user's computers: `mmbox.py person …`) may be confined. What it asks of this computer is then never
handed to a session: the daemon takes it and has an agent answer it inside an enclosure, a bubblewrap sandbox (Linux)
whose files are the project's folder, a home of its own, and what the user chose to give it when the enclosure was
made: SSH keys or the SSH agent, environment variables printed by a command (a secrets manager), the agent's memory
of the project, the user's instructions and skills, other paths. Nothing else of the computer exists in there: not the
home folder, not the other projects, not the mailbox's keys, not the other processes. It keeps the network.

This file plans an enclosure (`plan`), starts a command in it (`popen`), and is its own launcher inside (`--exec`):
there it cuts the command off the computer's abstract sockets (the X server's, an old D-Bus: they live in the network
namespace, which is shared) with Landlock, when the kernel has it (6.12).

Standard library only; mmbox.py loads it when needed (`confine_module`).
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/etc", "/opt")  # read-only in every enclosure
INSIDE = "/run/mmbox-enclosure.py"  # this file, as the enclosure sees it
LOGIN_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")  # a login given by the environment
ENV_CMD_TIMEOUT_S = 30.0
TOKEN_MIN_S = 120.0  # this computer's login of the agent: not passed when it ends sooner than this


# ---------------------------------------------------------------- where things are
_AVAILABLE: list = []  # one probe per process: (ok, why)


def available() -> tuple[bool, str]:
    """Whether this computer can make an enclosure, and why not: bubblewrap installed, and able to start one (a
    kernel or a system policy may refuse user namespaces to ordinary users)."""
    if _AVAILABLE:
        return _AVAILABLE[0]
    if not sys.platform.startswith("linux"):
        r = (False, "enclosures need Linux (bubblewrap): this computer cannot confine anybody's requests")
    elif not shutil.which("bwrap"):
        r = (False, "bubblewrap is not installed (Debian, Ubuntu: `sudo apt install bubblewrap`)")
    else:
        try:
            p = subprocess.run(["bwrap", "--unshare-user", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc",
                                "--dev", "/dev", "/bin/true"], capture_output=True, text=True, timeout=20)
            r = (True, "") if p.returncode == 0 else \
                (False, "bubblewrap cannot start an enclosure on this computer: "
                        + ((p.stderr or "").strip().splitlines() or ["no reason given"])[-1][:300]
                        + " (unprivileged user namespaces are refused: a kernel setting or a system policy)")
        except (OSError, subprocess.SubprocessError) as e:
            r = (False, f"bubblewrap cannot start an enclosure on this computer: {e}")
    _AVAILABLE.append(r)
    return r


def root() -> Path:
    """The folder of the enclosures' own files (each one's home)."""
    if os.environ.get("MMBOX_HOME"):  # a bench, or a second computer on this one
        return Path(os.environ["MMBOX_HOME"]) / ".confined"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "mmbox" / "confined"


def home_of(pid: str, create: bool = True) -> Path:
    """The home folder of a person's enclosure: its agent's own files (its conversations, its login if it has one of
    its own), kept between two requests. Nothing of the user's home is in it."""
    h = root() / pid / "home"
    if create:
        h.mkdir(parents=True, exist_ok=True)
        os.chmod(h.parent, 0o700)
    return h


def under(path: str, base: str) -> bool:
    p, b = os.path.abspath(path), os.path.abspath(base)
    return p == b or p.startswith(b.rstrip("/") + "/")


def system_path(path: str) -> bool:
    return any(under(path, s) for s in SYSTEM)


def refused_path(path: str, guards: list[str]) -> str | None:
    """Why a path is never given to an enclosure, or None. The path as written and what it leads to (a link) are both
    checked: a link to the home folder is the home folder."""
    home = str(Path.home())
    both = lambda x: {os.path.abspath(x), os.path.realpath(x)}
    gs = {g for x in guards if x for g in both(x)}
    login = both(os.path.join(home, ".claude", ".credentials.json"))
    for p in both(path):
        if p == "/" or any(under(h, p) for h in both(home)):
            return "the home folder (or what holds it) is what an enclosure exists to keep out"
        if any(under(p, g) or under(g, p) for g in gs):
            return "the mailbox's own files (its keys, every box's messages) never enter an enclosure"
        if any(under(c, p) for c in login):
            return ("it holds your own agent's login (what renews it, and other services' logins): an enclosure gets "
                    "the short-lived part only, or a login of its own")
        if p in ("/tmp", "/run", "/proc", "/sys", "/dev", f"/run/user/{os.getuid()}"):
            return "shared by every process of this computer"
    return None


def empty_dir() -> str:
    """An empty folder nobody writes to: bound read-only where an enclosure must not create anything."""
    d = root() / ".empty"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o555)
    return str(d)


# ---------------------------------------------------------------- Landlock: the computer's abstract sockets
def landlock_abi() -> int:
    """The kernel's Landlock version (6: it can scope abstract sockets), 0 without Landlock."""
    try:
        v = ctypes.CDLL(None, use_errno=True).syscall(444, None, 0, 1)  # landlock_create_ruleset(NULL, 0, VERSION)
        return v if v > 0 else 0
    except (OSError, AttributeError):
        return 0


def scope_self() -> bool:
    """Cut this process, and what it starts, off the abstract unix sockets and the processes outside it. Landlock 6."""
    if landlock_abi() < 6:
        return False

    class Attr(ctypes.Structure):
        _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64)]
    libc = ctypes.CDLL(None, use_errno=True)
    attr = Attr(0, 0, 1 | 2)  # LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET | LANDLOCK_SCOPE_SIGNAL
    fd = libc.syscall(444, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if fd < 0:
        return False
    libc.prctl(38, 1, 0, 0, 0)  # PR_SET_NO_NEW_PRIVS (bubblewrap set it already)
    ok = libc.syscall(446, fd, 0) == 0  # landlock_restrict_self
    os.close(fd)
    return ok


# ---------------------------------------------------------------- what the agent needs (Claude Code)
def claude_slug(path: str) -> str:
    """The name Claude Code gives a folder under ~/.claude/projects."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def claude_token() -> tuple[str | None, float, str]:
    """This computer's current login of Claude Code: (access token, seconds it still holds, why none). The refresh
    token never leaves its file: an enclosure that renewed it would log the user's own sessions out."""
    p = Path.home() / ".claude" / ".credentials.json"
    try:
        o = (json.loads(p.read_text(encoding="utf-8")) or {}).get("claudeAiOauth") or {}
    except (OSError, ValueError):
        return None, 0.0, "Claude Code is not logged in on this computer (no login file)"
    tok, left = o.get("accessToken"), float(o.get("expiresAt") or 0) / 1000 - time.time()
    if not tok:
        return None, 0.0, "Claude Code is not logged in on this computer"
    return tok, left, ""


def link_targets(folder: Path, cap: int = 4000) -> list[str]:
    """What the links of a folder point to outside it (a skills folder is made of links): to mount with it."""
    out, seen, n = [], set(), 0
    base = os.path.realpath(folder)
    todo = [str(folder)]
    while todo and n < cap:
        d = todo.pop()
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            n += 1
            p = os.path.join(d, name)
            if os.path.islink(p):
                t = os.path.realpath(p)
                if not os.path.exists(t) or under(t, base) or system_path(t) or t in seen:
                    continue
                seen.add(t)
                out.append(t)
                if os.path.isdir(t):
                    todo.append(t)  # a skill's own links (its scripts)
            elif os.path.isdir(p) and name not in (".git", "node_modules", "__pycache__", ".trash"):
                todo.append(p)
    # the innermost ones are covered by a folder already listed
    return [t for t in out if not any(t != o and under(t, o) for o in out)]


def command_files(cmd: list[str]) -> list[str]:
    """The files of a command that live outside the system folders (an agent's CLI installed in the home folder, the
    interpreter of its script): mounted read-only so that it runs."""
    out = []
    for i, a in enumerate(cmd):
        if not os.path.isabs(a) or not os.path.exists(a):
            if i == 0 and (w := shutil.which(a)):
                a = w
            else:
                continue
        real = os.path.realpath(a)
        for p in {a, real}:
            if not system_path(p) and p not in out:
                out.append(p)
        if i == 0 and os.path.isfile(real):
            try:
                with open(real, "rb") as f:
                    first = f.readline(200).decode("utf-8", "replace")
            except OSError:
                first = ""
            if first.startswith("#!"):
                parts = shlex.split(first[2:].strip())
                interp = parts[1] if len(parts) > 1 and os.path.basename(parts[0]) == "env" else (parts[0] if parts else "")
                w = shutil.which(interp) if interp and not os.path.isabs(interp) else interp
                if w and os.path.exists(w) and not system_path(os.path.realpath(w)):
                    r = os.path.realpath(w)
                    out.append(os.path.dirname(os.path.dirname(r)) if os.path.basename(os.path.dirname(r)) == "bin" else r)
            if os.path.isfile(os.path.join(os.path.dirname(real), "package.json")) and not system_path(real):
                out.append(os.path.dirname(real))  # a script that ships with its package
    return out


def git_common(folder: str) -> str | None:
    """The repository a worktree belongs to (its .git is a file): the project is not whole without it."""
    g = os.path.join(folder, ".git")
    try:
        if not os.path.isfile(g):
            return None
        line = Path(g).read_text(encoding="utf-8").strip()
        if not line.startswith("gitdir:"):
            return None
        gd = os.path.normpath(os.path.join(folder, line[7:].strip()))
        cd = os.path.join(gd, "commondir")
        return os.path.normpath(os.path.join(gd, Path(cd).read_text(encoding="utf-8").strip())) if os.path.isfile(cd) else gd
    except OSError:
        return None


def env_from_command(cmd: str) -> tuple[dict, str]:
    """The variables a command prints, one NAME=value a line (a secrets manager's export, `cat` of a file only its
    user reads): run outside the enclosure, as the user, each time one starts. ({name: value}, why it failed)"""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=ENV_CMD_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return {}, f"the command for its variables did not run: {type(e).__name__}"
    if p.returncode != 0:
        return {}, f"the command for its variables ended with code {p.returncode}"  # never its output: it may hold a secret
    out = {}
    for ln in p.stdout.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        name, eq, val = ln.removeprefix("export ").partition("=")
        name, val = name.strip(), val.strip()
        if not eq or not ENV_NAME.fullmatch(name):
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        out[name] = val
    return out, "" if out else "the command for its variables printed no NAME=value line"


def ssh_agent_socket() -> str | None:
    cands = [os.environ.get("SSH_AUTH_SOCK") or ""] + [f"/run/user/{os.getuid()}/{n}" for n in (
        "ssh-agent.socket", "keyring/ssh", "gcr/ssh", "gnupg/S.gpg-agent.ssh", "openssh_agent")]
    return next((c for c in cands if c and os.path.exists(c)), None)


# ---------------------------------------------------------------- the plan
def plan(pid: str, conf: dict, folder: str | None, cmd: list[str], guards: list[str] | None = None,
         interactive: bool = False, secrets: bool = True) -> dict:
    """The enclosure of person `pid` for one command: {ok, argv, env, mounts, env_names, problems, notes, home, cwd}.
    `conf`: the person's `confine` record; `folder`: the project's folder (None: the computer itself, no project: the
    command then runs in the enclosure's own home); `guards`: folders that never enter (the mailbox's). `secrets`
    False: only what it would see (the command for its variables is not run, no login is read). `env` holds secrets:
    never printed, never logged."""
    ok, why = available()
    problems, notes = ([] if ok else [why]), []
    guards = [os.path.abspath(g) for g in (guards or [])] + [str(root())]
    home, priv, uid = str(Path.home()), home_of(pid), os.getuid()
    mounts: dict[str, tuple[str, str, str]] = {}  # where it is inside -> (mode, what it is outside, why)

    def add(path: str, mode: str, what: str, must: bool = True, at: str | None = None) -> bool:
        src = os.path.abspath(os.path.expanduser(path))
        dst = os.path.abspath(os.path.expanduser(at)) if at else src
        if (bad := refused_path(src, guards)):
            problems.append(f"{src}: {bad}")
            return False
        if not os.path.exists(src):
            if must:
                problems.append(f"{src}: no such file or folder ({what})")
            return False
        if mode == "ro" and system_path(dst):
            return True  # there already, read-only
        if dst not in mounts or mode == "rw":
            mounts[dst] = (mode, src, what)
        return True

    if folder:
        if not os.path.isdir(folder):
            problems.append(f"{folder}: the project's folder does not exist")
        elif add(folder, "rw", "the project's folder"):
            g = git_common(folder)
            if g and not under(g, folder):
                add(g, "rw", "the repository this worktree belongs to", must=False)
            # What runs by itself outside the enclosure once written stays read-only: git's hooks and settings (run
            # at the user's next git command, an editor's included), the project's settings for agents (loaded by the
            # user's next session). Each is a mount of its own, so that none can be moved aside and made again. The
            # rest of the project is the work itself: what is written there runs when its user runs it. The user's
            # own `rw` paths, added below, win over these.
            dotgit, repo = os.path.join(folder, ".git"), g or os.path.join(folder, ".git")
            kept = [(os.path.join(folder, ".claude"), "the project's settings for agents: your own sessions load them")]
            if os.path.isfile(dotgit):
                mounts[dotgit] = ("ro", dotgit, "this worktree's link to its repository")
            if os.path.isdir(repo):
                if under(repo, folder):
                    mounts[repo] = ("rw", repo, "the project's repository (its hooks and settings apart)")
                kept += [(os.path.join(repo, n), "the repository's hooks and settings: git runs them outside the enclosure")
                         for n in ("hooks", "config")]
            for path, what in kept:
                if os.path.lexists(path):
                    mounts[path] = ("ro", path, what)
                elif not path.endswith("config"):
                    mounts[path] = ("ro", empty_dir(), what + " (none yet: none can be made in here)")
    for f in command_files(cmd):
        add(f, "ro", "the agent's own program", must=False)
    claude = Path(home) / ".claude"
    if conf.get("instructions") and (claude / "CLAUDE.md").is_file():
        add(str(claude / "CLAUDE.md"), "ro", "your instructions to your agents")
    if conf.get("skills") and (claude / "skills").is_dir():
        add(str(claude / "skills"), "ro", "your agents' skills")
        for t in link_targets(claude / "skills"):
            if not refused_path(t, guards):
                add(t, "ro", "a skill's files", must=False)
    memory = None
    if folder and conf.get("memory") in ("ro", "rw"):
        inside = claude / "projects" / claude_slug(os.path.abspath(folder)) / "memory"
        src = next((m for m in (claude / "projects" / claude_slug(os.path.realpath(folder)) / "memory", inside) if m.is_dir()), None)
        if src:
            add(str(src), conf["memory"], "your agents' memory of this project", at=str(inside))
            memory = str(inside)
    if conf.get("git"):
        for g in (".gitconfig", ".config/git"):
            add(os.path.join(home, g), "ro", "your git identity and settings", must=False)
    ssh = bool(conf.get("ssh_keys") or conf.get("ssh_agent"))
    for k in conf.get("ssh_keys") or []:
        k = os.path.abspath(os.path.expanduser(k))
        if add(k, "ro", "an SSH key"):
            for extra in (k + ".pub", k + "-cert.pub"):
                add(extra, "ro", "its public half, its certificate", must=False)
    if ssh:
        add(os.path.join(home, ".ssh", "known_hosts"), "ro", "the servers your SSH already knows", must=False)
        if conf.get("ssh_config"):
            add(os.path.join(home, ".ssh", "config"), "ro", "your SSH settings (hosts, users, jumps)", must=False)
            add(os.path.join(home, ".ssh", "config.d"), "ro", "your SSH settings", must=False)
    for p in conf.get("ro") or []:
        add(p, "ro", "chosen by you, read-only")
    for p in conf.get("rw") or []:
        add(p, "rw", "chosen by you, read and write")

    env = {"PATH": f"{home}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": home,
           "USER": os.environ.get("USER") or "user", "LOGNAME": os.environ.get("USER") or "user", "SHELL": "/bin/bash",
           "LANG": os.environ.get("LANG") or "C.UTF-8", "XDG_RUNTIME_DIR": f"/run/user/{uid}",
           "TERM": os.environ.get("TERM") or "xterm-256color" if interactive else "dumb",
           "MMBOX_CONFINED": pid, "DISABLE_AUTOUPDATER": "1"}
    for k in ("LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    names = []
    for n in conf.get("env") or []:
        if n in os.environ:
            env[n] = os.environ[n]
            names.append(n)
        else:
            notes.append(f"variable {n}: not set where this runs, not passed")
    if conf.get("env_cmd"):
        if secrets:
            got, bad = env_from_command(conf["env_cmd"])
            if bad:
                problems.append(bad)
            env.update(got)
            names += [n for n in got if n not in names]
        else:
            notes.append("its variables come from your command, run when an enclosure starts (`--check` runs it)")
    if conf.get("ssh_agent"):
        if (sock := ssh_agent_socket()):
            mounts[sock] = ("rw", sock, "your SSH agent (it signs with every key it holds, and gives none away)")
            env["SSH_AUTH_SOCK"] = sock
        else:
            problems.append("no SSH agent found where this runs (SSH_AUTH_SOCK): start one, or give it key files")
    own = (priv / ".claude" / ".credentials.json").is_file()
    if any(n in env for n in LOGIN_ENV):
        notes.append("the agent logs in with what its variables give it")
    elif own:
        notes.append("the agent uses the login made inside this enclosure")
    elif conf.get("login") == "own":
        problems.append(f"no login in this enclosure yet: `mmbox.py person confine {pid} --shell`, then `claude` and "
                        f"/login in there; or give it a key through its variables")
    elif secrets:
        tok, left, bad = claude_token()
        if not tok:
            problems.append(bad + ": log in, or give the enclosure a login of its own")
        elif left < TOKEN_MIN_S:
            problems.append("this computer's login of Claude Code is due for renewal and no session renewed it yet: open "
                            "any Claude Code session once, or give the enclosure a login of its own (`--login own`)")
        else:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
            notes.append(f"the agent uses this computer's login of Claude Code as it is now (valid {left / 60:.0f} min more; "
                         f"never the part that renews it)")
    else:
        notes.append("the agent uses this computer's login of Claude Code, read when an enclosure starts")

    if interactive:
        try:
            if Path("/proc/sys/dev/tty/legacy_tiocsti").read_text().strip() == "1":
                notes.append("this kernel lets a program type into the terminal it runs in (dev.tty.legacy_tiocsti=1): "
                             "what you start in this shell could type in your terminal once you leave it")
        except OSError:
            pass
    argv = ["bwrap", "--die-with-parent", "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
            "--unshare-cgroup-try"] + ([] if interactive else ["--new-session"])
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/var", "--dir", "/var/tmp", "--tmpfs", "/run",
             "--perms", "0700", "--dir", f"/run/user/{uid}", "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
    for d in SYSTEM[1:]:
        if d in ("/etc",):
            continue
        if os.path.islink(d):
            argv += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            argv += ["--ro-bind", d, d]
    rc = os.path.realpath("/etc/resolv.conf")
    if os.path.exists(rc) and not system_path(rc):
        argv += ["--ro-bind", rc, rc]  # where the system keeps its resolver's file (a link from /etc)
    argv += ["--bind", str(priv), home]
    if ssh:
        argv += ["--perms", "0700", "--tmpfs", os.path.join(home, ".ssh")]  # made anew each time: only what is listed
    for dst in sorted(mounts, key=lambda d: (d.count("/"), d)):
        mode, src, _ = mounts[dst]
        argv += ["--bind" if mode == "rw" else "--ro-bind", src, dst]
    cwd = folder if folder and os.path.isdir(folder) else home
    argv += ["--chdir", cwd]
    py = os.path.realpath(shutil.which("python3") or sys.executable)
    scoped = landlock_abi() >= 6 and system_path(py)
    if scoped:
        argv += ["--ro-bind", os.path.abspath(__file__), INSIDE, "--", py, "-I", INSIDE, "--exec", "--", *cmd]
    else:
        argv += ["--", *cmd]
        notes.append("this kernel cannot close the computer's abstract sockets to it (Landlock 6, Linux 6.12): a program "
                     "inside could reach the X server when it lets this user's programs in")
    return {"ok": not problems, "argv": argv, "env": env, "env_names": sorted(names), "problems": problems, "notes": notes,
            "home": str(priv), "cwd": cwd, "memory": memory, "scoped": scoped,
            "mounts": [{"path": d, "mode": mounts[d][0], "from": mounts[d][1], "why": mounts[d][2]}
                       for d in sorted(mounts)]}


def describe(pl: dict) -> list[str]:
    """What an enclosure sees, in lines for its user: never a value of its variables."""
    out = [f"its own home: {pl['home']} (kept between requests; nothing of yours is in it)",
           "the system's programs and settings, read-only (/usr, /etc); its own /tmp; the network of this computer"]
    for m in pl["mounts"]:
        there = "" if m["from"] == m["path"] else f" (there: {m['path']})"
        out.append(f"{'read and write' if m['mode'] == 'rw' else 'read-only'}: {m['from']}{there} · {m['why']}")
    if pl["env_names"]:
        out.append("variables: " + ", ".join(pl["env_names"]))
    out += [f"note: {n}" for n in pl["notes"]]
    out += [f"PROBLEM: {p}" for p in pl["problems"]]
    return out


def popen(pl: dict, **kw) -> subprocess.Popen:
    """The planned command, started in its enclosure. Its environment is the plan's, nothing of the caller's."""
    return subprocess.Popen(pl["argv"], env=pl["env"], cwd="/", **kw)


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[0] == "--exec" and argv[1] == "--":
        scope_self()  # inside the enclosure, before the command exists
        os.execvp(argv[2], argv[2:])
    print("mmbox_confine.py is run by mmbox.py (`mmbox.py person confine <id>`)", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
