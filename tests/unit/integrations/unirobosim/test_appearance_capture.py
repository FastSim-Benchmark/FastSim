from types import SimpleNamespace
import pytest
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter

class Snapshot:
    def __init__(self, value): self.value=value
    def to_dict(self): return {'material':self.value}
    @classmethod
    def from_dict(cls, data): return cls(data['material'])

class Adapter:
    _capture_appearance = _UniRoboSimAdapter._capture_appearance
    _check_recorded_appearance = _UniRoboSimAdapter._check_recorded_appearance
    _generation=1
    def __init__(self):
        self.value=1
        self.world=SimpleNamespace(capture_appearance=lambda: Snapshot(self.value))
    def _require_prepared(self, stage): pass
    def _required_world(self): return self.world

def test_native_changes_are_rejected_not_recorded_as_stale_static():
    adapter=Adapter()
    adapter._capture_appearance(establish=True)
    adapter._check_recorded_appearance()
    adapter.value=2
    with pytest.raises(RuntimeError, match='appearance changed'):
        adapter._check_recorded_appearance()

def test_old_backend_without_appearance_is_supported():
    adapter=Adapter();adapter.world=SimpleNamespace()
    assert adapter._capture_appearance(establish=True) is None
    adapter._check_recorded_appearance()


def test_conversion_notes_preserved_but_fatal_limitations_rejected():
    from unirobosim import AppearanceSnapshot, AppearanceEnvironment, AppearanceRenderer
    snapshot = AppearanceSnapshot(materials=(), bindings=(), lights=(),
        environment=AppearanceEnvironment((0.,0.,0.),(0.,0.,0.)),
        renderer=AppearanceRenderer('test','test'))
    result = SimpleNamespace(material_count=0,binding_count=0,light_count=0,
        limitations=(),conversion_notes=('source gamma22 to target srgb',))
    adapter = Adapter()
    adapter.world = SimpleNamespace(tick=0,apply_appearance=lambda payload:result)
    assert _UniRoboSimAdapter._apply_appearance(adapter,snapshot.to_dict()) == result.conversion_notes
    result.limitations = ('missing material',)
    with pytest.raises(RuntimeError,match='incomplete'):
        _UniRoboSimAdapter._apply_appearance(adapter,snapshot.to_dict())
