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


def load_ledger(date8, caps, path=None):
    """当日台账缺失就按 caps 新建，存在就只补缺失字段——重启后 cadence 靠它，不靠内存。

    path 参数只为验证器存在：判据 6 的灰度上限会被验证器自己每次跑记的调用吃掉，
    所以 Task 8 的验证器必须能把台账指向 tempfile。生产调用一律不传，走 LEDGER_PATH。
    """
    p = path or LEDGER_PATH
    led = {}
    unreadable = False
    if os.path.exists(p):
        try:
            with open(p, encoding='utf-8') as fh:      # 句柄必须在这里关掉：常驻进程随后要 os.replace 同一路径，
                led = json.load(fh)                     # Windows 上目标文件被自己开着会让 replace 抛 PermissionError
        except (ValueError, OSError):                   # 半截 JSON 与被别的进程占着读不动，都落到这里
            unreadable = True                           # 台账是当日预算的唯一权威：读不出来就不许当成新的一天归零
            led = {}
    if led.get('date') != date8:
        led = {'date': date8}
    led.setdefault('as_of', None)
    led.setdefault('ticks', 0)
    led.setdefault('skipped_ticks', 0)
    led.setdefault('calls_by_site', {})
    led.setdefault('ok_by_site', {})
    led.setdefault('consecutive_fuse_by_site', {})
    led.setdefault('fuse_days_by_site', {})
    led.setdefault('stamp_disagreement', 0)
    led.setdefault('last_tick_ts', None)
    led.setdefault('session_date', None)
    led.setdefault('cadence_s', caps['cadence_s'])
    led.setdefault('stop_reason', None)
    led.setdefault('retired_site', None)
    led.setdefault('non_trading', False)
    led.setdefault('started_at', None)
    if unreadable:                                  # 读不出预算＝预算未知，不是预算为零：tick_plan 见非空 stop_reason 即不放行
        led['stop_reason'] = 'ledger_unreadable'
    return led


def write_ledger(ledger, path=None):
    p = path or LEDGER_PATH
    ledger['as_of'] = dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(ledger, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, p)


def frame_path(date8, path=None):
    return path or os.path.join(FRAME_DIR, f'{date8}.jsonl')


def append_frame(row, path=None):
    p = path or frame_path(row['date8'])
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + '\n')
        fh.flush()
        os.fsync(fh.fileno())


def merge_symbols(tx, sina, fx, expect):
    """腾讯供 last/pct/amount_yi/报时；新浪供 open/high/low/volume/prev_close。
    无新浪源的港股 OHLC 只能缺着——本仓库没有腾讯那几位索引的证据（前置修正 D）。"""
    symbols, unfilled_codes, unfilled_fields = {}, [], []
    for code, t in tx.items():
        s = sina.get(code) or {}
        row = {'name': t.get('name') or s.get('name'), 'last': t.get('last'),
               'pct': t.get('pct'), 'amount_yi': t.get('amount_yi'),
               'prev_close': s.get('prev_close'), 'open': s.get('open'),
               'high': s.get('high'), 'low': s.get('low'), 'volume': s.get('volume'),
               'sina_stamp': s.get('quote_stamp'), 'quote_stamp': t.get('quote_stamp'),
               'quote_raw': t.get('quote_raw')}
        if not row['last'] or row['last'] <= 0:
            unfilled_codes.append(code)
            continue
        if code in expect.get('ohlc_missing_codes', []) and row['high'] is None:
            unfilled_fields.append(code)
        symbols[code] = row
    for code, s in sina.items():            # 腾讯没回这支、新浪回了：新浪行单独成立（fx 不进 quotes）
        if code not in symbols:
            symbols[code] = {'name': s.get('name'), 'last': s.get('close'),
                             'pct': None, 'amount_yi': s.get('amount_yi'),
                             'prev_close': s.get('prev_close'), 'open': s.get('open'),
                             'high': s.get('high'), 'low': s.get('low'),
                             'volume': s.get('volume'), 'sina_stamp': s.get('quote_stamp'),
                             'quote_stamp': s.get('quote_stamp'),
                             'quote_raw': s.get('quote_raw')}
            if not s.get('close'):
                unfilled_codes.append(code)
                del symbols[code]
    return {'symbols': symbols, 'unfilled_codes': sorted(set(unfilled_codes)),   # 两站同时回 0 会各登记一次：这是名单不是计数
            'unfilled_fields': sorted(unfilled_fields),
            'fx_hkd_cny': (fx or {}).get('bid')}


