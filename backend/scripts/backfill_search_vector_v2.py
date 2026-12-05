"""Backfill retomável de ``document_chunks.search_vector_v2`` (ADR-0025), sem chamada de API.

Usa o mesmo ``to_tsvector('public.arquivio', search_text)`` do trigger. O UPDATE não toca ``search_text``, então o
trigger não dispara. ``search_vector_v2 IS NULL`` quer dizer exatamente "ainda não migrado" (``search_text`` é NOT NULL).
"""
import argparse
import time
from uuid import UUID

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import build_engine


def backfill(engine, *, batch=1000, sleep_seconds=0.2, max_batches=None):
    if batch <= 0 or sleep_seconds < 0 or (max_batches is not None and max_batches < 0):
        raise ValueError('batch must be positive; sleep and max_batches must be nonnegative')
    total = batches = 0
    last_id = UUID(int=0)  # keyset: cada lote começa depois do anterior, sem reler as linhas já preenchidas
    while max_batches is None or batches < max_batches:
        with engine.begin() as connection:
            rows = connection.execute(text('''
                UPDATE document_chunks
                SET search_vector_v2 = to_tsvector('public.arquivio'::regconfig, search_text)
                WHERE id IN (
                    SELECT id FROM document_chunks
                    WHERE search_vector_v2 IS NULL AND id > :last_id
                    ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED)
                RETURNING id
            '''), {'batch': batch, 'last_id': last_id}).scalars().all()
        count = len(rows)
        if count == 0:
            break
        last_id = max(rows)
        total += count
        batches += 1
        time.sleep(sleep_seconds)
    return total


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', type=int, default=1000)
    parser.add_argument('--sleep', type=float, default=0.2)
    parser.add_argument('--max-batches', type=int, default=None)
    args = parser.parse_args()
    print(backfill(build_engine(get_settings()), batch=args.batch, sleep_seconds=args.sleep,
                   max_batches=args.max_batches))
