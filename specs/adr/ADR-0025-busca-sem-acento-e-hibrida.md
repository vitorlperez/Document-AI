# ADR-0025: Busca sem acento (expand) e busca híbrida RRF

- **Status:** Proposto (fatia A implementada: R1 + R2; R3 híbrida em fatia posterior)
- **Data:** 2026-12-05
- **Decisor:** produto (usuário), decisões de 2026-12-05: busca só sem acento (sem stemming), semântica no MCP aceita, gasto de ai-eval mínimo.
- **Relaciona-se com:** ADR-0014 (expand/contract, 7 dias + dump), ADR-0024.
- **Base de código:** main em 1ff653b3.

## Contexto

O MCP `search`, `/v1/search` e `/organizations/{id}/search` usam `RetrievalService.search`, que consulta `document_chunks.search_vector` (`to_tsvector('simple', search_text)`, coluna gerada da migração 0006). Resultado: "relatorio" não acha "relatório", e não há busca por significado. O chat **não** usa esse caminho (`questions.py` tem pontuação própria), e `POST /workspace-folders/{id}/search` (`api/ingestion.py` → `search.py`) segue lendo `search_vector`.

## Decisão

1. **Golden set sintético sem LLM (R1).** `backend/tests/eval/search_gold/{corpus,cases,baseline}.json`, gate `-m postgres` (`tests/integration/test_search_gold_postgres.py`, já coletado pelo CI). Métricas por tag (`accent|exact|semantic|negative`): recall@10 e MRR; `negative` mede a fração de consultas que voltam vazias. O teste falha se uma tag ficar abaixo do baseline; subir o baseline é um commit consciente, junto da melhoria. Corpus 100% sintético.
2. **Expand, sem reescrever a tabela (R2a).** Migração `20261205_0044`: extensão `unaccent`, configuração `public.arquivio` (dicionário `unaccent` + `simple`), coluna nula `search_vector_v2 tsvector`, trigger de dual-write `BEFORE INSERT OR UPDATE OF search_text`, índice GIN criado `CONCURRENTLY` fora da transação. Backfill em lotes retomável (`scripts/backfill_search_vector_v2.py`) e runbook. `search_text` é NOT NULL, então `search_vector_v2 IS NULL` significa exatamente "ainda não migrado".
3. **Config em vez de wrapper (R2b).** `to_tsvector(regconfig, text)` e `to_tsquery(regconfig, text)` são IMMUTABLE; o `unaccent()` solto é STABLE. Com a configuração, a remoção de acento ocorre nos dois lados dentro do Postgres e o lado Python não muda (`query_terms` e o chat ficam intactos).
4. **Leitura com fallback.** `match = v2 @@ to_tsquery('public.arquivio', T) OR (v2 IS NULL AND search_vector @@ to_tsquery('simple', T))`; o rank usa a coluna que existe na linha. O trecho (`_fold`, local de `retrieval.py`, preserva o comprimento) acha o termo sem acento.
5. **Híbrida (R3, fatia posterior).** `HybridRetriever`: RRF K=60 entre lexical e vetorial, documento = melhor trecho, piso de similaridade, fallback para lexical sem chave/cota/timeout de 2 s, cota cobrada em transação própria. Cada busca passa a gastar um embedding da cota (aceito em 2026-12-05).

## Alternativas descartadas

- Coluna gerada numa migração só: reescreve `document_chunks` sob ACCESS EXCLUSIVE.
- Índice GIN de expressão sem coluna: `ts_rank_cd` recalcula o tsvector de cada chunk casado.
- Wrapper IMMUTABLE de `unaccent` aplicado em cada consulta: função "mentirosa" e regra duplicada no Python.
- Juiz LLM ou embedder por hashing no golden set: R1 é a régua sem LLM.

## Calibração do piso semântico e cobrança de cota

`VECTOR_MIN_SIMILARITY = 0,31` (cosseno, `text-embedding-3-small`), medido no cache de embeddings reais do golden set (`tests/eval/search_gold/embeddings.json`, 72 vetores):

| grupo | cosseno | leitura |
|---|---|---|
| `negative` (8 consultas fora do domínio), maior similaridade com qualquer documento | 0,201 a 0,289 | tudo abaixo do piso |
| `semantic` (9 consultas), similaridade com o alvo | 0,327 (pior, "plataforma fora do ar") a 0,599 | tudo acima do piso |
| "feijoada completa" → `cardapio` (`semantic`) | 0,505 | vizinho tópico legítimo, fixado como caso que deve aparecer |

Margens: 0,021 sobre o maior negativo e 0,017 sob o pior semântico, estreitas por serem poucos casos e um só modelo. O piso foi calibrado no mesmo conjunto que o gate usa, então o gate pega falso positivo fora do domínio, mas não near-miss dentro do domínio. Revalidar ao trocar o modelo de embedding ou ao mudar o corpus (`scripts/search_gold_embed.py`).

A cobrança de cota roda em transação própria com `lock_timeout` de 400 ms, dentro do mesmo orçamento de 2 s do embedding: a linha de uso é segurada pelo chat e pela ingestão durante a requisição inteira, e a busca não pode esperar por ela. Erro de banco na cobrança ou no top-K vetorial (savepoint) vira fallback lexical, com log `search_hybrid_fallback reason=<classe>` sem o texto da consulta.

## Plano B sem `unaccent` (gate operacional antes do merge)

No Railway: `SELECT name FROM pg_available_extensions WHERE name='unaccent';` e `SELECT has_database_privilege(current_user, current_database(), 'CREATE');`. Extensão é *trusted* desde o PG13. Se indisponível, trocar só a expressão por `public.arquivio_fold(text)` (`translate` IMMUTABLE, Latin-1) mantendo coluna, trigger, backfill e fallback; trocar depois do backfill exige refazê-lo.

## Contract (fora da esteira)

Backfill em produção pelo runbook, 7 dias de observação (ADR-0014) e então: drop de `search_vector` e do índice antigo, `search.py` passa a ler v2, sai o fallback. Pré-requisito: migrar ou cortar a rota de `api/ingestion.py`.

## Consequências

- Colisões intencionais: "São"/"sao", "ação"/"acao" passam a casar; falso positivo raro ("é"/"e"), medido pela tag `accent`.
- O resultado depende de `unaccent.rules` (estável entre minors).
- CONCURRENTLY pode deixar índice INVALID: o runbook manda dropar e recriar.
- O trigger custa um `to_tsvector` por insert, igual à coluna gerada atual.
