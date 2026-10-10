from types import SimpleNamespace
import pytest
from unirobosim.api import EntityKind, EntityPath
from fastsim.integrations.unirobosim.adapter import _UniRoboSimAdapter

@pytest.mark.parametrize('kind',[EntityKind.SURFACE_DEFORMABLE,EntityKind.VOLUME_DEFORMABLE])
def test_resolve_uses_actual_projected_deformable_kind(monkeypatch,kind):
    path=EntityPath('/deformables/soft')
    projected=SimpleNamespace(entity_id='deformables.soft',path=path)
    adapter=object.__new__(_UniRoboSimAdapter)
    adapter._projection=SimpleNamespace(articulations=(),entities=(),fluids=(),cameras=(),
        deformables=(projected,),world_spec=SimpleNamespace(entities=(SimpleNamespace(path=path,kind=kind),)))
    calls=[]
    monkeypatch.setattr(adapter,'_resolve_one',lambda path,kind: calls.append((path,kind)) or object())
    monkeypatch.setattr(adapter,'_record',lambda *args:None)
    adapter._resolve_all()
    assert calls==[(path,kind)]

@pytest.mark.parametrize('native_capability',[False,True])
def test_query_uses_native_node_count_only_when_capability_declared(monkeypatch,native_capability):
    from unirobosim.api import ArrayValue,DeformableState,Tick
    adapter=object.__new__(_UniRoboSimAdapter)
    count=4 if native_capability else 3
    state=DeformableState(ArrayValue((1,count,3),tuple(0. for _ in range(count*3))),
        ArrayValue((1,count,3),tuple(0. for _ in range(count*3))),Tick(0,0.))
    adapter._declared_capabilities=frozenset({'deformable.topology.read@1'} if native_capability else ())
    adapter._native_deformable_reads=0
    adapter._live_deformables={'deformables.soft':SimpleNamespace(handle=object(),projected=SimpleNamespace(node_count=3))}
    monkeypatch.setattr(adapter,'_validate_simulation_query_context',lambda *a,**k:None)
    monkeypatch.setattr(adapter,'_required_world',lambda:SimpleNamespace(read_deformable=lambda h:state))
    monkeypatch.setattr(adapter,'_simulation_query_native_tick',lambda op:state.tick)
    monkeypatch.setattr(adapter,'_capture_deformable_topologies',lambda:(SimpleNamespace(entity_id='deformables.soft',rest_positions_m=((0.,0.,0.),)*4),))
    value=adapter._simulation_deformable('deformables.soft',SimpleNamespace(run_id='query',generation=1,tick=0,sim_time_seconds=0.))
    assert value.node_count==count
