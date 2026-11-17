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


def roll_ledger(prev, date8):
    """换日重建台账（spec §7.1，终审 I-1）：当日字段归零，但熔断链与退役名单跨日。

    连续性判据落在这一句：fuse_last_date_by_site[site] 等于台账旧 date 才结转——上一被尝试日
    就是熔断日；否则中间穿插过被尝试且未熔断的日子，链清零重数。空档日（周末/关机）不写台账，
    旧 date 停在上一尝试日上，所以链不断——保守方向是下线。retired_sites 永久保留，
    仅人工改台账可复活；stop_reason 是当日字段，不结转。
    """
    rolled = {'date': date8}
    last_fuse = dict(prev.get('fuse_last_date_by_site') or {})
    prev_date = prev.get('date')
    rolled['fuse_days_by_site'] = {s: n for s, n in (prev.get('fuse_days_by_site') or {}).items()
                                   if prev_date and last_fuse.get(s) == prev_date}
    rolled['fuse_last_date_by_site'] = last_fuse
    rolled['retired_sites'] = list(prev.get('retired_sites') or ())
    return rolled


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
        led = roll_ledger(led, date8)             # 归零≠整体丢弃：链与退役跨日（§7.1）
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
    led.setdefault('retired_sites', [])
    led.setdefault('fuse_last_date_by_site', {})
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
        if row['high'] is None:      # 任何 OHLC 空洞都登记，不限已知无证据清单（终审 #13：清单外意外缺失不得静默）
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
RETIRE_AFTER_DAYS = 2    # 连续 2 个交易日熔断 → 该站下线（连续性判据见 spec §7.1）
SITES = ('tencent', 'sina')   # 旁路仅有的两台主机；退役判定与"全下线"派生都从这里来
PROCESS_CAP_S = 7 * 3600  # 进程存活上限 7 h（09:25 起到 16:25 有余量，卡死也必然退出）
SKIPPED_STATUSES = ('degraded', 'stamp_unparsable')   # spec §8 + §12 的两行，按帧计数


def tick_plan(ledger, caps, now_ts, started_ts):
    """唯一有权回答"这一帧该不该发"的函数：先判停摆与上限，再判 cadence 下限。"""
    retired = set(ledger.get('retired_sites') or ())
    if retired >= set(SITES):
        # 派生自下线名单而非 stop_reason：stop_reason 是当日字段不跨日，隔日新进程靠这条拦（§7.1-4）
        return {'allow': False, 'wait_s': 0.0, 'reason': 'all_sites_dead'}
    if ledger.get('stop_reason'):
        return {'allow': False, 'wait_s': 0.0, 'reason': str(ledger['stop_reason'])}
    if started_ts and now_ts - started_ts >= PROCESS_CAP_S:
        return {'allow': False, 'wait_s': 0.0, 'reason': 'process_cap'}
    calls = ledger.get('calls_by_site') or {}
    total = sum(calls.values())
    if total >= caps['total']:
        return {'allow': False, 'wait_s': 0.0, 'reason': 'total_cap'}
    for site, n in calls.items():
        if n >= caps['per_site'] and site not in retired:
            # 退役站的当日残量不再拦另一站：它已被排除在 fetch 之外，数字只是历史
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
        ledger['fuse_last_date_by_site'][site] = ledger.get('date')   # 连续性由次日 roll_ledger 判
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
        if site not in ledger['retired_sites']:
            ledger['retired_sites'].append(site)
        ledger['stop_reason'] = ('all_sites_dead'
                                 if set(ledger['retired_sites']) >= set(SITES)
                                 else None)     # 单站下线另一站继续；两站下线写终态（§7.1-4）
    return ledger


