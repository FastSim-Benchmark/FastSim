from types import SimpleNamespace as S
import pytest
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter

def check(*, target_digest='a'*64, target_count=12, source_digest='a'*64):
    source=S(articulations=(),rigids=(),particle_fluids=(S(entity_id='fluids.water',particle_count=12),),deformables=())
    def appearance(digest):
        return {'bindings':[{'entity_path':'/environment','mesh_key':'link:panel/visual:0','uv_topology_sha256':digest},{'entity_path':'/fluids/water','mesh_key':'particles'}]}
    adapter=S(_capture_recorded_render_state=lambda ctx:((),(),(S(entity_id='fluids.water',particle_count=target_count),),()),
              _capture_appearance=lambda **kwargs:appearance(target_digest))
    _UniRoboSimAdapter._validate_structural_render(adapter,source,appearance(source_digest),None)

def test_same_native_geometry_and_counts_pass():
    check()

def test_geometry_mismatch_rejected():
    with pytest.raises(RuntimeError,match='geometry SHA256'):check(target_digest='b'*64)

def test_missing_geometry_proof_rejected():
    with pytest.raises(RuntimeError,match='geometry SHA256'):check(source_digest=None)

def test_particle_count_mismatch_rejected():
    with pytest.raises(RuntimeError,match='topology/DOF'):check(target_count=13)
