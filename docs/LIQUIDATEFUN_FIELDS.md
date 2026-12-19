# Liquidate.Fun — campos reais observados (Fase 1, probe único)

Fonte: probe de 2026-12-18 04:18:52–04:18:56 UTC, corrido no bots-01 com as chaves
do ambiente (primeira utilização de sempre da chave — `you.used_today` era 1 no
`/v1/health`). Respostas cruas em `data/liquidatefun/probe/` (git-ignored).
Referência OpenAPI: **v1.35** (`data/liquidatefun/openapi-1.35.json` — o plano foi
escrito contra 1.19/1.20; a API evoluiu). Conta: `you.access_until` **2027-01-09**,
limites 2 000/dia e 120/min confirmados pela própria API.

Estado das respostas no probe: `meta.alerts` vazio em todas; `meta.as_of` com
0–3 s de idade. **Caveat importante para a Fase 2/3:** o `/v1/health` mostrava o
feed `entry profiles` com `late=true` (lag ~226 000 s vs `allow_s` 14 400) **sem
qualquer alert em `meta.alerts`** — alerts vazio NÃO garante todos os feeds
frescos; a frescura tem de ser avaliada feed a feed pelo `/v1/health` horário.

`hl_orders` e `carry` sondados no **segundo probe** (Fase 1.1, aprovado pelo
dono): 2026-12-18 13:07:58–13:08:02 UTC, 7 chamadas (health + hl_orders×3 com
`pct_band=1.0` + carry×3), 0 Marin, `consumer="collect"`. Respostas cruas em
`data/liquidatefun/probe2/` (git-ignored). **Todos os campos de que a prereg
precisa para M1 e M3 existem** — ver mapeamento no fim.

## Convenções confirmadas

- Tempos ISO 8601 UTC com `Z` (`meta.as_of`, `meta.now`, `price.at`, …).
- Tamanhos em USD (`*_usd`), percentagens em pontos percentuais quando o nome é
  `*_pct` (`accounts_long_pct` = 68,86 significa 68,86 %, não 0,6886).
- `meta` em toda a resposta: `as_of` (str ISO), `now` (str ISO), `alerts` (lista),
  `coin` (no snapshot).
- Mudanças fraccionárias (`chg_1h` = 0,0053 ≈ +0,53 %) são fracções, não percentagens
  — atenção à assimetria com os `*_pct`.

## `/v1/health` (probe real, BTC/ETH/SOL live)

| campo | tipo | observação |
|---|---|---|
| `coins` | list[str] | 19 moedas live (ANT, BNB, BTC, …) — mais que as 12 do plano |
| `copy_lag_s` | float | lag da cópia servida (0,3 s no probe) |
| `feeds[]` | list[obj] | 31 feeds; cada um: `feed` (str), `lag_s` (float), `allow_s` (int), `last` (ISO), `late` (bool) |
| `you` | obj | quota da chave: `per_day` 2000, `per_minute` 120, `used_today`, `used_this_minute`, `access_until` (date str), `name` |

## `/v1/snapshot?coin=` (probe real — shape idêntico BTC/ETH/SOL)

