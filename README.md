# Escritório de Trade — Robô Binance Futuros

Robô que analisa os contratos perpétuos USDT da **Binance Futures USDⓈ-M**
e mostra as melhores oportunidades com score explicado por departamento.

## Onde ele roda (desenho atual)

O primeiro teste real rodando direto no **GitHub Actions** retornou
**Binance HTTP 451**: a Binance recusou o IP/localização do servidor do
GitHub. Sem VPN/proxy para burlar restrição, o desenho mudou:

- **Render (plano free)** executa o robô de verdade
  (`server.py` + `render.yaml` neste repositório). O Blueprint define
  **dois** serviços iguais, só muda a região:
  - `escritorio-trade-bot` em **Singapore** (principal);
  - `escritorio-trade-bot-fra` em **Frankfurt** (teste, ver abaixo).
- **GitHub Actions** só serve de despertador: a cada **5 minutos** ele
  chama `POST /run` no Render com um token secreto no header
  `X-Run-Token`. Quem fala com a Binance é o Render.

### O que aconteceu no primeiro teste real (25/12/2026)

O serviço de Singapore subiu (**Live**, plano **Free**), o GitHub
acordou ele (workflow verde), mas o primeiro scan retornou
**Binance HTTP 418**: o IP compartilhado do Render em Singapore já
estava temporariamente banido pela Binance por excesso de pedidos
(o limite é por IP, e o IP é dividido com outros usuários). Não foi
erro da conta nem do token, e nenhuma ordem foi enviada. O workflow
do GitHub foi **desativado** para não ficar chamando durante o ban.

Por isso o Blueprint ganhou o serviço de teste em **Frankfurt**
(`escritorio-trade-bot-fra`, também **Free**, trading desligado).
Frankfurt **pode ou não** funcionar — o IP de lá também pode receber
418, e a região também pode receber 451. É um teste, não uma garantia.

### Backoff automático em HTTP 429/418

Se a Binance responder **429** (limite de pedidos) ou **418** (ban
temporário do IP), o robô:

- lê o header `Retry-After` e/ou o "banned until" da mensagem, quando
  a Binance informa; sem informação, espera um mínimo conservador
  (60s no 429, 15 min no 418);
- expõe só `retry_after_seconds` e `banned_until` no `/status` e nos
  logs — nunca IP, saldo, secret ou dados da conta;
- **recusa novos scans** até o prazo acabar: `POST /run` responde
  `429 {"error": "binance_backoff", ...}` e o `/status` mostra
  `state: "backoff"`, sem chamar a Binance de novo;
- guarda esse prazo **só na memória**: reinício ou novo deploy do
  Render zera o backoff (por isso o workflow fica desativado até o
  teste manual decidir a região).
- `GET /health` responde só `{"status": "ok"}` e `GET /status` mostra
  apenas estado, horários e um resumo redigido do último scan — nunca
  saldo, secrets ou IDs de ordens.
- No plano free o Render "dorme" após um tempo sem visitas; a chamada
  do GitHub acorda o serviço (a primeira resposta pode demorar um pouco).

> **Trading começa DESLIGADO.** Sem a variável `TRADING_ENABLED` igual a
> exatamente `true`, o robô só analisa. Nenhuma ordem é enviada.
>
> **Sem promessa de lucro.** Trade com alavancagem pode perder dinheiro,
> inclusive rápido. O teste foi dimensionado para uma banca de 5 USDT.

## O que ele analisa

- Todos os contratos perpétuos USDT em negociação (triagem por liquidez,
  spread e movimento).
- Análise profunda multi-timeframe (**15m / 1h / 4h**) nos melhores candidatos:
  tendência (EMAs), momentum (RSI/MACD), volatilidade (ATR), volume,
  estrutura de preço (rompimento, pullback, suporte/resistência).
- Regime geral BTC/ETH e força relativa do ativo contra o BTC.
- Derivativos: funding, variação de open interest, long/short ratio e
  taker buy/sell nos candidatos principais.
- Liquidez, spread do book e custo estimado de taxas/slippage.
- Penalidades: ativo esticado da média, funding extremo, volatilidade
  anormal, baixa liquidez, spread alto e conflito entre timeframes.
