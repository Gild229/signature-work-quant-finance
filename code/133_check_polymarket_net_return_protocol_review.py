import argparse
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path


PROJECT = Path.home() / 'Documents/ChatGPT/SW'
DEFAULT_CONFIG = PROJECT / 'configs/polymarket_net_return_protocol_review_v0_1.json'
ENDPOINT = 'net_strategy_return_after_costs'
SCHEMA = 'polymarket_net_return_protocol_review_v1'
FIELDS = (
    'research_question_and_comparator_roles',
    'comparable_method_rules',
    'cohort_and_information_clocks',
    'capital_costs_and_execution',
    'exit_and_cash_recognition',
    'evaluation_and_uncertainty',
)


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def load(path):
    return json.loads(path.read_bytes())


def sha256(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def validate_review(config, current):
    require(config['schema'] == SCHEMA and config['status'] == 'awaiting_student_review',
            'Expected a draft review document')
    require(config['title'] == current['title'], 'Proposal title differs from the current project record')
    require(config['primary_endpoint_direction'] == current['december_submission_readiness']['primary_endpoint_direction'] == ENDPOINT,
            'This draft is bound to the confirmed after-cost net-return direction')
    require(config['submission_ready_target_local'] == current['december_submission_readiness']['submission_ready_target_local']
            and config['final_manuscript_target_month'] == current['final_target_month'],
            'Milestones differ from the current project record')
    require(config['formal_protocol_frozen'] is False and config['no_paid_apis'] is True and config['no_brokerage_orders'] is True,
            'A draft review document does not freeze the protocol or expand permissions')
    require(config['data_path'] is None or config['data_path'] in config['data_path_options'],
            'Unknown data path')
    definitions = config['student_defined_fields']
    require(set(definitions) == set(FIELDS), 'Missing or unrecognized student-defined research fields')
    for row in definitions.values():
        require(set(row) == {'question', 'answer'} and isinstance(row['question'], str) and row['question'].strip(),
                'Each field needs a concrete review question')
        require(row['answer'] is None or type(row['answer']) is str and row['answer'].strip(),
                'Leave unanswered choices null, or record the decision explicitly')
    return [field for field in FIELDS if definitions[field]['answer'] is None]


def collect_evidence(root, config):
    bindings = {}
    for key, name in config['source_files'].items():
        path = (root / name).resolve()
        require(path.is_relative_to(root.resolve()), 'A review source must be inside the project evidence or configuration')
        bindings[key] = (load(path), {'path': name, 'sha256': sha256(path)})

    def evidence(label):
        return bindings[label][0]

    preflight = evidence('historical_event_preflight')
    exposure = evidence('later_catalog_exposure')
    lineage = evidence('date_access_lineage')
    historical_terms = evidence('historical_execution_terms')
    current_terms = evidence('live_metadata_sample')
    pilot = evidence('development_method_outputs')
    observer = evidence('causal_observer_view')
    harness = evidence('integrated_artificial_cash_harness')
    kalman = evidence('matched_kalman_bridge')
    uncertainty = evidence('event_uncertainty_interface')
    redemption = evidence('deployed_redemption_mechanism')
    source_domain = evidence('proposal_input_compatibility')
    require(preflight['development_only'] and preflight['formal_protocol_frozen'] is False
            and historical_terms['model_calls'] == 0,
            'Unexpected historical development receipt role')
    require(len(preflight['events']) == exposure['original_chain_rule_date_groups'],
            'The bound original-chain date count disagrees with the four-date preflight')
    require(sum(item['conditions'] for item in preflight['events']) == historical_terms['conditions'] == redemption['condition_count'],
            'The execution and settlement receipts cover different condition counts')
    require(source_domain['polymarket_development_conditions'] == historical_terms['conditions']
            and source_domain['fits_or_forecasts'] == 0,
            'The proposal input audit does not match this development cohort')
    return {
        'known_development_groups_explicitly_enumerated_in_four_date_preflight': len(preflight['known_development_groups_lower_bound']),
        'date_access_register_rows': lineage['date_rows'],
        'project_dates_with_attested_outcome_label_audit': lineage['outcome_label_audit_dates'],
        'public_result_context_dates_without_attested_exact_labels': lineage['public_result_context_dates_without_attested_exact_labels'],
        'holdout_designated_in_access_register': lineage['holdout_designated_dates'],
        'catalogue_dates_with_matching_rule_text': exposure['gamma_exact_rule_date_groups'],
        'catalogue_conditions_with_matching_rule_text': exposure['gamma_exact_rule_condition_identities'],
        'exact_original_chain_rule_event_dates': exposure['original_chain_rule_date_groups'],
        'historical_quote_pair_coordinates': historical_terms['paired_archive_quote_coordinates'],
        'historical_quote_coordinates_with_admissible_terms': historical_terms['quote_coordinates_with_admissible_execution_parameters'],
        'historical_events_with_authenticated_fixed_time_arrival': preflight['events_with_authenticated_fixed_time_arrival'],
        'public_example_complete_current_execution_term_sets': current_terms['complete_observed_current_execution_parameter_sets'],
        'paired_development_output_rows_not_formally_scored': pilot['both_outputs_valid'] if not pilot['scoring_performed'] else None,
        'proposal_feature_classes_audited': source_domain['proposal_feature_classes_audited'],
        'verified_spot_covariate_packets_at_event_cutoffs': source_domain['verified_matching_spot_covariate_packets_at_event_cutoffs'],
        'nov21_24_matched_kalman_live_data_model_fits': kalman['observed_market_model_fits'],
        'causal_book_view_nonresearch_example_checks': observer['nonresearch_example_checks'],
        'standard_redemption_route_bound_condition_count': redemption['standard_root_deployment_compatible_conditions'],
        'read_actual_redemptions_or_cash_credits': redemption['actual_redemption_calls_or_cash_credits_read'],
        'integrated_artificial_checks': harness['integration_checks_passed'],
        'event_uncertainty_artificial_checks': uncertainty['artificial_checks_passed'],
    }, {key: info for key, (_, info) in bindings.items()}


def report(root, config_path):
    config = load(config_path)
    pending = validate_review(config, load(root / 'configs/current_research_scope.json'))
    verified, sources = collect_evidence(root, config)
    return {
        'status': 'draft_review_inventory_verified',
        'recorded_at_utc': datetime.now(UTC).isoformat(),
        'review_template_sha256': sha256(config_path),
        'runner_sha256': sha256(Path(__file__)),
        'endpoint_direction': config['primary_endpoint_direction'],
        'data_path': config['data_path'],
        'student_choices_open': pending,
        'student_review_evidence_recorded_in_template': config['design_review_evidence'] is not None,
        'formal_protocol_frozen': False,
        'verified_receipt_summary': verified,
        'source_bindings': sources,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    receipt = report(PROJECT, args.config)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    stage = args.output.with_suffix('.tmp')
    stage.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + '\n')
    stage.replace(args.output)
    print(f"{len(receipt['student_choices_open'])} protocol choices awaiting student input")


if __name__ == '__main__':
    main()
