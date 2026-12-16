"""The monitor must never be able to place, modify or cancel an order: fail if
any broker order endpoint or the live order bridge is referenced in the package
or the replay script."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = list((ROOT / "algotime").rglob("*.py")) + [ROOT / "scripts" / "replay.py",
                                                   ROOT / "scripts" / "delta_check.py"]

FORBIDDEN = [
    r"\bplace_order\b", r"\bmodify_order\b", r"\bcancel_order\b", r"\bsquare_off\b",
    r"\bsquareoff\b", r"\bOrderRouter\b", r"\blive_orders\b", r"\bLiveOrderBridge\b",
    r"\bpreview_order\b", r"\bgtt\b", r"\bbasket_order\b", r"\bplace_basket\b",
    r"\bpaper_engine\b", r"\bPaperTrader\b",
    # Delta Exchange order/position endpoints (the Bitcoin provision is read-only)
    r"/v2/orders\b", r"orders/batch", r"orders/bracket", r"orders/leverage", r"positions/margin",
    r"positions/auto_topup", r"positions/close_all", r"\bbatch_orders\b", r"\bedit_order\b",
    r"\bset_leverage\b", r'method="(POST|PUT|DELETE)"',
]


def test_no_order_endpoints_referenced():
    hits = []
    for f in FILES:
        text = f.read_text(encoding="utf-8")
        for pat in FORBIDDEN:
            for m in re.finditer(pat, text):
                line = text.count("\n", 0, m.start()) + 1
                hits.append(f"{f.relative_to(ROOT)}:{line}: {m.group(0)}")
    assert not hits, "order-capable symbols found in the monitor:\n" + "\n".join(hits)


def test_breeze_source_only_reads():
    src = (ROOT / "algotime" / "monitor" / "feed.py").read_text(encoding="utf-8")
    api_calls = set(re.findall(r"self\._api\.(\w+)", src))
    assert api_calls <= {"get_historical_data_v2", "get_option_chain_quotes", "generate_session",
                         "get_customer_details"}, api_calls


def test_delta_source_only_reads():
    """The Delta client may touch only the whitelisted read endpoints, with GET."""
    src = (ROOT / "algotime" / "monitor" / "delta.py").read_text(encoding="utf-8")
    paths = set(re.findall(r'"(/v2/[a-z_/]+)"', src))
    assert paths <= {"/v2/history/candles", "/v2/products", "/v2/tickers", "/v2/wallet/balances"}, paths
    assert set(re.findall(r'method="(\w+)"', src)) == {"GET"}
