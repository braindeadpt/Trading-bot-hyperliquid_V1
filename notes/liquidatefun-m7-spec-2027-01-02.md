# M7, agente só por eventos: regras (2027-01-02)

**Estado: regras aprovadas pelo dono a 2027-01-02.** Nada está programado. Só
paper. O M1 ao M5 não mudam. O M6 está encerrado e as suas regras também não
mudam.

## 1. O que o M7 testa

Um agente LLM que só entra quando o mercado faz algo raro, vê o gráfico maior e
só desiste quando um nível de preço é perdido, ganha mais do que o acaso depois
de custos?

### De onde vem a ideia

Das 101 trades do M6, fechadas entre 2026-12-24 e 2026-12-29. O M6 terminou por
`kill_pf:n100_pf0.392`.

| Entrada do M6 | Trades | Ganhas | Líquido (USD) | PF | Duração mediana |
|---|---|---|---|---|---|
| Por evento | 24 | 46 % | +34,7 | 2,09 | 54 min |
| Periódica | 77 | 13 % | −174,3 | 0,11 | 15 min |

- As 43 trades com menos de 15 min perderam todas. Nenhuma trade chegou ao stop
  ou ao target: 100 foram fechadas pelo agente e uma no encerramento.
- Os motivos de fecho que o agente escreveu citam, em regra, a inversão do fluxo
  de 5 min.

**Isto não é prova.** As 24 trades por evento vêm de 11 grupos de entradas (menos de 1 h
entre entradas seguidas), só 4 positivos, e sem as 3 melhores o ganho é de 0,64 USD. O grupo foi escolhido
depois de ver os resultados. Estes dados servem para formular a hipótese e nunca
entram no veredicto do M7.

O M6 continuou a registar decisões depois de fechar. Os resultados dessas
decisões **não foram consultados** para escrever estas regras.

## 2. O que muda face ao M6

| | M6 | M7 |
|---|---|---|
| Quando pode abrir | De 5 em 5 min e em eventos | Só em eventos, e só na moeda do evento |
| Quando o agente pode fechar | Sempre | Depois de 30 min e com o nível de saída perdido |
| Gráfico | Última hora e extremos de 24 h | Mais tendência 1h/4h, suportes, resistências e volatilidade |
| Spot | Saldo de compras e vendas | Mais volume spot e origem do movimento |
| Unidade do veredicto | Trades | Momentos de mercado |

Ficam iguais: tamanho, stop, target, prazo máximo, custos, confiança mínima,
modelo de IA e os dados que o M6 já recebia.

## 3. Evento

Avaliado a cada minuto, por moeda, só pelo código. Há cinco famílias:

- **Preço:** variação absoluta a 1 min ou a 5 min. Contam como **uma só** família.
- **Volume** a 5 min.
- **Liquidações** a 5 min.
- **Posições abertas (OI):** variação absoluta a 5 min.
- **Livro de ordens:** desequilíbrio a 25 bp, em módulo.

Dispara quando as duas condições são verdadeiras:

1. **Raro:** o preço passa o percentil 99,9 das últimas 24 h, **ou** duas famílias
   diferentes passam o percentil 99.
2. **Tamanho mínimo:** a maior das variações de preço a 1 min e a 5 min é de pelo
   menos **0,39 %**, três vezes o custo de ida e volta (0,13 %).

Cada medida precisa de 6 h de histórico. Há uma pausa de 5 min por moeda depois
de um evento que gerou chamada, com um máximo de 96 chamadas por dia UTC. Cada
disparo fica gravado, mesmo sem chamada, com a causa.

**Frequência esperada:** nos eventos gravados de 2026-12-24 a 2027-01-01, esta
regra daria cerca de 15 chamadas por dia (entre 4 e 20), contra 25 no M6. Só se
contaram disparos; não se olhou para o preço depois deles.

Um evento é autorização para analisar, não para entrar.

## 4. Entrada

- Uma chamada por evento. Respostas válidas: `wait`, `long` ou `short`, **só para
  a moeda do evento** e só se não houver posição nela.
- `confidence` mínima de 0,60.
- Para abrir, o agente tem de indicar `exit_level`: o preço que, se for perdido,
  prova que estava errado. O código exige que esteja do lado da perda e entre
  **0,30 % e 0,90 %** do preço de entrada. Fora disso não abre
  (`invalid_exit_level`).
- O `exit_level` não pode ser alterado depois.
- Mantêm-se os limites do M6: 15 min sem reabrir a moeda depois de fechar, 8
  entradas por moeda e por dia, e a abertura é descartada se passarem mais de
  90 s entre os dados e a execução.

## 5. Saída

Por esta ordem, em cada minuto:

1. **Stop −1,0 %, target +3,0 % e prazo de 8 h**, aplicados pelo código desde o
   primeiro minuto, mesmo com a IA em baixo.
2. **Decisão do agente**, de 5 em 5 min, só se já passaram **30 min** desde a
   entrada **e** a última vela de 5 min fechou para lá do `exit_level`. O agente
   responde `hold` ou `close`.

Enquanto o nível não for perdido, não há chamada: o agente não pode fechar por
inversão de fluxo, por notícia nem para garantir lucro. Se responder `hold`, volta
a ser perguntado 5 min depois, enquanto o preço continuar para lá do nível.

Se a chamada falhar, a posição mantém-se com o stop e há nova tentativa 5 min
depois.

## 6. Dados novos no pacote

Tudo calculado pelo nosso código, só com velas **fechadas** e com a idade de cada
dado. Um dado em falta entra como `missing`, nunca estimado.

