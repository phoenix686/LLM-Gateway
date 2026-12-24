"""Durable, tenant-scoped evaluation setup and result projection."""
import json
from uuid import uuid4

from sqlalchemy import text


class EvaluationNotFound(Exception):
    pass


async def create_dataset(conn, team_id, name, cases):
    # Serialize version allocation without relying on process-local locks.
    team = (await conn.execute(text('SELECT id FROM teams WHERE id=:id FOR UPDATE'),
                               {'id': team_id})).scalar_one_or_none()
    if team is None:
        raise EvaluationNotFound()
    version = (await conn.execute(text('''SELECT COALESCE(MAX(version),0)+1 FROM eval_datasets
        WHERE team_id=:team AND name=:name'''), {'team': team_id, 'name': name})).scalar_one()
    dataset_id = uuid4()
    await conn.execute(text('INSERT INTO eval_datasets(id,team_id,name,version,sealed) VALUES (:id,:team,:name,:version,false)'),
                       {'id': dataset_id, 'team': team_id, 'name': name, 'version': version})
    for ordinal, case in enumerate(cases):
        await conn.execute(text('''INSERT INTO eval_cases(id,dataset_id,ordinal,category,input,expected)
            VALUES (:id,:dataset,:ordinal,:category,CAST(:input AS JSON),CAST(:expected AS JSON))'''),
            {'id': uuid4(), 'dataset': dataset_id, 'ordinal': ordinal, 'category': case['category'],
             'input': json.dumps(case['input'], allow_nan=False), 'expected': json.dumps(case['expected'], allow_nan=False)})
    await conn.execute(text('UPDATE eval_datasets SET sealed=true WHERE id=:id'), {'id': dataset_id})
    return dataset_id, version


async def create_run(conn, team_id, dataset_id, prompt_ids, model_ids):
    if len(prompt_ids) != 2 or len(set(prompt_ids)) != 2 or len(model_ids) != 2 or len(set(model_ids)) != 2:
        raise ValueError('Two distinct prompt versions and models required')
    dataset = (await conn.execute(text('SELECT id FROM eval_datasets WHERE id=:id AND team_id=:team AND sealed=true'),
                                  {'id': dataset_id, 'team': team_id})).scalar_one_or_none()
    if dataset is None:
        raise EvaluationNotFound()
    for prompt in prompt_ids:
        exists = (await conn.execute(text('''SELECT v.id FROM prompt_versions v
            JOIN prompt_templates t ON t.id=v.template_id WHERE v.id=:id AND t.team_id=:team'''),
            {'id': prompt, 'team': team_id})).scalar_one_or_none()
        if exists is None:
            raise EvaluationNotFound()
    for model in model_ids:
        exists = (await conn.execute(text('SELECT id FROM models WHERE id=:id AND enabled=true'),
                                     {'id': model})).scalar_one_or_none()
        if exists is None:
            raise EvaluationNotFound()
    cases = (await conn.execute(text('SELECT id FROM eval_cases WHERE dataset_id=:id ORDER BY ordinal'),
                                {'id': dataset_id})).scalars().all()
    if not cases:
        raise ValueError('Dataset must contain cases')
    run_id = uuid4()
    await conn.execute(text('INSERT INTO eval_runs(id,team_id,dataset_id) VALUES (:id,:team,:dataset)'),
                       {'id': run_id, 'team': team_id, 'dataset': dataset_id})
    for case in cases:
        for prompt in prompt_ids:
            for model in model_ids:
                await conn.execute(text('''INSERT INTO eval_results(id,run_id,case_id,prompt_version_id,model_id)
                    VALUES (:id,:run,:case,:prompt,:model)'''),
                    {'id': uuid4(), 'run': run_id, 'case': case, 'prompt': prompt, 'model': model})
    return run_id, len(cases) * 4
