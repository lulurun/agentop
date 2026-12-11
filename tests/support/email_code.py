from agentop import plugin


def _module(name):
    import importlib.util
    import sys

    path = plugin.DEFAULT_ROOT / "email_code" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"email_code_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module
