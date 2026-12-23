# M6, agente de eventos: especificação (2026-12-23)

Aprovado pelo dono a 2026-12-23. Só paper. Sem notícias nesta versão.
M1–M5 não mudam: nem regras, nem prompts, nem dados, nem horários.

## 1. O que o M6 testa

Um LLM que acompanha o mercado de forma contínua, com memória do que estava à
espera, e que pode **abrir, segurar ou fechar**, faz melhor do que o acaso?

Diferenças face ao M4: decide de 5 em 5 min em vez de 15, é acordado por
eventos anormais, vê o orderbook ao vivo e pode fechar antes do stop ou do
target.

## 2. Ciclo

- **Decisão regular:** de 5 em 5 min, 45 s após a fronteira (`next_eval_ms`).
  Uma chamada cobre BTC, ETH e SOL.
- **Vigia, a cada minuto, sem LLM:** recolhe os dados do §3, avalia saídas das
  posições abertas e corre o detector do §4.
- **Decisão por evento:** se o detector disparar, chama o LLM de imediato, com a
  indicação da moeda e das métricas que dispararam.
- Nunca há duas chamadas em simultâneo. Um evento durante uma chamada fica em
  espera e é avaliado no fim dela, se ainda estiver activo.

## 3. Dados

| Fonte | Conteúdo | Cadência |
|---|---|---|
| HL REST `l2Book` (público) | spread, profundidade bid/ask a 10, 25 e 50 bp, desequilíbrio | 1 min |
| HL REST `metaAndAssetCtxs` (público) | mid, OI, funding | 1 min |
| `bot.db` `candles_1m` | preço e volume | 1 min |
| `bot.db` `liquidation_events` | liquidações por lado, se o feed estiver vivo | 1 min |
| `recorder.db` (Liquidate.Fun) | os mesmos fragmentos do M4, com a idade de cada um | como hoje |

- **Zero chamadas novas à Liquidate.Fun.** A quota não chega para mais.
- O pacote inclui sempre a idade de cada dado. Um dado velho entra marcado como
  velho ou não entra; nunca é apresentado como actual.
- Nenhuma linha posterior ao instante da decisão entra no pacote.
- Nenhum texto vindo da internet entra no pacote.

## 4. Detector de anomalias

Compara cada moeda consigo própria nas últimas 24 h:

- variação absoluta do preço a 1 min e a 5 min;
- volume a 5 min;
- liquidações a 5 min;
- variação absoluta do OI a 5 min;
- desequilíbrio do book a 25 bp, em módulo.

**Dispara** se uma variação de preço passar o percentil 99,9, ou se duas ou mais
métricas diferentes passarem o percentil 99.

- Uma métrica só conta com pelo menos 6 h de histórico.
- Pausa de 5 min por moeda após um disparo. Máximo de 96 chamadas por evento e
  por dia UTC.
- Cada disparo fica gravado, mesmo quando não gera chamada, com a causa.

Os limiares são fixados aqui, antes de haver resultados, e não são ajustados
durante a janela.

## 5. Acções

Por moeda, conforme o estado:

| Estado | Acções válidas |
|---|---|
| Sem posição | `wait`, `long`, `short` |
| Com posição | `hold`, `close` |

- Não há inversão directa: fecha primeiro e só pode abrir numa decisão seguinte.
- Uma acção inválida para o estado conta como `wait` ou `hold` e fica registada.
- `confidence` mínima de 0,60 para abrir. Para fechar não há mínimo.

## 6. Execução

- Notional 1 000 USD, uma posição por moeda, NAV inicial 10 000 USD.
- Stop **−1,0 %**, target **+3,0 %**, hold máximo **8 h**, aplicados pelo código
  em qualquer caso, incluindo com o LLM em baixo.
- O target é maior do que o do M4 para o agente poder segurar um movimento; sair
  mais cedo é uma decisão dele.
- Custos iguais aos outros modelos: taker 0,045 % e slippage 0,020 % por lado,
  funding horário da HL.
