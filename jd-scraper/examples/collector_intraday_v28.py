#!/usr/bin/env python3
"""v2.8 盘中旁路快照 —— 交易日盘中只追加的现价帧序列。

与九段日更链路物理隔离：不进 PIPELINE、不进 GATE_STAGES、不参与棘轮、
不写 evolution_journal.json、不修改任何现有文件。产物不被任何现有脚本读取。
隔离由 examples/test_intraday_isolation_v28.py 的 grep + 哈希证明，不靠自觉。
"""
import datetime as dt
import hashlib
import json
import os
import random
import re
import sys
import time

sys.path.insert(0, 'D:/tongyi/jd-scraper/examples')
import finance_deep_collector as DC          # noqa: E402  传输层与失败分类
import finance_deep_collector_v27 as v27     # noqa: E402  标的集唯一来源 SERIES

DATA = 'D:/tongyi/jd-scraper/data'
FRAME_DIR = f'{DATA}/intraday'
LEDGER_PATH = f'{DATA}/intraday_ledger.json'
# 与 v27 的 LEDGER_PATH(=data/ann_density_ledger.json) 不同名不同址，且绝不复用 save_ledger()
DEEP_OUT = f'{DATA}/ah_share_api_deep_data_v27.json'      # 只读
METRICS_OUT = f'{DATA}/ah_share_metrics_v27.json'         # 只读

TX_URL, TX_REF = 'https://qt.gtimg.cn/q=', 'https://gu.qq.com/'
SINA_URL, SINA_REF = 'https://hq.sinajs.cn/list=', 'https://finance.sina.com.cn/'
TX_TAG, SINA_TAG = 'v28-intraday-tx', 'v28-intraday-sina'   # 两次调用在 API_LOG 里的身份


def stamp8(raw):
    """两站报时共用：只从原始串里抠数字，前 8 位当日期；抠不满 8 位就是 None。

    腾讯 f[30] 与新浪 v[30] 的位数/分隔符差异由这里吸收，不在代码里靠推理定死。
    None 不当"看起来像日期"用——调用方按 stamp_unparsable 处置并打印原始字节。
    """
    digs = re.sub(r'\D', '', raw or '')
    return digs[:8] if len(digs) >= 8 else None


def today8(now=None):
    return (now or dt.datetime.now()).strftime('%Y%m%d')


# 新浪港股指数形式：spec §9.1 依 finance_api_probe.py:56 记了两条。该 probe 自己的产物
# （data/finance_api_probe_20261109.json）里这两条的载荷是空串——200/53B/`hq_str_b_rt_hsi="";`。
# 所以它们**不进新浪请求表**，只在这里留名留证据，等哪天有实测的形式再换（前置修正 H）。
SINA_HK_EMPTY_FORM = [('恒生指数', 'hkHSI', 'b_rt_hsi'), ('恒生科技', 'hkHSTECH', 'b_rt_hkHSTECH')]
ETF_CODE_RE = re.compile(r'\((\d{6})\)')
TOOL_NAME_RE = re.compile(r'ETF|指数化工具')


def etf_prefix(code):
    """5x/6x → sh，其余 → sz。交易所位本身有独立证据：`finance_deep_collector_v25.py:39`
    的 `ETF_POOL` 记着这些 ETF 实测成功时用过的东财 secid（`1.510300`/`0.159915`…），
    `1`/`0` 与 `sh`/`sz` 的对应由 `finance_deep_collector.py:339-341` 六条同现记录给出；
    判据 `etf_exchange_bit_matches_collected_secids` 把这条函数输出与那份记录对账。
    仍未证的是腾讯/新浪是否接受这个形态——由第 0 步打印 unfilled_codes 兜底：
    非空就改规则，不是放过那一帧。"""
    return 'sh' if code[0] in '56' else 'sz'


def build_symbols():
    tx, sina, not_collected, items = [], [], [], []
    for name, tx_sym, sina_sym in v27.SERIES:
        tx.append((name, tx_sym))
        if sina_sym:
            sina.append((name, sina_sym))
    allocations = json.load(open(METRICS_OUT, encoding='utf-8'))['allocations_v27']
    for sleeve in allocations.values():
        for item in (sleeve.get('items') or []):
            if not isinstance(item, dict) or 'name' not in item:
                continue
            items.append(item)
            m = ETF_CODE_RE.search(item['name'])
            if m:
                sym = etf_prefix(m.group(1)) + m.group(1)
                tx.append((item['name'], sym))
                sina.append((item['name'], sym))
            elif TOOL_NAME_RE.search(item['name']):
                not_collected.append(item['name'])   # 自称指数工具却没有数字代码 → 登记不采
    covered = {c for _, c in sina}
    ohlc_missing = [c for _, c in tx if c not in covered]
    return {'tx': tx, 'sina': sina, 'fx': 'fx_shkdcny', 'not_collected': not_collected,
            'allocations_items': items,
            'expect': {'tx': len(tx), 'sina': len(sina) + 1,
                       'ohlc_missing_codes': ohlc_missing}}