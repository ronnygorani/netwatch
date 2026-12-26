"""A simulated Arista switch: enough of eAPI for NetWatch to manage it for real.

NetWatch has no demo mode. It polls, previews, commits and confirms against this
exactly as it does against EOS. Reply formats were captured from cEOS 4.35.

    python switch.py serve <config-file>
    python switch.py edit "interface Ethernet2" "shutdown"    # as if typed at the console
"""

import base64
import copy
import json
import math
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USERNAME = os.getenv("SWITCH_USERNAME", "demo")
PASSWORD = os.getenv("SWITCH_PASSWORD", "demo")
MEMORY_KB = 8_130_196

SECTIONS = {
    r"vlan \d+": [r"name \S+"],
    r"interface (Ethernet|Management|Loopback|Vlan)\d+": [
        r"description .+",
        r"shutdown",
        r"ip address \S+/\d+",
        r"mtu \d+",
        r"speed \S+",
        r"no switchport",
        r"switchport mode (access|trunk)",
        r"switchport access vlan \d+",
        r"switchport trunk allowed vlan \S+",
        r"spanning-tree portfast",
    ],
    r"management api http-commands": [r"shutdown", r"protocol https?"],
    r"management ssh": [r"shutdown", r"idle-timeout \d+"],
    r"ip access-list (standard )?[\w-]+": [r"(\d+ )?(permit|deny) .+"],
    r"router bgp \d+": [r"router-id \S+", r"neighbor \S+ .+", r"network \S+"],
}
GLOBALS = [
    r"username \S+ .+",
    r"hostname \S+",
    r"logging host \S+",
    r"ntp server \S+",
    r"snmp-server (community|location|contact) .+",
    r"spanning-tree mode \S+",
    r"ip routing",
    r"ip route \S+ \S+",
    r"ip name-server .+",
]
# The order EOS prints things in.
ORDER = [
    "username", "management api", "logging", "hostname", "ip name-server", "ntp",
    "snmp-server", "spanning-tree", "vlan", "interface", "ip access-list", "ip route",
    "ip routing", "router", "management ssh",
]  # fmt: skip
# Setting one of these replaces its old value; anything else adds a line.
SINGLE_VALUED = (
    "hostname", "description", "shutdown", "ip address", "mtu", "speed", "name", "router-id",
    "switchport mode", "switchport access vlan", "switchport trunk allowed vlan",
    "spanning-tree mode", "snmp-server location", "snmp-server contact", "idle-timeout",
)  # fmt: skip


class CliError(Exception):
    pass


def matches(line: str, patterns) -> bool:
    return any(re.fullmatch(p, line) for p in patterns)


def section_commands(header: str | None) -> list[str] | None:
    if header is None:
        return None
    return next((c for p, c in SECTIONS.items() if re.fullmatch(p, header)), None)


def key(line: str) -> str:
    """Two lines with the same key cannot both be configured."""
    bare = line.removeprefix("no ")
    return next((s for s in SINGLE_VALUED if bare == s or bare.startswith(s + " ")), bare)


def replaces(line: str, old: str) -> bool:
    # "no snmp-server community public" removes "snmp-server community public ro".
    if line.startswith("no ") and old.startswith(line.removeprefix("no ") + " "):
        return True
    return key(old) == key(line)


