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
    with open(METRICS_OUT, encoding='utf-8') as _fh:      # 句柄显式关闭：Windows 上不关会拖住只读产物
        allocations = json.load(_fh)['allocations_v27']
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


def last_failure(tag=None):
    """fetch() 不返回失败类别（成功给文本、失败给 None），类别只在 API_LOG 条目里。

    带 tag 时按 tag 找自己那一条，不靠位置：`DC.API_LOG` 的尾条前提是"本进程只发过我这
    两次请求"，这个前提在生产里成立，在验证器里不成立（判据 11 的扫描器、Task 8 的隔离
    自检都可能往同一个列表里追加条目）。tag 版的判据与位置无关。
    """
    entries = [e for e in DC.API_LOG if tag is None or e.get('tag') == tag]
    return entries[-1].get('failure') if entries else None


def _raw_segment(line):
    m = re.search(r'="([^"]*)"', line)
    return m.group(1) if m else ''


def parse_tencent(raw):
    """字段索引出处 finance_deep_collector.py:477-486：f[1]名 f[3]现价 f[30]报时 f[32]涨跌 f[37]成交额(元)。
    本仓库对腾讯只用过这五个索引，所以这里只读这五个——日内高低/开/量属新浪证据面。"""
    out = {}
    for line in (raw or '').strip().split(';'):
        if '="' not in line:
            continue
        code = line.split('=')[0].replace('v_', '').strip()
        f = _raw_segment(line).split('~')
        if len(f) < 38 or not f[3]:
            continue
        try:
            out[code] = {'name': f[1], 'last': float(f[3]),
                         'pct': float(f[32]) if f[32] else None,
                         'amount_yi': round(float(f[37]) / 1e8, 4) if f[37] else None,
                         'quote_stamp': stamp8(f[30]), 'quote_raw': f[30]}
        except ValueError:
            continue
    return out


def parse_sina(raw):
    """行情索引出处 finance_deep_collector_v25.py:113-132（必须全格式，s_ 短格式 v[30] 越界）。
    fx_ 行是另一种形状、比行情行短（生产实测 18 个字段——DEEP_OUT['fx_spot_cross_check']['fx_shkdcny']
    里的 raw_n；v[0]时间 v[1]bid v[2]ask v[3]昨收 v[9]名 v[10]日涨跌），
    所以形状分流必须在行情长度门槛**之前**：顺序写反，整条 FX 通道会被 `len(v) < 32` 静默吃掉，
    而它是我们唯一有成功证据的 HKDCNY 现汇来源。
    字段切割必须走 `_raw_segment`（只取引号内整段），不能 `line.split('="')[1]`——后者把行尾的 `";`
    留在最后一个字段上。行情行有 v[31] 兜着，污染落在没人读的下标上；被读的下标一旦恰好落在末位
    （最短合法形状 11 字段时的 v[10]），
    day_pct 就会被静默存成 `0.14";`。
    代价：载荷引号没闭合（响应被截断）时取不到整段，整条放弃，而不是存下半截数据。"""
    quotes, fx = {}, {}
    for line in (raw or '').split('\n'):
        line = line.strip()
        if 'hq_str_' not in line or '="' not in line:
            continue
        key = line.split('hq_str_')[1].split('=')[0]
        v = [x.strip() for x in _raw_segment(line).split(',')]
        try:
            if key.startswith('fx_'):
                if len(v) < 11:
                    continue
                fx = {'pair': key, 'bid': float(v[1]), 'ask': float(v[2]),
                      'prev_close': float(v[3]), 'name': v[9],
                      'day_pct': v[10], 'stamp_raw': v[0]}   # 单一 FX 通道：fx 就是那条记录，'pair' 自带身份
                continue
            if len(v) < 32:                          # 短格式/截断：宁可整条不采
                continue
            quotes[key] = {'name': v[0], 'close': float(v[1]) if v[1] else 0.0,
                           'prev_close': float(v[2]) if v[2] else None,
                           'open': float(v[3]) if v[3] else None,
                           'high': float(v[4]) if v[4] else None,
                           'low': float(v[5]) if v[5] else None,
                           'volume': float(v[8]) if v[8] else None,
                           'amount_yi': round(float(v[9]) / 1e8, 4) if v[9] else None,
                           'quote_stamp': stamp8(v[30]), 'quote_raw': v[30]}
        except (ValueError, IndexError):             # 单行解析炸了不拖垮整帧
            continue
    return quotes, fx