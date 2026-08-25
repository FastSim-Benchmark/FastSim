"""Human-first configuration compiler boundary."""

from fastsim.diagnostics import ConfigCompileError, Diagnostic
from fastsim.plan import (
    CompiledObservationDemand,
    CompiledRun,
    ExecutionPlan,
    FrozenDict,
    LockVerification,
    ScenarioPlan,
)
from fastsim.plan.documents import (
    MAX_RAW_DOCUMENT_BYTES,
    TextDocumentError,
    decode_bounded_utf8_document,
    ensure_bounded_utf8_document,
    read_bounded_utf8_document,
    read_bounded_utf8_stream,
)

from .codecs import (
    ConfigFormat,
    dump_config,
    infer_config_format,
    load_config_file,
    load_config_text,
    normalize_config_mapping,
    validate_config_mapping,
    write_config_file,
)
from .compiler import AUTHORING_SCHEMA, EFFECTIVE_SCHEMA, LOCK_SCHEMA, ConfigCompiler
from .config_components import (
    CONFIG_COMPONENT_KIND,
    CONFIG_COMPONENT_LOCK_SCHEMA,
    CONFIG_COMPONENT_SEMANTICS_SCHEMA,
    CONFIG_PRESET_KIND,
    CONFIG_PRESET_SEMANTICS_SCHEMA,
    PLUGIN_CONFIGURATION_LOCK_SCHEMA,
    PLUGIN_CONFIGURATION_SCHEMA,
)
from .project import PROJECT_FILE, PROJECT_FILES, ProjectContext, discover_project, load_project
from .registry import (
    COMPONENT_SCHEMA,
    PLUGIN_COMPONENT_SCHEMA,
    PROJECT_SCHEMA,
    REGISTRY_INDEX_SCHEMA,
    ComponentManifest,
    ComponentRegistry,
    ManifestSelection,
)
from .scenario import SCENARIO_PLAN_SCHEMA, materialize_run
from .uri import ComponentReference, ComponentVersion

__all__ = (
    "AUTHORING_SCHEMA",
    "COMPONENT_SCHEMA",
    "CONFIG_COMPONENT_KIND",
    "CONFIG_COMPONENT_LOCK_SCHEMA",
    "CONFIG_COMPONENT_SEMANTICS_SCHEMA",
    "CONFIG_PRESET_KIND",
    "CONFIG_PRESET_SEMANTICS_SCHEMA",
    "EFFECTIVE_SCHEMA",
    "LOCK_SCHEMA",
    "MAX_RAW_DOCUMENT_BYTES",
    "PLUGIN_COMPONENT_SCHEMA",
    "PLUGIN_CONFIGURATION_LOCK_SCHEMA",
    "PLUGIN_CONFIGURATION_SCHEMA",
    "PROJECT_FILE",
    "PROJECT_FILES",
    "PROJECT_SCHEMA",
    "REGISTRY_INDEX_SCHEMA",
    "SCENARIO_PLAN_SCHEMA",
    "CompiledObservationDemand",
    "CompiledRun",
    "ComponentManifest",
    "ComponentReference",
    "ComponentRegistry",
    "ComponentVersion",
    "ConfigCompileError",
    "ConfigCompiler",
    "ConfigFormat",
    "Diagnostic",
    "ExecutionPlan",
    "FrozenDict",
    "LockVerification",
    "ManifestSelection",
    "ProjectContext",
    "ScenarioPlan",
    "TextDocumentError",
    "decode_bounded_utf8_document",
    "discover_project",
    "dump_config",
    "ensure_bounded_utf8_document",
    "infer_config_format",
    "load_config_file",
    "load_config_text",
    "load_project",
    "materialize_run",
    "normalize_config_mapping",
    "read_bounded_utf8_document",
    "read_bounded_utf8_stream",
    "validate_config_mapping",
    "write_config_file",
)