SESSION_TAIL_A, SESSION_TAIL_H = '15:00', '16:00'      # 窗尾：A 15:00、H 16:00（spec §8 规则 5）


def decide_session(tx_stamp, sina_stamp, today, hhmm, ledger, weekend=False):
    """交易日不由日历文件决定（data/ 里没有交易日历，实测），由载荷报时自证。

    两站报时不一致时取较早者——宁可少一帧，不可把昨天标成今天。
    不一致本身计入 stamp_disagreement，它是升第 2 步的前置（非零说明我对报时字段
    的理解仍然错，不许带病升速）。
    """
    if weekend:
        return {'status': 'non_trading_holiday', 'session_date': None,
                'disagreement': False, 'reason': 'weekend'}
    if tx_stamp is None and sina_stamp is None:
        return {'status': 'stamp_unparsable', 'session_date': None,
                'disagreement': False, 'reason': 'no_stamp'}
    fresh = [s for s in (tx_stamp, sina_stamp) if s == today]
    if tx_stamp is None or sina_stamp is None:
        st = 'stamp_unparsable' if not fresh else 'ok'
        return {'status': st, 'session_date': min(fresh) if fresh else None,
                'disagreement': False, 'reason': 'partial_stamp'}
    disagreement = tx_stamp != sina_stamp
    if not fresh:
        return {'status': 'non_trading_holiday', 'session_date': None,
                'disagreement': disagreement,
                'reason': 'stale:%s/%s' % (tx_stamp, sina_stamp)}
    session_date = min(fresh + [s for s in (tx_stamp, sina_stamp) if s])
    if ledger.get('session_date') and session_date < ledger['session_date']:
        return {'status': 'non_trading_holiday', 'session_date': session_date,
                'disagreement': disagreement, 'reason': 'date_regression'}
    tail = ('session_close_h' if hhmm >= SESSION_TAIL_H
            else 'session_close_a' if hhmm >= SESSION_TAIL_A else 'ok')
    return {'status': tail, 'session_date': session_date,
            'disagreement': disagreement, 'reason': tail}


# 阈值先于结果写死（spec §7）。灰度 60 分钟是唯一的降险手段——满速是日更请求量的 2.6 倍。
CAPS = {'ramp': {'cadence_s': 3600, 'jitter_s': 0, 'per_site': 8, 'total': 16,
                 'ticks_per_day': 8, 'tier': 'ramp'},
        'full': {'cadence_s': 300, 'jitter_s': 15, 'per_site': 80, 'total': 160,
                 'ticks_per_day': 80, 'tier': 'full'}}
FUSE_STREAK = 3          # 同站连续 3 次 transport/bot_wall → 当日整站停摆
RETIRE_AFTER_DAYS = 2    # 连续 2 个交易日熔断 → 该站下线
PROCESS_CAP_S = 7 * 3600  # 进程存活上限 7 h（09:25 起到 16:25 有余量，卡死也必然退出）
SKIPPED_STATUSES = ('degraded', 'stamp_unparsable')   # spec §8 + §12 的两行，按帧计数


