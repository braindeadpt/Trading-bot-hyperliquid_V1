# Prereg: Liquidate.Fun paper experiment (M1–M5)

Estado: **REGISTADO — congelado**
Escrito: 2026-11-27, antes de comprar/consultar qualquer dado de mercado através da chave Liquidate.Fun.
Nota de registo: a chave Liquidate.Fun foi comprada antes deste registo (~2026-12-10). Nenhum código deste experimento fez chamadas com ela antes do registo (a Fase 1 ainda não existe); qualquer consulta manual do dono ao site/painel não usou retornos para fixar regras.
Registado: 2026-12-18 02:31 UTC (aprovação do dono em chat, 2026-12-18)

Este documento é a pré-registação da Fase 0 do plano
`notes/liquidatefun-experiment-plan-2026-11-24.md`. Só pode ser congelado com a
linha `Registado: <UTC>` depois de aprovação explícita do dono. Depois de
congelado, qualquer alteração entra só por emenda datada, escrita antes dos
dados que afecta.

## 0. Classe, âmbito e não-objectivos

- Classe: **EXPERIMENT** (precedente JevJudge). É uma promoção declarada pelo
  dono, **paper-only e com zero evidência reclamada**. Não é um PASS e nunca
  pode ser apresentado como PASS.
- Sem capital real, sem cliente de ordens, sem leitura de chaves Hyperliquid,
  sem alterações a `config/settings.yaml`, ao `TradingEngine`, a
  `strategy.phase08.execution_strategies`, a pré-registos congelados ou a
  artefactos selados.
- O objectivo é medir em forward se fontes Liquidate.Fun acrescentam informação
  accionável em paper e simultaneamente gravar dados para um screening futuro.
- O objectivo **não** é promover estratégias. Qualquer regra promissora sai
  daqui apenas como proposta para feature screening + baseline gate + nova
  pré-registação com holdout.

Nota de versão: o plano foi escrito contra OpenAPI 1.19 em 2026-11-24; à
redacção deste rascunho a descrição pública era OpenAPI 1.20. Isto é metadado
público da API, não dado de mercado. A cópia versionada do OpenAPI e o mapa de
campos reais serão fixados na Fase 1 antes da primeira decisão.

## 1. Modelos registados

Há **três modelos de regra fixa** (M1–M3), um por família de dados, por ordem
decrescente de qualidade do dado. M4 e M5 são controlos/experimentos de processo
sobre os mesmos dados, não novas famílias de regras fixas. M3/M4 têm limiares
fixos neste documento. `theta1` e `theta2` não são valores fixos escolhidos à priori:
são calibrados apenas pela taxa de disparo durante os dias de aquecimento da
Fase 2 e fixados por emenda datada antes da primeira trade. Os
dias de aquecimento ficam fora do resultado e fora do relógio de 90 dias.

### M1 — stops/take-profits reais da Hyperliquid

**Hipótese falsificável:** quando o desequilíbrio de stops/take-profits reais
pendentes na Hyperliquid dentro de ±1% do preço aponta assimetricamente para um
lado, o lado com mais forced flow potencial tende a ser atravessado primeiro e a
gerar continuação de curto prazo.

**Dados:** `/v1/hl_orders`, só ordens `stop` e `take-profit`; ordens `limit` são
excluídas. Dentro da banda ±1%, todas as ordens stop/TP que comprariam ao
disparar contam como `buy_trigger_usd`; todas as que venderiam ao disparar
contam como `sell_trigger_usd`, independentemente de o trigger estar acima ou
abaixo do preço.

**Sinal por símbolo:**

`S1 = (buy_trigger_usd - sell_trigger_usd) / hl_open_interest_usd`

- `S1 >= +theta1[coin]` → **long**
- `S1 <= -theta1[coin]` → **short**
- caso contrário → sem entrada

`theta1` não está numericamente definido neste documento e não é necessariamente
igual nos três símbolos: a calibração produz `theta1[coin]` por moeda. A regra de
calibração pela taxa de disparo está fixada no §7.3. Os valores numéricos serão
acrescentados por emenda datada antes da primeira trade, usando apenas os dias de
aquecimento da Fase 2, sem retornos.

**Razão económica fixada a priori:** o que conta é o lado do trigger, não só o
seu preço: stops de shorts e TPs de shorts são compras potenciais; stops de
longs e TPs de longs são vendas potenciais. Se o forced flow potencial de compra
domina de forma material, espera-se continuação para cima; se domina o de venda,
continuação para baixo. Se o efeito real for de reversão, a hipótese falha e
não é invertida depois dos dados.

### M2 — desequilíbrio de liquidações multi-venue

**Hipótese falsificável:** quando as liquidações de longs na última hora
dominam materialmente as de shorts, o forced flow recente produz continuação de
curto prazo para baixo; quando dominam as liquidações de shorts, produz
continuação para cima.

**Dados:** `/v1/snapshot` (`liquidations` 1h por lado e open interest agregado).
As liquidações CEX são tratadas como subestimadas, sobretudo Binance, porque o
stream público está limitado a 1/s/símbolo.

**Sinal por símbolo:**

`S2 = (long_liquidations_1h_usd - short_liquidations_1h_usd) / total_open_interest_usd`

- `S2 >= +theta2[coin]` → **short**
- `S2 <= -theta2[coin]` → **long**
- caso contrário → sem entrada

`theta2` não está numericamente definido neste documento e não é necessariamente
igual nos três símbolos: a calibração produz `theta2[coin]` por moeda. A regra de
calibração pela taxa de disparo está fixada no §7.3. Os valores numéricos serão
acrescentados por emenda datada antes da primeira trade, usando apenas os dias de
aquecimento da Fase 2, sem retornos.

**Direcção fixada a priori:** liquidações de longs são vendas forçadas; a
hipótese é de continuação/cascata, não de mean reversion. Se o efeito real for
de exaustão/reversão, a hipótese falha e não é invertida depois dos dados.

### M3 — dispersão de funding como proxy do prémio HL

**Hipótese falsificável:** quando o funding normalizado da Hyperliquid está
materialmente acima do funding doutras venues para o mesmo perp, isso indica um
prémio relativo rico da perna HL; esse prémio tende a convergir e uma posição
short paper na Hyperliquid beneficia dessa convergência. Quando o funding HL
está materialmente abaixo, o prémio relativo está barato e uma posição long
paper beneficia da convergência.

**Importante:** a hipótese **não** é receber funding. Com hold de 4h, o funding
esperado é duas ordens de grandeza abaixo dos custos de ida e volta; ver §7.4.
O funding real continua a ser aplicado no ledger porque faz parte do PnL, mas
não é a razão económica da aposta.

**Dados:** `/v1/carry`, normalizado para taxa por 8h. Usar todas as venues
válidas reportadas para o símbolo; exigir Hyperliquid + pelo menos duas outras
venues. Se esse mínimo não existir, não há decisão.

**Sinal por símbolo:**

`S3 = funding_hl_8h - mediana(funding_outras_venues_8h)`

- `S3 >= +0,00005` → **short**
- `S3 <= -0,00005` → **long**
- caso contrário → sem entrada

`0,00005` = 0,005% por 8h (meio ponto base por 8h). O limiar é fixado por
raciocínio económico: dispersões menores são comparáveis a ruído operacional e
a diferenças de timing entre venues. Não foi escolhido em dados.

**Direcção fixada a priori:** dispersão positiva → short HL; dispersão negativa
→ long HL. O modelo nunca tenta arbitrar entre venues — só abre uma posição
paper na Hyperliquid, por isso fica exposto a direcção de mercado e não é uma
arbitragem market-neutral.

### M4 — agente LLM fixo (controlo)

**Pergunta principal:** um agente LLM, com um pacote fixo dos mesmos dados,
bate as regras simples M1–M3 em forward?

**Precedente obrigatório:** JevJudge (LLM judge), KILLED em 2026-11-11 com PF
0,84 e n=325. M4 não herda evidência do JevJudge; é um novo forward paper
EXPERIMENT.

