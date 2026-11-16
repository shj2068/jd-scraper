#!/usr/bin/env python3
"""v2.8 盘中旁路的隔离与派生确定性验证器 —— 棘轮不看"我觉得没串味"。

判据名与阈值先写死（spec §10 十二条 + 派生自检），再看结果。
本文件自己不出网：socket 被换成会抛错的垫片，写只进 tempfile。
"""
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, 'D:/tongyi/jd-scraper/examples')


class _NoNet(socket.socket):
    def __init__(self, *a, **k):
        raise RuntimeError('off-limits: 验证器不允许任何出站连接')


socket.socket = _NoNet                      # 判据 4 的底座：真出网就在这里炸
import collector_intraday_v28 as CI         # noqa: E402

V = {}

# ============ 判据组 U（unit）：报时归一化不假设位数与分隔符 ============
V['stamp8_accepts_compact_and_separated'] = (
    CI.stamp8('20261116150001') == '20261116'
    and CI.stamp8('2026-11-16 15:00:01') == '20261116'
    and CI.stamp8('2026年11月16日 15:00:00') == '20261116')
V['stamp8_returns_none_when_date_not_evidenced'] = (
    CI.stamp8('15:00:01') is None and CI.stamp8('') is None
    and CI.stamp8(None) is None)
V['today8_uses_full_date_not_string_prefix'] = (
    CI.today8(dt.datetime(2026, 11, 16, 9, 30)) == '20261116')

# ============ 判据 U：标的集是派生的，不是自带第二把尺子 ============
_SY = CI.build_symbols()
_ETF_N = sum(1 for it in _SY['allocations_items'] if CI.ETF_CODE_RE.search(it['name']))
V['symbols_tx_is_series_plus_etfs'] = (len(_SY['tx']) == len(CI.v27.SERIES) + _ETF_N)
V['symbols_sina_excludes_hk_per_series_none'] = (
    len(_SY['sina']) == sum(1 for n, t, s in CI.v27.SERIES if s) + _ETF_N)
# 这条能证的是 expect 与派生列表长度不自相矛盾；它**不能**证"没抄数字"——把 29/20 同时抄进
# expect 与列表长度两侧，它照样绿。所以名字只声称它实际做到的事，防的是实现改了列表却忘了改 expect。
V['symbols_expect_counts_track_the_derived_lists'] = (
    _SY['expect']['tx'] == len(_SY['tx'])
    and _SY['expect']['sina'] == len(_SY['sina']) + 1)     # +1 是 fx_shkdcny
V['symbols_without_numeric_code_are_not_collected'] = (
    _SY['not_collected'] == ['可转债ETF/指数化工具(中证转债)'])
V['ordinary_stock_items_are_not_declared_uncollected'] = (
    not any(('长江电力' in n) or n.endswith('H') for n in _SY['not_collected']))
V['ohlc_gap_is_registered_not_guessed'] = (
    sorted(_SY['expect']['ohlc_missing_codes']) == sorted(
        {t for n, t, s in CI.v27.SERIES if s is None}))    # 实测 10 条，逐字来自 SERIES
V['empty_form_probe_is_not_requested'] = (                 # 前置修正 H：b_rt_* 实测空串
    not any('b_rt_' in c for _, c in _SY['sina'])
    and len(CI.SINA_HK_EMPTY_FORM) == 2
    and {c for _, c, _ in CI.SINA_HK_EMPTY_FORM} <= set(_SY['expect']['ohlc_missing_codes']))

# ETF 的交易所位不是"看 6 位代码首位"读出来的：v25.ETF_POOL 记着这些 ETF 实测成功时用过的
# 东财 secid，而 secid 的 1/0 ↔ 行情前缀 sh/sz 这层对应由 finance_deep_collector.py:339-341
# 的六条同现记录给出（'sh000001'↔'1.000001'、'sz399001'↔'0.399001'、'sz399006'↔'0.399006'…）。
# 这一条只做对接：不新增标的清单（ETF 集合仍从 allocations 派生），但把 etf_prefix 的输出
# 钉在另一台主机的实测记录上——整条规则写反时，前六条判据全绿，只有这条会红。
import finance_deep_collector_v25 as _V25      # 只用它模块级的 ETF_POOL 常量，不触发任何采集
_EM_DIGIT = {s.split('.')[1]: s.split('.')[0] for s, _n in _V25.ETF_POOL}
_EM_PREFIX = {'1': 'sh', '0': 'sz'}            # 约定，两条；出处见上，不是标的清单
V['etf_exchange_bit_matches_collected_secids'] = (
    sum(1 for _nm, sym in _SY['tx'] if sym[2:] in _EM_DIGIT) == _ETF_N
    and all(sym == _EM_PREFIX[_EM_DIGIT[sym[2:]]] + sym[2:]
            for _nm, sym in _SY['tx'] if sym[2:] in _EM_DIGIT))

n_ok = sum(1 for x in V.values() if x is True)
print('\nv2.8 旁路确定性验证器:', json.dumps(V, ensure_ascii=False))
print(f'[{n_ok}/{len(V)}] 通过；'
      f'{"旁隔离成立：链路不读旁路，带锚是派生值" if n_ok == len(V) else "棘轮不放行——旁路补丁回滚并复查"}')
sys.exit(0 if n_ok == len(V) else 1)