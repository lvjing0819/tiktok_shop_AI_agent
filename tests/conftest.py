"""Keep integrity keys/checkpoints from test databases out of the user's files."""
import pytest


@pytest.fixture(autouse=True)
def isolated_audit_storage(tmp_path,monkeypatch):
    monkeypatch.setenv('AUDIT_INTEGRITY_DIR',str(tmp_path/'audit-integrity'))
    monkeypatch.delenv('AUDIT_HMAC_KEY',raising=False)
    # A CLI may load .env after the fixture starts. Pin the temporary DB namespace.
    monkeypatch.setenv('AUDIT_DATABASE_ID','')


@pytest.fixture
def independent_reviewer_model(monkeypatch):
    """Isolate the reviewer provider in unrelated executor unit tests.

    Keep the real brief, schema, evidence-reference and fail-closed validation.
    Dedicated completion-review tests exercise the actual provider boundary.
    """
    import json
    from unittest.mock import patch
    from app import completion_review as cr, model, execution_context
    review = cr.review

    def provider(messages, tools):
        assert tools[0]['function']['name'] == 'submit_completion_review'
        packet = json.loads(messages[-1]['content'])['data']
        refs = list(packet['actual_results'])
        execution_context.model_start(2000)
        execution_context.model_end({'total_tokens': 1})
        checks = [{'criterion_id': item['id'], 'verdict': 'passed' if refs else 'insufficient_evidence',
                   'reason': 'Isolated reviewer fixture checks supplied test delivery.',
                   'evidence_refs': refs[:1]} for item in packet['brief']['criteria']]
        return {'tool_calls': [{'function': {'name': 'submit_completion_review',
                'arguments': json.dumps({'summary': 'Offline reviewer test response', 'checks': checks})}}]}

    def isolated_review(*args, **kwargs):
        with patch.object(model, 'message', provider):
            return review(*args, **kwargs)

    monkeypatch.setattr(cr, 'review', isolated_review)