- Score 0–100 por departamento: Tendência, Momentum, Estrutura,
  Volume/liquidez, Derivativos, Regime/força relativa e Custo/risco,
  com motivos e recusas nos logs/resumo da execução.

## Regras de risco do teste (travadas no código)

- Banca de teste: **5 USDT**; **uma posição por vez**; margem **isolada**.
- Stop loss e take profit obrigatórios, colocados logo após a entrada.
  Se a proteção falhar, o robô tenta fechar a posição na hora.
- Risco máximo estimado: **0,10 USDT** por operação comum.
- **BTCUSDT/ETHUSDT só com score excepcional** (mínimo 82) e risco máximo
  de **0,25 USDT**. Score mínimo comum: 72.
- Parada no dia ao perder **0,50 USDT** realizado (inclui taxas e funding).
- Alavancagem máxima: 5x comum, 10x ETH, 20x BTC — só o necessário para
  atingir o notional mínimo, sem usar a banca inteira como margem.
- Respeita os filtros reais da Binance (`minNotional`, `stepSize`,
  `tickSize`, `minQty`) e o saldo disponível. Se o risco mínimo não couber,
  a operação é recusada.
- Conta em Hedge Mode é recusada (use One-way Mode neste teste).

## Secrets necessários (nunca no código, nunca no chat)

Os secrets ficam no **painel do Render** (variáveis de ambiente do
serviço), nunca neste repositório público. No `render.yaml` eles estão
marcados com `sync: false`, ou seja: o Render pede os valores na
criação do Blueprint e eles não são gravados no GitHub.

| Variável | O que é |
| --- | --- |
| `RUN_TOKEN` | Senha longa e aleatória que o GitHub usa para acordar o robô. O mesmo valor vai depois num secret do GitHub. Nunca mandar no chat. |
| `BINANCE_API_KEY` | API Key ID gerado pela Binance para a chave Ed25519 |
| `BINANCE_PRIVATE_KEY` | Chave privada Ed25519 em formato PEM (a pública vai na Binance) |
| `TRADING_ENABLED` | Começa `false`. Só vira `true` depois do teste de leitura confirmar saldo/posições e com decisão explícita do dono. |

Permissões da chave na Binance: **leitura + Futuros ligados**;
**saque e transferência desligados**.

## Deploy no Render (passo a passo)

1. Criar conta gratuita no Render e entrar no painel.
2. **New → Blueprint** e conectar este repositório
   (`escritorio-trade-bot`, branch `main`). O Render lê o `render.yaml`
   sozinho e cria os dois web services Python do plano **free**:
   Singapore (`escritorio-trade-bot`) e Frankfurt
   (`escritorio-trade-bot-fra`).
3. Quando ele pedir as variáveis `sync: false` de cada serviço:
   - `RUN_TOKEN`: usar **o mesmo valor** nos dois serviços (é o mesmo
     que está no secret do GitHub). Não mandar no chat.
   - `BINANCE_API_KEY` e `BINANCE_PRIVATE_KEY`: deixar **em branco**
     por enquanto — o robô só analisa, sem operar. Elas entram depois,
     na aba **Environment** do serviço que for escolhido.
4. Confirmar/Apply e esperar os deploys terminarem. Conferir antes de
   confirmar: os dois no plano **Free**, um em **Singapore** e o outro
   em **Frankfurt**, `TRADING_ENABLED=false` nos dois.
5. Abrir a URL de cada serviço + `/health` no navegador: tem que
   responder `{"status": "ok"}`. Depois abrir `/status`.

Se o Blueprint já existe (caso atual), basta abrir o Blueprint no
painel do Render e fazer **Manual sync**/Apply para ele criar o novo
serviço de Frankfurt a partir do `render.yaml` atualizado; o serviço
de Singapore não muda. Na sincronização, o Render pede as variáveis
`sync: false` do serviço novo: preencher o `RUN_TOKEN` com o mesmo
valor já usado e deixar os campos da Binance em branco.

## Teste de Frankfurt e o despertador no GitHub

O workflow `.github/workflows/bot.yml` já acorda o Render a cada
5 minutos (token num secret do GitHub, nunca no arquivo), mas está
**desativado** desde o HTTP 418 de Singapore. Ele continua desativado
até o teste manual:

