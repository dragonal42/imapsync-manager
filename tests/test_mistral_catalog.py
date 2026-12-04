import pytest
import ai_quotas
from test_tenants import env, client


def test_pdf_mistral_limits_are_enforced_without_raising_lower_limits():
    values = {'mistral_rps': 10, 'mistral_tpm': 20000}
    effective = ai_quotas.effective_settings('Mistral', 'zai-glm-5-3-flash', values)
    assert effective['mistral_rps'] == 1 and effective['mistral_tpm'] == 6666
    low = {'mistral_rps': .2, 'mistral_tpm': 1000}
    assert ai_quotas.effective_settings('Mistral', 'zai-glm-5-3-flash', low) == low
    assert ai_quotas.effective_settings('Mistral', 'custom-model', values) == values
    assert ai_quotas.effective_settings('Gemini', 'zai-glm-5-3-flash', values) == values
    assert values['mistral_rps'] == 10
    assert ai_quotas.effective_settings('Mistral', 'deepseek-v4-1-flash-1017', values)['mistral_tpm'] == 20000


def test_catalog_available_and_custom_model_preserved(env):
    browser = client('alice@example.com')
    assert browser.post('/ai/settings', data={'mistral_model':'custom-private-model'}).status_code == 303
    page = browser.get('/ai/settings').text
    assert 'custom-private-model' in page and 'zai-glm-5-3-flash' in page
    assert 'mistral-preset' in page and 'mistral_settings.js' in page
    rows = ai_quotas.MISTRAL_CATALOG['models']
    assert len({row['id'] for row in rows}) == len(rows)
