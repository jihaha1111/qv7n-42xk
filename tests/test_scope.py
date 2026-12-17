import pytest

from collector.discovery import Page, explore, token


def params():
    return dict(
        salt="a" * 32,
        existing=[token("a" * 32, "seen01")],
        queries=["term1", "term2"],
        pages=2,
        profiles=8,
        rules={},
        depth=1,
        listings_only=True,
    )


def forbidden(_):
    pytest.fail("loads disabled")


def test_no_direct_loads():
    cfg = params()
    result = explore(cfg, lambda q, p: Page(["seen01", "new01", q]), forbidden)
    assert len(result["pages"]) == 2
    assert result["existing"] == 1 and result["unique"] == 4
    assert all(
        r["status"] == "unverified" and r["label"] == "review"
        for r in result["candidates"].values()
    )
    assert result["coverage"] == "partial" and result["counts"] == {"review": 3}


def test_gate_still_stops():
    result = explore(params(), lambda q, p: Page(state="rate_limited"), forbidden)
    assert result["stop"] == "rate_limited" and len(result["pages"]) == 1
    assert not result["candidates"]


def test_reject_invalid_setting():
    with pytest.raises(ValueError, match="invalid scope"):
        explore(dict(params(), listings_only=1), forbidden, forbidden)
