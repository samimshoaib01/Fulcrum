from uuid import UUID, uuid4

from sqlalchemy import JSON, Column, String, Table, select
from sqlalchemy.engine import Engine

from fulcrum.model_catalog import ModelCatalog
from fulcrum.routing.rules import MaxCost, RoutingRules, SavedRuleSet

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore, workspace_column, workspace_metadata


_rule_sets = Table(
    "routing_rule_sets", workspace_metadata,
    workspace_column(),
    Column("id", String(36), primary_key=True),
    Column("rules", JSON, nullable=False),
)


class UnknownRuleModel(ValueError):
    """A rule references an ID missing from the configured catalog."""


class RoutingRuleStore(WorkspaceStore):
    """Persist ordered rule sets as a single document per routing profile."""

    def __init__(self, engine: Engine, catalog: ModelCatalog, workspace_id: str = LEGACY_WORKSPACE_ID) -> None:
        super().__init__(engine, workspace_id)
        self._catalog = catalog

    def validate_models(self, rules: RoutingRules) -> None:
        for rule in rules.rules:
            action = rule.action
            if not isinstance(action, MaxCost) and action.model_id not in self._catalog.models:
                raise UnknownRuleModel(f"Rule '{rule.id}' references unknown model '{action.model_id}'.")

    def create(self, rules: RoutingRules) -> SavedRuleSet:
        self.validate_models(rules)
        rule_set_id = uuid4()
        with self._transaction() as connection:
            connection.execute(_rule_sets.insert().values(
                workspace_id=self._workspace_id, id=str(rule_set_id), rules=rules.model_dump(mode="json")["rules"],
            ))
        return SavedRuleSet(id=rule_set_id, rules=rules.rules)

    def get(self, rule_set_id: UUID) -> SavedRuleSet | None:
        with self._transaction() as connection:
            document = connection.execute(
                select(_rule_sets.c.rules).where(self._scope(_rule_sets), _rule_sets.c.id == str(rule_set_id))
            ).scalar_one_or_none()
        if document is None:
            return None
        return SavedRuleSet.model_validate({"id": rule_set_id, "rules": document})

    def list(self) -> list[SavedRuleSet]:
        with self._transaction() as connection:
            return [SavedRuleSet.model_validate(row) for row in connection.execute(
                select(_rule_sets.c.id, _rule_sets.c.rules).where(self._scope(_rule_sets)).order_by(_rule_sets.c.id)
            ).mappings()]

    def replace(self, rule_set_id: UUID, rules: RoutingRules) -> SavedRuleSet | None:
        self.validate_models(rules)
        with self._transaction() as connection:
            result = connection.execute(
                _rule_sets.update().where(self._scope(_rule_sets), _rule_sets.c.id == str(rule_set_id)).values(
                    rules=rules.model_dump(mode="json")["rules"],
                )
            )
            if result.rowcount == 0:
                return None
        return SavedRuleSet(id=rule_set_id, rules=rules.rules)
