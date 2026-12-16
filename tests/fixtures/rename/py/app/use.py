from unittest.mock import patch

import pkg.models as pm
from pkg import Foo

TITLE = "Foo"


def make():
    return Foo(3)


def make_through_module():
    return pm.Foo(4)


def annotated(x: "Foo") -> int:
    return x.size


def by_name():
    return getattr(pm, "Foo")  # noqa: B009


def patched():
    with patch("pkg.models.Foo") as fake:
        fake.return_value = "patched"
        return pm.Foo(5)
