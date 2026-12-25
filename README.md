# Escritório de Trade — Robô Binance Futuros

Robô que roda de graça no **GitHub Actions**, acorda a cada **5 minutos**,
analisa os contratos perpétuos USDT da **Binance Futures USDⓈ-M** e mostra as
melhores oportunidades com score explicado por departamento.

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

Em **Settings → Secrets and variables → Actions → Secrets**, cadastrar:

| Secret | O que é |
| --- | --- |
| `BINANCE_API_KEY` | API Key ID gerado pela Binance para a chave Ed25519 |
| `BINANCE_PRIVATE_KEY` | Chave privada Ed25519 em formato PEM (a pública vai na Binance) |

Permissões da chave na Binance: **leitura + Futuros ligados**;
**saque e transferência desligados**.

A variável `TRADING_ENABLED` (em **Variables**) só deve virar `true` depois
do modo `check` confirmar saldo/posições e com decisão explícita do dono.
Sem ela, o padrão é `false`.

## Como rodar manualmente

1. Aba **Actions** → **Escritório de Trade Bot** → **Run workflow**.
2. Modo `check`: só leitura — saldo Futuros, posições e ordens abertas.
   Sem secrets, ele avisa e termina sem erro feio.
3. Modo `scan`: scanner completo; só opera se `TRADING_ENABLED=true`,
   secrets presentes e todas as travas passarem.
4. Modo `backtest`: avaliação histórica walk-forward simples (1h, custos
   incluídos, sem otimização de parâmetros).

O agendamento roda `scan` a cada 5 minutos (o GitHub pode atrasar em horários de pico; não dependa de precisão de relógio). Isso **não é HFT**: entre uma
execução e outra o mercado anda sozinho, protegido apenas pelo stop/alvo já
colocados na Binance. Execuções agendadas do GitHub também podem atrasar.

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
  ordens, API key ou assinatura. Os secrets continuam só em
  **GitHub Secrets**, que não são expostos pelo repositório público.
- **A Binance pode recusar o IP do runner do GitHub com HTTP 451**
  (localização restrita). A primeira execução manual de `scan`/`check`
  confirma se o runner sorteado é aceito. Se der 451 de forma consistente,
  este executor não serve para operar e será preciso um servidor em região
  permitida — sem VPN/proxy para burlar a restrição.
- Score é heurística explicável, não previsão. Indicadores atrasam.
- Slippage real pode superar o estimado, principalmente em notícia.
- Se a Binance mudar endpoints/permissões, o modo `check` deve ser rodado
  antes de qualquer liberação de trading.