def tick_plan(ledger, caps, now_ts, started_ts):
    """唯一有权回答"这一帧该不该发"的函数：先判停摆与上限，再判 cadence 下限。"""
    if ledger.get('stop_reason'):
        if str(ledger['stop_reason']).startswith('fuse') and ledger.get('retired_site'):
            return {'allow': False, 'wait_s': 0.0, 'reason': 'all_sites_dead'}
        return {'allow': False, 'wait_s': 0.0, 'reason': str(ledger['stop_reason'])}
    if started_ts and now_ts - started_ts >= PROCESS_CAP_S:
        return {'allow': False, 'wait_s': 0.0, 'reason': 'process_cap'}
    calls = ledger.get('calls_by_site') or {}
    total = sum(calls.values())
    if total >= caps['total']:
        return {'allow': False, 'wait_s': 0.0, 'reason': 'total_cap'}
    for site, n in calls.items():
        if n >= caps['per_site'] and ledger.get('retired_site') != site:
            return {'allow': False, 'wait_s': 0.0, 'reason': 'per_site_cap:%s' % site}
    cadence = ledger.get('cadence_s') or caps['cadence_s']
    last = ledger.get('last_tick_ts')
    if last is not None:
        wait = last + cadence * 0.8 - now_ts          # 判据 5 的 0.8 是容忍抖动，不是许可提前
        if wait > 0:
            return {'allow': False, 'wait_s': wait, 'reason': 'cadence_floor'}
    return {'allow': True, 'wait_s': 0.0, 'reason': None}


def record_tick(ledger, now_ts):
    if ledger.get('started_at') is None:
        ledger['started_at'] = now_ts
    ledger['ticks'] = ledger.get('ticks', 0) + 1
    ledger['last_tick_ts'] = now_ts


def record_site_result(ledger, site, ok):
    """只统计，不重试：被限速的主机不在本轮重试，下一个自然日才是它的下一次合法尝试。"""
    ledger['calls_by_site'][site] = ledger['calls_by_site'].get(site, 0) + 1
    if ok:
        ledger['ok_by_site'][site] = ledger['ok_by_site'].get(site, 0) + 1
        ledger['consecutive_fuse_by_site'][site] = 0
        return 'ok'
    streak = ledger['consecutive_fuse_by_site'].get(site, 0) + 1
    ledger['consecutive_fuse_by_site'][site] = streak
    ledger['ok_by_site'].setdefault(site, 0)
    if streak >= FUSE_STREAK:
        ledger['stop_reason'] = 'fuse:%s' % site
        ledger['fuse_days_by_site'][site] = ledger['fuse_days_by_site'].get(site, 0) + 1
        return 'fuse'
    return 'failure'


def missing_frames(ledger, caps, now_ts):
    """进程死掉的那几个槽位——spec §6"断帧记入 skipped_ticks，不回补"里的那一半。

    另一半（这一帧落下来了但没有可用数据）由 capture_tick 按 status 记，不在这里：
    §8 说 `stamp_unparsable` 计入、§12 说 `no_data`/`parse` 计入而 `transport` 只计熔断。
    这里只按台账自己的时间轴算缺口：从当日第一帧起按 cadence 本该有的帧数，减去已经落下
    的与正要落下的这一帧。用"槽位数"而不是"距上一帧的间隔"：每次 fetch 后 `fetch()` 内置
    `REQUEST_INTERVAL` 的 0.35 s 限速加上解析，真实间隔必然略大于 `cadence_s`，拿间隔算
    会把每一帧都算成迟交、天天虚增断帧。缺口只登记不回补（历史分钟数据不可得，回补即编造）。
    """
    started = ledger.get('started_at')
    if started is None or now_ts <= started:
        return 0
    cadence = ledger.get('cadence_s') or caps['cadence_s']
    expected = 1 + int((now_ts - started) // cadence)
    return max(0, expected - (ledger.get('ticks', 0) + 1))


def apply_retirement(ledger, site):
    if ledger['fuse_days_by_site'].get(site, 0) >= RETIRE_AFTER_DAYS:
        ledger['retired_site'] = site
        ledger['stop_reason'] = None            # 停摆从"当日"升级为"该站下线"，另一站继续
    return ledger