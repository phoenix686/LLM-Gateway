"""Provision one administrator from private environment variables; never print secrets."""
import asyncio
import os
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import password_hash


async def main():
    login = os.environ.get('CONTROL_ADMIN_LOGIN', '')
    password = os.environ.get('CONTROL_ADMIN_PASSWORD', '')
    role = os.environ.get('CONTROL_ADMIN_ROLE', 'admin')
    raw_team = os.environ.get('CONTROL_ADMIN_TEAM_ID')
    if not 1 <= len(login) <= 128 or role not in ('admin', 'viewer'):
        raise ValueError('Invalid administrator configuration')
    team = UUID(raw_team) if raw_team else None
    hashed = password_hash(password)
    engine = create_async_engine(os.environ['DATABASE_URL'])
    try:
        async with engine.begin() as conn:
            await conn.execute(text('''INSERT INTO control_admins(id,login,password_hash,role,team_id)
                VALUES (:id,:login,:password_hash,:role,:team)'''),
                {'id': uuid4(), 'login': login, 'password_hash': hashed, 'role': role, 'team': team})
    finally:
        await engine.dispose()
    print('Administrator created')


if __name__ == '__main__':
    asyncio.run(main())