| campo | tipo | observação / relevância |
|---|---|---|
| `price` | obj | `last` (float USD), `chg_1h`/`chg_24h` (fracções), `high_24h`, `low_24h`, `at` (ISO). **Não usar para entrada — prereg §3 manda usar mid HL `allMids`** |
| `liquidations.1h` / `.24h` | obj | `long_usd`, `short_usd`, `long_n`, `short_n`, `largest_usd` — **a fonte do sinal M2** (`long_liquidations_1h_usd` = `liquidations.1h.long_usd`, idem short) |
| `open_interest` | obj | `all_exchanges_usd` (agregado — denominador de M2: `total_open_interest_usd`), `direct_exchanges_usd` (só venues lidas directamente), `chg_1h`/`chg_24h`/`direct_chg_*` (fracções), `all_exchanges_at` (ISO), `venues[]` (`venue`, `usd`, `chg_1h`) — 11 venues no probe |
| `flow.5m` / `flow.1h` | obj | `perp_buy_usd`, `perp_sell_usd`, `perp_net_usd`, `perp_buy_share` (fracção), `spot_net_usd`, `coinbase_premium_bps` |
| `funding_pct` | float | funding corrente em pontos percentuais (0,0058 no probe ≈ 0,0058 %). **Escala/período por confirmar contra `/v1/carry` na Fase 2** — M3 não usa este campo, usa o carry cross-venue |
| `accounts_long_pct` | float | % de contas long (68,86 no probe) |
| `depth_within_50bp` | obj | `bid_usd`, `ask_usd` agregados ±0,5 %; `venues[]` por venue (`venue`, `bid_usd`, `ask_usd`); `not_counted` (venues excluídas — Binance+Bybit no probe) |
| `liquidation_map` | obj | modelo estimado (não ordens observadas — ver fidelidade §6 da prereg): `longs_below_usd`, `shorts_above_usd` totais; `band_pct`; `bands[]` (`band_pct`, `longs_below_usd`, `shorts_above_usd`, `tilt`, `site`, `thin`); `cluster_above`/`cluster_below` (`side`, `price`, `dist_pct`, `resting_usd`, `in_range_usd`, `crossed_days`, `cover`, `lookback`, `swept`, `cluster`); `level_above`/`level_below` (null no probe); `moves` (spans median/p90 de movimento 1h–? para dimensionar distâncias) |
| `options` | obj | `dvol`, `front_atm_iv` (fracção), `gamma_flip`, `max_pain_front`, `max_pain_week`, `front_expiry`, `week_expiry` (ISO) |
| `walls` | list[obj] | maiores paredes: `side` (bid/ask), `price`, `dist_bps` (assinado), `usd`, `venue`, `market` (perp/spot) |
| `wall_events_1h` | obj | contagens esparsas de eventos de paredes: `grew`, `appeared`, `flicker`, `faded`, `pulled`, `shrank`, `held`, `left_range`, `moved` (+ `eaten` só apareceu no ETH — chaves esparsas, tratar ausência como 0) |
| `wall_floor_usd` | float | corte mínimo de tamanho de parede considerado (8 M USD no probe) |

### Notas para o desenho da recolha (Fase 2)

- O payload compacto de um snapshot é ~7,3 KB em JSON pretty; `format=compact`
  (registado na prereg) reduz — medir na Fase 2 contra o alvo < 20 MB/dia
  (3 moedas × 144 ciclos ≈ 432 snapshots/dia ≈ 3,2 MB/dia mesmo sem compact).
- Chaves esparsas existem (`wall_events_1h.eaten`): o recorder deve gravar o
  payload inteiro comprimido e os modelos devem tratar campos em falta como
  dados degradados/zero conforme a prereg, nunca inventar defaults silenciosos.

## `/v1/hl_orders?coin=&pct_band=1.0` (segundo probe — shape idêntico BTC/ETH/SOL)

| campo | tipo | observação / relevância |
|---|---|---|
| `band_pct` | float | eco do pedido (1.0) — confirma que os agregados são dentro de ±1 % |
| `ref_price` | float | preço de referência da banda (44304,0 BTC no probe) |
| `snapshot` | str ISO | **não é um objecto** — é o timestamp do snapshot de ordens (igual a `meta.as_of`) |
| `forced_flow_within_band` | obj | **o coração de M1**: `buy_triggers_usd` (float), `sell_triggers_usd` (float), `resting_bids_usd`, `resting_asks_usd` — tudo dentro de ±1 % do ref_price. Atenção: a prereg escreve `buy_trigger_usd` no singular; o campo real é **plural** (`buy_triggers_usd`/`sell_triggers_usd`) |
| `large_triggers` | obj | actividade de triggers grandes: `standing` (n), `standing_usd`, `placed_last_hour` (n), `gone_last_hour` (n) |
| `maps[]` | list[obj] | 12 entradas por `kind`×`side`×`intent` (ex. limit/sell/add): `orders` (n), `wallets` (n), `usd` total, `within_band_usd`, `orders_within_band`, `shelves[]` com `dist_pct` ∈ {0.0, 0.5, 1.0}, `price`, `usd`, `orders` — as prateleiras dentro da banda |
| `meta` | obj | `as_of` pode ter minutos de idade (3m46s no probe — o feed `HL orders` tem `allow_s` 3600 no health); validar frescura contra isso, não contra o snapshot de 5 min |