**Regra operacional:** a cada 15 minutos o agente decide `long`, `short` ou
`wait` para BTC, ETH e SOL. `wait` é a resposta por defeito. Cada entrada exige
justificação escrita. Entradas só são válidas com `confidence >= 0,60`; abaixo
disso são registadas como `wait`.

**Pacote de entrada fixo, versão `lf_agent_input_v1`:** para cada símbolo, os
campos disponíveis e documentados na Fase 1 correspondentes a: preço/variações,
liquidações 1h/24h por lado, taker flow perps/spot 5m/1h, prémio Coinbase, OI
por venue e variação, funding, percentagem de contas long, profundidade ±0,5%,
maiores paredes, resumo de opções, mapa de liquidação perto do preço, resumo
`hl_orders` ±1%, funding cross-venue e estado de frescura da API
(`meta.as_of`, `meta.alerts`). O prompt fica num ficheiro com sha256 registado;
mudança de prompt ou modelo cria nova `agent_version`.

**Modelo M4 (fixo):** `deepseek-v4.1-flash-1214` via Marin — ver §7.7.

**Saída validada:** JSON com decisões por símbolo. SL/TP têm de ser exactamente
os mesmos valores fixos de M1–M3 nesta versão (1,0% / 1,5%); qualquer resposta
inválida, fora de limites ou sem justificação vira `wait` + registo.

### M5 — agente autónomo que aprende (experimento de processo)

**Pergunta registada:** o processo de adaptação de um agente autónomo — pesquisar,
estudar, backtestar e alterar a sua própria especificação — produz melhor
resultado forward do que regras fixas, um LLM fixo, buy-and-hold e uma estratégia
aleatória com a mesma actividade?

M5 não é uma regra fixa e não entra no limite de “três modelos”. A unidade de
avaliação é **o agente inteiro**, com todas as mudanças: NAV e PnL contínuos
desde o dia 1, sem reset em mudança de versão. Regras, parâmetros, moedas,
frequência e endpoints usados podem mudar apenas para a frente e só entram em
vigor no ciclo seguinte.

**Modelo M5:** o mesmo de M4 (`deepseek-v4.1-flash-1214` via Marin, §7.7) no
arranque. Uma troca de modelo é uma mudança do M5 como qualquer outra:
registada em `lf_agent_changes`, sem reset de NAV.

**Quota própria de API:** máximo **150 chamadas/dia** para exploração/histórico
do M5, separada das chamadas de recolha. A infraestrutura recusa chamadas acima
desta quota.

**Benchmarks registados:** buy-and-hold BTC; M1–M3; M4; estratégia aleatória
com o mesmo número de trades e distribuição de durações, 200 seeds. Se M5 não
ficar acima do p95 aleatório no fim do período, a adaptação não demonstrou
aprendizagem.

## 2. Universo, cadência, frescura e dados

- Universo: **BTC, ETH, SOL**. Ampliação só por emenda antes dos dados dessa
  ampliação.
- Recolha base:
  - `/v1/snapshot?coin=<sym>&format=compact` a cada 10 min por símbolo;
  - `/v1/hl_orders?coin=<sym>&pct_band=1&format=compact` a cada 15 min por
    símbolo;
  - `/v1/carry?coin=<sym>&format=compact` a cada hora por símbolo;
  - `/v1/health` a cada hora;
  - `allMids` público da Hyperliquid, capturado pelo recorder em cada ciclo de
    decisão de 5 min, exclusivamente como fonte do mid HL de entrada/marcação.
    Não conta para o orçamento Liquidate.Fun.
- Aquecimento/calibração: todos os dias da Fase 2 antes da primeira trade são
  dias de aquecimento, ficam fora do resultado e fora do relógio de 90 dias.
  Podem ser usados apenas para calibrar `theta1[coin]`/`theta2[coin]` segundo o
  §7.3, sem retornos, PnL ou resultados de trades.
- Fonte da cadência `hl_orders`: a descrição pública OpenAPI de
  `/v1/hl_orders` diz “Every resting order on Hyperliquid, every 15 minutes”
  (`https://mcp.liquidate.fun/openapi.json`, v1.20, consultado em 2026-11-27).
- Decisões M1/M2: avaliadas a cada 5 min, usando apenas linhas com
  `meta.as_of <= t` e frescura dentro do limite próprio da fonte.
- Decisões M3: avaliadas uma vez por hora, no primeiro ciclo de 5 min depois da
  hora UTC, usando apenas carry fresco.
- Decisões M4: a cada 15 min.
- Nenhum modelo chama a API Liquidate.Fun directamente; todos leem apenas a
  base gravada pelo recorder, acrescentando as velas HL de 1m já gravadas pelo
  bot e o mid HL gravado pelo recorder.
- Sem look-ahead: decisão em `t` usa só respostas com `meta.as_of <= t` e
  candles/minutos já fechados.
- Frescura por fonte:
  - `hl_orders`: máximo **30 min**. Conta: cadência do endpoint ~15 min +
    cadência de recolha 15 min = 30 min. Este é um limite operacional conservador
    para não tornar o M1 impossível por construção; não é uma afirmação de que
    todos os ciclos terão dados com 30 min.
  - `snapshot`: máximo **15 min** (cadência de recolha 10 min + 5 min de margem).
  - `carry`, `health`: máximo **10 min** após a recolha horária, salvo
    especificação própria futura fundamentada.
  - mid HL `allMids`: máximo **60 s** no momento da decisão; se não existir ou
    estiver mais velho, não há decisão.
- Dados degradados: se `meta.alerts` não estiver vazio, se faltarem campos
  essenciais ou se houver buraco na recolha, o modelo não decide nesse ciclo e
  regista a causa.

## 3. Execução simulada comum

- Capital paper atribuído: **10 000 USD por modelo** (M1, M2, M3, M4, M5).
- Tamanho fixo: **1 000 USD de notional por trade**.
- Máximo: uma posição aberta por modelo e símbolo. Sem pyramiding e sem
  aumento de posição.
- Fonte única e reprodutível do preço de entrada: **mid HL gravado pelo recorder
  a partir do endpoint público HL REST `allMids` no ciclo da decisão**. Nunca se
  usa o preço agregado do `/v1/snapshot` para entrada. Se o mid HL não existir
  ou tiver mais de 60 s, não há decisão — dados degradados.
- Entrada: mid HL gravado, ajustado por slippage fixo de **0,020%** contra a
  posição.
- Custos: taker HL tier-0 **0,045% por lado**.
- Funding: funding real da HL durante o hold, conforme gravado.
- Saídas fixas M1–M4:
  - stop-loss a **1,0%** contra a posição;
  - take-profit a **1,5%** a favor;
  - saída por tempo ao fim de **4h**.
- SL/TP avaliados com os **candles de 1m da Hyperliquid já gravados pelo bot**
  (high/low), não com mids amostrados a 5 min:
  - long: SL se `low <= stop_price`; TP se `high >= take_profit_price`;
  - short: SL se `high >= stop_price`; TP se `low <= take_profit_price`;
  - se no mesmo minuto high e low tocarem SL e TP, conta **SL** — regra
    conservadora fixa;
  - fill de SL/TP ao preço do nível, ajustado pelo slippage fixo;
  - saída por tempo ao **close do minuto que completa 4h**, ajustado pelo
    slippage fixo.
- M5 pode alterar a sua própria especificação dentro dos limites infraestruturais
  do plano, mas execução, custos, uma posição por símbolo e critérios de kill
  passam pelo mesmo ledger paper.

## 4. Critérios de kill, leitura e duração da chave

Para cada modelo:

- **KILL:** se `n_indep >= 100` e PF líquido `<= 1,0`.
- **KILL antecipado:** drawdown líquido do modelo `<= -25%` do capital paper
  atribuído. Este kill fica declarado como guarda-rail largo/decorativo para
  eventos persistentes, não como protecção de um único evento.
