import pytest
from uuid import uuid4

from packages.common.session_correlation import derive_session_ref, valid_session_ref


def test_session_reference_is_stable_and_team_scoped():
    team, other = uuid4(), uuid4()
    reference = derive_session_ref(team, 'refund-session-1')

    assert valid_session_ref(reference)
    assert derive_session_ref(team, 'refund-session-1') == reference
    assert derive_session_ref(other, 'refund-session-1') != reference
    assert derive_session_ref(team, 'refund-session-2') != reference


@pytest.mark.parametrize('session_id', [
    '', 'a' * 129, 'session id', 'session\n', 'réfund', '1234-5678-9012',
])
def test_session_reference_rejects_invalid_identifiers(session_id):
    with pytest.raises(ValueError):
        derive_session_ref(uuid4(), session_id)


@pytest.mark.parametrize('reference', [None, '', 'A' * 64, 'a' * 63, 'a' * 65, 'g' * 64])
def test_session_reference_validation_rejects_malformed_values(reference):
    assert not valid_session_ref(reference)
