import ast
from pathlib import Path

from app import auth, main, web


def test_shared_renderer_and_small_composition_root():
    assert auth.templates is web.templates
    assert len(Path(main.__file__).read_text().splitlines()) < 100
    tree = ast.parse(Path(main.__file__).read_text())
    assert not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in tree.body)


def test_all_routes_have_unique_method_path_pairs():
    def endpoints(routes):  # included routers are wrappers without methods of their own
        for route in routes:
            inner = getattr(getattr(route, "original_router", None), "routes", None)
            if inner:
                yield from endpoints(inner)
            elif getattr(route, "methods", None):
                yield route

    pairs = [(method, route.path) for route in endpoints(main.app.routes) for method in route.methods]
    assert len(pairs) > 100  # an empty list would pass the next line without proving anything
    assert len(pairs) == len(set(pairs))