- **INCONCLUSIVO:** `n_indep < 30` ao fim de 90 dias de decisão.
- **INCONCLUSIVO por frequência insuficiente:** se a regra não conseguir gerar
  30 trades independentes em 90 dias, é não validável na prática; não é FAIL.
- **Expiração da chave:** o modelo pára e o estado nesse momento fica
  INCONCLUSIVO, nunca PASS/FAIL.
- Não há PASS operacional nem promoção. Um bom resultado é apenas evidência para
  uma proposta de screening posterior.

`n_indep` conta trades fechados por modelo/símbolo sem sobreposição dentro do
mesmo símbolo. A correlação BTC/ETH/SOL entre símbolos é uma limitação
declarada; o dashboard/report deve mostrar também uma contagem conservadora de
clusters temporais sobrepostos como diagnóstico, não como critério.

### Calendário da chave, aquecimento e relógio de 90 dias

Decisão registada do dono em 2026-11-27:

- **Fases 1–2 e calibração:** usar uma chave de **30 dias**. Neste período não há
  trades paper; serve para mapear campos, validar o recorder e medir taxas de
  disparo no aquecimento.
- **Antes da primeira trade:** upgrade para a chave anual — **99 USD**. Fonte do
  preço: `https://liquidate.fun/data/access`, consultado em 2026-11-27. Se o
  upgrade não estiver activo, não há primeira trade; a Fase 3 fica bloqueada e o
  aquecimento continua fora do resultado.
- **Relógio de 90 dias:** começa na primeira trade paper válida do experimento,
  não na compra da chave nem no início do aquecimento. Os dias de aquecimento não
  contam para o resultado nem para `n_indep`.
- **Frequência planeada:** o alvo de calibração de M1/M2 é ~1–2 entradas por
  moeda e por dia. Se esse alvo se materializar, corresponde aproximadamente a
  **90–180 entradas por modelo em 90 dias** nos três símbolos antes de perdas por
  dados degradados e restrições operacionais. É uma meta de desenho, não uma
  garantia; o critério de INCONCLUSIVO `n_indep < 30` mantém-se.
- M3/M4/M5 não são calibrados por esta regra de frequência e não têm `n` esperado
  estimável com as fontes permitidas.

## 5. Diagnósticos obrigatórios (não são critérios)

No fim do período, para cada modelo:

1. Spearman IC entre o sinal numérico e o retorno forward a 1h e 4h.
   - M1: `S1`; M2: `S2`; M3: `S3`.
   - M4: `direction * confidence`, com `direction=+1` long, `-1` short; `wait`
     excluído do IC.
   - M5: sinal agregado da especificação vigente, se for representável; se não
     for, reportar como não aplicável com razão.
2. Percentagem de ciclos sem decisão por dados degradados.
3. Chamadas/dia reais, MB/dia, percentagem de chamadas falhadas, percentagem de
   respostas com `alerts`, latência `meta.as_of -> gravação`.
4. Para M4: percentagem de `wait`, percentagem de `not_decided`, respostas
   inválidas e distribuição de confidence.
5. Para M5: número de mudanças, tempo por versão, PnL antes/depois de cada
   mudança sem reatribuir retroactivamente, fontes consultadas e resultado do
   backtest que motivou cada mudança.

## 6. Fidelidade declarada

- Stops/TPs e posições da Hyperliquid são dados reais/on-chain na medida em que
  a Liquidate.Fun os observa; mesmo assim são dados de terceiro, sem controlo
  sobre revisões ou cobertura.
- Mapas de liquidação de CEX são modelos estimados a partir de OI e pressupostos
  de alavancagem, não ordens observadas.
- Liquidações CEX são subestimadas; Binance está limitada a 1/s/símbolo no
  stream público. M2 é por isso conservador e pode perder cascatas grandes.
- Entradas usam mid HL `allMids` gravado no ciclo; não usam preço agregado de
  terceiros. Mesmo assim, um mid não é garantia de fill real.
- SL/TP usam high/low de candles HL de 1m já gravados pelo bot. Isto melhora a
  fidelidade face a mids de 5 min, mas continua sem tick data: dentro do minuto,
  a ordem exacta dos toques é desconhecida. Por isso a regra conservadora fixa é
  SL quando SL e TP são tocados no mesmo minuto.
- Slippage fixo pode subestimar custo em stress e sobrestimar em momentos calmos.
- Latência entre `meta.as_of` e decisão é medida e declarada. Dados velhos ou com
  alerts não produzem decisão, com o limite próprio de 30 min apenas para
  `hl_orders` por causa da cadência publicada do endpoint.
- O histórico inicial da API é curto (~2,5 meses de barras de 5 min desde
  set/2026), insuficiente para baseline-signal gate; este experimento é forward.
- Correlação entre BTC/ETH/SOL reduz independência estatística mesmo com uma
  posição por símbolo.

## 7. Aritmética verificada antes dos dados

Lição aplicada do FundCarry: cada limite foi calculado numericamente para evitar
um tecto activo em 100% dos casos sem ninguém notar.

### 7.1 Custos e breakeven

- Slippage por lado: 0,020%.
- Taker por lado: 0,045%.
- Fricção total por lado: **0,065%**; round trip: **0,130%**.
- Trade de 1 000 USD: custo+slippage de entrada = **0,65 USD**; round trip sem
  funding = **1,30 USD**.
- TP bruto 1,5% = +15,00 USD; líquido antes de funding ≈ **+13,70 USD**.
- SL bruto -1,0% = -10,00 USD; líquido antes de funding ≈ **-11,30 USD**.
- Breakeven win-rate sem funding, ignorando saídas por tempo:
  `11,30 / (13,70 + 11,30) = 45,2%`.

### 7.2 Limites de posição

- Três símbolos x 1 000 USD = máximo **3 000 USD gross por modelo**.
- Sobre 10 000 USD de capital paper, gross máximo = **30%** do capital; o limite
  não está trivialmente activo nem é decorativo por estar alto demais para a
  conta paper.
- Se as três posições baterem SL ao mesmo tempo: perda estimada sem funding =
  `3 x 11,30 = 33,90 USD`, ou **0,339%** do capital.
- O kill de drawdown a -25% (-2 500 USD) não é uma protecção de um único evento;
  é um guarda-rail de perda persistente/catastrófica. Fica como está por decisão
  do dono, mesmo sendo decorativo na prática.

### 7.3 Escala de mercado e calibração de θ por taxa de disparo

#### Fontes públicas usadas

| Fonte | Data/hora dos números | Números usados |
|---|---|---|
| CoinGlass `https://www.coinglass.com/open-interest/BTC` | consultado 2026-11-27 ~03:15–03:20 UTC | OI agregado BTC ≈ **41,2B USD**; OI HL BTC ≈ **2,07B USD** |
| CoinGlass `https://www.coinglass.com/open-interest/ETH` | consultado 2026-11-27 ~03:15–03:20 UTC | OI agregado ETH ≈ **20,2B USD**; OI HL ETH ≈ **1,15B USD** |
| CoinGlass `https://www.coinglass.com/open-interest/SOL` | consultado 2026-11-27 ~03:15–03:20 UTC | OI agregado SOL ≈ **4,00B USD**; OI HL SOL ≈ **307M USD** |
| Liquidate.Fun `https://liquidate.fun/data/access` | exemplos públicos timestamped 2026-11-19 23:15/23:26 UTC; página consultada 2026-11-27 | BTC: sell stops 1% abaixo **3,5M USD/98 ordens**; buy stops 1% acima **2,1M USD/89 ordens**; stops+TP >=100k no book **88M USD**; triggers de venda dentro de 2% **9,7M USD** |
| Liquidate.Fun `https://liquidate.fun/data/access` | exemplo público de 8h em 2026-11-19; página consultada 2026-11-27 | BTC: **121,7M USD** longs liquidados vs **14,2M USD** shorts → líquido ≈ **107,5M USD em 8h**, média ≈ **13,4M USD/h** |
| OpenAPI Liquidate.Fun `https://mcp.liquidate.fun/openapi.json` | v1.20, consultado 2026-11-27 | `/v1/hl_orders`: “every 15 minutes” |

