from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKeyConstraint, Index, Integer, String, Table, UniqueConstraint


from .workspace import workspace_column, workspace_metadata
experiments = Table(
    "routing_experiments", workspace_metadata,
    workspace_column(),
    Column("id", String(36), primary_key=True),
    Column("settings", JSON, nullable=False),
    Column("strategy_version", String, nullable=False),
    Column("salt", String(32), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("stopped_at", DateTime(timezone=True)),
    UniqueConstraint("workspace_id", "id"),
)
assignments = Table(
    "routing_experiment_assignments", workspace_metadata,
    workspace_column(),
    Column("experiment_id", String(36), primary_key=True),
    Column("subject_key", String(64), primary_key=True),
    Column("arm_id", String(40), nullable=False),
    ForeignKeyConstraint(["workspace_id", "experiment_id"], ["routing_experiments.workspace_id", "routing_experiments.id"]),
)
exposures = Table(
    "routing_experiment_requests", workspace_metadata,
    workspace_column(),
    Column("request_id", String(36), primary_key=True),
    Column("experiment_id", String(36), nullable=False),
    Column("subject_key", String(64), nullable=False),
    Column("arm_id", String(40), nullable=False),
    Column("grading_sampled", Boolean, nullable=False),
    Column("grade", Boolean),
    Column("elapsed_ms", Integer),
    ForeignKeyConstraint(["workspace_id", "experiment_id"], ["routing_experiments.workspace_id", "routing_experiments.id"]),
    ForeignKeyConstraint(["workspace_id", "request_id"], ["routing_request_history.workspace_id", "routing_request_history.id"]),
)
by_experiment = Index("ix_routing_experiment_requests_experiment", exposures.c.workspace_id, exposures.c.experiment_id)
