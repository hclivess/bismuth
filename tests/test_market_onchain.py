"""wBIS market price read on-chain (rest_stats.MARKET_POOLS): the reserve maths, with getReserves mocked.

Hermetic — no network: rest_stats._reserves is replaced by a table of fixed reserves.
Run: python3 -m pytest tests/test_market_onchain.py -v
"""
import rest_stats as R


def test_pool_quote_wbis_token1(monkeypatch):
    # wBIS/WETH pool (WETH token0): 2 WETH vs 1,000,000 wBIS; USDC/WETH pool: 3,000,000 USDC vs 1,000 WETH
    res = {"pool": (2 * 10 ** 18, 1_000_000 * 10 ** 8), "usd": (3_000_000 * 10 ** 6, 1_000 * 10 ** 18)}
    monkeypatch.setattr(R, "_reserves", lambda rpc, pair: res[pair])
    q = R._pool_quote("rpc", "pool", "usd", False, True, 6, "uniswap-v2")
    assert abs(q["price_usd"] - 0.006) < 1e-12          # 2 WETH * $3000 / 1M wBIS
    assert abs(q["liquidity_usd"] - 12_000) < 1e-6      # both sides of the pool


def test_pool_quote_wbis_token0(monkeypatch):
    # wBIS/WBNB pool (wBIS token0): 500,000 wBIS vs 5 WBNB; USDT/WBNB pool: 600,000 USDT vs 1,000 WBNB
    res = {"pool": (500_000 * 10 ** 8, 5 * 10 ** 18), "usd": (600_000 * 10 ** 18, 1_000 * 10 ** 18)}
    monkeypatch.setattr(R, "_reserves", lambda rpc, pair: res[pair])
    q = R._pool_quote("rpc", "pool", "usd", True, True, 18, "pancakeswap-v2")
    assert abs(q["price_usd"] - 0.006) < 1e-12          # 5 WBNB * $600 / 500k wBIS
    assert abs(q["liquidity_usd"] - 6_000) < 1e-6