Não foram usados retornos. Os números acima são valores de mercado/fluxo em USD.

Caveat de agregação: os totais CoinGlass “All” são uma ordem de grandeza pública
do mercado de derivados e incluem venues/instrumentos que a Liquidate.Fun pode
não agregar exactamente da mesma forma (por exemplo CME). O denominador operacional
do modelo será o OI agregado reportado pela própria Liquidate.Fun; os cálculos
abaixo servem para escala, não para substituir esse denominador.

#### Porque as variantes A/B foram removidas

A escala real mostra que nenhum limiar fixo escolhido à priori era defensável sem
medir frequência:

- M1/BTC: 1% do OI HL ≈ **20,7M USD**, cerca de **14,8×** o desequilíbrio público
  de exemplo ≈**1,4M USD**; 0,025% do OI HL ≈ **0,518M USD**, apenas **0,37×**
  esse mesmo desequilíbrio.
- Por isso nenhuma frequência pode ser inferida desses dois pontos: um limiar
  baixo dispara até num snapshot de referência comum; um limiar alto exige stress
  de cauda. A taxa tem de ser medida no aquecimento.
- M2/BTC: 0,25% do OI agregado ≈ **103M USD/hora**, cerca de **7,7×** a média
  horária do episódio público de stress; 0,025% ≈ **10,3M USD/hora**, cerca de
  **0,77×** essa média. Também aqui a frequência não pode ser extrapolada de uma
  única âncora.

Conclusão: a única parte fixada à priori é a **regra de calibração**, não o valor
numérico de θ.

#### Regra de calibração fixada à priori

1. **Janela de aquecimento `W`:** os primeiros **7 dias UTC completos** com
   recolha utilizável na Fase 2. Se a Fase 2 tiver menos de 7 dias completos,
   usam-se todos os dias completos disponíveis, com mínimo de **3**. Um dia só
   conta como utilizável se pelo menos **80%** dos ciclos esperados do endpoint
   relevante existirem, estiverem frescos e não tiverem `meta.alerts` — 144
   ciclos/dia para snapshot/M2 e 96 ciclos/dia para hl_orders/M1 (Revisão 3). As datas
   exactas, dias excluídos e percentagens de cobertura são registados na emenda
   de calibração.
2. **Dados permitidos:** apenas as séries temporais dos sinais `S1`/`S2`,
   timestamps, frescura e alerts gravados durante `W`. É proibido usar retornos,
   PnL, resultados de SL/TP ou qualquer medida de rentabilidade.
3. **Unidade de θ:** θ é o limiar do sinal normalizado já definido (`S1` ou
   `S2`). Porque o alvo é por moeda, calibra-se `theta1[coin]` e
   `theta2[coin]` separadamente para BTC, ETH e SOL.
4. **Candidatos:** zero mais todos os valores positivos observados de `abs(S)`
   em `W` para esse modelo/moeda, sem duplicados.
5. **Taxa simulada sem retornos:** para cada candidato, percorre-se a grelha de
   decisão em ordem temporal. Quando `S != 0`, `abs(S) >= theta` e não há
   bloqueio operacional simulado, conta-se uma entrada. Essa entrada bloqueia novas
   entradas nesse símbolo durante **4h**, o hold máximo registado. A taxa é
   `entradas_simuladas / dias_utilizáveis_em_W`. Não se simulam SL/TP nem PnL,
   porque isso usaria retornos; a taxa medida é por isso uma taxa de oportunidades
   de entrada sob ocupação máxima, não uma previsão exacta de trades reais.
6. **Alvo:** ~**1–2 entradas por moeda e por dia**. Escolhe-se o candidato cuja
   taxa medida fica mais próxima de **1,5/dia** dentro do intervalo [1, 2]. Em
   empate, escolhe-se o θ maior — o mais selectivo. Se nenhum candidato cair em
   [1, 2], escolhe-se deterministicamente o candidato cuja taxa fica mais próxima
   do intervalo; em empate, o θ maior. O desvio é declarado na emenda.
7. **Emenda obrigatória antes da primeira trade:** a emenda datada regista a
   janela `W`, dias/ciclos excluídos, versão/hash do código de calibração, a
   tabela `theta1[coin]`/`theta2[coin]`, as taxas medidas por moeda e equivalentes
   em USD usando o OI médio observado no aquecimento. Depois da primeira trade,
   θ fica imutável durante os 90 dias.
8. **Fora do resultado:** todos os dados em `W` ficam fora do resultado forward,
   do relógio de 90 dias e de `n_indep`.

Se a calibração não puder ser executada por falta de dados válidos, o modelo
afectado fica BLOCKED/INCONCLUSIVE; não se improvisa outro limiar depois de ver
resultados.

### 7.4 M3 — funding é demasiado pequeno para ser a tese

- Dispersão limiar: 0,005% por 8h.
- Hold máximo: 4h, metade do período de 8h.
- Funding esperado durante um hold completo, com prorata linear simples:
  `0,005% / 2 = 0,0025%`.
- Fricção round trip: **0,130%**.
- Razão custo/funding: `0,130 / 0,0025 = 52×`.

Conclusão aritmética: receber funding não pode ser a tese de M3. A tese só pode
ser convergência do prémio relativo HL vs outras venues. Funding real entra no
ledger, mas é um termo secundário.

### 7.5 Orçamento da API

Projectado na recolha base:

- snapshot: 3 símbolos x 144 ciclos/dia = **432 chamadas/dia**;
- hl_orders: 3 x 96 ciclos/dia = **288 chamadas/dia**;
- carry: 3 x 24 = **72 chamadas/dia**;
- health: **24 chamadas/dia**;
- total projectado: **816 chamadas/dia** <= 850/dia da recolha.

M5 tem quota própria hard-cap de **150 chamadas/dia**. Total esperado 966/dia;
tecto combinado do bot **1 000/dia** (recolha 850 + M5 150), metade do limite
de 2 000/dia do plano de 30 dias.
Qualquer endpoint extra entra por emenda e tem de manter estes tectos.

### 7.6 Chave partilhada com outro projecto (CLAREZA)

A mesma chave é usada pelo projecto CLAREZA (dashboard público do dono,
servidor separado). Regras fixadas antes dos dados:

- Tecto do bot: **1 000 chamadas/dia** (recolha 850 + M5 150), aplicado no
  código com contador persistente que recusa chamadas acima do tecto.
- Uso do CLAREZA: decidido pelo dono, fora deste experimento. Margem
  disponível ao CLAREZA dentro do limite da chave: **1 000/dia** (30 dias) ou
  ~5 000/dia (anual). Não é verificável daqui.
- Limite por minuto da chave (120/min) é partilhado; o bot usa ≤ ~10 por ciclo.
- **Qualquer 429, 403 ou recusa por quota** no bot é dado em falta: o ciclo
  fica `not_decided` com a causa registada, nunca preenchido depois. A
  percentagem de ciclos perdidos por quota é reportada em separado no
  diagnóstico (§5.3), para se distinguir falha da API de consumo do CLAREZA.
- Calendário: os **30 dias são de teste** (Fases 1–2 e calibração, sem
  trades). Upgrade para o plano anual antes da primeira trade; o relógio de
  90 dias só começa com a chave anual activa (§4).

### 7.7 Fornecedor LLM (M4 e M5)

- **Fornecedor:** Marin (`https://fabric.marin.io/v1`, formato OpenAI-compatible;
  docs `https://docs.marin.io`, consultadas 2026-12-18). Modelos de pesos
  abertos em GPUs operadas pela Marin, Zero Data Retention por defeito.
- **Modelo:** `deepseek-v4.1-flash-1214` (versão datada; contexto 1 048 576
  tokens; reasoning opcional; saída estruturada). Preço publicado: 0,027 USD
  entrada / 0,16 USD saída por 1 M tokens.