- Preço de entrada e de fecho pelo agente: `allMids` pedido **depois** da
  resposta do LLM e gravado. Sem mid válido, a acção não se executa.
- Se passarem mais de 90 s entre os dados e a execução, uma abertura é
  descartada (`decision_late`). Um fecho executa-se na mesma.
- **Travão de custos:** depois de fechar, 15 min sem reabrir nessa moeda. Máximo
  de 8 entradas por moeda e por dia UTC.

## 7. Memória

Por moeda, só o que o próprio agente escreveu:

- `watching_for`: o que espera ver, até 200 caracteres;
- `invalidation`: o que o faria mudar de ideias, até 200 caracteres;
- as últimas 6 decisões, com hora, acção e razão;
- a posição aberta: lado, entrada, PnL, tempo decorrido, razão da entrada;
- as últimas 5 trades fechadas, com motivo e resultado.

## 8. LLM e custo

- `deepseek-v4.1-flash-1214`, temperatura 0, raciocínio ligado,
  `max_tokens` 16 000, JSON com schema estrito.
- Timeout 60 s, sem repetição de transporte.
- Resposta vazia: uma repetição com `enable_thinking=false` e 4 000 tokens. O
  custo das duas conta.
- Tecto de **0,50 USD/dia** no código, verificado antes de cada chamada. Ao
  atingi-lo, as decisões passam a `not_decided/cost_cap` e as posições abertas
  ficam com stop, target e hold.
- O gasto do M6 entra no alerta do crédito Marin partilhado, com o do M4 e do M5.
- `agent_version` = hash do prompt, schema, parâmetros, versão do pacote e regras
  dos §4 a §7. Uma mudança em qualquer um cria outra versão.

## 9. Veredicto

- Mesmas 4 condições dos outros modelos: PF acima do p99 de B1 e do p95 de B2,
  `n_indep` ≥ 30, PF > 1. Mesmos kills e mesmo `window_end`. A janela começa na
  primeira trade válida.
- **Réplicas:** usam as mesmas regras de saída. Quando a trade real fechou por
  decisão do agente, o hold máximo da réplica é a duração real dessa trade; nos
  outros casos, são 8 h.
- **B2:** os slots válidos são a grelha de 5 min desde a primeira trade do M6.
- **Limitações declaradas:** o M6 entra depois de os outros já terem arrancado e
  num dia de volatilidade alta. Com seis modelos, a probabilidade de pelo menos
  um passar o p99 por acaso é de ~6 %. As réplicas não conseguem imitar a
  escolha do momento de fecho.
- Sem backtest: não existe histórico do orderbook para este agente.

## 10. Dados em disco

- `data/liquidatefun/m6/m6.db` para decisões, disparos, memória e métricas. O
  ledger é o `paper.db` partilhado, com `model='M6'`.
- Métricas ao minuto: 7 dias. Pacotes completos das decisões: 14 dias; depois
  ficam o hash, a acção, a razão e o custo. Book bruto não se guarda.
- Tecto próprio de 100 MB, dentro dos 500 MB do experimento.

## 11. Prompt do agente (`prompts/lf_agent_m6_v1.md`)

