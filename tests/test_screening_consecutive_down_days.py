# -*- coding: utf-8 -*-
"""Offline contracts for the consecutive-down-days daily feature and its filter."""

import pandas as pd
import pytest

from src.services.screening.daily import _consecutive_down_days
from src.services.screening.filter import (
    apply_hard_filters,
    requires_daily_features,
    without_daily_filters,
)
from src.services.screening.models import HardFilterConfig


@pytest.mark.unit
@pytest.mark.parametrize(
    ("closes", "expected", "label"),
    [
        ([10.0, 9.0, 8.0], 2, "two down days"),
        ([10.0, 9.0, 8.0, 9.0], 0, "last session turned up"),
        ([10.0, 11.0, 12.0], 0, "rising series"),
        ([10.0, 9.0, 8.0, 7.0], 3, "three down days"),
        ([10.0, 9.0, 8.0, 7.0, 8.0], 0, "rebound after three down days"),
        ([10.0, 10.0, 10.0], 0, "flat series is not a decline"),
    ],
)
def test_consecutive_down_days_counts_trailing_declines(closes, expected, label):
    assert _consecutive_down_days(pd.Series(closes)) == expected, label


@pytest.mark.unit
@pytest.mark.parametrize("closes", [[], [10.0]])
def test_consecutive_down_days_returns_none_without_enough_history(closes):
    # 数据不足时必须是「缺失」而不是 0，否则会被当成「没有连跌」误判为满足条件
    assert _consecutive_down_days(pd.Series(closes)) is None


@pytest.mark.unit
def test_consecutive_down_days_ignores_non_numeric_entries():
    series = pd.Series([10.0, "bad", 9.0, 8.0])
    assert _consecutive_down_days(series) == 2


@pytest.mark.unit
def test_consecutive_down_days_filter_keeps_only_matching_rows():
    frame = pd.DataFrame(
        [
            {"code": "600000", "name": "two-down", "consecutive_down_days": 2},
            {"code": "600001", "name": "three-down", "consecutive_down_days": 3},
            {"code": "600002", "name": "one-down", "consecutive_down_days": 1},
        ]
    )
    filters = HardFilterConfig(consecutive_down_days_min=2)
    kept = apply_hard_filters(frame, filters)
    assert list(kept["code"]) == ["600000", "600001"]


@pytest.mark.unit
def test_consecutive_down_days_filter_drops_rows_with_missing_value():
    frame = pd.DataFrame(
        [
            {"code": "600000", "name": "known", "consecutive_down_days": 2},
            {"code": "600001", "name": "unknown", "consecutive_down_days": None},
        ]
    )
    kept = apply_hard_filters(frame, HardFilterConfig(consecutive_down_days_min=2))
    assert list(kept["code"]) == ["600000"]


@pytest.mark.unit
def test_consecutive_down_days_is_registered_as_a_daily_filter():
    # 未登记时该条件会在快照阶段被当作快照字段，导致误判/报错
    assert requires_daily_features(HardFilterConfig(consecutive_down_days_min=2)) is True
    assert requires_daily_features(HardFilterConfig(consecutive_down_days_max=5)) is True
    assert requires_daily_features(HardFilterConfig()) is False


@pytest.mark.unit
def test_without_daily_filters_strips_the_new_key():
    stripped = without_daily_filters(HardFilterConfig(consecutive_down_days_min=2))
    assert stripped.consecutive_down_days_min is None
    assert stripped.consecutive_down_days_max is None
    assert requires_daily_features(stripped) is False


@pytest.mark.unit
def test_default_config_does_not_filter_on_the_new_field():
    # 现有策略不设置该键时必须完全不受影响
    frame = pd.DataFrame([{"code": "600000", "name": "any", "consecutive_down_days": 0}])
    kept = apply_hard_filters(frame, HardFilterConfig())
    assert len(kept) == 1