- **Parâmetros fixos do M4:** reasoning **ligado**; `temperature = 0`;
  `max_tokens = 8 000` (reasoning conta para este tecto — as docs avisam que um
  tecto baixo pode esgotar-se a pensar e não dar resposta, o que geraria `wait`
  sistemático); saída por `json_schema` estrito.
- **Chave:** `MARIN_API_KEY` (vault ou env), nunca em código, logs ou commits.
  Domínio `fabric.marin.io` entra na allowlist do auditor (AUDIT-003).
- **Orçamento:** crédito de oferta de **30 USD**, partilhado M4+M5. Estimativa
  M4: 96 decisões/dia × ~15 000 tokens entrada + ~1 500 saída ≈ 1,4 M entrada
  + 0,14 M saída/dia ≈ **0,06 USD/dia ≈ 1,8 USD/mês**. M5 sem tecto próprio de
  tokens, mas com tecto de custo **≤ 0,20 USD/dia** imposto no código, para
  limitar o gasto num crédito partilhado (M4+M5 ≤ 0,26 USD/dia; 90 dias
  ≈ 23 USD).
- **Validade do crédito:** os 30 USD de oferta **expiram a 2027-01-14**
  (painel Marin, consultado 2026-12-18) e são partilhados com outros projectos
  do dono. Decisão do dono (2026-12-18): M4/M5 arrancam com este crédito e o
  dono garante nova conta/crédito Marin antes da expiração. Trocar de conta ou
  de chave **com o mesmo fornecedor e o mesmo model ID** não muda a
  `agent_version`; trocar de fornecedor ou de modelo muda.
- Qualquer intervalo sem crédito é `not_decided` com causa, contado no
  diagnóstico §5; não pára o relógio de 90 dias nem é preenchido depois.
- **Alerta** quando o saldo Marin < 5 USD (via notifier). Crédito esgotado,
  429, 5xx ou timeout → ciclo `not_decided` com causa, nunca preenchido depois.
- **Modelo retirado pela Marin** (o catálogo muda) → M4 pára (`not_decided`)
  até emenda datada com novo modelo = nova `agent_version`, trades separadas.
- `max_tokens`, temperatura e modelo são registados em cada decisão (§ Fase 5
  do plano).

## 8. Governança de alterações

- Nenhuma estratégia, regra, limiar, universo, prompt ou parâmetro muda depois
  de ver resultados.
- Mudanças só por emenda datada, antes dos dados que afecta.
- A emenda de calibração de θ é a excepção planeada e registada neste documento:
  os dados de aquecimento existem antes dela, mas a regra exacta de como os usar
  fica congelada aqui; a emenda apenas regista o output dessa regra e tem de ser
  escrita antes da primeira trade/resultado.
- Mudanças de M5 são permitidas porque o objecto do experimento é o processo de
  adaptação, mas ficam registadas em `lf_agent_changes` com spec versionado,
  sha256, justificação, fontes, backtest motivador e PnL acumulado no momento.
- M5 nunca reescreve histórico, nunca reinicia NAV e nunca promove regras.
- O dashboard deve mostrar badge **“EXPERIMENT — sem evidência”** em todos os
  cards M1–M5.

## 9. O que este rascunho ainda não fixa

- Os valores numéricos de `theta1[coin]` e `theta2[coin]` — intencionalmente.
  Serão produzidos pela regra de calibração do §7.3 e fixados por emenda datada
  antes da primeira trade.
- Nomes literais dos campos JSON da API — serão documentados na Fase 1 em
  `docs/LIQUIDATEFUN_FIELDS.md`, sem alterar as quantidades conceptuais acima.
- Schema exacto do pacote `lf_agent_input_v1` — será congelado antes da primeira
  decisão M4, com sha256 do ficheiro de prompt e do schema.
- Se um endpoint não fornecer uma quantidade conceptual essencial, o modelo
  afectado fica BLOCKED/INCONCLUSIVE; a regra não é redesenhada para usar outro
  campo depois dos dados.

Estas lacunas são emendas operacionais já previstas, não decisões económicas
pendentes do dono. Fora elas, o rascunho está pronto para aprovação e congelamento.

## Revisão 1 — 2026-11-27

Mudanças feitas nesta revisão e porquê:

1. **§1 M1/M2:** os limiares deixaram de estar fixos como valores únicos e
   passaram a `theta1`/`theta2` com variantes A/B, porque a aritmética inicial
   usava OI hipotético demasiado baixo. Nenhuma variante foi escolhida; ficou
   marcada como decisão do dono.
2. **§2:** corrigida a contradição de frescura do `hl_orders`. O limite próprio
   passou a 25 min, com a conta 15 min de cadência publicada do endpoint + 10 min
   de cadência de recolha. Fonte: OpenAPI v1.20 consultado em 2026-11-27.
3. **§2/§3:** fixada a fonte única do preço de entrada: mid HL público `allMids`,
   capturado pelo recorder no ciclo da decisão, nunca o preço agregado do
   `/v1/snapshot`; stale >60 s = sem decisão.
4. **§3/§6:** SL/TP passaram a avaliar high/low dos candles HL de 1m já gravados
   pelo bot. Se SL e TP forem tocados no mesmo minuto, conta SL. Saída por tempo
   ao close do minuto das 4h. Razão: maior fidelidade que mids de 5 min.
5. **§4:** adicionada a contradição de calendário chave 30 dias vs critérios de
   90 dias/`n_indep>=100`, com as opções (i) chave anual 99 USD e critérios
   inalterados ou (ii) chave 30 dias declarada EXPLORATÓRIA. Decisão do dono.
6. **§4/§7.3:** adicionados n esperados aos 30/90 dias para M1/M2 por variante.
   M3/M4/M5 ficam explicitamente não estimáveis com as fontes permitidas.
7. **§1 M3/§7.4:** hipótese reescrita como convergência do prémio relativo HL vs
   outras venues. Removido “receber funding” como motivo, porque 0,0025% de
   funding esperado em 4h é ~52× menor que 0,13% de fricção round trip.
8. **§7.3:** refeita a escala M1/M2 com OI público real aproximado de BTC/ETH/SOL
   (CoinGlass, consultado 2026-11-27 ~03:15–03:20 UTC) e âncoras públicas
   Liquidate.Fun de stops/liquidações em USD. Acrescentado caveat de que o
   “All” da CoinGlass pode não ser o mesmo agregado operacional da Liquidate.Fun.
   As frequências ficam explicitadas como intervalos de planeamento, com método
   declarado. Não foram usados retornos.
9. **§6:** actualizadas as limitações de fidelidade para refletir entrada por
   `allMids` e SL/TP por candles de 1m.

## Revisão 2 — 2026-11-27

Mudanças feitas nesta revisão e porquê:

1. **Estado/§9:** o documento passou a **RASCUNHO — PRONTO PARA APROVAÇÃO — NÃO
   REGISTADO**, sem decisões económicas A/B pendentes.
2. **§1/§7.3:** removidas as variantes A/B de `theta1`/`theta2`. Foram substituídas
   por uma regra única de calibração pela taxa de disparo, alvo ~1–2 entradas por
   moeda e por dia, medida no aquecimento da Fase 2, sem retornos, com aquecimento
   fora do resultado e θ fixado por emenda antes da primeira trade. Razão: o dono
   escolheu frequência controlada em vez de limiares económicos arbitrários.
3. **§7.3:** corrigida a incoerência da antiga estimativa M1-B. Como 0,518M era
   apenas 0,37× o desequilíbrio público de referência de 1,4M, a estimativa de
   15–45 entradas BTC/90d não era defensável; foi removida em vez de substituída
   por outra extrapolação inventada.
4. **§2/§4:** registado que os dias de aquecimento não contam para o resultado,
   para `n_indep` nem para o relógio de 90 dias.
5. **§4:** registada a decisão de calendário do dono: chave de 30 dias para as
   Fases 1–2 e calibração; upgrade para a chave anual de 99 USD antes da primeira
   trade; relógio de 90 dias começa na primeira trade.