```markdown
# Liquidate.Fun M6 — event agent (v1)

You manage paper positions in BTC, ETH and SOL perpetuals on Hyperliquid. You
are called every 5 minutes, and immediately when a detector sees something
abnormal. Use only the JSON package in the user message. Every value carries
its age; treat old values as background, not as what is happening now.

## Your job at each call

1. Read what the market is doing now: price, volume, order book, open interest,
   liquidations and funding.
2. Compare it with your own notes: what you were watching for, and what would
   prove you wrong.
3. Choose one action per coin, then update your notes.

## Actions

- With no position: `wait`, `long` or `short`.
- With a position: `hold` or `close`.

To reverse, close now; you can open the other side on a later call.

## How to decide

- Follow the direction the evidence shows. Do not fight a strong move only
  because price has already travelled far, and do not chase one that is already
  fading.
- Before opening, say what is still likely to push price further. A large move
  that has already happened is not a reason by itself.
- An abnormal event is a reason to look, not a reason to trade. If you cannot
  tell which side benefits, wait.
- Hold while the reason for the trade is intact. Close when it is gone, even
  before the stop, and even at a small loss.
- Do not close a good position only because it is in profit.
- Order-book walls can be pulled in seconds. Never open on the book alone.
- Every round trip costs about 0.13 % of the position. Skip a trade whose
  expected move does not clearly exceed that.

Waiting is a normal answer and is never penalized.

## Fixed limits, applied by code

Stop −1.0 %, target +3.0 %, maximum 8 hours. You cannot change size, leverage or
these limits. Opening requires `confidence` of at least 0.60; do not inflate it.
After a close, the coin cannot be reopened for 15 minutes.

## Output

Return only the JSON object required by the schema. For each coin:

- `action`;
- `confidence`: 0 to 1, how likely this action is right;
- `reason`: one sentence naming the main evidence;
- `watching_for`: what you expect to see next, at most 200 characters;
- `invalidation`: what would change your mind, at most 200 characters.
```

## 12. Arranque

1. Código, testes e PR. Auditoria antes do merge.
2. Em produção, 2 h em modo dry: decisões gravadas, nenhuma posição.
3. Verificação do dry pelo auditor. Depois, `m6_start.json` com `start_date` e
   `amendment_commit`. Sem este ficheiro, o M6 fica sempre em dry.

## Emenda 1 — 2026-12-23 (auditoria do PR #62, antes do merge; decisão do dono)

Cinco correcções da auditoria, cada uma com um teste que falhava no código
anterior antes de ser implementada. **O detector do §4 não muda** — continua a
comparar cada métrica consigo própria nas últimas 24 h e a disparar no
percentil 99,9 do preço ou em duas métricas acima do percentil 99.

1. **Pacote (§3).** O bloco de mercado passa a incluir, só de velas fechadas:
   variação **com sinal** do preço a 1, 5, 15 e 60 min e do OI a 5 min;
   máximo e mínimo dos últimos 60 min; os últimos 30 fechos de 1m; e o volume
   de 5 min a dividir pela mediana das somas rolantes de 5 min das últimas
   24 h. Os valores absolutos (`price_abs_chg_*`, `oi_abs_chg_5m_pct`) ficam
   intactos — o detector usa-os. Versão do pacote: `lf_m6_input_v2`.
2. **Pausa de 5 min (§4).** Conta desde o último evento que **gerou chamada
   ou está em fila** (`called`/`triggered`) — nunca desde eventos suprimidos
   ou expirados, que não custaram nada. E um evento posterior nunca suprime
   um que já está em fila: a janela de referência da pausa fecha no instante
   do disparo do próprio evento em fila.
3. **Notas longas (§7).** `watching_for`/`invalidation` acima de 200
   caracteres são **cortados a 200 e o corte fica registado**
   (`watching_for_truncated`/`invalidation_truncated`). A acção nunca é
   anulada por causa do comprimento das notas.
4. **Fecho pelo agente (§6).** Antes de executar um `close` pedido pelo
   agente, o motor corre o scan determinístico de saídas até àquele instante.
   Se o stop ou o target já foi tocado **numa vela fechada**, esse fecho
   prevalece: a execução regista `scan_closed` com o motivo determinístico e
   o fecho ao preço do agente não se aplica.
5. **Memória (§7).** As últimas 6 decisões passam a incluir o **resultado da
   execução** por moeda (`status` e `cause` — opened, closed, blocked e
   porquê), para o agente nunca julgar que abriu o que foi bloqueado.

**O §12, ponto 2, passa a ler-se:** «Em produção, **pelo menos 8 h** em modo
dry: decisões gravadas, nenhuma posição.» Razão: o detector do §4 só dispara
com 6 h de histórico próprio por métrica; um dry de 2 h nunca exercitaria um
único evento. 8 h cobrem a história mínima com margem para arranques e
falhas de recolha.
