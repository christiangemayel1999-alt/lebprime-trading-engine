"""Trades section pagination (dashboard.js): page slice, pager controls, re-render on page change."""

from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / "dashboard" / "static" / "dashboard.js").read_text(encoding="utf-8")


def test_trades_table_renders_only_the_current_page():
    render = SOURCE[SOURCE.index("function renderTrades()"):SOURCE.index("function renderPerformance()")]
    assert "tradesPageSlice(trades)" in render
    assert "pageRows.map((t) =>" in render and "trades.map((t) =>" not in render
    assert "${tradesPager(pageInfo)}" in render


def test_pager_controls_and_page_sizes():
    assert "const TRADE_PAGE_SIZES = [25, 50, 100, 0];" in SOURCE
    assert 'data-trades-page="${page}"' in SOURCE and "data-trades-size" in SOURCE
    assert "Showing ${info.start + 1}-${end} of ${info.total} trades" in SOURCE


def test_page_state_is_part_of_the_render_signature_and_bound_once():
    assert '"section-trades":[state.lebprimeTrades,state.positions,state.tradesPage]' in SOURCE
    assert "tradesPage: { page: 1, size: 25 }" in SOURCE
    assert "bindTradesPager();" in SOURCE and "root.dataset.pagerBound" in SOURCE
