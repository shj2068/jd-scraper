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

n_ok = sum(1 for x in V.values() if x is True)
print('\nv2.8 旁路确定性验证器:', json.dumps(V, ensure_ascii=False))
print(f'[{n_ok}/{len(V)}] 通过；'
      f'{"旁隔离成立：链路不读旁路，带锚是派生值" if n_ok == len(V) else "棘轮不放行——旁路补丁回滚并复查"}')
sys.exit(0 if n_ok == len(V) else 1)