**Gráfico**, a partir de `candles_1m`:

- **Tendência** em 1h e em 4h: `up` se fecho > EMA20 > EMA50, `down` se fecho <
  EMA20 < EMA50, `mixed` nos outros casos.
- **Volatilidade:** ATR de 14 velas de 1h, em percentagem do preço.
- **Níveis:** máximo e mínimo do dia UTC anterior, do dia actual e dos últimos 7
  dias.
- **Suportes e resistências:** extremos de velas de 1h dos últimos 7 dias que
  superam as 5 velas anteriores e as 5 seguintes. Só existem depois de fechadas
  as 5 seguintes. Entram os 3 mais próximos acima e abaixo, com a distância.

**Spot**, das velas públicas de 1 min da Binance (sem chave e sem gastar chamadas
da Liquidate.Fun):

- volume de 5 min a dividir pela mediana das últimas 24 h;
- saldo de compras e vendas agressivas em 5 min.

**Origem do movimento**, uma etiqueta calculada por esta ordem:

1. `stops`: os stops foram pelo menos 10 % das compras (subida) ou das vendas
   (descida) agressivas, segundo `hl_stops`.
2. `spot`: o saldo spot tem o sinal do movimento e o volume spot é pelo menos 2
   vezes a mediana.
3. `perps`: nos outros casos. `unknown` se faltarem os dados.

A etiqueta é informação para o agente, não bloqueia entradas.

Não entram contagens de ondas de Elliott: a contagem depende de quem a faz e muda
com o preço seguinte, por isso não se pode testar.

## 7. Execução, IA e custo

- Notional de 1 000 USD, uma posição por moeda, NAV inicial de 10 000 USD.
- Taker 0,045 % e slippage 0,020 % por lado, mais o funding da Hyperliquid.
- Preço `allMids` pedido depois da resposta da IA.
- Mesmo modelo e parâmetros do M6, com prompt e esquema próprios.
- Estimativa: cerca de **0,02 USD por dia**, ao custo médio por decisão do M6
  (~0,00075 USD). Tecto de 0,20 USD por dia, verificado antes de cada chamada.
- Usa as 500 chamadas diárias da Liquidate.Fun que eram do M6. O total de 1 500
  não sobe e a parte da CLAREZA não muda.

## 8. Critério para passar ou falhar

**Momento de mercado:** grupo de trades, em qualquer moeda, cujos períodos de
posição aberta se sobrepõem em cadeia. Um momento começa quando se abre uma
posição sem nenhuma outra aberta e acaba quando todas fecham. BTC, ETH e SOL
andam muito juntas, e contar cada trade exagerava a amostra.

**Leitura única, aos 30 momentos fechados.** Passa (`CANDIDATO`) só se cumprir
tudo:

1. PF líquido acima de 1.
2. PF acima do percentil 99 de **B1**: as mesmas entradas com direcção sorteada.
   O sorteio é por momento, e todas as trades do momento são invertidas ou não em
   conjunto.
3. PF acima do percentil 95 de **B2**: os mesmos momentos, em bloco, começados em
   minutos sorteados da janela.
4. Resultado líquido ainda positivo **sem o melhor momento**.

**Saída das réplicas de B1 e B2.** Cada réplica tem a sua própria saída, calculada
com o preço que ela encontra: stop, target e 8 h como na secção 5 e, passados 30
min, fecho na primeira vela de 5 min que feche para lá do `exit_level`. O nível
fica à mesma distância percentual da entrada que na trade real, do lado da perda
da réplica. A duração da trade real nunca é usada.

Falhar qualquer uma é `FAIL`. São 1 000 réplicas, com a tolerância de 5 % já
registada na nota de 2026-12-27.

**Paragem antecipada, só para falhar:** aos 15 momentos fechados, se o PF líquido,
calculado só com as trades desses momentos, for igual ou inferior a 0,50, ou em
qualquer altura com drawdown de 5 % do NAV.

**Sem 30 momentos até 45 dias depois do arranque**, ou se acabar antes o acesso à
Liquidate.Fun ou ao crédito Marin: `INCONCLUSIVO`. Não é falha nem aprovação.

Passar não autoriza dinheiro real. Autoriza só a discutir a fase seguinte.

### Limitações declaradas

- É o sétimo modelo e nasceu de um grupo escolhido depois de ver os dados. A
  exigência de dados novos existe por isso.
- Muda várias coisas ao mesmo tempo. Se resultar, não se saberá qual ajudou.
- Aguentar mais tempo pode transformar perdas pequenas em perdas de 1 %.
- 30 momentos só detectam uma vantagem grande. Uma vantagem pequena pode dar
  `FAIL`.
- As réplicas fecham sempre que o nível é perdido, mas o agente pode responder
  `hold`. Não conseguem imitar essa escolha.

## 9. Arranque

1. Aprovação destas regras pelo dono.
2. Código, testes e PR, com auditoria antes do merge.
3. Em produção, pelo menos 8 h em dry e pelo menos um evento completo com todos os
   dados novos.
4. `m7_start.json` com a data e o commit destas regras. Sem ele, fica sempre em
   dry. O M6 só pára quando o M7 arrancar, por ordem do dono.

O M7 depende da renovação da chave Liquidate.Fun (termina a 2027-01-09) e do
crédito Marin (termina a 2027-01-14). Sem a chave renovada, não arranca.

Depois do arranque nenhum número deste documento muda. Uma correcção de avaria
entra como nota datada. Uma mudança de regra obriga a um modelo novo.
