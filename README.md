# Escritório de Trade — Robô Binance Futuros

Robô que analisa os contratos perpétuos USDT da **Binance Futures USDⓈ-M**
e mostra as melhores oportunidades com score explicado por departamento.

## Onde ele roda (desenho atual)

O primeiro teste real rodando direto no **GitHub Actions** retornou
**Binance HTTP 451**: a Binance recusou o IP/localização do servidor do
GitHub. Sem VPN/proxy para burlar restrição, o desenho mudou:

- **Render (Singapore, plano free)** executa o robô de verdade
  (`server.py` + `render.yaml` neste repositório).
- **GitHub Actions** só serve de despertador: a cada **5 minutos** ele
  chama `POST /run` no Render com um token secreto no header
  `X-Run-Token`. Quem fala com a Binance é o Render.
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
   sozinho: web service Python, plano **free**, região **Singapore**.
3. Quando ele pedir as variáveis `sync: false`:
   - `RUN_TOKEN`: inventar uma senha longa e aleatória e guardar num
     lugar seguro (ela será usada também no GitHub). Não mandar no chat.
   - `BINANCE_API_KEY` e `BINANCE_PRIVATE_KEY`: podem ficar vazias
     neste primeiro deploy, se o painel permitir — o robô só analisa
     sem operar. Elas entram depois, na aba **Environment** do serviço.
4. Confirmar/Apply e esperar o deploy terminar. Conferir se o plano
   ficou **Free** e a região **Singapore** antes de confirmar.
5. Abrir a URL do serviço + `/health` no navegador: tem que responder
   `{"status": "ok"}`. Depois abrir `/status` para ver o estado.

## Depois do deploy: trocar o despertador no GitHub

Hoje o workflow `.github/workflows/bot.yml` ainda tenta rodar o scan
direto no GitHub (e recebe HTTP 451). Depois que o Render estiver no
ar, o workflow passa a só acordar o Render a cada 5 minutos, mais ou
menos assim (o token fica num secret do GitHub, nunca no arquivo):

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
  real (localização restrita). Por isso quem executa é o Render em
  Singapore. Se o Render também receber 451, o `/status` vai mostrar
  `binance_http_451` e será preciso outra região/servidor permitido —
  sem VPN/proxy para burlar a restrição.
- Plano free do Render: o serviço dorme sem tráfego e a primeira
  chamada pode demorar (cold start). O estado do `/status` zera a cada
  reinício/deploy.
- Score é heurística explicável, não previsão. Indicadores atrasam.
- Slippage real pode superar o estimado, principalmente em notícia.
- Se a Binance mudar endpoints/permissões, o modo `check` deve ser rodado
  antes de qualquer liberação de trading.
