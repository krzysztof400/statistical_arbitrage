```shell
uv run python -c "import json,urllib.request as u; d=json.load(u.urlopen('https://api.bybit.com/v5/market/tickers?category=linear'))['result']['list']; d=[x for x in d if x['symbol'].endswith('USDT') and '-' not in x['symbol']]; d.sort(key=lambda x: float(x['turnover24h']), reverse=True); print(' '.join(x['symbol'] for x in d[:30]))" > symbols.txt

cat symbols.txt

uv run python bybit_recorder.py --symbols $(cat symbols.txt) --depth 50 --out ./data
```