6. **§8:** acrescentada a excepção planeada da emenda de calibração de θ, para não
   contradizer a regra geral de emendas antes dos dados/resultados.

## Revisão 3 — 2026-12-10 (antes de congelar)

Pedido do dono: dividir a chave 1 000/1 000 entre o bot e o CLAREZA.
- Recolha: snapshot 5 → **10 min** (432/dia); hl_orders 10 → **15 min**
  (288/dia — igual à cadência publicada do endpoint, sem perda de informação
  nova); carry e health inalterados. Total 816/dia, tecto 850.
- M5: quota 200 → **150/dia**. Tecto combinado do bot **1 000/dia**.
- Frescura: hl_orders 25 → **30 min**; snapshot 10 → **15 min**.
- Calibração §7.3: ciclos esperados por dia passam a 144 (snapshot/M2) e 96
  (hl_orders/M1); critério de 80% mantém-se.
- Custo declarado: M2 decide com dados até ~15 min, não ~10. SL/TP (candles
  HL 1m) e preço de entrada (`allMids`) não usam a API e não são afectados.

## Revisão 4 — 2026-12-18 (antes de congelar)

- M4 e M5 passam a ter fornecedor e modelo fixados: `deepseek-v4.1-flash-1214`
  via Marin (§7.7), parâmetros do M4 fixos (reasoning ligado, temperature 0,
  max_tokens 8 000, json_schema).
- Orçamento LLM: crédito 30 USD partilhado; M5 com tecto de custo
  0,20 USD/dia; alerta abaixo de 5 USD; esgotamento/retirada = `not_decided`.
- Crédito de oferta expira 2027-01-14 e é partilhado com outros projectos;
  M4/M5 usam-no também em trades; o dono garante nova conta Marin antes da
  expiração (mesmo model ID = mesma `agent_version`); falhas = `not_decided`.

## Emenda 1 — 2026-12-19 (antes de qualquer decisão M4)

Pacote `lf_agent_input_v1`: o bloco `carry` aceita idade ≤ 70 min (1 recolha
horária + 10 min de margem). M3 mantém ≤ 10 min. Razão: com 10 min o M4 só
decidiria 1 de 4 slots/hora; o funding é lento. Zero chamadas extra.

## Emenda 2 — 2026-12-19 (antes de qualquer trade; decisão do dono)

Motivo: o dono não financia o plano anual sem evidência e recusa prazos de 90
dias. O experimento passa a ser um **teste curto com veredicto duro**, dentro
de **dois planos mensais** da chave Liquidate.Fun (o actual, até 2027-01-09, e
uma renovação contígua). Substitui, para este experimento, o calendário da
chave e o relógio de 90 dias do §4. Tudo o resto mantém-se.

1. **Chave:** plano mensal actual + **uma** renovação mensal feita pelo dono
   antes de 2027-01-09. Não há terceira renovação nem plano anual antes do
   veredicto. Falha de renovação → ciclos `not_decided` com causa; o fim da
   janela não se desloca.
2. **Calibração (§7.3):** janela de aquecimento `W` = dias UTC completos
   **2026-12-19, 20 e 21** (o mínimo de 3 dias já previsto). Mesma regra de
   dia utilizável (≥ 80 %), mesmos candidatos, mesmo alvo ~1,5/moeda/dia,
   empate → θ maior, sem retornos. Se algum destes dias não for utilizável,
   acrescenta-se o dia seguinte até haver 3 utilizáveis e o início desliza.
   Os θ resultantes entram numa emenda datada antes da primeira trade.
3. **Janela de decisão:** da primeira trade válida após
   `experiment_start.json` (alvo 2026-12-22 00:00 UTC) até **ao dia anterior
   ao `access_until` da renovação** (≈ 2027-02-07). ≈ 47 dias. Sem
   prolongamento.
4. **Modelos em teste:** M1, M2, M3, M4 e **M5**. O M5 arranca já (dry até
   `experiment_start.json`), com o desenho e os limites da Fase 6 do plano;
   unidade de avaliação = o agente inteiro, NAV contínua desde a sua primeira
   trade válida.
5. **Veredicto por modelo no fim da janela** (substitui o readout de 90 dias):
   - **CANDIDATO** ⇔ (a) PF líquido acima do **p99** de 1 000 réplicas com
     **direcção aleatória** nos mesmos instantes de entrada e mesmas regras de
     saída/custos (M5: aleatória com o mesmo número de trades e distribuição
     de durações), **e** (b) `n_indep ≥ 30`, **e** (c) PF líquido > 1.
     p99 e não p95: cinco modelos em paralelo; com p95 a probabilidade de
     pelo menos um passar por acaso seria ~23 %.
   - **FAIL** se `n_indep ≥ 30` e falhar (a) ou (c).
   - **INCONCLUSIVO** se `n_indep < 30`.
   - Kills do §4 (DD ≤ −25 %; `n_indep ≥ 100` e PF ≤ 1) mantêm-se durante a
     janela. Nunca PASS: CANDIDATO é apenas o critério de compra abaixo.
6. **Regra de compra do plano anual (fixada antes dos dados):** o dono compra
   o anual **só se pelo menos um modelo terminar CANDIDATO**. Nesse caso, o
   período seguinte serve de confirmação fora da amostra com regras
   inalteradas. Sem nenhum CANDIDATO, a chave expira e o experimento fecha.
7. **Sem decisões a meio:** o dashboard mostra tudo em tempo real, mas nenhum
   resultado intermédio antecipa o fim, muda regras/limiares de M1–M4 ou
   altera a regra de compra. O M5 altera a sua própria spec por desenho.
8. **Limitação declarada:** ~47 dias só detectam vantagens grandes; uma
   vantagem pequena e real pode sair FAIL/INCONCLUSIVO. É aceite pelo dono
   como critério de compra, não como prova de ausência de vantagem.

## Emenda 3 — 2026-12-20 (antes de qualquer trade; decisão do dono)

Motivo: o dono quer trades já. M3, M4 e M5 não dependem da calibração do
§7.3; só M1 e M2 precisam de θ. Tudo o resto mantém-se.

1. **Arranque escalonado.** M3, M4 e M5 abrem posições a partir do momento
   em que `data/liquidatefun/experiment_start.json` válido existir no
   servidor (alvo 2026-12-20). M1 e M2 ficam `awaiting_calibration` até à
   Emenda 4 (θ1/θ2 calibrados nos dias 19–21/12, alvo 2026-12-22) e ao
   respectivo `thetas.json`. A janela de cada modelo começa na sua primeira
   trade válida; todas terminam no mesmo `window_end`.
2. **`experiment_start.json`** (escrito pelo dono): `start_date` (ISO UTC),
   `amendment_commit` (o commit desta emenda), `window_end` (ISO UTC).
   `window_end` = **2027-02-07T00:00:00Z** (provisório: dia anterior ao
   `access_until` esperado da renovação mensal). Quando a renovação for
   feita (antes de 2027-01-09), `window_end` passa a ser o dia anterior ao
   `access_until` real, por nota datada; nunca mais tarde do que isso, sem
   prolongamento. Ficheiro sem estes três campos → dry.
3. **4.ª condição de CANDIDATO (aprovada pelo dono a 2026-12-19):** além de
   PF > p99 de B1 (direcção aleatória nos mesmos instantes), `n_indep ≥ 30`
   e PF > 1, o PF líquido tem de ficar acima do **p95 de B2**: 1 000
   réplicas com **timing aleatório** (slots válidos da cadência do modelo,
   último slot = `window_end` − hold máximo) e a **mesma mistura
   long/short**. As réplicas de B1 e B2 replicam as mesmas regras de saída
   (SL/TP intrabar em velas HL 1m, SL ganha empates, hold máximo; M5 com os
   parâmetros da spec vigente na entrada), mesmos custos e funding. Razão:
   B1 sozinho premeia viés de regime (ex.: só short numa queda).
