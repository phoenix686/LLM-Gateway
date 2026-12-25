"""Provision one synthetic demo customer and two sample orders."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from apps.control.auth import password_hash


async def main():
    login = os.environ.get('REFUND_DEMO_LOGIN', '')
    password = os.environ.get('REFUND_DEMO_PASSWORD', '')
    if not 1 <= len(login) <= 128:
        raise ValueError('Invalid synthetic demo login')
    hashed = password_hash(password)
    customer, damaged, cancelled = uuid4(), uuid4(), uuid4()
    engine = create_async_engine(os.environ['DATABASE_URL'])
    try:
        async with engine.begin() as conn:
            await conn.execute(text('''
                INSERT INTO mock_customers (id,login,password_hash) VALUES (:id,:login,:hash)
            '''), {'id': customer, 'login': login, 'hash': hashed})
            for order, status, paid, delivered in (
                (damaged, 'delivered', 12345, datetime.now(timezone.utc) - timedelta(days=1)),
                (cancelled, 'cancelled', 5000, None),
            ):
                await conn.execute(text('''
                    INSERT INTO mock_orders (id,customer_id,status,paid_paise,delivered_at)
                    VALUES (:id,:customer,:status,:paid,:delivered)
                '''), {'id': order, 'customer': customer, 'status': status,
                       'paid': paid, 'delivered': delivered})
    finally:
        await engine.dispose()
    print(f'Synthetic damaged order: {damaged}')
    print(f'Synthetic cancelled order: {cancelled}')


if __name__ == '__main__':
    asyncio.run(main())
