import pkg.models as pm
from app import use


def test_make():
    assert use.make().size == 3


def test_module_attribute():
    assert use.make_through_module().size == 4


def test_annotation():
    assert use.annotated(use.make()) == 3


def test_patch_target():
    assert use.patched() == "patched"


def test_names_that_are_text():
    # A rename leaves text and other names alone; a textual replace lengthens them.
    assert len(use.TITLE) == 3
    assert len(pm.FooBar.__name__) == 6