4. **Regras de execução declaradas antes da primeira trade** (como
   implementadas e testadas nas Fases 3–6):
   - funding: taxa horária HL aplicada a cada fronteira de hora UTC com a
     posição aberta, com sinal por lado;
   - SL/TP calculados sobre o preço de **entrada executado** (mid ±
     slippage 0,020 %); taker 0,045 %/lado sobre o notional executado;
   - S3: mediana das outras venues exclui HL e valores nulos;
   - frescura por feed: snapshot ≤ 15 min, hl_orders ≤ 30 min, carry
     ≤ 10 min para M3 e ≤ 70 min no pacote M4 (Emenda 1), allMids ≤ 60 s.
5. Sem outras alterações a regras, limiares ou critérios.

## Emenda 4 — 2026-12-22 (θ de M1/M2; antes de qualquer trade de M1/M2)

Calibração §7.3 corrida a 2026-12-22T02:10:16Z por
`scripts/research/liquidatefun_calibrate.py` (só leitura do recorder,
artefacto `data/liquidatefun/calibration/calibration_20261222T021016Z.{json,md}`
no servidor). Dias utilizáveis: **2026-12-19, 20 e 21** (cobertura 100–102 %);
18/12 e 22/12 parciais, excluídos. Regra cumprida: sem retornos, alvo
~1,5 entradas/moeda/dia em [1, 2], empate → θ maior. Taxa simulada resultante
**1,333 entradas/dia** em todos os pares.

| Modelo | BTC | ETH | SOL |
|---|---|---|---|
| **θ1 (M1, S1)** | 0.02547391 | 0.01089570 | 0.00869288 |
| **θ2 (M2, S2)** | 0.00046183 | 0.00053874 | 0.00064593 |

Candidatos avaliados: M1 290 por moeda; M2 434–437 por moeda.

Estes θ entram em `data/liquidatefun/thetas.json` (`{"theta1": {...},
"theta2": {...}}`) no servidor; M1 e M2 começam a decidir com entradas a
partir daí. A janela de M1/M2 começa na sua primeira trade válida e termina
no `window_end` da Emenda 3. Os θ ficam fixos até ao fim da janela.

## Nota datada — 2026-12-22

2026-12-22 — M5: features de tempo e horário fixo de investigação; regras de M1–M4 inalteradas

Detalhe da implementação (M5 apenas):

- Quatro features de tempo entram na lista fechada do spec M5, funções
  puras do instante t (estruturalmente incapazes de look-ahead), disponíveis
  no backtest e no trading pelo mesmo `compute_features`:
  - `utc_hour` (0–23), `utc_weekday` (0–6, segunda=0);
  - `session` — codificação ordinal cronológica: 0 = sem sessão
    (21:00–24:00), 1 = asia só (00:00–07:00), 2 = asia+europa (07:00–08:00),
    3 = europa só (08:00–13:30), 4 = europa+eua (13:30–16:00), 5 = eua só
    (16:00–21:00); sessões asia 00–08, europa 07–16, eua 13:30–21 UTC,
    intervalos semi-abertos, sobreposições como valores próprios;
  - `min_to_funding_reset` — minutos até à próxima fronteira de funding
    00/08/16 UTC estritamente futura; exactamente numa fronteira vale 480.
- Sessões de investigação do M5 passam a horas fixas UTC — **00:30, 07:30,
  13:00, 19:00** — em vez de 6 h desde o arranque. Slots perdidos com o
  daemon parado são saltados, nunca recuperados em rajada. O tecto de
  custo diário passa a 0,50 USD/dia por decisão do dono da mesma data
  (ver a segunda nota de 2026-12-22).

## Nota datada — 2026-12-22 (segunda)

M5 a 64000 tokens por resposta, timeout de 1200 s; M1–M4 inalterados

Detalhe da implementação (M5 apenas):

