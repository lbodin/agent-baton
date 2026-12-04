"""Verify runtime resolution of annotations under Python 3.9+."""

import importlib
import inspect
import pkgutil
import typing
import unittest

import agent_baton


class TestTypeHints(unittest.TestCase):
    def test_package_function_and_method_annotations_resolve(self) -> None:
        modules = [agent_baton]
        modules.extend(
            importlib.import_module(info.name)
            for info in pkgutil.walk_packages(agent_baton.__path__, agent_baton.__name__ + ".")
        )

        for module in modules:
            for obj in vars(module).values():
                if getattr(obj, "__module__", None) != module.__name__:
                    continue
                if inspect.isfunction(obj):
                    with self.subTest(module=module.__name__, function=obj.__qualname__):
                        typing.get_type_hints(obj)
                elif inspect.isclass(obj):
                    for name, method in inspect.getmembers(obj, inspect.isroutine):
                        if inspect.isfunction(method) or inspect.ismethod(method):
                            with self.subTest(module=module.__name__, method=f"{obj.__name__}.{name}"):
                                typing.get_type_hints(method)
