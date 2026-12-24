"""Preview or create the fixed synthetic evaluation dataset and prompt pair."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from packages.common.privacy import PrivacyScanner, PrivacyUnavailable
from packages.common.prompts import validate_template


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--team', type=UUID, required=True)
    parser.add_argument('--apply', action='store_true')
    options = parser.parse_args()
    dataset = json.loads(Path('fixtures/refund_evaluation.json').read_text(encoding='utf-8'))
    prompts = json.loads(Path('fixtures/refund_prompt_versions.json').read_text(encoding='utf-8'))
    if len(dataset['cases']) != 30 or len(prompts['versions']) != 2:
        raise ValueError('Invalid fixture size')
    scanner = await asyncio.to_thread(PrivacyScanner.load)
    _, found = await asyncio.to_thread(scanner.structured, dataset['cases'])
    if found:
        raise PrivacyUnavailable('Fixture contains recognized sensitive information')
    for content in prompts['versions']:
        validate_template(content, prompts['variables_schema'])
        if (await asyncio.to_thread(scanner.scan, content)).found:
            raise PrivacyUnavailable('Prompt contains recognized sensitive information')
    if not options.apply:
        print('Dry run: 30 synthetic cases and two prompt versions validated')
        return
    url = os.environ.get('CONTROL_INTERNAL_URL', 'http://127.0.0.1:8001')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', 'localhost', '::1', 'control')
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ValueError('Control URL must identify the local control service')
    token = os.environ.get('CONTROL_SESSION_TOKEN', '')
    if not token.startswith('tc_') or len(token) > 128:
        raise ValueError('A local administrator session is required')
    async with httpx.AsyncClient(base_url=url, timeout=30, headers={'Authorization': 'Bearer ' + token}) as client:
        async def post(path, body):
            response = await client.post(path, json=body)
            if response.status_code != 200:
                raise RuntimeError('Control-plane seed request failed; prior steps may have been saved')
            return response.json()
        template = await post('/api/admin/prompts', {'team_id': str(options.team), 'name': prompts['name']})
        versions = []
        for content in prompts['versions']:
            row = await post('/api/admin/prompts/' + template['id'] + '/versions',
                             {'content': content, 'variables_schema': prompts['variables_schema']})
            versions.append(row['id'])
        row = await post('/api/admin/eval/datasets', {'team_id': str(options.team),
                         'name': dataset['name'], 'cases': dataset['cases']})
    print(json.dumps({'dataset_version_id': row['id'], 'dataset_version': row['version'],
                      'prompt_version_ids': versions, 'case_count': len(dataset['cases'])}))


if __name__ == '__main__':
    asyncio.run(main())
