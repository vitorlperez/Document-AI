# Busca sem acento — runbook (ADR-0025: expand, trigger, backfill, leitura com fallback)

Escopo: migração `20261205_0044_search_unaccent_expand`, trigger de dual-write, `scripts/backfill_search_vector_v2.py` e a leitura de `RetrievalService.search` (MCP `search`, `/v1/search`, `/organizations/{id}/search`). Fora do escopo: o *contract* (drop de `search_vector`, fallback e rota de `api/ingestion.py`), ≥ 7 dias depois do backfill (ADR-0014), e a busca híbrida (R3).

## Pré-requisitos por ambiente

- `CREATE EXTENSION unaccent` é *trusted* desde o PG13: o dono do banco cria sem superuser. Disponibilidade local não prova permissão no destino.
- Conferência (Railway, **antes do merge**): `SELECT name, installed_version FROM pg_available_extensions WHERE name = 'unaccent';` e `SELECT has_database_privilege(current_user, current_database(), 'CREATE');`.
- Sem o privilégio: criar a extensão uma vez como dono do banco (`CREATE EXTENSION unaccent SCHEMA public;`, sempre em `public`: a config usa `public.unaccent` e o `IF NOT EXISTS` não move extensão de outro schema); o `IF NOT EXISTS` da migração segue.
- Extensão indisponível: plano B da ADR-0025 (função `public.arquivio_fold` com `translate`, mesma coluna e trigger). Trocar depois do backfill exige refazê-lo (zerar v2 em lotes e rodar o script).

## Sequência

1. Backup (`pg_dump`) e teste de restauração em homologação.
2. Deploy: o pre-deploy roda `alembic upgrade head`. A 0044 cria extensão, config `public.arquivio`, coluna `search_vector_v2` nula (só metadado, sem reescrever), trigger e o índice GIN `CONCURRENTLY` (a coluna está nula, então o índice nasce vazio e sem bloquear escrita). `lock_timeout` de 5 s: se estourar, repita o deploy. Todos os passos antes do `CREATE INDEX CONCURRENTLY` são idempotentes: se o índice falhar (cancelamento, timeout, transação longa) a versão fica em 0043 com o resto já gravado, e repetir o deploy reaplica a 0044 sem erro. Se sobrar um índice `INVALID` (passo 6), faça `DROP INDEX CONCURRENTLY IF EXISTS ix_document_chunks_search_vector_v2;` e repita o deploy: o `IF NOT EXISTS` não recria índice inválido.
3. A partir do deploy, todo chunk novo ou com `search_text` alterado ganha v2 pelo trigger. A leitura já usa v2 e, para linhas com v2 nula, cai em `search_vector` (`'simple'`, com acento), então nada some da busca durante o backfill.
4. Backfill em lotes, retomável e idempotente, sem custo de API:
   `cd backend && python -m scripts.backfill_search_vector_v2 --batch 1000 --sleep 0.2`
   (`--max-batches N` para na metade; rode de novo para continuar). Um commit por lote, paginação por chave (`id > último id do lote`, sem reler linhas já preenchidas) e `FOR UPDATE SKIP LOCKED`; linhas travadas por outra transação ficam para a próxima execução (repita até o passo 5 dar 0). A imagem não copia `scripts/`: rode de um checkout com a `DATABASE_URL` de produção (`railway run` ou shell do host do worker).
5. Fim do backfill: `SELECT count(*) FROM document_chunks WHERE search_vector_v2 IS NULL;` = 0.
6. Índice válido: `SELECT indisvalid FROM pg_index WHERE indexrelid = 'ix_document_chunks_search_vector_v2'::regclass;` = `t`. Se `f` (CONCURRENTLY interrompido): `DROP INDEX CONCURRENTLY IF EXISTS ix_document_chunks_search_vector_v2;` e recriar com `CREATE INDEX CONCURRENTLY ix_document_chunks_search_vector_v2 ON document_chunks USING gin (search_vector_v2);`.
7. Paridade: `pytest -m postgres tests/integration/test_search_gold_postgres.py` (golden set: nenhuma tag abaixo do baseline) e uma busca real sem acento ("relatorio") achando "relatório".

## Rollback

- Leitura: reverter o deploy do código (a coluna antiga segue íntegra e é a única fonte do código anterior).
- Esquema: `alembic downgrade 20261024_0043` remove índice, trigger, função, coluna, config e `DROP EXTENSION unaccent` (sem CASCADE: falha alto se outro objeto depender dela; nesse caso, remova a dependência antes). O downgrade apaga `unaccent` mesmo que ela já existisse antes da 0044 (por exemplo criada à mão pelo dono do banco); nesse caso, recrie com `CREATE EXTENSION unaccent SCHEMA public;`. O downgrade usa `lock_timeout` de 5 s: se estourar, repita.

## Contract (futuro, ≥ 7 dias de observação)

Drop de `search_vector` e de `ix_document_chunks_search_vector`; `knowledge/search.py` passa a ler v2 (pré-requisito: migrar ou cortar `POST /workspace-folders/{id}/search`); sai o fallback de `retrieval.py`.

## Evidência de execução

Registrada na entrega da esteira (`.herdr/lanes/busca-melhor/runs/implementar-busca-sem-acento.md`): ciclo base → head → base em `pgvector/pgvector:pg16` descartável, backfill com `batch=1`, golden set antes/depois.
