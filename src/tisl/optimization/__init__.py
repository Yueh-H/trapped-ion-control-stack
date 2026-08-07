"""Deterministic optimization and ideal-equivalence verification."""

from .contracts import (
    SCHEMA_VERSION,
    MetricSnapshot,
    OptimizationPass,
    OptimizationResult,
    PassContext,
    PassTrace,
)
from .control import (
    CONTROL_OPTIMIZATION_SCHEMA,
    ControlOptimizationError,
    ControlOptimizationResult,
    catalog as control_optimizer_catalog,
    optimize_control,
)
from .objectives import ObjectiveError, state_fidelity
from .passes import DEFAULT_PASSES, FoldAdjacentRotations, NormalizeRotations
from .pipeline import (
    DEFAULT_SEED,
    InvalidPassError,
    OptimizationError,
    SemanticRegressionError,
    compile_optimize_simulate,
    optimize_program,
)

__all__ = [
    "DEFAULT_PASSES",
    "DEFAULT_SEED",
    "CONTROL_OPTIMIZATION_SCHEMA",
    "SCHEMA_VERSION",
    "ControlOptimizationError",
    "ControlOptimizationResult",
    "FoldAdjacentRotations",
    "InvalidPassError",
    "MetricSnapshot",
    "NormalizeRotations",
    "ObjectiveError",
    "OptimizationError",
    "OptimizationPass",
    "OptimizationResult",
    "PassContext",
    "PassTrace",
    "SemanticRegressionError",
    "compile_optimize_simulate",
    "control_optimizer_catalog",
    "optimize_control",
    "optimize_program",
    "state_fidelity",
]
