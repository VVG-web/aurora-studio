"""Process-local transport and file-open probe for the real cockpit handlers, without a socket."""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit


class FileReads:
    def __init__(self, roots, timed_paths=()):
        self.roots = [Path(root) for root in roots]
        self.root_keys = [os.path.normcase(os.path.abspath(os.fspath(root))) for root in self.roots]
        self.timed = set(timed_paths)
        self.opens = set()
        self.listings = []
        self.commands = []
        self.reads = Counter()
        self.expired = False
        self.active = False
        self.by_id = self._identities()
        sys.addaudithook(self._audit)

    def _identities(self):
        identities = {}
        for i, root in enumerate(self.roots):
            for parent, _, files in os.walk(root):
                for name in files:
                    path = Path(parent) / name
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_ino:
                        identities[info.st_dev, info.st_ino] = (i, path.relative_to(root).as_posix())
        return identities

    def observe(self, target):
        if not self.active:
            return None
        if isinstance(target, int):
            try:
                info = os.fstat(target)
            except OSError:
                return None  # an audit event can precede validation of an invalid fd
            label = self.by_id.get((info.st_dev, info.st_ino))
        elif isinstance(target, (str, bytes)):
            path = Path(os.fsdecode(target)).absolute()
            label = next(((i, path.relative_to(root).as_posix()) for i, root in enumerate(self.roots)
                          if path.is_relative_to(root)), None)
        else:
            return None
        if label is not None:
            self.opens.add(label)
            if label in self.timed:
                self.expired = True
        return label

    def _project_listing(self, target):
        """Only listings inside the selected projects are product reads.

        Python's import machinery lists its own directories (on Windows `ctypes` is
        imported lazily). Counting those made the Windows UI check fail before the
        handler touched the project.
        """
        if not isinstance(target, (str, bytes, os.PathLike)):
            return None
        key = os.path.normcase(os.path.abspath(os.fsdecode(target)))
        if any(key == root or key.startswith(root + os.sep) for root in self.root_keys):
            return key
        return None

    def _audit(self, event, args):
        if not self.active:
            return
        if event in ("os.listdir", "os.scandir"):
            if self._project_listing(args[0]) is not None:
                self.listings.append(str(args[0]))
        elif event == "subprocess.Popen":
            # Windows may report the executable as None until the process is
            # resolved; fsdecode(None) aborted the real git probe.
            executable = args[0]
            self.commands.append(os.fsdecode(executable) if isinstance(
                executable, (str, bytes, os.PathLike)) else "<unresolved>")
        elif (event == "open" and not args[2] & (os.O_WRONLY | getattr(os, "O_DIRECTORY", 0))
              or event == "mmap.__new__" and args[0] >= 0):
            self.observe(args[0])

    def install(self):
        read = os.read
        fdopen = os.fdopen

        def observed_read(fd, n):
            label = self.observe(fd)
            data = read(fd, n)
            if label is not None:
                self.reads[label] += len(data)
            return data

        os.read = observed_read

        def observed_fdopen(fd, *args, **kwargs):
            stream = fdopen(fd, *args, **kwargs)
            if stream.readable():
                self.observe(fd)
            return stream

        os.fdopen = observed_fdopen
        if self.timed:
            # Advance time when the real comparison opens the selected input. No sleep,
            # changed filesystem data, or mocked verdict. Audit records reaching it.
            for name in ("monotonic", "perf_counter", "time", "monotonic_ns", "perf_counter_ns", "time_ns"):
                setattr(time, name, self._clock(getattr(time, name), name.endswith("_ns")))

    def _clock(self, clock, ns):
        return lambda: clock() + (86400 * (10**9 if ns else 1) if self.expired else 0)


def _request(panel, roots, spec):
    raw = spec.get("body", "").encode()
    request = panel.Handler.__new__(panel.Handler)
    request.path = spec["path"]
    request.command = spec.get("method", "GET")
    request.client_address = ("127.0.0.1", 0)
    request.headers = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json",
                       "Content-Length": str(len(raw)), "X-Aurora-Token": panel.TOKEN}
    request.server = SimpleNamespace(roots=roots, seen_projects=set(roots), storage_projects=frozenset(spec.get("roster", ())))
    request.rfile = io.BytesIO(raw)
    request.wfile = io.BytesIO()
    codes = []
    request.send_response = lambda status, _message=None: codes.append(status)
    request.send_header = lambda *_: None
    request.end_headers = lambda: None
    parsed = urlsplit(request.path)
    assert not (parsed.netloc or parsed.scheme) and parsed.path.startswith("/api/"), request.path
    assert request.command in ("GET", "POST"), request.command
    getattr(request, f"do_{request.command}")()
    assert len(codes) == 1, f"no unique response to {request.command} {request.path}"
    return {"code": codes[0], "data": json.loads(request.wfile.getvalue())}


def _update_command(panel):
    import kit_commands

    original = kit_commands.read_registry

    def only_update(*args, **kwargs):
        return [row for row in original(*args, **kwargs) if row["cmd"] == "kit:update"]

    # Keep the real row and help parser, but don't launch --help for unrelated commands.
    with patch.object(kit_commands, "read_registry", only_update):
        return panel.command_by_name("kit:update")


def main():
    kit, project, other, raw = sys.argv[1:]
    spec = json.loads(raw)
    tap = None
    if not spec.get("bootstrap"):
        tap = FileReads([project, other], map(tuple, spec.get("expire", ())))
        tap.install()
    sys.path.insert(0, str(Path(kit) / "cockpit"))
    import aurora_cockpit as panel

    roots = [project, other]
    if tap is None:
        # Shell bootstraps project selection and i18n before comparison monitoring.
        cmd = _update_command(panel) if spec.get("preview") else None
        cards = {p["path"]: p for p in panel.find_projects(roots)}
        assert cards.keys() == set(roots), cards.keys()
        result = {"project": cards[project], "roster": sorted(cards), "strings": panel.i18n_catalogue("ru")["strings"],
                  "commands": [cmd] if cmd else []}
    else:
        limit, seconds = spec.get("byte_limit"), spec.get("seconds")
        tap.active = True
        with ExitStack() as budget:
            if limit is not None:
                budget.enter_context(patch.object(panel.local_storage, "COMPARE_BYTES", limit))
            if seconds is not None:
                budget.enter_context(patch.object(panel.local_storage, "COMPARE_SECONDS", seconds))
            result = _request(panel, roots, spec)
        result.update(opens=sorted(tap.opens), expired=tap.expired, listings=tap.listings, commands=tap.commands,
                      reads=[[*key, count] for key, count in sorted(tap.reads.items())])
    print("AC " + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