**Sem campo de open interest** neste endpoint — o denominador de S1 vem do
`/v1/snapshot` (ver mapeamento M1 abaixo).

## `/v1/carry?coin=` (segundo probe — shape idêntico BTC/ETH/SOL)

| campo | tipo | observação / relevância |
|---|---|---|
| `exchanges[]` | list[obj] | 20–21 venues por moeda; cada uma: `exchange` (str), `t` (ISO da observação), **`rate_8h_pct` (float — escala normalizada 8h em pontos percentuais, a resposta à pergunta da Fase 1)**, `rate_pct` (taxa nativa no intervalo da venue), `interval_h` (float — **Hyperliquid é 1.0: funding horário nativo**; a maioria das venues é 8.0), `next_funding` (ISO ou null), `own_stream` (bool, só em Deribit) |
| `coins[0]` | obj | resumo: `coin`, `exchanges` (n), `highest`/`lowest` (`exchange`+`rate_8h_pct`), `gap_8h_pct`, `gap_a_year_pct`, `median_8h_pct` — **atenção: esta mediana inclui TODAS as venues, incluindo a Hyperliquid; o S3 da prereg exige a mediana das OUTRAS venues, que tem de ser calculada a partir de `exchanges[]` excluindo HL** |

**Pergunta 8h vs 1h — respondida:** o funding nativo da Hyperliquid é **horário**
(`interval_h` 1.0, `rate_pct` 0,00125 %/h no probe). A API já normaliza tudo
para `rate_8h_pct` (HL: 0,01 %/8h no probe = 8 × 0,00125). **M3 usa sempre
`rate_8h_pct`** — nunca `rate_pct` cru, que mistura intervalos.

**`funding_pct` do snapshot — escala NÃO verificada:** os probes foram a horas
diferentes (04:18 vs 13:07) e não há par simultâneo para confrontar. Não importa:
M3 lê funding exclusivamente do `/v1/carry`; o `funding_pct` do snapshot fica
registado como campo de escala desconhecida até observação simultânea na
recolha — não usar em nenhum sinal.

## Mapeamento exacto prereg → campos reais

### M1 — `S1 = (buy_trigger_usd − sell_trigger_usd) / hl_open_interest_usd`

| prereg | campo real | endpoint |
|---|---|---|
| `buy_trigger_usd` | `forced_flow_within_band.buy_triggers_usd` (plural!) | `/v1/hl_orders?pct_band=1.0` |
| `sell_trigger_usd` | `forced_flow_within_band.sell_triggers_usd` (plural!) | idem |
| `hl_open_interest_usd` | `open_interest.venues[venue=="Hyperliquid"].usd` | `/v1/snapshot` |

Regra da prereg «todas as ordens que comprariam ao disparar contam como buy,
independentemente de o trigger estar acima ou abaixo»: já vem agregada pela
API em `forced_flow_within_band` — **não reimplementar a classificação** a
partir de `maps[]` (que serve para contexto/depuração).

### M3 — `S3 = funding_hl_8h − mediana(funding_outras_venues_8h)`

| prereg | campo real | endpoint |
|---|---|---|
| `funding_hl_8h` | `exchanges[exchange=="Hyperliquid"].rate_8h_pct` | `/v1/carry` |
| `funding_outras_venues_8h` | `[e.rate_8h_pct for e in exchanges if e.exchange != "Hyperliquid"]` — mediana calculada por nós | idem |

