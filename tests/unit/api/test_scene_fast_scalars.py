"""Fast scalar classification retains real-type and detached-value defenses."""

import math
from itertools import permutations

import pytest

from fastsim.api import scene as contract
from fastsim.api.scene import Pose


def _reference_actual_base(value, allowed_bases):
    actual_type = type(value)
    inspection_failed = False
    mro = []
    try:
        candidate = type.mro(actual_type)
        if type(candidate) is not list or list.__len__(candidate) > contract._TYPE_MRO_LIMIT:
            inspection_failed = True
        else:
            mro = candidate
    except Exception:
        inspection_failed = True
    if inspection_failed:
        return contract._TYPE_INSPECTION_FAILED
    for allowed_base in allowed_bases:
        for index in range(list.__len__(mro)):
            if list.__getitem__(mro, index) is allowed_base:
                return allowed_base
    return None


def test_classifier_matches_reference_for_allowed_order_and_hostile_types():
    class HostileMeta(type):
        def __eq__(self, other):
            raise AssertionError("type equality hook called")

        def __hash__(self):
            raise AssertionError("type hash hook called")

    class Integer(int, metaclass=HostileMeta):
        @property
        def __class__(self):
            raise AssertionError("instance class property called")

    class Text(str):
        pass

    class Float(float):
        pass

    class Spoof:
        @property
        def __class__(self):
            return str

    values = ("", "robot", 0, -1, 2**128, 0.0, -0.0, math.nan, math.inf,
              True, False, Integer(3), Float(1.5), Text("robot"), Spoof(), None, ())
    bases = (bool, int, float, str, object, Integer)
    for length in range(4):
        for allowed in permutations(bases, length):
            for value in values:
                assert contract._actual_base(value, allowed) is _reference_actual_base(value, allowed)


def test_classifier_keeps_real_mro_and_depth_budget():
    class CustomMro(type):
        forbid = False

        def mro(cls):
            if CustomMro.forbid:
                raise AssertionError("metaclass MRO override called")
            return super().mro()

    class Integer(int, metaclass=CustomMro):
        pass

    CustomMro.forbid = True
    assert contract._actual_base(Integer(1), (bool, int, float)) is int
    deep = int
    for index in range(256):
        deep = type(f"Depth{index}", (deep,), {})
    assert contract._actual_base(deep(1), (int,)) is contract._TYPE_INSPECTION_FAILED


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -float("inf"), 10**1000])
def test_pose_keeps_non_portable_numeric_rejection(value):
    with pytest.raises((TypeError, ValueError, OverflowError)):
        Pose("frame.world", (value, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))


def test_pose_text_subclass_is_detached_without_user_hooks():
    class Text(str):
        def __str__(self):
            raise AssertionError("subclass string hook called")

        def encode(self, *args, **kwargs):
            raise AssertionError("subclass encode hook called")

        @property
        def __class__(self):
            raise AssertionError("subclass class hook called")

    pose = Pose(Text("frame.world"), (1.0, 0.0, -0.0), (0.0, 0.0, 0.0, -1.0))
    assert type(pose.frame_id) is str
    assert pose.frame_id == "frame.world"
    assert pose.quat_xyzw == (0.0, 0.0, 0.0, 1.0)


@pytest.mark.parametrize("value", ["", "x\x00", "\ud800", "x" * 4097])
def test_text_budget_and_unicode_rejection_are_unchanged(value):
    with pytest.raises((TypeError, ValueError)):
        Pose(value, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
