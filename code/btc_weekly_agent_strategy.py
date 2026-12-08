import json
import math
from fractions import Fraction


STRATEGY_VERSION = "btc_weekly_agent_three_factor_long_flat_v1"
FEATURE_NAMES = ("A", "B", "C")
WEIGHT_VALUES = (-2, -1, 0, 1, 2)
PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": {
        "weights": {
            "type": "object",
            "properties": {
                name: {"type": "integer", "enum": list(WEIGHT_VALUES)}
                for name in FEATURE_NAMES
            },
            "required": list(FEATURE_NAMES),
            "additionalProperties": False,
        }
    },
    "required": ["weights"],
    "additionalProperties": False,
}


def proposal_prompt(factor_definitions):
    if not isinstance(factor_definitions, dict) or set(factor_definitions) != set(FEATURE_NAMES):
        raise ValueError("Provide factor definitions for A, B, and C")
    if any(not isinstance(value, str) or not value.strip() for value in factor_definitions.values()):
        raise ValueError("Every factor definition must be nonempty text")
    definitions = {name: factor_definitions[name].strip() for name in FEATURE_NAMES}
    return (
        "Propose one fixed BTCUSDT spot weekly long-or-flat signal using only the factor definitions below. "
        "Choose one signed integer weight from −2 through 2 for each factor A, B, and C. "
        "At least one weight must be nonzero. Each input will be standardized using training-only statistics. "
        "The score is the weighted sum of those inputs divided by the sum of absolute weights. "
        "Positive scores give a target position of 1 (long). Other scores give 0 (flat). "
        "The weights stay fixed across weeks. Use the definitions and economic reasoning without any market observations, "
        "evaluation outcomes, external sources, or additional factors. "
        "Return only one JSON object with a single key weights, containing exactly A, B, and C. "
        f"Factor definitions: {json.dumps(definitions, ensure_ascii=False)}"
    )


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate proposal field")
    return result


def _validated_weights(proposal):
    if not isinstance(proposal, dict) or set(proposal) != {"weights"}:
        raise ValueError("Proposal must contain exactly one weights object")
    weights = proposal["weights"]
    if not isinstance(weights, dict) or set(weights) != set(FEATURE_NAMES):
        raise ValueError("Weights must contain exactly A, B, and C")
    if any(type(weight) is not int or weight not in WEIGHT_VALUES for weight in weights.values()):
        raise ValueError("Each factor weight must be an integer from -2 to 2")
    if not any(weights.values()):
        raise ValueError("At least one factor weight must be nonzero")
    return {name: weights[name] for name in FEATURE_NAMES}


def parse_proposal(raw_json):
    if not isinstance(raw_json, str) or len(raw_json) > 512:
        raise ValueError("Expected a strategy proposal JSON string of at most 512 characters")
    proposal = json.loads(raw_json, object_pairs_hook=_unique_fields)
    return {"weights": _validated_weights(proposal)}


def evaluate_strategy(proposal, standardized_features):
    weights = _validated_weights(proposal)
    if not isinstance(standardized_features, dict) or set(standardized_features) != set(FEATURE_NAMES):
        raise ValueError("Standardized inputs must contain exactly A, B, and C")
    for feature in standardized_features.values():
        if type(feature) not in (int, float):
            raise ValueError("Standardized inputs must be finite numbers")
        try:
            finite = math.isfinite(feature)
        except OverflowError as error:
            raise ValueError("Standardized inputs must be finite numbers") from error
        if not finite:
            raise ValueError("Standardized inputs must be finite numbers")
    weight_total = sum(abs(weight) for weight in weights.values())
    weighted_sum = sum(weights[name] * Fraction(standardized_features[name]) for name in FEATURE_NAMES)
    score = float(weighted_sum / weight_total)
    return {"score": score, "target_position": int(score > 0)}