Cuidados: `interval_h` de HL é 1.0 mas `rate_8h_pct` já está normalizado —
não multiplicar outra vez por 8. `median_8h_pct` do resumo **inclui HL** e por
isso não serve para S3. Venues com `rate_8h_pct` null (Deribit tinha
`rate_pct` null/`rate_8h_pct` 0.0 com `own_stream` no probe — verificar
semântica na recolha) não podem entrar na mediana sem regra explícita; proposta
para a Fase 2: excluir venues com `rate_8h_pct` null e registar quantas foram
excluídas no campo de frescura do ciclo.

### Campos da prereg confirmados no probe 1 (já documentados)

`long_liquidations_1h_usd`/`short_liquidations_1h_usd` (M2) =
`snapshot.liquidations.1h.long_usd`/`.short_usd`; `total_open_interest_usd` (M2)
= `snapshot.open_interest.all_exchanges_usd`; profundidade ±0,5 % =
`snapshot.depth_within_50bp`; contas long = `snapshot.accounts_long_pct`;
frescura = `/v1/health` `feeds[]` feed a feed (nunca `meta.alerts`).

**Nenhum campo exigido pela prereg está em falta na API.**

## Marin `POST /v1/chat/completions` (probe real)

Resposta OpenAI-compatible servida por vLLM (`system_fingerprint`:
`vllm-0.36.0rc1…`). Confirmado no probe:

- `model` ecoa exactamente `deepseek-v4.1-flash-1214` — o ID fixado na prereg §7.7 existe e serve.
- `choices[0].message.content` — string com a resposta (`{"ok": true}` no probe, conforme pedido).
- **Raciocínio presente em DOIS campos**: `message.reasoning` e `message.reasoning_content`
  (mesmo conteúdo no probe). O cliente lê `reasoning_content` primeiro.
- `choices[0]` traz campos vLLM extra (`token_ids`, `weight_versions`, `routed_experts`,
  `stop_reason` — todos null no probe). Ignorar com forward-tolerance.
- `usage`: `prompt_tokens` 44, `completion_tokens` 13, `total_tokens` 57,
  **`completion_tokens_details.reasoning_tokens` 6** (o raciocínio conta para os
  completion tokens — confirma o aviso da prereg sobre `max_tokens` baixo),
  `prompt_tokens_details.cached_tokens`, e **`cost` em USD directamente no usage
  (3,268e-06 no probe)** — a contabilização de custo de M4/M5 pode ler este campo
  em vez de calcular por tabela de preços.
- `created` epoch segundos; `finish_reason` `stop`.

### Chamadas gastas nos probes

Probe 1: 4 Liquidate.Fun (health + 3 snapshots) + 1 Marin. Probe 2 (Fase 1.1):
7 Liquidate.Fun (health + hl_orders×3 + carry×3) + 0 Marin — contador do
servidor no fim: `total 7, by_consumer {collect: 7, m5: 0}`, endpoints
`/v1/health` 1, `/v1/hl_orders` 3, `/v1/carry` 3. Nota honesta: o contador vive
no scratch do probe (apagado no fim) — a persistência real entre processos
só entra em produção com o recorder da Fase 2; os testes de concorrência
(multiprocessing) provam a exactidão do mecanismo.

## `lf_agent_input_v1` — fixed M4 package (Phase 5)

The recorder stores three compact `agent_json` fragments per successful
collection row (snapshot, hl_orders, carry). At each aligned 15-minute cycle
the M4 agent assembles those fragments into the fixed input package. Every
field below is copied from the documented real response path; no feature is
invented and no extra Liquidate.Fun endpoint/call exists.

Package envelope (not market data): `input_version`, `ts_ms`,
`freshness_limits_ms`, and per-fragment `meta.as_of`, `meta.alerts`,
`age_ms_at_decision`. `degraded_causes` appears only when input assembly is
degraded; in that case Marin is not called.

### `/v1/snapshot` fragment → `coins.<COIN>.snapshot`

