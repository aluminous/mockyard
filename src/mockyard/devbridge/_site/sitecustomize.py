"""Mockyard dev-bridge shim: loads ``../preload.py`` by file path when MOCKYARD_DEV_CONTROL is set.

Put this directory first on ``PYTHONPATH``. Python's ``site`` module imports ``sitecustomize`` at
startup; this one activates the preload (which does nothing unless MOCKYARD_DEV_CONTROL is set)
and then runs the ``sitecustomize`` it shadows, if there is one further down ``sys.path``. The
application's interpreter does not need Mockyard installed: only the standard library is used.
"""

import os
import sys


def _mockyard_devbridge_load():
    import importlib.util

    here = os.path.dirname(os.path.abspath(__file__))
    if os.environ.get("MOCKYARD_DEV_CONTROL"):
        try:
            path = os.path.join(os.path.dirname(here), "preload.py")
            spec = importlib.util.spec_from_file_location("_mockyard_devbridge_preload", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            module.activate()
        except Exception as e:  # never break the application
            sys.stderr.write(f"[mockyard-dev] the dev bridge preload failed to load "
                             f"({type(e).__name__}: {e}); this process uses the laptop's "
                             "network directly\n")
    # run the sitecustomize this one shadows
    for entry in sys.path:
        candidate = os.path.join(os.path.abspath(entry or os.curdir), "sitecustomize.py")
        if os.path.dirname(candidate) == here or not os.path.isfile(candidate):
            continue
        try:
            spec = importlib.util.spec_from_file_location("_mockyard_shadowed_sitecustomize",
                                                          candidate)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as e:
            sys.stderr.write(f"[mockyard-dev] error in {candidate}: {type(e).__name__}: {e}\n")
        break


_mockyard_devbridge_load()
del _mockyard_devbridge_load
