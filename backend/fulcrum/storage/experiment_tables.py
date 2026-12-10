from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Index, Integer, MetaData, String, Table


metadata = MetaData()
experiments = Table(
    "routing_experiments", metadata,
    Column("id", String(36), primary_key=True),
    Column("settings", JSON, nullable=False),
    Column("strategy_version", String, nullable=False),
    Column("salt", String(32), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("stopped_at", DateTime(timezone=True)),
)
assignments = Table(
    "routing_experiment_assignments", metadata,
    Column("experiment_id", ForeignKey(experiments.c.id), primary_key=True),
    Column("subject_key", String(64), primary_key=True),
    Column("arm_id", String(40), nullable=False),
)
exposures = Table(
    "routing_experiment_requests", metadata,
    Column("request_id", String(36), primary_key=True),
    Column("experiment_id", ForeignKey(experiments.c.id), nullable=False),
    Column("subject_key", String(64), nullable=False),
    Column("arm_id", String(40), nullable=False),
    Column("grading_sampled", Boolean, nullable=False),
    Column("grade", Boolean),
    Column("elapsed_ms", Integer),
)
by_experiment = Index("ix_routing_experiment_requests_experiment", exposures.c.experiment_id)