# 政策旋钮（可以字面量，逐个注来源）；带锚是价格，必须派生。spec §11.5
BAND_POLICY = {
    'CONVERGE_MAX_SPREAD': 0.03,      # §11.0，人为选定，非采集值
    'PREMIUM_TIER': 40.0,             # A/H 溢价档，单位 %；实际溢价另从 ah_premium 读并同屏打印
    'HK_TAX': 0.20,                   # 港股通个人红利税，政策值，不在数据里
    'DY_AFTER_TAX_TARGET': 4.5,       # 税后息率目标，单位 %，人为选定
    'PE_TIER': [12, 13, 14],          # 腾讯估值档，人为选定
    'FLOW_GATE_YI': 50.0,             # 旭创板块资金门，单位亿；人为选定且非实时
}
MA_SHORT = 20
MA_MID = 120
MA_LONG = 250                  # 样本不足即 None，绝不用全窗均值顶替（v2.10 修过的同一族缺陷）
P50 = 0.50
RIGHT_BAND_DAYS = 5
INVALID_LOOKBACK = 60
ROW_PRINT_CHARS = 2000
MAX_SLEEP_S = 60               # run_loop 分段睡：单段不超过 1 分钟，重启后由 ledger 接手
SHENHUA_A = '中国神华(601088)'
SHENHUA_H = '中国神华H(01088.HK)'
SHENHUA_A_XQ = '中国神华(SH601088)'
SHENHUA_PREMIUM_KEY = '中国神华'
SHENHUA_H_CODE = '01088'
SHENHUA_H_TX_CODE = 'hk01088'
TENCENT_H = '腾讯控股(00700.HK)'
TENCENT_XQ = '腾讯控股(00700)'
TENCENT_TX_CODE = 'hk00700'
INNOTECH = '中际旭创(300308)'
INNOTECH_CODE = 'sz300308'
FLOW_GATE_NAME = '通信设备'
TX_FLOW_NAME = '腾讯控股'
TPL_BAND_IN = '[带内] {key} 现价 {price} ∈ {lo:.2f}~{hi:.2f}（{anchor_note}，极差 {spread:.1%}）'
TPL_BAND_OUT = '[锚不收敛] {key} 极差 {spread:.1%} > {max_spread:.1%}，全部锚：{anchor_note} —— 不合成假带'
TPL_COORDS = '[坐标] {key} {anchor_note}（此构造不成带：门与失效位只报坐标，不装成一把带）'
BAND_ROW_KEYS = ('price', 'lo', 'hi', 'anchors', 'spread', 'converged')


def mean(vals, k):
    return sum(vals[-k:]) / float(k) if vals and len(vals) >= k else None


def quantile(vals, p):
    """线性插值分位（与上一轮触发位同口径；公式抄进这里，就是为了那份临时脚本删掉后尺子还在）。"""
    if not vals:
        return None
    sv = sorted(vals)
    if len(sv) == 1:
        return sv[0]
    idx = p * (len(sv) - 1)
    lo_i = int(idx)
    hi_i = min(lo_i + 1, len(sv) - 1)
    return sv[lo_i] + (sv[hi_i] - sv[lo_i]) * (idx - lo_i)


def stdev(vals):
    if len(vals) < 2:
        return None
    mu = sum(vals) / len(vals)
    return (sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)) ** 0.5


def _series(deep, name):
    return ((deep.get('year_price_history') or {}).get('series') or {}).get(name) or {}


def _closes(deep, name):
    return [r['close'] for r in (_series(deep, name).get('daily') or []) if r.get('close')]


def _lows(deep, name):
    return [r['low'] for r in (_series(deep, name).get('daily') or []) if r.get('low')]


def _rets(closes):
    return [(closes[i] / closes[i - 1] - 1) * 100 for i in range(1, len(closes))
            if closes[i - 1]]


def _vol_ratio(closes):
    r = _rets(closes)
    s_all, s_near = stdev(r), stdev(r[-MA_SHORT:])
    if not s_all or not s_near:
        return None
    return s_near / s_all


