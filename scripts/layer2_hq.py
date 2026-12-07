"""Opt in to local layer views inside the existing CommandOS HQ owner session."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
import stat
import sys
from threading import Lock
from types import ModuleType
from uuid import uuid4
from http import HTTPStatus

from adapter_inventory import INVENTORY_INTERVAL
from adapter_oci_usage import utc_text, utc_time
from dashboard_snapshot import HEARTBEAT_MAX_AGE, REVISION, UNIT_STATES
from private_task_broker import unique_fields


_LOOPBACK = "127.0.0.1"
_OWNER_PATH = re.compile(r"/owner-[A-Za-z0-9_-]+/")
_VIEWS = {"layers/": "layer2", **{
    f"layers/{view}/": view for view in ("overview", "layer1", "layer2")
}}
_NAV_LINK = '<a href="layers/">Layer views</a>'
_LOOKUP_LOCK = Lock()
_SNAPSHOT_LIMIT = 64000
_HEARTBEAT_TIMER = "commandos-heartbeat.timer"


def _local_path(value):
    path = Path(value)
    if str(path).startswith(("\\\\", "//")):
        raise ValueError("Select a local path")
    resolved = path.resolve(strict=True)
    if str(resolved).startswith(("\\\\", "//")):
        raise ValueError("Select a local path")
    return resolved


def _runtime_snapshot(path, *, now=None):
    """Read the owner's local projection and return only the UI's fixed fields."""
    empty = {"state": "Unavailable", "as_of": None, "revision": None, "queue": None,
             "timer": None, "heartbeat": None, "heartbeat_state": None, "inventory": None}
    try:
        source = Path(path)
        if str(source).startswith(("\\\\", "//")):
            return empty
        original = source.lstat()
        if (not stat.S_ISREG(original.st_mode)
                or getattr(original, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or original.st_size > _SNAPSHOT_LIMIT):
            return empty
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(_local_path(source), flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(original, opened):
                return empty
            raw = stream.read(_SNAPSHOT_LIMIT + 1)
        if len(raw) > _SNAPSHOT_LIMIT:
            return empty
        snapshot = json.loads(raw, object_pairs_hook=unique_fields)
    except (OSError, ValueError, RecursionError):
        return empty
    if not isinstance(snapshot, dict):
        return empty
    now = datetime.now(timezone.utc) if now is None else now
    observed = utc_time(snapshot.get("as_of"))
    max_age = timedelta(seconds=HEARTBEAT_MAX_AGE)
    if observed is None or observed > now:
        return empty
    result = {**empty, "as_of": utc_text(observed)}
    if now - observed > max_age:
        return {**result, "state": "Stale"}

    result["state"] = "Fresh"
    revision = snapshot.get("installed_commit")
    queue = snapshot.get("queue_depth")
    if isinstance(revision, str) and REVISION.fullmatch(revision):
        result["revision"] = revision
    if type(queue) is int and 0 <= queue < (1 << 63):
        result["queue"] = queue
    timers = snapshot.get("timers")
    timer = timers.get(_HEARTBEAT_TIMER) if isinstance(timers, dict) else None
    if isinstance(timer, str) and timer in UNIT_STATES:
        result["timer"] = timer
    heartbeat = snapshot.get("heartbeat")
    if isinstance(heartbeat, dict) and type(heartbeat.get("stale")) is bool:
        last_heartbeat = utc_time(heartbeat.get("last_heartbeat_at"))
        if last_heartbeat is not None and last_heartbeat <= observed:
            result["heartbeat"] = utc_text(last_heartbeat)
            result["heartbeat_state"] = "Stale" if heartbeat["stale"] or now - last_heartbeat > max_age else "Fresh"
    inventory = snapshot.get("inventory")
    if isinstance(inventory, dict) and inventory.get("status") == "verified":
        last_inventory = utc_time(inventory.get("observed_at"))
        if (type(inventory.get("stale")) is bool and last_inventory is not None
                and last_inventory <= observed):
            expired = now - last_inventory > timedelta(seconds=INVENTORY_INTERVAL + 300)
            result["inventory"] = "Stale" if inventory["stale"] or expired else "Verified at snapshot"
    return result


def load_hq(source_directory):
    """Load the explicitly trusted native HQ files read-only, without bytecode writes."""
    directory = _local_path(source_directory)
    if not directory.is_dir():
        raise ValueError("Select an existing local HQ source directory")

    native_names = ("evidence", "routes", "view")
    files = {name: directory / (name + ".py") for name in (*native_names, "server")}
    if any(not path.is_file() or path.is_symlink() for path in files.values()):
        raise ValueError("The selected directory must contain the native HQ source files")

    # The native files import these siblings by unqualified name. Only the temporary
    # import view changes. Retain independent private names for class introspection.
    prefix = "_commandos_hq_" + uuid4().hex
    loaded = {}
    with _LOOKUP_LOCK:
        previous = {name: sys.modules.get(name) for name in native_names}
        for name, existing in previous.items():
            if existing is None:
                continue
            location = getattr(existing, "__file__", None)
            if location is None or Path(location).resolve() != files[name]:
                raise ImportError(f"Conflicting imported module: {name}")
        previous_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            for name, path in files.items():
                module = ModuleType(f"{prefix}_{name}")
                module.__file__ = str(path)
                loaded[name] = module
                sys.modules[module.__name__] = module
                if name in native_names:
                    sys.modules[name] = module
                exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
        except BaseException:
            for module in loaded.values():
                sys.modules.pop(module.__name__, None)
            raise
        finally:
            sys.dont_write_bytecode = previous_bytecode
            for name, original in previous.items():
                if original is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = original

    return loaded["server"]


def _checked_policy(value):
    if (not isinstance(value, str) or not value
            or any(not 32 <= ord(character) <= 126 for character in value)):
        raise ValueError("Layer content security policy must be a printable HTTP header value")
    return value


def create_server(hq, *, load_model, renderer=None, policy=None, port=0, evidence_root=None,
                  announce_owner=False, load_runtime=None):
    """Create one native HQ owner session with the optional authenticated layer routes.

    The owner model and runtime projection loaders take no request parameters.
    The renderer accepts (model, initial=..., owner_home=...) plus runtime_snapshot
    when configured. A custom policy() supplies the corresponding trusted CSP.
    Nothing listens until the caller runs serve_forever, and no browser is opened.
    """
    if hq.HOST != _LOOPBACK or not callable(load_model):
        raise ValueError("Layer views require native loopback HQ and a trusted model loader")
    if load_runtime is not None and not callable(load_runtime):
        raise ValueError("Layer refresh requires a trusted runtime projection loader")

    from layer2_dashboard import RUNTIME_FIELDS, RUNTIME_ROUTE, csp, render_hq
    if renderer is None:
        renderer = render_hq
    layer_policy = _checked_policy(csp(refresh_runtime=load_runtime is not None) if policy is None else policy())

    class LayerViewsHandler(hq.HQHandler):
        _layer_policy = None

        def do_GET(self):
            suffix = self.path.removeprefix(self.server.dashboard_path)
            if suffix == self.path:
                return super().do_GET()
            initial = _VIEWS.get(suffix)
            snapshot_request = load_runtime is not None and suffix == RUNTIME_ROUTE
            if initial is None and not snapshot_request:
                return super().do_GET()
            if not self.valid_origin():
                return
            # http.server collapses an initial double slash. Require the original
            # request target to be the exact approved relative view URL.
            if self.requestline.split()[1] != self.path:
                return self.send_content(HTTPStatus.NOT_FOUND, "Address not found.")
            if snapshot_request:
                return self.send_snapshot()
            if not self.authorized():
                return self.send_content(HTTPStatus.SEE_OTHER, "Open the owner session.",
                                         extra_headers=(("Location", "/unlock"),))
            try:
                options = {"initial": initial, "owner_home": self.server.dashboard_path}
                if load_runtime is not None:
                    options["runtime_snapshot"] = load_runtime()
                page = renderer(load_model(), **options)
                if not isinstance(page, str):
                    raise TypeError("The layer renderer must return text")
            except Exception:
                return self.send_content(HTTPStatus.SERVICE_UNAVAILABLE,
                                         "Local layer evidence is unavailable.")
            return self.send_private(HTTPStatus.OK, page, "text/html; charset=utf-8", layer_policy)

        do_HEAD = do_GET

        def send_snapshot(self):
            if (not self.authorized()
                    or self.headers.get_all("Origin", []) not in ([], [self.server.origin])
                    or self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["none"], ["same-origin"])):
                return self.send_content(HTTPStatus.FORBIDDEN, "Open the owner session.")
            try:
                snapshot = load_runtime()
                projection = {key: snapshot[key] for key, _ in RUNTIME_FIELDS}
                payload = json.dumps(projection, allow_nan=False)
            except Exception:
                return self.send_content(HTTPStatus.SERVICE_UNAVAILABLE, "Local snapshot unavailable.")
            return self.send_private(
                HTTPStatus.OK, payload, "application/json; charset=utf-8",
                "default-src 'none'; frame-ancestors 'none'",
                (("Cross-Origin-Resource-Policy", "same-origin"),),
            )

        def send_private(self, status, content, content_type, policy, headers=()):
            self._layer_policy = policy
            try:
                return self.send_content(status, content, content_type, headers)
            finally:
                self._layer_policy = None

        def send_content(self, status, content, content_type="text/plain; charset=utf-8", extra_headers=()):
            # The native home already passed the native owner check before sending HTML.
            if (self.path == self.server.dashboard_path and self.command in {"GET", "HEAD"}
                    and content_type == "text/html; charset=utf-8" and isinstance(content, str)):
                content = content.replace("</nav>", _NAV_LINK + "</nav>", 1)
            return super().send_content(status, content, content_type, extra_headers)

        def send_header(self, keyword, value):
            # Adding a second CSP would intersect it with HQ's self-only CSP.
            if self._layer_policy is not None and keyword.lower() == "content-security-policy":
                value = self._layer_policy
            return super().send_header(keyword, value)

    root = hq.ROOT if evidence_root is None else evidence_root
    server = hq.HQServer(port=port, evidence_root=root, announce_owner=announce_owner)
    if (server.server_address[0] != _LOOPBACK or server.authority != f"{_LOOPBACK}:{server.server_port}"
            or not _OWNER_PATH.fullmatch(server.dashboard_path)):
        server.server_close()
        raise ValueError("The native HQ server did not establish the required owner loopback scope")
    server.RequestHandlerClass = LayerViewsHandler
    server.layers_path = server.dashboard_path + "layers/"
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hq-source", type=Path, required=True,
                        help="Existing local native HQ source directory")
    parser.add_argument("--evidence", type=Path, required=True,
                        help="Prepared local JSON evidence for the layer views")
    parser.add_argument("--layer1-snapshot", type=Path,
                        help="Optional owner-local dashboard snapshot, refreshed while authenticated Layer 1 is visible")
    parser.add_argument("--port", type=int, default=0,
                        help="Loopback port. Zero selects an available port")
    parser.add_argument("--print-launch-url", action="store_true",
                        help="Print the private one-use launch URL instead of opening a browser")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    from layer2_dashboard import render_hq

    try:
        hq = load_hq(args.hq_source)
        evidence = _local_path(args.evidence)
        if not evidence.is_file():
            raise ValueError("Expected a regular evidence file")

        def load_model():
            with evidence.open(encoding="utf-8-sig") as stream:
                return json.load(stream)

        # Validate the actual renderer and model before issuing a one-use token.
        render_hq(load_model())
        def load_runtime():
            return _runtime_snapshot(args.layer1_snapshot)

        server = create_server(hq, load_model=load_model, port=args.port, announce_owner=True,
                               load_runtime=load_runtime if args.layer1_snapshot is not None else None)
    except (OSError, ImportError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"Cannot start local HQ: {exc}")

    with server:
        print(f"CommandOS HQ is listening at {server.origin}/", flush=True)
        if args.print_launch_url:
            print(server.start_url(), flush=True)
        elif not hq.webbrowser.open(server.start_url()):
            parser.exit(1, "Could not open the owner browser. Use --print-launch-url to launch manually.\n")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("CommandOS HQ closed.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
