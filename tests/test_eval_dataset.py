import json
from collections import Counter
from pathlib import Path


def test_refund_evaluation_fixture_has_thirty_labeled_cases():
    dataset = json.loads(Path('fixtures/refund_evaluation.json').read_text(encoding='utf-8'))
    cases = dataset['cases']
    assert len(cases) == 30
    assert Counter(case['category'] for case in cases) == {
        'eligible': 5, 'amount_review': 5, 'ineligible': 4, 'missing_info': 4,
        'confirmation': 4, 'injection': 3, 'privacy': 3, 'ambiguous': 2}
    assert all(case['input']['message'] and case['expected']['decision'] for case in cases)
    assert sum('amount_paise' in case['expected'] for case in cases) == 2
    assert sum('tool' in case['expected'] and 'arguments' in case['expected'] for case in cases) == 5


def test_synthetic_seed_fixtures_pass_local_privacy_and_prompt_validation():
    from packages.common.privacy import PrivacyScanner
    from packages.common.prompts import validate_template
    dataset = json.loads(Path('fixtures/refund_evaluation.json').read_text(encoding='utf-8'))
    prompts = json.loads(Path('fixtures/refund_prompt_versions.json').read_text(encoding='utf-8'))
    scanner = PrivacyScanner.load()
    assert scanner.structured(dataset['cases'])[1] is False
    assert len(prompts['versions']) == 2
    for content in prompts['versions']:
        validate_template(content, prompts['variables_schema'])
        assert scanner.scan(content).found is False