def sort_key(header: str):
    bare = header.removeprefix("no ")
    rank = next((i for i, p in enumerate(ORDER) if bare.startswith(p)), len(ORDER))
    return rank, [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", bare)]


class Config:
    """Top-level lines, each with its indented children."""

    def __init__(self, text: str = "") -> None:
        self.sections: dict[str, list[str]] = {}
        context = None
        for line in text.splitlines():
            if line.strip() and not line.startswith("!"):
                context = self.apply(line.strip(), context)

    def apply(self, line: str, context: str | None) -> str | None:
        """Apply one line, as typed. Returns the section it leaves us in."""
        if not line:
            return context
        negated = line.startswith("no ")
        bare = line.removeprefix("no ")
        allowed = section_commands(context)
        if allowed and (
            matches(line, allowed)
            or (negated and any(p.startswith(key(line)) or re.fullmatch(p, bare) for p in allowed))
        ):
            self._set_child(context, line)
            return context
        if section_commands(bare) is not None:
            if negated:
                self.sections.pop(bare, None)
                return None
            self.sections.setdefault(bare, [])
            return bare
        if matches(bare, GLOBALS) or (negated and bare in SINGLE_VALUED):
            self.sections = {s: c for s, c in self.sections.items() if not replaces(line, s)}
            if not negated:
                self.sections[line] = []
            return None
        raise CliError(f"Invalid input (at token 0: '{line.split()[0]}')")

    def _set_child(self, header: str, line: str) -> None:
        children = [c for c in self.sections[header] if not replaces(line, c)]
        # "no shutdown" is the default on a port, but not for the management API.
        if not line.startswith("no ") or (
            line == "no switchport" or line == "no shutdown" and header.startswith("management api")
        ):
            children.append(line)
        self.sections[header] = children

    def headers(self) -> list[str]:
        return sorted(self.sections, key=sort_key)

    def render(self) -> str:
        out = []
        for header in self.headers():
            out += [header, *(f"   {c}" for c in self.sections[header]), "!"]
        return "\n".join(out)

    def diff(self, new: "Config") -> str:
        out, last_mark = [], ""
        for header in sorted({*self.sections, *new.sections}, key=sort_key):
            before, after = self.sections.get(header), new.sections.get(header)
            if before == after:
                continue
            mark = "+" if before is None else "-" if after is None else " "
            if out:
                out.append((mark if mark == last_mark else " ") + "!")
            last_mark = mark
            out.append(mark + header)
            out += [f"-   {c}" for c in before or [] if c not in (after or [])]
            out += [f"+   {c}" for c in after or [] if c not in (before or [])]
        return "\n".join(out)


class Switch:
    def __init__(self, config: str) -> None:
        self.lock = threading.RLock()
        self.running = Config(config)
        self.startup = copy.deepcopy(self.running)
        self.sessions: dict[str, dict] = {}
        self.undo: dict | None = None
        self.management_ip = self._management_ip()
        self.seed = zlib.crc32(self.hostname.encode())
        self.booted = time.time() - 86_400 * (20 + self.seed % 200)

    @property
    def hostname(self) -> str:
        line = next((s for s in self.running.sections if s.startswith("hostname ")), "")
        return line.removeprefix("hostname ") or "localhost"

    def _management_ip(self) -> str | None:
        port = self.running.sections.get("interface Management0", [])
        return next((c for c in port if c.startswith("ip address")), None)

    def reachable(self) -> bool:
        """False once the running config has cut off its own management access."""
        api = self.running.sections.get("management api http-commands", [])
        port = self.running.sections.get("interface Management0", [])
        return (
            "no shutdown" in api
            and "shutdown" not in port
            and self._management_ip() == self.management_ip
        )

    def run(self, commands: list, as_text: bool) -> list[dict]:
        """Run commands in order, tracking config mode. Raises CommandFailed."""
        results: list[dict] = []
        target: Config | None = None
        context: str | None = None
        with self.lock:
            for number, command in enumerate(commands, start=1):
                line = (command["cmd"] if isinstance(command, dict) else command).strip()
                try:
                    if session := re.fullmatch(r"configure session (\S+)", line):
                        target, context = self._open_session(session[1]), None
                        output = {}
                    elif line in ("configure", "configure terminal"):
                        target, context, output = self.running, None, {}
                    elif line == "end":
                        target, context, output = None, None, {}
                    elif line == "exit":
                        target, context = (target, None) if context else (None, None)
                        output = {}
                    elif target is not None:
                        context, output = target.apply(line, context), {}
                    else:
                        output = self._exec(line, as_text)
                except CliError as exc:
                    raise CommandFailed(number, len(commands), line, str(exc), results) from None
                results.append({"output": output.get("output", "")} if as_text else output)
        return results

    def _open_session(self, name: str) -> Config:
        session = self.sessions.get(name)
        if session is None or session["state"] != "pending":
            session = {"state": "pending", "config": copy.deepcopy(self.running)}
            self.sessions[name] = session
        return session["config"]

    def _session(self, name: str) -> dict:
        if name not in self.sessions:
            raise CliError(f"Session {name} does not exist")
        return self.sessions[name]

    def _exec(self, line: str, as_text: bool) -> dict:
        if line in ("enable", "write memory") or line.startswith("copy startup-config "):
            if line == "write memory":
                self.startup = copy.deepcopy(self.running)
            return {}
        if m := re.fullmatch(r"configure session (\S+) abort", line):
            if self.undo and self.undo["session"] == m[1]:
                self._revert(m[1])
            self.sessions.pop(m[1], None)
            return {}
        if m := re.fullmatch(r"configure session (\S+) commit(?: timer (\d+):(\d+):(\d+))?", line):
            self._commit(m[1], [int(g) for g in m.groups()[1:]] if m[2] else None)
            return {}
        if m := re.fullmatch(r"show session-config named (\S+) diffs", line):
            diff = self.running.diff(self._session(m[1])["config"])
            header = f"--- system:/running-config\n+++ session:/{m[1]}-session-config\n"
            return {"output": header + diff + "\n" if diff else ""}
        if line == "show running-config":
            return {
                "output": self._banner("show running-config") + self.running.render() + "\nend\n"
            }
        if line == "show startup-config":
            return {
                "output": self._banner("show startup-config") + self.startup.render() + "\nend\n"
            }
        if line == "show processes top once":
            return {"output": self._top()}
        replies = {
            "show version": self._version,
            "show hostname": lambda: {"hostname": self.hostname, "fqdn": self.hostname},
            "show interfaces": self._interfaces,
            "show configuration sessions": self._sessions,
            "show configuration sessions detail": self._sessions,
            "show system environment cooling": lambda: {"fanTraySlots": [], "powerSupplySlots": []},
            "show system environment temperature": lambda: {
                "tempSensors": [],
                "cardSlots": [],
                "powerSupplySlots": [],
            },
        }
        if line not in replies:
            raise CliError(f"Invalid input (at token 0: '{line.split()[0] if line else ''}')")
        reply = replies[line]()
        return {"output": json.dumps(reply)} if as_text else reply

    def _commit(self, name: str, timer: list[int] | None) -> None:
        if self.undo and self.undo["session"] == name:
            self.undo["timer"].cancel()
            self.undo = None
            return
        session = self._session(name)
        previous, self.running = self.running, session["config"]
        self.sessions = {name: {"state": "committed", "config": copy.deepcopy(self.running)}}
        if timer:
            seconds = timer[0] * 3600 + timer[1] * 60 + timer[2]
            thread = threading.Timer(seconds, self._revert, args=[name])
            thread.daemon = True
            self.undo = {
                "session": name,
                "previous": previous,
                "expires": time.time() - self.booted + seconds,
                "timer": thread,
            }
            thread.start()

    def _revert(self, name: str) -> None:
        with self.lock:
            if self.undo and self.undo["session"] == name:
                self.undo["timer"].cancel()
                self.running, self.undo = self.undo["previous"], None

    def _banner(self, command: str) -> str:
        return f"! Command: {command}\n! device: {self.hostname} (vEOS, simulated by NetWatch)\n!\n"

    def _version(self) -> dict:
        return {
            "mfgName": "Arista",
            "modelName": "vEOS",
            "serialNumber": f"DEMO{self.seed:08X}",
            "version": "4.35.4M",
            "internalVersion": "4.35.4M-simulated",
            "bootupTimestamp": self.booted,
            "uptime": time.time() - self.booted,
            "memTotal": MEMORY_KB,
        }

    def _interfaces(self) -> dict:
        ports = {}
        for header, children in self.running.sections.items():
            if header.startswith("interface "):
                name = header.removeprefix("interface ")
                up = "shutdown" not in children
                ports[name] = {
                    "name": name,
                    "interfaceStatus": "connected" if up else "disabled",
                    "lineProtocolStatus": "up" if up else "down",
                }
        return {"interfaces": ports}

    def _sessions(self) -> dict:
        reply = {"sessions": {n: {"state": s["state"]} for n, s in self.sessions.items()}}
        if self.undo:
            reply["commitTimerSessionName"] = self.undo["session"]
            reply["commitTimerExpireTime"] = self.undo["expires"]
        return reply

    def _top(self) -> str:
        """Invented load: a slow wave, different on each switch."""
        wave = math.sin(time.time() / 240 + self.seed % 628 / 100)
        idle = 100 - (12 + self.seed % 14 + 7 * wave)
        total = MEMORY_KB / 1024
        used = total * (0.42 + self.seed % 17 / 100 + 0.02 * wave)
        return (
            "top - 00:00:00 up 1 day,  0 users,  load average: 0.10, 0.10, 0.10\n"
            "Tasks:  87 total,   1 running,  86 sleeping,   0 stopped,   0 zombie\n"
            f"%Cpu(s):  {100 - idle:.1f} us,  0.0 sy,  0.0 ni, {idle:.1f} id,  0.0 wa\n"
            f"MiB Mem : {total:.1f} total, {total - used:.1f} free, {used:.1f} used, 0.0 buff/cache\n"
        )


class CommandFailed(Exception):
    def __init__(self, number, total, line, reason, results) -> None:
        self.reply = {
            "code": 1002,
            "message": f"CLI command {number} of {total} '{line}' failed: invalid command",
            "data": [*results, {"errors": [reason]}],
        }


def make_server(switch: Switch, host: str, port: int, tls: bool) -> ThreadingHTTPServer:
    expected = "Basic " + base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def do_POST(self) -> None:
            local = self.client_address[0] == "127.0.0.1" and self.headers.get("X-Console")
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if not switch.reachable() and not local:
                return self._hang_up()
            if self.headers.get("Authorization") != expected:
                return self._reply(401, {"error": "Unable to authenticate user"})
            request = json.loads(body)
            params = request["params"]
            reply = {"jsonrpc": "2.0", "id": request["id"]}
            try:
                reply["result"] = switch.run(params["cmds"], params.get("format") == "text")
            except CommandFailed as exc:
                reply["error"] = exc.reply
            # A change that cuts off access also cuts off the answer.
            if not switch.reachable() and not local:
                return self._hang_up()
            self._reply(200, reply)

        def _hang_up(self) -> None:
            self.close_connection = True

        def _reply(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with tempfile.TemporaryDirectory() as folder:
            cert, private = f"{folder}/cert.pem", f"{folder}/key.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                 "-subj", f"/CN={switch.hostname}", "-keyout", private, "-out", cert],
                check=True, capture_output=True,
            )  # fmt: skip
            context.load_cert_chain(cert, private)
        # Handshake in the handler thread, so one stalled client cannot block the rest.
        server.socket = context.wrap_socket(
            server.socket, server_side=True, do_handshake_on_connect=False
        )
    return server


def edit(lines: list[str]) -> None:
    body = {
        "jsonrpc": "2.0",
        "method": "runCmds",
        "id": "console",
        "params": {"version": 1, "cmds": ["enable", "configure", *lines, "end"], "format": "json"},
    }
    auth = base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()
    request = urllib.request.Request(
        "https://127.0.0.1/command-api",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Basic {auth}", "X-Console": "1"},
    )
    context = ssl._create_unverified_context()
    reply = json.load(urllib.request.urlopen(request, context=context, timeout=10))
    if "error" in reply:
        raise SystemExit(reply["error"]["message"])
    print("Applied. Nobody approved this, so the next config check will flag it.")


def main() -> None:
    match sys.argv[1:]:
        case ["serve", path]:
            with open(path) as config:
                switch = Switch(config.read())
            print(f"{switch.hostname}: simulated switch ready", flush=True)
            make_server(switch, "0.0.0.0", 443, tls=True).serve_forever()
        case ["edit", *lines] if lines:
            edit(lines)
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
