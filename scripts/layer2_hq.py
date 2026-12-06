"""Opt in to local layer views inside the existing CommandOS HQ owner session."""

import argparse
import json
import re
from pathlib import Path
import sys
from threading import Lock
from types import ModuleType
from uuid import uuid4
from http import HTTPStatus


_LOOPBACK = "127.0.0.1"
_OWNER_PATH = re.compile(r"/owner-[A-Za-z0-9_-]+/")
_VIEWS = {"layers/": "layer2", **{
    f"layers/{view}/": view for view in ("overview", "layer1", "layer2")
}}
_NAV_LINK = '<a href="layers/">Layer views</a>'
_LOOKUP_LOCK = Lock()


def _local_path(value):
    path = Path(value)
    if str(path).startswith(("\\\\", "//")):
        raise ValueError("Select a local path")
    resolved = path.resolve(strict=True)
    if str(resolved).startswith(("\\\\", "//")):
        raise ValueError("Select a local path")
    return resolved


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
                  announce_owner=False):
    """Create one native HQ owner session with the optional authenticated layer routes.

    The owner model loader takes no request parameters. The renderer accepts
    (model, initial=..., owner_home=...) and policy() supplies its trusted CSP.
    Nothing listens until the caller runs serve_forever, and no browser is opened.
    """
    if hq.HOST != _LOOPBACK or not callable(load_model):
        raise ValueError("Layer views require native loopback HQ and a trusted model loader")
    if renderer is None or policy is None:
        from layer2_dashboard import csp, render_hq
        if renderer is None:
            renderer = render_hq
        if policy is None:
            policy = csp
    layer_policy = _checked_policy(policy())

    class LayerViewsHandler(hq.HQHandler):
        _layer_policy = None

        def do_GET(self):
            suffix = self.path.removeprefix(self.server.dashboard_path)
            initial = _VIEWS.get(suffix) if suffix != self.path else None
            if initial is None:
                return super().do_GET()
            if not self.valid_origin():
                return
            # http.server collapses an initial double slash. Require the original
            # request target to be the exact approved relative view URL.
            if self.requestline.split()[1] != self.path:
                return self.send_content(HTTPStatus.NOT_FOUND, "Address not found.")
            if not self.authorized():
                return self.send_content(HTTPStatus.SEE_OTHER, "Open the owner session.",
                                         extra_headers=(("Location", "/unlock"),))
            try:
                page = renderer(load_model(), initial=initial, owner_home=self.server.dashboard_path)
                if not isinstance(page, str):
                    raise TypeError("The layer renderer must return text")
            except Exception:
                return self.send_content(HTTPStatus.SERVICE_UNAVAILABLE,
                                         "Local layer evidence is unavailable.")
            self._layer_policy = layer_policy
            try:
                return self.send_content(HTTPStatus.OK, page, "text/html; charset=utf-8")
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
        server = create_server(hq, load_model=load_model, port=args.port, announce_owner=True)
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