def _keys_of(obj, acc=None):
    acc = set() if acc is None else acc
    if isinstance(obj, dict):
        for k, v in obj.items():
            acc.add(str(k))
            _keys_of(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _keys_of(v, acc)
    return acc


def _num(anchors):
    return {k: v for k, v in anchors.items() if isinstance(v, (int, float)) and v > 0}


def _band(anchors, notes):
    """§11.0 的通用构造规则：极差 ≤ 收敛阈值才是一把带；否则只列锚，不合成假带。"""
    vals = _num(anchors)
    if len(vals) < 2:
        return _coords(anchors, notes + ['可用锚不足两条：按坐标处理'])
    z_lo, z_hi = min(vals.values()), max(vals.values())
    spread = z_hi / z_lo - 1
    return {'price': None, 'lo': z_lo, 'hi': z_hi, 'anchors': anchors, 'spread': spread,
            'converged': spread <= BAND_POLICY['CONVERGE_MAX_SPREAD'], 'notes': notes}


def _coords(anchors, notes):
    """门 / 失效位 / 单锚：spread 与 converged 恒为 None——它不是一把带，不做收敛判定。"""
    return {'price': None, 'lo': None, 'hi': None, 'anchors': anchors,
            'spread': None, 'converged': None, 'notes': notes}


def derive_bands(deep, metrics):
    """启动时从日更产物现算带锚：每个锚都带派生名，窗 begin/end 逐字取自运行时 window。

    绝不写死根数（11-16 那跑已把窗滚动过），绝不把全窗均值当 MA250 顶替，
    绝不用 A 端 EPS 除 H 端 HKD 价冒充"H 的 PE"（估值源没有 01088 条目）。
    """
    window = (deep.get('year_price_history') or {}).get('window') or {}
    bands = {}
    prem = (metrics.get('ah_premium') or {}).get(SHENHUA_PREMIUM_KEY) or {}
    a_closes, h_closes = _closes(deep, SHENHUA_A), _closes(deep, SHENHUA_H)
    xq = (deep.get('valuation_xueqiu') or {}).get(SHENHUA_A_XQ) or {}
    if prem.get('h_hkd') and a_closes and h_closes:
        fx = prem['h_in_cny'] / prem['h_hkd']
        dv, dy_a = a_closes[-1], xq.get('dividend_yield')
        notes = ['FX=ah_premium.%s.h_in_cny/h_hkd=%.4f（采集值相除）' % (SHENHUA_PREMIUM_KEY, fx),
                 '实际A/H溢价=%s%%，政策档=%s%%（后者是旋钮）'
                 % (prem.get('premium_pct'), BAND_POLICY['PREMIUM_TIER']),
                 'dv=A收盘×A息率，H端估值缺项时只报算术比']
        if not any(SHENHUA_H_CODE in k for k in (deep.get('valuation_xueqiu') or {})):
            notes.append('valuation_xueqiu 无 %s 条目：H 端 PE 不可由 A 端 EPS 推得，'
                         'H-in-CNY 只是算术结果' % SHENHUA_H_CODE)
        anchors = {'ma20': mean(h_closes, MA_SHORT), 'ma120': mean(h_closes, MA_MID),
                   'p50': quantile(h_closes, P50),
                   'parity_40': dv / (1 + BAND_POLICY['PREMIUM_TIER'] / 100) / fx,
                   'dy_target': ((dv * dy_a / 100 * (1 - BAND_POLICY['HK_TAX']) / fx)
                                 / (BAND_POLICY['DY_AFTER_TAX_TARGET'] / 100)) if dy_a else None}
        if len(h_closes) >= MA_LONG:
            anchors['ma250'] = mean(h_closes, MA_LONG)
            notes.append('MA250 存在（样本 N=%d≥%d）' % (len(h_closes), MA_LONG))
        else:
            notes.append('MA250 不存在（样本 N=%d<%d），不以全窗均值顶替'
                         % (len(h_closes), MA_LONG))
        bands['%s#年带' % SHENHUA_H_TX_CODE] = _band(anchors, notes)
    tx_xq = (deep.get('valuation_xueqiu') or {}).get(TENCENT_XQ) or {}
    t_closes = _closes(deep, TENCENT_H)
    if tx_xq.get('price') and tx_xq.get('pe_ttm') and t_closes:
        eps = tx_xq['price'] / tx_xq['pe_ttm']                       # 同源同快照
        tiers = {'pe_%s' % p: eps * p for p in BAND_POLICY['PE_TIER']}
        # eps 是展示锚（notes 首条），不进极差集合——它不是价格坐标，混入会让 spread 恒为 14/1−1（终审 OOS-1）
        flow = next((e for e in (metrics.get('flow_history') or [])
                     if TX_FLOW_NAME in str(e.get('name'))), None)
        ma20, s20 = mean(t_closes, MA_SHORT), stdev(_rets(t_closes)[-MA_SHORT:])
        bands['%s#PE档' % TENCENT_TX_CODE] = _band(tiers, [
            'eps=%s 快照 price/pe_ttm（同源同快照）' % TENCENT_XQ,
            'PE 档 %s 属政策旋钮，非采集值' % (BAND_POLICY['PE_TIER'],),
            '阶梯 L1 以盘中现价为下沿、pe13 为上沿：那是实时比较，不落锚'])
        bands['%s#右侧带' % TENCENT_TX_CODE] = _band(
            {'ma20': ma20,
             'ma20_up_sigma': ((ma20 * (1 + (s20 / 100) * RIGHT_BAND_DAYS ** 0.5))
                               if ma20 and s20 is not None else None)},
            ['σ20=%s%%（日），√%d 日折算' % (s20, RIGHT_BAND_DAYS)])
        bands['%s#失效位' % TENCENT_TX_CODE] = _coords(
            {'invalid_pe_low': eps * min(BAND_POLICY['PE_TIER'])},
            ['失效位=eps×最低 PE 档（算术结果，非采集值）']
            + (['资金证据 %s window=%s 非实时' % (flow.get('name'), flow.get('window'))]
               if flow else ['无腾讯 flow_history 条目：该项不可得，不用别的数顶替']))
    a_c = _closes(deep, INNOTECH)
    pc = (deep.get('prime_cost_key_a') or {}).get(INNOTECH) or {}
    vol = (metrics.get('year_structure_v27') or {}).get('vol_regime') or {}
    g_flow = next((e for e in (metrics.get('flow_history') or [])
                   if str(e.get('name', '')).startswith(FLOW_GATE_NAME)), None)
    lo60 = _lows(deep, INNOTECH)
    bands['%s#σ门' % INNOTECH_CODE] = _coords(
        {'sigma_20d_over_year_self': _vol_ratio(a_c),
         'sigma_20d_over_year_market': vol.get('sigma_20d_over_year_sigma')},
        ['G1 判据：self ≤ market（市场态那个数由日更刷新，不在这里钉死）'])
    bands['%s#成本门' % INNOTECH_CODE] = _coords(
        {'cost_20d': pc.get('cost_20d'), 'close_last_closed': a_c[-1] if a_c else None},
        ['G2 判据：收盘 ≥ prime_cost_key_a.cost_20d'])
    bands['%s#资金门' % INNOTECH_CODE] = _coords(
        {'flow_last5_yi': (g_flow or {}).get('last5_yi')},
        (['G3 判据：last5_yi ≥ 政策档 %s 亿；陈旧证据 flow window=%s，打印必须附此日期与"非实时"'
          % (BAND_POLICY['FLOW_GATE_YI'], (g_flow or {}).get('window'))]
         if g_flow else
         ['flow_history 无 %s 条目：G3 不可判，不猜数' % FLOW_GATE_NAME]))
    bands['%s#失效位' % INNOTECH_CODE] = _coords(
        {'invalid_60d_low': (min(lo60[-INVALID_LOOKBACK:]) if lo60 else None),
         'close_last_closed': a_c[-1] if a_c else None},
        ['失效位=窗内 %d 日低（纯派生，无第二候选）' % INVALID_LOOKBACK])
    return {'window': window, 'bands': bands,
            'notes': dict((k, b['notes']) for k, b in bands.items())}


def band_row_view(bands):
    """§11.4：进 .jsonl 的每个条目只允许那五类键。notes 走 row['band_notes']，不混进坐标对象。"""
    return dict((k, dict((key, b[key]) for key in BAND_ROW_KEYS)) for k, b in bands.items())


def fmt_price(px):
    """带内行的现价：None 不是 0。把 None 交给 %.2f 会抛 TypeError，而打印发生在
    append_frame 之后——帧已经落盘、进程却死在这一行，循环就此断到今天收盘。"""
    return '缺失' if px is None else '%.2f' % px


def format_band(key, b, band_policy=None):
    """模板里没有任何具体数字：极差与锚值全部来自派生结果。不打印该买/该卖/目标价。"""
    band_policy = band_policy or BAND_POLICY
    anchors = _num(b['anchors'])
    if not anchors:
        return '[无锚] %s：%s' % (key, b['notes'][-1] if b['notes'] else '派生输入缺失')
    note = ' '.join('%s=%.4f' % kv for kv in sorted(anchors.items()))
    if b['spread'] is None:
        return TPL_COORDS.format(key=key, anchor_note=note)
    if not b['converged']:
        return TPL_BAND_OUT.format(key=key, spread=b['spread'],
                                   max_spread=band_policy['CONVERGE_MAX_SPREAD'],
                                   anchor_note=note)
    return TPL_BAND_IN.format(key=key, price=fmt_price(b['price']), lo=b['lo'], hi=b['hi'],
                              spread=b['spread'], anchor_note=note)


def grab_frame(symbols, skip=()):
    """一次 tick 恰好两次调用：一腾讯（全量 code 逗号拼），一新浪（全格式，含 fx）。

    每个 URL 一支逗号拼到底，不分页、不重试（retries=0）；失败类别按 tag 从 API_LOG 认领。
    skip 传退役站（§7.1-3）：下线的主机一次调用都不发——是"不呼叫"，不是"呼叫了不计"。
    """
    tx_raw = None if 'tencent' in skip else DC.fetch(
        TX_URL + ','.join(c for _, c in symbols['tx']),
        referer=TX_REF, encoding='gbk', raw=True, retries=0,
        tag=TX_TAG, site='tencent', tier='tier0_api', soft=True)
    sina_raw = None if 'sina' in skip else DC.fetch(
        SINA_URL + ','.join([c for _, c in symbols['sina']] + [symbols['fx']]),
        referer=SINA_REF, encoding='gbk', raw=True, retries=0,
        tag=SINA_TAG, site='sina', tier='tier0_api', soft=True)
    tx = {} if tx_raw is None else parse_tencent(tx_raw)
    quotes, fx = ({}, {}) if sina_raw is None else parse_sina(sina_raw)
    failures = []
    for site, tag in (('tencent', TX_TAG), ('sina', SINA_TAG)):
        if site in skip:          # 退役站本帧没呼叫，API_LOG 里退役前的旧条目不算进本帧 failures
            continue
        fl = last_failure(tag)
        if fl and fl != 'ok':
            failures.append({'site': site, 'failure': fl})
    return {'tx_raw': tx_raw, 'sina_raw': sina_raw, 'tx': tx,
            'quotes': quotes, 'fx': fx, 'failures': failures,
            'stamp_raw': {'tencent_f30': [t.get('quote_raw')
                                          for t in list(tx.values())[:1]],
                          'sina_v30': [q.get('quote_raw')
                                       for q in list(quotes.values())[:1]]}}


def selfcheck_artifacts():
    """判据 2 的量具：spec §10 判据 2 点名的八件日更产物（五份 JSON + 三份 v7 PDF）的
    (mtime,size,sha1)。旁路跑一帧前后各调一次，两个字典必须全等——这比"我没写它们"可靠。
    路径逐个实测存在；缺件时值是 None，判据侧用 isinstance 兜，宁可红也不崩。"""
    targets = [DEEP_OUT, METRICS_OUT, v27.FRESH_PATH, v27.LEDGER_PATH,
               os.path.join(DATA, 'evolution_journal.json'),
               os.path.join(DATA, 'ah_share_coverage_audit_v27.pdf'),
               os.path.join(DATA, 'ah_share_data_collection_v7_report.pdf'),
               os.path.join(DATA, 'spring_festival_strategy_v7_report.pdf')]
    out = {}
    for p in targets:
        if not os.path.exists(p):
            out[os.path.basename(p)] = None
            continue
        st = os.stat(p)
        with open(p, 'rb') as fh:
            out[os.path.basename(p)] = [round(st.st_mtime, 3), st.st_size,
                                        hashlib.sha1(fh.read()).hexdigest()]
    return out


def capture_tick(tier='ramp', now=None, led_path=None, frames_path=None,
                 force_cadence=False):
    """一帧的全部动作：预算判定 → 两次调用 → 合并 → 报时自证 → 带锚现价 → 落帧落账。

    led_path/frames_path 只为验证器指向 tempfile 而存在（判据 6 的自噬：验证器每次跑
    都给两台主机各记 1 次调用，写进真台账会在灰度期把自己拦死）。生产调用一律不传。
    force_cadence 是 --once 的唯一特权：只越过 cadence 下限，不越过 per_site/total 上限、
    不越过熔断、不越过 stop_reason——那三条是预算与授权信号，手动运行没有理由绕过它们。
    started_ts 这里恒为 0（=不判进程存活上限）：process_cap 是循环的护栏，一次性的
    --once 没有"进程活了多久"这回事，真要用上限由台账里的 calls/total 拦。
    """
    caps, now = CAPS[tier], (now or dt.datetime.now())
    date8 = now.strftime('%Y%m%d')
    symbols = build_symbols()
    led = load_ledger(date8, caps, led_path)
    plan = tick_plan(led, caps, now.timestamp(), 0.0)
    forced = bool(force_cadence and plan['reason'] == 'cadence_floor')
    if not plan['allow'] and not forced:
        return {'status': 'blocked', 'reason': plan['reason'], 'seq': led['ticks'],
                'src_checked': plan['reason']}
    got = grab_frame(symbols, led['retired_sites'])
    try:
        for site, tag in (('tencent', TX_TAG), ('sina', SINA_TAG)):
            if site in led['retired_sites']:    # 呼叫记录不回填退役站：进程内 API_LOG 有退役前的旧 tag
                continue
            if not any(e.get('tag') == tag for e in DC.API_LOG):
                continue
            if record_site_result(led, site,
                                  not any(f['site'] == site for f in got['failures'])) == 'fuse':
                apply_retirement(led, site)
        if any(f['failure'] == 'compliance_block' for f in got['failures']):
            led['stop_reason'] = 'compliance_block'
        merged = merge_symbols(got['tx'], got['quotes'], got['fx'], symbols['expect'])
        # "请求了、两条通道却都没回这支"是 merge_symbols 看不见的出口：它只拿到回来的两个字典，
        # 没回来的代码既不在 symbols 也不在 unfilled_codes。不补这一刀，第 0 步的
        # `unfilled_codes == []` 就证不了 ETF 交易所位被通道接受（前置修正 H 那条）——一支被静默
        # 丢弃的标的会让它照样绿。请求清单在这里现成可得，所以补在这一层，不动 merge_symbols 的签名。
        for rc in {c for _, c in symbols['tx']} | {c for _, c in symbols['sina']}:
            if rc not in merged['symbols'] and rc not in merged['unfilled_codes']:
                merged['unfilled_codes'].append(rc)
        merged['unfilled_codes'].sort()
        tx_stamps = [t['quote_stamp'] for t in got['tx'].values() if t.get('quote_stamp')]
        sina_stamps = [q['quote_stamp'] for q in got['quotes'].values() if q.get('quote_stamp')]
        dec = decide_session(min(tx_stamps) if tx_stamps else None,
                             min(sina_stamps) if sina_stamps else None,
                             date8, now.strftime('%H:%M'), led, weekend=now.weekday() >= 5)
        status = dec['status']
        if got['failures'] and status == 'ok':
            status = 'degraded'
        if dec['disagreement']:
            led['stamp_disagreement'] = led.get('stamp_disagreement', 0) + 1
        if status in SKIPPED_STATUSES:
            led['skipped_ticks'] = led.get('skipped_ticks', 0) + 1
        with open(DEEP_OUT, encoding='utf-8') as _fd, open(METRICS_OUT, encoding='utf-8') as _fm:
            bands = derive_bands(json.load(_fd), json.load(_fm))   # 两只句柄先关掉再落帧：
            # 同一次 tick 随后要 os.replace 台账，Windows 上不关句柄会让那次 replace 抛 PermissionError
        for key, b in bands['bands'].items():
            b['price'] = (merged['symbols'].get(key.split('#')[0]) or {}).get('last')
        led['skipped_ticks'] = (led.get('skipped_ticks', 0)
                                + missing_frames(led, caps, now.timestamp()))
        led['session_date'] = dec['session_date'] or led.get('session_date')
        led['cadence_s'] = caps['cadence_s']
        record_tick(led, now.timestamp())
        row = {'ts_local': now.strftime('%Y-%m-%d %H:%M:%S'), 'date8': date8,
               'session_date': dec['session_date'], 'src_checked': dec['reason'],
               'seq': led['ticks'], 'fx_hkd_cny': merged['fx_hkd_cny'],
               'symbols': merged['symbols'],
               'calls': sum(led['calls_by_site'].values()),
               'ok': sum(led['ok_by_site'].values()),
               'failures': got['failures'], 'status': status,
               'stamp_disagreement': led['stamp_disagreement'],
               'band_anchors': band_row_view(bands['bands']),
               'band_notes': bands['notes'], 'band_window': bands['window'],
               'unfilled_codes': merged['unfilled_codes'],
               'unfilled_fields': merged['unfilled_fields'],
               'stamp_raw': got['stamp_raw'], 'cadence_s': caps['cadence_s'],
               'cadence_forced': forced}
        append_frame(row, frames_path)
    finally:
        write_ledger(led, led_path)
    return row


STOP_AFTER_STATUS = ('non_trading_holiday', 'session_close_h')


def run_loop(tier='ramp', sleep=time.sleep, clock=dt.datetime.now, max_ticks=None,
             tick_fn=None, led_path=None, frames_path=None):
    """进程自持到收盘：帧由进程发，cron 每天只起这一个 python。

    重启安全：cadence 判据来自台账的 last_tick_ts，不是内存；断帧由 capture_tick 记
    skipped_ticks，不回补（历史分钟数据不可得，回补即编造）。
    led_path/frames_path 同 capture_tick：验证器必须把循环写向 tempfile——周末分支与上限
    分支都会 write_ledger，落在真台账上就留下一条 stop_reason='weekend'，而 tick_plan 对
    任何 stop_reason 都返回 allow=False：验证器会把之后的每一个交易日都拦死。
    """
    caps = CAPS[tier]
    tick = tick_fn or (lambda **k: capture_tick(tier=tier, led_path=led_path,
                                                frames_path=frames_path, **k))
    started = time.time()
    done = 0
    while True:
        now = clock()
        date8 = now.strftime('%Y%m%d')
        led = load_ledger(date8, caps, led_path)
        if led.get('stop_reason') == 'compliance_block':
            print('[compliance_block] 硬停：整进程退出，登记不补齐（授权信号不可绕过）')
            return 2
        plan = tick_plan(led, caps, now.timestamp(), started)
        if not plan['allow']:
            if plan['reason'] in ('process_cap', 'total_cap') or plan['reason'] in STOP_AFTER_STATUS or str(
                    plan['reason'] or '').startswith(('fuse', 'per_site_cap',
                                                      'all_sites_dead', 'weekend',
                                                      'ledger_unreadable')):   # 台账读不动也要退出：不在列表里就是 sleep(0) 的热自旋
                led['stop_reason'] = led.get('stop_reason') or plan['reason']
                write_ledger(led, led_path)
                print('[退出] %s → 停摆原因 %s' % (now.strftime('%H:%M'), plan['reason']))
                return 0
            sleep(min(plan['wait_s'], MAX_SLEEP_S))
            continue
        if now.weekday() >= 5:
            led['non_trading'] = True
            led['stop_reason'] = 'weekend'
            write_ledger(led, led_path)
            print('[跳过] 周末不发请求（判据来自日历，请求由载荷自证留给交易日第一帧）')
            return 0
        row = tick()
        led = load_ledger(date8, caps, led_path)
        if led.get('stop_reason') == 'compliance_block' or (
                row.get('stop_reason') == 'compliance_block'):
            print('[compliance_block] 硬停：本帧即退出，不等到下一轮')
            return 2
        done += 1
        print('[tick %s] %s 状态=%s 调用=%s 熔断计数=%s 断帧=%s' % (
            row['seq'], now.strftime('%H:%M'), row['status'], led.get('calls_by_site'),
            led.get('consecutive_fuse_by_site'), led.get('skipped_ticks')))
        for key, b in (row.get('band_anchors') or {}).items():
            notes = (row.get('band_notes') or {}).get(key) or []
            print(format_band(key, dict(b, notes=notes), BAND_POLICY))
        if row.get('status') in STOP_AFTER_STATUS:
            led['stop_reason'] = row['status']
            write_ledger(led, led_path)
            print('[退出] %s → 全天只花两次调用即确认，不重打' % row['status'])
            return 0
        if max_ticks is not None and done >= max_ticks:
            return 0
        sleep(caps['cadence_s'] + random.uniform(-caps['jitter_s'], caps['jitter_s']))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    tier = 'full' if '--tier-full' in argv else 'ramp'
    if '--once' in argv:
        row = capture_tick(tier=tier, force_cadence=True)
        if row['status'] == 'blocked':
            print('[拦下] %s —— 上限/熔断/停摆优先于 --once，这是正确结果，不去绕它'
                  % row['reason'])
            return 0
        print(json.dumps(row, ensure_ascii=False)[:ROW_PRINT_CHARS])
        print('[原始报时]', json.dumps(row['stamp_raw'], ensure_ascii=False))
        for key, b in row['band_anchors'].items():
            notes = (row.get('band_notes') or {}).get(key) or []
            print(format_band(key, dict(b, notes=notes), BAND_POLICY))
        for key, ns in (row['band_notes'] or {}).items():
            print('[带注]', key, '；'.join(ns))
        print('[窗口]', json.dumps(row['band_window'], ensure_ascii=False))
        print('[未采到]', row['unfilled_codes'], '[无OHLC证据]', row['unfilled_fields'])
        print('[不采]', build_symbols()['not_collected'])
        return 0
    return run_loop(tier)


if __name__ == '__main__':
    sys.exit(main())
