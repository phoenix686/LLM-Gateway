"""Tenant-scoped prompt persistence; callers own transactions and authorization."""
import json
import re
from uuid import uuid4

from sqlalchemy import text

from .prompt_rendering import render_prompt

NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
VARIABLE_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')


class PromptNotFound(Exception):
    pass


def validate_template(content, schema):
    """Allow bounded required strings only, with no executable templating."""
    if not isinstance(schema, dict) or set(schema) != {'type', 'properties', 'required', 'additionalProperties'}:
        raise ValueError('Invalid variable schema')
    properties = schema['properties']
    required = schema['required']
    if (schema['type'] != 'object' or schema['additionalProperties'] is not False
            or not isinstance(properties, dict) or len(properties) > 32
            or not isinstance(required, list) or any(not isinstance(name, str) for name in required)
            or len(set(required)) != len(required) or set(required) != set(properties)):
        raise ValueError('Invalid variable schema')
    for name, definition in properties.items():
        if not isinstance(name, str) or not VARIABLE_NAME.fullmatch(name) or not isinstance(definition, dict):
            raise ValueError('Invalid variable schema')
        if set(definition) != {'type', 'maxLength'} or definition['type'] != 'string':
            raise ValueError('Invalid variable schema')
        limit = definition['maxLength']
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 4096:
            raise ValueError('Invalid variable schema')
    render_prompt(content, {name: '' for name in properties}, set(properties))


def render_version(content, schema, variables):
    validate_template(content, schema)
    if not isinstance(variables, dict) or set(variables) != set(schema['properties']):
        raise ValueError('Prompt variables do not match declaration')
    for name, value in variables.items():
        if not isinstance(value, str) or len(value) > schema['properties'][name]['maxLength']:
            raise ValueError('Invalid prompt variable')
    return render_prompt(content, variables, set(schema['properties']))


async def create_template(connection, team_id, name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError('Invalid prompt name')
    template_id = uuid4()
    await connection.execute(text('INSERT INTO prompt_templates (id,team_id,name) VALUES (:id,:team,:name)'),
                             {'id': template_id, 'team': team_id, 'name': name})
    return template_id


async def create_version(connection, team_id, template_id, content, schema, actor):
    validate_template(content, schema)
    if not isinstance(actor, str) or not 1 <= len(actor) <= 128:
        raise ValueError('Invalid actor')
    owned = await connection.execute(text('SELECT id FROM prompt_templates WHERE id=:id AND team_id=:team FOR UPDATE'),
                                     {'id': template_id, 'team': team_id})
    if owned.scalar_one_or_none() is None:
        raise PromptNotFound()
    version = (await connection.execute(text('SELECT COALESCE(MAX(version),0)+1 FROM prompt_versions WHERE template_id=:id'),
                                        {'id': template_id})).scalar_one()
    version_id = uuid4()
    await connection.execute(text('''INSERT INTO prompt_versions
        (id,template_id,version,content,variables_schema,created_by)
        VALUES (:id,:template,:version,:content,CAST(:schema AS JSON),:actor)'''),
        {'id': version_id, 'template': template_id, 'version': version, 'content': content,
         'schema': json.dumps(schema), 'actor': actor})
    return version_id, version


async def promote(connection, team_id, template_id, version, label):
    if not isinstance(label, str) or not NAME.fullmatch(label) or len(label) > 64:
        raise ValueError('Invalid deployment label')
    result = await connection.execute(text('''SELECT v.id FROM prompt_versions v
        JOIN prompt_templates t ON t.id=v.template_id
        WHERE t.team_id=:team AND t.id=:template AND v.version=:version'''),
        {'team': team_id, 'template': template_id, 'version': version})
    version_id = result.scalar_one_or_none()
    if version_id is None:
        raise PromptNotFound()
    await connection.execute(text('''INSERT INTO prompt_deployments(template_id,label,active_version_id)
        VALUES (:template,:label,:version_id) ON CONFLICT (template_id,label) DO UPDATE
        SET active_version_id=EXCLUDED.active_version_id,updated_at=CURRENT_TIMESTAMP'''),
        {'template': template_id, 'label': label, 'version_id': version_id})


async def resolve(connection, team_id, name, version):
    if isinstance(version, int) and not isinstance(version, bool) and version > 0:
        where = 'v.version=:version'
        params = {'version': version}
        join = ''
    elif isinstance(version, str) and NAME.fullmatch(version) and len(version) <= 64:
        where = 'd.label=:label'
        params = {'label': version}
        join = 'JOIN prompt_deployments d ON d.template_id=t.id AND d.active_version_id=v.id'
    else:
        raise ValueError('Invalid prompt version')
    query = f'''SELECT v.id,v.version,v.content,v.variables_schema FROM prompt_templates t
        JOIN prompt_versions v ON v.template_id=t.id {join}
        WHERE t.team_id=:team AND t.name=:name AND {where}'''
    result = await connection.execute(text(query), {'team': team_id, 'name': name, **params})
    row = result.mappings().one_or_none()
    if row is None:
        raise PromptNotFound()
    return dict(row)
