from __future__ import annotations

import fastsim.control as control
import fastsim.control.executor as executor_module
import fastsim.control.service as service_module


def test_public_control_exports_are_unique_and_resolvable() -> None:
    assert len(control.__all__) == len(set(control.__all__))
    assert all(getattr(control, name) is not None for name in control.__all__)
    assert control.ControlService.__module__ == "fastsim.control.service"
    assert control.ControlChunkExecutor.__module__ == "fastsim.control.executor"
    assert control.ControlChunkExecutorOptions.__module__ == "fastsim.control.executor"
    assert service_module.ControlChunkExecutorPort.__module__ == "fastsim.control.service"
    assert service_module.ControlCompletionBoundaryPort.__module__ == "fastsim.control.service"
    assert "ControlChunkExecutor" in executor_module.__all__
    assert "ControlChunkExecutorOptions" in executor_module.__all__
    assert "ControlChunkExecutorPort" in service_module.__all__
    assert "ControlCompletionBoundaryPort" in service_module.__all__
    legacy_name = "Task" + "Executor"
    assert not hasattr(control, legacy_name)
    assert not hasattr(executor_module, legacy_name)
    assert not hasattr(executor_module, f"{legacy_name}Options")
    assert not hasattr(service_module, f"{legacy_name}Port")
    assert control.ArbitrationSnapshot.__module__ == "fastsim.control.executor"
    assert control.ArbitrationWaiterSnapshot.__module__ == "fastsim.control.executor"
    assert control.AuthorityActuationPort.__module__ == "fastsim.control.contracts"
    assert control.validate_chunk_limits.__module__ == "fastsim.control.codec"
    assert control.validate_projection_binding.__module__ == "fastsim.control.projection"