| Package path | Real response path |
|---|---|
| `price.last/at/chg_1h/chg_24h/low_24h/high_24h` | same names under `price` |
| `liquidations.1h.long_usd/long_n/short_usd/short_n/largest_usd` | same names under `liquidations.1h` |
| `liquidations.24h.long_usd/long_n/short_usd/short_n/largest_usd` | same names under `liquidations.24h` |
| `taker_flow.5m.perp_buy_usd/perp_sell_usd/perp_net_usd/perp_buy_share/spot_net_usd/coinbase_premium_bps` | same names under `flow.5m` |
| `taker_flow.1h.perp_buy_usd/perp_sell_usd/perp_net_usd/perp_buy_share/spot_net_usd/coinbase_premium_bps` | same names under `flow.1h` |
| `open_interest.all_exchanges_usd/all_exchanges_at/chg_1h/chg_24h/direct_exchanges_usd/direct_chg_1h/direct_chg_24h` | same names under `open_interest` |
| `open_interest.venues[].venue/usd/chg_1h` | same names in `open_interest.venues[]` |
| `funding_pct` | top-level `funding_pct` |
| `accounts_long_pct` | top-level `accounts_long_pct` |
| `depth_within_50bp.bid_usd/ask_usd` | same names under `depth_within_50bp` |
| `depth_within_50bp.venues[].venue/bid_usd/ask_usd` | same names in `depth_within_50bp.venues[]` |
| `depth_within_50bp.not_counted` | `depth_within_50bp.not_counted` |
| `walls[].side/price/dist_bps/usd/venue/market` | same names in top-level `walls[]`, sorted by `usd` descending and capped at 10 entries for size |
| `options.dvol/front_atm_iv/gamma_flip/max_pain_front/front_expiry/max_pain_week/week_expiry` | same names under `options`; individual values may legitimately be null (real probe: SOL `dvol` is null) |
| `liquidation_map.band_pct/shorts_above_usd/longs_below_usd` | same names under `liquidation_map` |
| `liquidation_map.bands[].band_pct/shorts_above_usd/longs_below_usd/tilt/site/thin` | same names in `liquidation_map.bands[]`, restricted to bands `<= 5%` near price |
| `liquidation_map.cluster_above/cluster_below` objects | same object names, retaining `price/low/high/side/dist_pct/in_range_usd/site_label_usd/cluster/swept/lookback/crossed_days/cover/resting_usd` |
| `liquidation_map.level_above/level_below` | same names under `liquidation_map` (may be null) |
| `liquidation_map.moves_spans[].over/hours/median_pct/p90_pct/band_pct/cases` | same names in `liquidation_map.moves.spans[]` |

### `/v1/hl_orders` fragment → `coins.<COIN>.hl_orders`

| Package path | Real response path |
|---|---|
| `band_pct`, `ref_price`, `snapshot` | same top-level names |
| `forced_flow_within_band.buy_triggers_usd/sell_triggers_usd/resting_bids_usd/resting_asks_usd` | same names under `forced_flow_within_band` |
| `large_triggers.standing/standing_usd/placed_last_hour/gone_last_hour` | same names under `large_triggers` |
| `maps[].kind/side/intent/orders/wallets/usd/within_band_usd/orders_within_band` | same names in `maps[]` (aggregate summary only; per-shelf detail intentionally excluded for size) |

### `/v1/carry` fragment → `coins.<COIN>.carry`

| Package path | Real response path |
|---|---|
| `summary.coin/exchanges/highest/lowest/gap_8h_pct/gap_a_year_pct/median_8h_pct` | same names in `coins[0]` for the requested coin |
| `exchanges[].exchange/t/rate_8h_pct/rate_pct/interval_h/next_funding` | same names in `exchanges[]` |

Freshness/lookahead semantics are not payload fields: a fragment participates
only when its row is `ok=1`, `meta.alerts` is empty, `meta.as_of <= ts_ms`,
and the applicable age limits pass (snapshot 15 min, hl_orders 30 min, carry
within 70 min of its hourly collection for the M4 package under Emenda 1 —
2026-12-19; M3 separately keeps the frozen 10-minute rule).