- `MAX_TOKENS_PER_CALL` 16 000 → **64 000**. A documentação da Marin não
  declara máximo de saída para `deepseek-v4.1-flash-1214` ("Max output: not
  stated" — docs.marin.io/api/models.md e models.json `max_output_tokens:
  null`, consultado 2026-12-22), pelo que vale a decisão do dono. M4 mantém
  os seus 8 000 do prereg — intocado.
- `MarinClient(timeout_s=1200, max_retries=1)` apenas no runner do M5; os
  defaults do cliente (120 s, 3 retries) continuam a servir o M4. O research
  corre em thread própria (`m5-research`) com ligações SQLite separadas — um
  call longo não bloqueia o trading do M5.
- Respostas vazias passam a contar para o custo: o usage de cada tentativa
  falha entra nos totais da sessão e no `daily_cost_usd`; o tecto diário é
  re-verificado antes de gastar o retry; ausência de usage é registada como
  tal. `finish_reason` passa a gravar-se também nos passos com tool_calls.
- **Tecto de custo diário 0,20 → 0,50 USD/dia** (decisão do dono
  2026-12-22): `DAILY_COST_CAP_USD`, system prompt, painel e comentários
  passam a ler/refletir o novo valor.

## Nota datada — 2026-12-22 (terceira)

M1, M2, M3 e M5 passam a decidir 45 s após cada fronteira de 5 min; a
varredura de saída começa no primeiro minuto completo após a entrada

- **Defeito corrigido.** M1–M3 e M5 avaliavam com o instante arredondado à
  fronteira de 5 min, mas o recorder só grava o mid `allMids` segundos depois
  dela. O único mid visível tinha ~5 min e a regra congelada dos 60 s recusava
  todas as entradas (`mid_stale`). Nenhum destes quatro modelos tem trades
  anteriores a esta nota. M4 já decidia a +45 s e não foi afectado.
- **Correcção.** O instante de decisão, de frescura, de entrada e de fecho é o
  instante real, 45 s após a fronteira, como no M4. A cadência de cada modelo
  mantém-se. A frescura do mid mantém-se em ≤ 60 s e nenhuma linha gravada
  depois do instante de decisão é usada. Sinais, θ, SL/TP, hold, custos e
  critério de veredicto não mudam.
- **Varredura de saída (M1–M5 e réplicas B1/B2).** Uma entrada a meio de um
  minuto deixa de varrer a vela desse minuto, cujos máximo e mínimo incluem
  preços anteriores à entrada. Aplica-se daqui para a frente; as trades já
  fechadas do M4 não são recalculadas. As réplicas das trades antigas do M4
  usam a regra nova.
- Os sinais recusados antes desta nota não geram trades retroactivas.

## Nota datada — 2026-12-22 (quarta)

M5: a repetição de uma resposta vazia passa a ser feita sem raciocínio

- Na sessão das 19:00 UTC, um passo gastou os 64 000 tokens a raciocinar e não
  respondeu, nas duas tentativas (`finish_reason="length"`). Repetir o mesmo
  pedido repete a falha.
- Só essa repetição passa a levar `chat_template_kwargs.enable_thinking=false`,
  a solução documentada pela Marin para este caso. Todas as outras chamadas
  mantêm o raciocínio ligado, e cada passo regista em que modo foi feito.
- Aplica-se apenas à investigação do M5. M1–M4 e o tecto de custo não mudam.

## Nota datada — 2026-12-23

Correcções de auditoria F-04, F-05 e F-08; regras de entrada, θ, SL/TP e
trades já fechadas inalterados

- **F-04 — funding.** A regra escrita passa a ser aplicada ao instante real
  de saída gravado na trade (`exit_ts`): conta-se cada fronteira horária UTC
  `H` com `entry_ts < H <= exit_ts`. Antes disto, uma saída encontrada pela
  varredura de velas podia excluir a fronteira da própria vela de saída por
  usar o timestamp da vela como limite. A correcção é forward-only: nenhuma
  trade histórica é recalculada nem reescrita.
- **F-05 — expiração da chave depois de `window_end`.** Depois do fim da
  janela, `key_expired` já não abre um closeout nem pode terminar o modelo
  como INCONCLUSIVO à frente da evidência estatística B1/B2. Antes de
  `window_end` a regra de expiração da chave mantém-se inalterada.
- **F-08 — janela e preço em B2.** A janela de entradas aleatórias de B2
  começa na primeira trade válida do próprio modelo, não na data de arranque
  vazia do experimento. Se não existir close de vela válido para um instante
  sorteado, essa réplica/trade é excluída como `no_entry_price`; B2 nunca
  substitui esse preço pelo `entry_mid` da trade real nem pelo preço de
  outra trade. A distribuição passa a contar estas exclusões na evidência.
- **Canonicalização das velas 1m.** As velas de 1 minuto passam a ser lidas
  pelo início do minuto. Antes, a fonte de produção apresentava
  `candles_1m.timestamp_ms` como `close_time` da vela (`:59.999`). O efeito
  da leitura corrigida é alinhar as features de velas do M5 ao minuto
  pretendido; as saídas encontradas pela varredura podem ocorrer até 1
  minuto mais cedo do que na leitura não canonicalizada. A correcção é
  forward-only: nenhuma trade já fechada é recalculada nem reescrita.
- Nada nesta nota muda sinais, θ, regras de entrada, SL/TP, hold, custos ou
  a regra conservadora SL+TP na mesma vela. Nenhum resultado histórico é
  apagado ou recalculado por esta nota.

## Emenda 5 — 2026-12-23 (M6, antes de qualquer decisão ou trade do modelo)

M6, agente de eventos, aprovado pelo dono; arranque obrigatoriamente em dry

- A especificação completa e vinculativa do M6 fica registada em
  `notes/liquidatefun-m6-spec-2026-12-23.md`. Essa especificação passa a fazer
  parte deste preregistro por referência, incluindo os dados, o detector, as
  acções, a execução, a memória, o custo, o veredicto, a retenção e o arranque.
- O prompt inicial do agente fica versionado em `prompts/lf_agent_m6_v1.md` e
  é exactamente o texto do §11 da especificação. O `agent_version` do M6 é o
  hash do prompt, do schema, dos parâmetros, da versão do pacote e das regras
  dos §4–§7; qualquer mudança cria uma versão nova.
- M1–M5 não mudam: nem regras, nem prompts, nem dados, nem horários, nem o
  `agent_version` do M4. O M6 é um modelo paper adicional, sem chamadas novas
  à Liquidate.Fun e sem texto vindo da internet no pacote do agente.
- O arranque é dry: decisões e custo são gravados, mas nenhuma posição abre.
  O M6 só sai de dry depois de verificação do dry pelo auditor e da existência
  de `data/liquidatefun/m6_start.json` com `start_date` e `amendment_commit`.
  Sem esse ficheiro válido fica sempre em dry. Trades fechadas nunca são
  recalculadas nem reescritas.


## Emenda 6 — 2026-12-23 (orçamento Liquidate.Fun: consumidor m6; decisão do dono)

- Junta-se o consumidor **`m6`** à tabela do §7.5/§7.6 com **500 chamadas/dia**.
  `collect` fica em 850/dia e `m5` em 150/dia, inalterados. O total combinado do
  bot sobe de **1 000 para 1 500/dia**, dentro das 2 000/dia do plano de 30
  dias da chave. A margem do projecto CLAREZA desce de **1 000 para 500/dia**,
  por decisão do dono de 2026-12-23 — substitui o valor do §7.6.
- Um estado de orçamento escrito antes desta emenda não tem a chave `m6`: lê-se
  como **0** — sem reset e sem perda da contagem do dia dos outros consumidores.
- Esgotar o `m6` nunca bloqueia `collect` nem `m5`: os sub-caps por consumidor
  mantêm-se independentes, como sempre.
- O tecto máximo do `m6` está dimensionado em 384 chamadas/dia (96 news +
  24 catalysts + 72 context + 192 de eventos); os 500/dia ficam com margem
  para repetições contadas e arranques. Os dados recolhidos pelo `m6` servem
  o pacote do agente M6 — ver a Emenda 2 de
  `notes/liquidatefun-m6-spec-2026-12-23.md`.

## Nota datada — 2026-12-24 (arranque do M6)

O M6 saiu de dry e abre posições paper desde **2026-12-24T04:31:31Z**, por
ordem do dono. Esta nota regista o arranque; não altera regras, limiares nem
critérios.

- **Versão instalada:** commit `256d3588dbed1d03b97a196106262ae933474e4d`,
  `agent_version` `38e5b0c135…`, pacote `lf_m6_input_v3`, prompt
  `prompts/lf_agent_m6_v2.md`. Emenda de referência em `m6_start.json`:
  `34c82b11c13b74fa189ed9210ca22673af6d4245`.
- **Dry da v2:** desde 2026-12-23T19:21:14Z, mais de 9 h (mínimo: 8 h). Até às
  04:20 UTC: 109 decisões, todas `decided`; latência mediana 10,2 s e máxima
  31,9 s; custo 0,076 USD; 21 entradas pedidas em 16 decisões (11 long,
  10 short), nenhuma aberta.
- **Eventos no dry (ETH):** a 2026-12-23T22:05:05Z chegaram `flow` e
  `hl_stops`; a 2026-12-24T01:06:05Z falharam ambos por timeout de 4,5 s,
  entraram como `missing` e a decisão seguiu. O dono aceitou o primeiro como
  prova do circuito de eventos.
- **Diferença entre a versão testada e a instalada (PR #67):** notícias
  ordenadas por hora e resultado do evento fechado no fim do prazo. Na versão
  instalada houve duas decisões completas em dry antes do arranque.
- **Primeira decisão fora de dry:** 2026-12-24T04:35:45Z, `wait` nas três moedas.
- Entradas pedidas em dry não contam para o veredicto. O fim da janela
  mantém-se em 2027-02-07T00:00:00Z (provisório).

## Nota datada — 2026-12-27 (tolerância de réplicas sem resolução)

Regra fixada pelo dono **antes do veredicto**, na sequência da reprodução em
`05cccd9` (M6, 60 trades, janela de 45 dias, 1000 réplicas): uma vela de 1m
em falta deixava `unresolved=1` em 60000 e um fecho do agente de 40 s deixava
`unresolved=1000`, e em ambos os casos o veredicto ficava bloqueado apesar de
1000/1000 PF. A partir desta data:

- Uma saída sem preço é **excluída da réplica** e contada em
  `n_unresolved_replays`, em B1 e B2. Nunca recebe PnL inventado.
- O veredicto só bloqueia se faltar PF em alguma réplica pedida, ou se, num
  dos controlos, `unresolved / (réplicas x trades)` exceder **5%**
  (`MAX_UNRESOLVED_REPLAY_FRACTION` em
  `src/research/liquidatefun/benchmark.py`). Exactamente em 5% o veredicto
  é calculado.
- Mantém-se o bloqueio do B1 por `no_entry_price` e a regra F-08 do B2
  (entradas sem preço excluídas dentro da réplica, nunca cotadas por outro
  trade).
- A evidência grava a contagem e a percentagem de réplicas sem resolução de
  B1 e de B2 (`n_unresolved_replays` e `unresolved_replay_pct`).

## Nota datada — 2026-12-27 (instalação do PR #72)

- **Hora:** 2026-12-27T04:31:18Z, commit
  `ea70ccaabcea42cb5125ba0eb53e08a27fbc59b8`, nos serviços `lf-paper` (M1–M3),
  `lf-agent` (M4), `lf-m5` e `lf-m6`. Posições abertas iguais antes e depois.
- **O que muda no M6 a partir desta hora:** a execução é registada quando a
  resposta de preços (`allMids`) chega, e é essa hora que conta para o limite de
  90 s das entradas. As trades anteriores mantêm a hora medida antes do pedido
  e não são recalculadas.
- **O que não muda:** sinais, prompts, custos, limites e `agent_version` do M4
  (`64f1693b…`) e do M6 (`38e5b0c1…`). M1 a M4 correm as mesmas regras.
- O cálculo do veredicto com a tolerância de 5% fica activo na mesma versão.
