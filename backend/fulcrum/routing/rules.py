from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from fulcrum.prompt_analysis import ComplexityLevel, PromptAnalysis, TaskType


RuleID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")]
ModelID = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\S+:\S+$")]


class RuleModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PreferModel(RuleModel):
    type: Literal["prefer_model"]
    model_id: ModelID
    boost: Annotated[float, Field(strict=True, gt=0, le=1)] = 0.10


class ForceModel(RuleModel):
    type: Literal["force_model"]
    model_id: ModelID


class ExcludeModel(RuleModel):
    type: Literal["exclude_model"]
    model_id: ModelID


class MaxCost(RuleModel):
    type: Literal["max_cost"]
    max_cost_usd: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


RuleAction = Annotated[PreferModel | ForceModel | ExcludeModel | MaxCost, Field(discriminator="type")]


class RuleCondition(RuleModel):
    task_type: TaskType | None = None
    complexity: ComplexityLevel | None = None

    def matches(self, analysis: PromptAnalysis, levels: tuple[ComplexityLevel, ...]) -> bool:
        return (
            (self.task_type is None or self.task_type == analysis.task_type)
            and (self.complexity is None or levels == (self.complexity,))
        )


class RoutingRule(RuleModel):
    id: RuleID
    when: RuleCondition = Field(default_factory=RuleCondition)
    action: RuleAction


class RoutingRules(RuleModel):
    rules: tuple[RoutingRule, ...] = ()

    @model_validator(mode="after")
    def check_unique_ids(self) -> Self:
        ids = {rule.id for rule in self.rules}
        if len(ids) != len(self.rules):
            raise ValueError("Routing rule IDs must be unique within a rule set")
        return self


class SavedRuleSet(RoutingRules):
    id: UUID


@dataclass(frozen=True)
class RuleTrace:
    rule_id: str
    action: RuleAction
    status: Literal["applied", "skipped"]
    message: str


@dataclass(frozen=True)
class RuleEffects:
    matched_rules: tuple[RoutingRule, ...]
    force: RoutingRule | None
    prefer: RoutingRule | None
    excluded: dict[str, tuple[str, ...]]
    max_cost_usd: Decimal | None
    cap_rule_ids: tuple[str, ...]

    def explain(self, boosted: bool) -> tuple[RuleTrace, ...]:
        traces = []
        for rule in self.matched_rules:
            action = rule.action
            if isinstance(action, ForceModel):
                applied = rule == self.force
                message = f"Restricted routing to {action.model_id}." if applied else "An earlier force rule took priority."
            elif isinstance(action, PreferModel):
                applied = rule == self.prefer and boosted
                if self.force is not None:
                    message = "A force rule took priority over preferences."
                elif rule != self.prefer:
                    message = "An earlier preference rule took priority."
                elif applied:
                    message = f"Added {action.boost:g} to the ranking score for {action.model_id}."
                else:
                    message = f"{action.model_id} was ineligible for the preference boost."
            elif isinstance(action, ExcludeModel):
                applied = True
                message = f"Excluded {action.model_id} from routing."
            else:
                applied = rule.id in self.cap_rule_ids
                message = f"Set the estimated cost cap to ${action.max_cost_usd:f}." if applied else "A tighter cost cap took priority."

            traces.append(RuleTrace(rule.id, action, "applied" if applied else "skipped", message))
        return tuple(traces)


def resolve_rules(
    rules: RoutingRules,
    analysis: PromptAnalysis,
    levels: tuple[ComplexityLevel, ...],
    requested_cap: Decimal | None,
) -> RuleEffects:
    matched = tuple(
        rule for rule in rules.rules
        if not analysis.needs_clarification and rule.when.matches(analysis, levels)
    )
    force = None
    prefer = None
    excluded: dict[str, list[str]] = {}
    cap = requested_cap
    for rule in matched:
        action = rule.action
        if isinstance(action, ForceModel) and force is None:
            force = rule
        elif isinstance(action, PreferModel) and prefer is None:
            prefer = rule
        elif isinstance(action, ExcludeModel):
            excluded.setdefault(action.model_id, []).append(rule.id)
        elif isinstance(action, MaxCost):
            cap = action.max_cost_usd if cap is None else min(cap, action.max_cost_usd)

    cap_rule_ids = tuple(
        rule.id for rule in matched
        if isinstance(rule.action, MaxCost) and rule.action.max_cost_usd == cap
    )
    return RuleEffects(
        matched, force, prefer, {model_id: tuple(ids) for model_id, ids in excluded.items()}, cap, cap_rule_ids,
    )
