"""Load adapters from files named in a registry. The dispatcher has no integration list."""
import importlib.util
from pathlib import Path
import re

NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")


def names_from_text(text):
    names = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if not NAME.fullmatch(line):
            raise ValueError("Invalid adapter name")
        names.append(line)
    return tuple(names)


def default_names():
    import adapter_registry
    return tuple(adapter_registry.ADAPTERS)


def load(directory, names):
    directory = Path(directory)
    loaded = {}
    for name in names:
        if name in loaded or not NAME.fullmatch(name):
            raise ValueError("Invalid adapter name")
        path = directory / (name + ".py")
        if path.is_symlink() or not path.is_file():
            raise ValueError("Adapter file missing")
        if path.resolve().parent != directory.resolve():
            raise ValueError("Adapter path escaped")
        spec = importlib.util.spec_from_file_location("commandos_" + name, path)
        if spec is None or spec.loader is None:
            raise ValueError("Adapter could not be loaded")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        info = module.describe()
        if not isinstance(info, dict) or info.get("name") != name or not callable(getattr(module, "run", None)):
            raise ValueError("Adapter interface mismatch")
        loaded[name] = module
    return loaded


def run(adapters, name, params=None):
    if name not in adapters:
        raise KeyError(name)
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("Params must be an object")
    result = adapters[name].run(params)
    if not isinstance(result, dict):
        raise ValueError("Adapter result must be an object")
    return result