1. Com o serviço de Frankfurt **Live**, disparar **um** scan manual
   nele (uma chamada `POST /run` com o token, ou religar o workflow
   apontando para a URL de Frankfurt e rodar uma vez).
2. Conferir o `/status` de Frankfurt: se o scan terminar `ok`, a
   região serve; se voltar `binance_http_418` ou `binance_http_451`,
   Frankfurt também não serve e nada de ficar tentando em loop — o
   backoff segura as chamadas seguintes.
3. Só depois apontar a URL do workflow para o serviço que funcionou
   (Singapore ou Frankfurt) e religar o agendamento de 5 em 5 minutos.

O trecho que acorda o Render no workflow é mais ou menos assim:

```yaml
- name: Acordar robô no Render
  env:
    RUN_TOKEN: ${{ secrets.RUN_TOKEN }}
  run: |
    curl -sS -X POST "https://URL-DO-SERVICO.onrender.com/run" \
      -H "X-Run-Token: $RUN_TOKEN"
```

Isso **não é HFT**: entre uma execução e outra o mercado anda sozinho,
protegido apenas pelo stop/alvo já colocados na Binance. O GitHub pode
atrasar o agendamento em horários de pico.

## Como rodar manualmente (local)

- `python bot.py check` — só leitura; sem secrets, avisa e termina.
- `python bot.py scan` — scanner completo; só opera se
  `TRADING_ENABLED=true`, secrets presentes e todas as travas passarem.
- `python bot.py backtest` — avaliação histórica walk-forward simples.
- `python server.py` — sobe o servidor HTTP local (porta via `PORT`).

## Backtest

`python bot.py backtest --symbols BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT`

Sinal calculado só com candles passados, entrada no candle seguinte,
stop/alvo por ATR, custos estimados e resultado em R. Serve para detectar
estratégia quebrada — passado não garante futuro.

## Fontes oficiais Binance consultadas

- Assinatura e segurança de endpoints (Ed25519, `X-MBX-APIKEY`):
  https://developers.binance.com/docs/binance-spot-api-docs/testnet/rest-api/request-security
- Ordens condicionais migraram para Algo Order (`POST /fapi/v1/algoOrder`,
  `triggerPrice`, `reduceOnly`):
  https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order
- Changelog da migração das ordens condicionais USDⓈ-M:
  https://developers.binance.com/docs/derivatives
- Filtros de símbolo (`PRICE_FILTER`, `LOT_SIZE`, `MIN_NOTIONAL`):
  https://developers.binance.com/docs/derivatives/usds-margined-futures/common-definition
- Exchange info e market data USDⓈ-M:
  https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information
- Long/short ratio e dados de derivativos:
  https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Symbol-Price-Ticker

## Limitações honestas

- Repositório público: **código e logs das execuções são públicos**.
  Por isso o robô nunca imprime saldo, margem, PnL detalhado, IDs de
  ordens, API key ou assinatura. Os secrets ficam só no painel do
  Render (e o `RUN_TOKEN` também num secret do GitHub), fora do código.
- **A Binance recusou o IP do GitHub Actions com HTTP 451** no teste
  real (localização restrita) e **o IP compartilhado do Render em
  Singapore com HTTP 418** (ban temporário por excesso de pedidos de
  outros usuários do mesmo IP). Por isso existe o serviço de teste em
  Frankfurt. Se ele também receber 418/451, o `/status` mostra
  `binance_http_418`/`binance_http_451` e será preciso outra
  região/servidor permitido — sem VPN/proxy para burlar a restrição.
  IP compartilhado de plano free pode voltar a ser banido a qualquer
  momento; o backoff evita piorar, mas não garante disponibilidade.
- Plano free do Render: o serviço dorme sem tráfego e a primeira
  chamada pode demorar (cold start). O estado do `/status` zera a cada
  reinício/deploy.
- Score é heurística explicável, não previsão. Indicadores atrasam.
- Slippage real pode superar o estimado, principalmente em notícia.
- Se a Binance mudar endpoints/permissões, o modo `check` deve ser rodado
  antes de qualquer liberação de trading.
