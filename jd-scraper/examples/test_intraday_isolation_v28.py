#!/usr/bin/env python3
"""v2.8 盘中旁路的隔离与派生确定性验证器 —— 棘轮不看"我觉得没串味"。

判据名与阈值先写死（spec §10 十二条 + 派生自检），再看结果。
本文件自己不出网：socket 被换成会抛错的垫片，写只进 tempfile。
"""
import ast
import copy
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
V['stamp8_returns_none_when_fewer_than_8_digits'] = (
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

# ============ 判据 U：解析器只认有证据的字段索引 ============
# 合成样本一律"下标钉死"构造，不靠手数分隔符：上一版的腾讯样本把报时放在了 7 号位，
# 而 f[30] 才是有证据的那一位——样本错了，判据就成了摆设。
_tf = ['0'] * 40
_tf[1], _tf[3], _tf[30], _tf[32], _tf[37] = ('上证指数', '3888.88', '20261116150001',
                                             '1.23', '1234567890')
_TX = 'v_sh000001="' + '~'.join(_tf) + '";'
V['tencent_reads_only_evidenced_indices'] = (
    CI.parse_tencent(_TX)['sh000001']['last'] == 3888.88
    and CI.parse_tencent(_TX)['sh000001']['quote_stamp'] == '20261116'
    and CI.parse_tencent(_TX)['sh000001']['pct'] == 1.23)
V['tencent_amount_yi_divides_by_1e8'] = (
    CI.parse_tencent(_TX)['sh000001']['amount_yi'] == round(1234567890 / 1e8, 4))
# 终审 #6：上面两条只查键值，扩读下标（如加 'high': f[4]）照样绿——输出键集把"只读有证据的五个索引"钉死
V['tencent_output_keys_are_exactly_the_evidenced_six'] = (
    set(CI.parse_tencent(_TX)['sh000001']) ==
    {'name', 'last', 'pct', 'amount_yi', 'quote_stamp', 'quote_raw'})
V['tencent_zero_price_is_not_silently_dropped'] = (
    'sh000001' not in CI.parse_tencent(_TX.replace('3888.88', '0.00', 1))
    or CI.parse_tencent(_TX.replace('3888.88', '0.00', 1))['sh000001']['last'] <= 0)
_qf = ['0'] * 33
for _i, _v in ((0, '中国神华'), (1, '39.00'), (2, '38.80'), (3, '38.90'),
               (4, '39.20'), (5, '38.70'), (8, '12345600'), (9, '480000000.00'),
               (30, '2026-11-16'), (31, '15:00:01')):
    _qf[_i] = _v
_ff = ['0'] * 12
for _i, _v in ((0, '15:00:01'), (1, '0.8503'), (2, '0.8505'), (3, '0.8501'),
               (9, '港元人民币'), (10, '0.12')):
    _ff[_i] = _v
_SINA = ('var hq_str_sh601088="' + ','.join(_qf) + '";\n'
         'var hq_str_fx_shkdcny="' + ','.join(_ff) + '";')
_q, _fx = CI.parse_sina(_SINA)
V['sina_ohlc_from_evidenced_indices'] = (
    _q['sh601088']['open'] == 38.90 and _q['sh601088']['high'] == 39.20
    and _q['sh601088']['low'] == 38.70 and _q['sh601088']['volume'] == 12345600.0
    and _q['sh601088']['amount_yi'] == round(480000000.00 / 1e8, 4))
V['sina_quote_stamp_normalizes_separated_date'] = (
    _q['sh601088']['quote_stamp'] == '20261116')
V['sina_fx_bid_is_the_hkd_cny_spot'] = (                 # fx 比行情行短得多：形状分流必须在长度门槛之前
    _fx.get('bid') == 0.8503 and _fx.get('name') == '港元人民币'
    and _fx.get('prev_close') == 0.8501 and _fx.get('day_pct') == '0.12')
_FX_11_FIELDS = ('var hq_str_fx_shkdcny="16:59:59,0.8503,0.8505,0.8501,0.8498,'
                 '0.8510,0.8490,0.0012,0.14,港元兑人民币,0.14";')
V['sina_fx_last_field_has_no_payload_tail'] = (          # 恰好 11 字段是 `len(v) < 11` 放行的最短合法形状，不是生产形状
    CI.parse_sina(_FX_11_FIELDS)[1].get('day_pct') == '0.14'
    and CI.parse_sina(_FX_11_FIELDS)[1].get('name') == '港元兑人民币'
    and CI.parse_sina(_FX_11_FIELDS)[1].get('stamp_raw') == '16:59:59')
# 下一条把 FX 的下标映射钉在 v25 的成功产物上：DEEP_OUT['fx_spot_cross_check']['fx_shkdcny'] 存着当年按
# vals[0]/[1]/[2]/[3]/[9]/[10] 读出来的 time/bid/ask/prev_close/name/day_pct，以及真实字段数 raw_n（实测 18）。
# 用它反向拼一条响应、整条记录逐键比对——身份键 'pair' 也一起被钉住。18 字段时旧切割污染的是没人读的 v[17]，
# 所以上一条才用 11 字段这个门槛边界构造：它证明的是接缝，不是生产形状。
with open(CI.DEEP_OUT, encoding='utf-8') as _fh:
    _FXR = json.load(_fh)['fx_spot_cross_check']['fx_shkdcny']
_FXF = ['0'] * _FXR['raw_n']
for _i, _v in ((0, _FXR['time']), (1, str(_FXR['bid'])), (2, str(_FXR['ask'])),
               (3, str(_FXR['prev_close'])), (9, _FXR['name']), (10, _FXR['day_pct'])):
    _FXF[_i] = _v
V['sina_fx_indices_match_the_collected_record'] = (
    CI.parse_sina('var hq_str_fx_shkdcny="' + ','.join(_FXF) + '";')[1] ==
    {'pair': 'fx_shkdcny', 'bid': _FXR['bid'], 'ask': _FXR['ask'],
     'prev_close': _FXR['prev_close'], 'name': _FXR['name'],
     'day_pct': _FXR['day_pct'], 'stamp_raw': _FXR['time']}
    and _FXR['raw_n'] > 11)                             # 生产形状确实比上一条的边界构造长——这句话本身也是判据
V['sina_unterminated_quote_is_dropped_not_stored'] = (   # 载荷引号没闭合：整条放弃，绝不把半截尾巴当数据存
    CI.parse_sina(_FX_11_FIELDS.rstrip('";')) == ({}, {}))
# 短格式不入库——这条钉的是"结果"。删掉 `len(v) < 32` 门槛后 v[30] 抛 IndexError、被同一行的 except 吞掉，
# 结果一样，所以它证明不了门槛还在；门槛的意义是不靠异常控制流把短格式挡在库外。
V['sina_short_form_is_refused'] = (                    # s_ 前缀会让 v[30] 越界
    'sh601088' not in CI.parse_sina('var hq_str_s_sh601088="中国神华,39.0,1.2,123";')[0])
_LOG_BACKUP = list(CI.DC.API_LOG)                      # 就地改完立刻还原：验证器不把自己的台账留在进程里
CI.DC.API_LOG.extend([{'tag': 'v28-tx', 'failure': 'transport'},
                      {'tag': 'v28-tx', 'failure': 'parse'},
                      {'tag': 'v28-sina', 'failure': 'bot_wall'}])  # 尾条故意是另一个 tag 的：按位置取就会取错
V['last_failure_tag_picks_its_own_entry'] = (          # 把 tag 过滤改成按位置取尾条，这一条会红
    CI.last_failure('v28-tx') == 'parse'
    and CI.last_failure('v28-sina') == 'bot_wall'
    and CI.last_failure('v28-none') is None)
del CI.DC.API_LOG[:]
CI.DC.API_LOG.extend(_LOG_BACKUP)
V['last_failure_is_none_when_log_empty'] = (
    CI.last_failure() is None if not CI.DC.API_LOG else isinstance(CI.last_failure(), str))

# ============ 判据 U：写入协议与标的完整性 ============
_TMP = tempfile.mkdtemp(prefix='v28iso')
# CAPS 常量本身是 Task 6 的产物，本 Task 的运行期还不存在——这里只给 load_ledger 一个 caps 形状。
# cadence 的数值不在这里钉：tick_plan 用 `ledger.get('cadence_s') or caps['cadence_s']`，种子写错也会回落到 caps，
# 真正的 cadence 判据在 Task 6。
_led = CI.load_ledger('19991231', {'cadence_s': 3600})
_led['calls_by_site']['tencent'] = 3
_LED_P = os.path.join(_TMP, 'led.json')
CI.write_ledger(_led, path=_LED_P)
with open(_LED_P, encoding='utf-8') as fh:         # 句柄必须关掉：下面还要 os.replace 同一路径（Ruling 13 的理由）
    _before = fh.read()
try:
    CI.write_ledger(dict(_led, bad=object()), path=_LED_P)     # json.dump 写到一半抛 TypeError
    _blew_up = False
except TypeError:
    _blew_up = True                               # 失败要响亮：不许把半截台账当成写成功继续跑
with open(_LED_P, encoding='utf-8') as fh:
    _after = fh.read()
V['ledger_atomic_roundtrip'] = (                  # 原子性只能靠"写到一半崩"来证：直写目标文件的实现会被截断
    _blew_up and _after == _before
    and json.loads(_after)['calls_by_site']['tencent'] == 3)
_V28_BAD_LED = os.path.join(_TMP, 'bad_led.json')
with open(_V28_BAD_LED, 'w', encoding='utf-8') as fh:           # 半截 JSON＝写坏/被截断的台账
    fh.write('{"date": "19991231", "ticks": 40, "calls_by_site": {"tencent": 8},')
V['unreadable_ledger_is_not_a_fresh_ledger'] = (  # 台账是当日预算的唯一权威：读不出来就不能归零重打 8/16
    CI.load_ledger('19991231', {'cadence_s': 3600}, path=_V28_BAD_LED)['stop_reason']
    == 'ledger_unreadable'
    and CI.load_ledger('19991231', {'cadence_s': 3600},
                       path=os.path.join(_TMP, 'nope.json'))['stop_reason'] is None)
V['ledger_path_is_not_the_daily_density_ledger'] = (
    CI.LEDGER_PATH != getattr(CI.v27, 'LEDGER_PATH')
    and not os.path.exists(CI.v27.LEDGER_PATH + '.tmp')
    and not os.path.exists(CI.LEDGER_PATH + '.tmp'))    # 验证器自己的 .tmp 只该出现在 tempfile 目录里
with open(os.path.join(os.path.dirname(CI.__file__),
                       'collector_intraday_v28.py'), encoding='utf-8') as _fh:
    _CODE8 = '\n'.join(l for l in _fh if not l.lstrip().startswith('#'))   # 整文件扫会把 Task 1 那句"绝不复用 save_ledger()"的注释也算成复用
V['ledger_never_reuses_save_ledger'] = (
    'save_ledger' not in _CODE8 and getattr(CI, 'save_ledger', None) is None)
_rows = [os.path.join(_TMP, 'fr.jsonl'), os.path.join(_TMP, 'fr.jsonl')]
CI.append_frame({'seq': 1, 'status': 'ok'}, path=_rows[0])
CI.append_frame({'seq': 2, 'status': 'ok'}, path=_rows[0])
with open(_rows[0], encoding='utf-8') as _fh:
    _lines0 = [l for l in _fh if l.strip()]
V['jsonl_is_append_only_one_line_per_tick'] = (
    len(_lines0) == 2 and json.loads(_lines0[0])['seq'] == 1)
_txp = {'sh601088': {'name': 'x', 'last': 39.0, 'pct': 1.0, 'amount_yi': 4.8,
                     'quote_stamp': '20261116', 'quote_raw': '20261116150001'},
        'hk01088': {'name': 'y', 'last': 43.36, 'pct': 0.5, 'amount_yi': 2.2,
                    'quote_stamp': '20261116', 'quote_raw': '20261116160001'},
        'sh510300': {'name': 'z', 'last': 0.0, 'pct': None, 'amount_yi': None,
                     'quote_stamp': None, 'quote_raw': ''}}
_snp = {'sh601088': {'name': 'x', 'close': 39.0, 'open': 38.9, 'high': 39.2,
                      'low': 38.7, 'volume': 123456.0, 'amount_yi': 4.8,
                      'quote_stamp': '20261116', 'quote_raw': '2026-11-16'},
        'sh510300': {'name': 'z', 'close': 0.0, 'open': 0.0, 'high': 0.0,       # 停牌：两站同时回 0
                     'low': 0.0, 'volume': 0.0, 'amount_yi': None,
                     'quote_stamp': None, 'quote_raw': ''}}
_exp = {'tx': 3, 'sina': 2, 'ohlc_missing_codes': ['hk01088']}
_mg = CI.merge_symbols(_txp, _snp, {'bid': 0.8503}, _exp)
V['merged_row_keeps_both_sources'] = (
    _mg['symbols']['sh601088']['high'] == 39.2 and _mg['symbols']['sh601088']['last'] == 39.0)
V['zero_price_code_is_unfilled_not_silent'] = (
    _mg['unfilled_codes'] == ['sh510300'])
V['hk_ohlc_absence_is_registered_as_field_gap'] = (
    _mg['unfilled_fields'] == ['hk01088'])
V['fx_spot_is_on_the_row'] = (_mg['fx_hkd_cny'] == 0.8503)

# ============ 判据 7 + §8 五条判据：交易日由载荷自证 ============
_L = {'stamp_disagreement': 0}
V['session_ok_when_either_stamp_is_today'] = (
    CI.decide_session('20261116', '20261113', '20261116', '10:00', _L)['status'] == 'ok')
V['session_non_trading_when_both_stale'] = (
    CI.decide_session('20261113', '20261112', '20261116', '10:00', _L)['status']
    == 'non_trading_holiday')
V['session_earlier_of_two_stamps_wins'] = (                  # 宁可少一帧，不虚标一天
    CI.decide_session('20261116', '20261113', '20261116', '10:00', _L)['session_date']
    == '20261113')
V['session_disagreement_is_counted'] = (
    CI.decide_session('20261116', '20261113', '20261116', '10:00', _L)['disagreement']
    is True)
V['session_unparsable_beats_stale_assumption'] = (              # 一站没报时与两站都没报时，都不许猜成交易日
    CI.decide_session(None, '20261113', '20261116', '10:00', _L)['status'] == 'stamp_unparsable'
    and CI.decide_session(None, None, '20261116', '10:00', _L)['status'] == 'stamp_unparsable')
# reason 不是内部变量：Task 8 把它原样写进帧行的 src_checked（plan:1601），运维看到的"为什么这帧没定成交易日"就是它。
# 两站全静默与一站静默共用同一个 status，差别只剩这一串——不钉住，删掉 no_stamp 早退后整条旁路仍全绿，
# 而产物里从此把"谁都没报时"记成"报了一半"。
V['session_no_stamp_reason_is_not_partial'] = (
    CI.decide_session(None, None, '20261116', '10:00', _L)['reason'] == 'no_stamp'
    and CI.decide_session(None, '20261113', '20261116', '10:00', _L)['reason'] == 'partial_stamp')
V['session_tail_a_then_h_in_order'] = (
    CI.decide_session('20261116', '20261116', '20261116', '15:30', _L)['status']
    == 'session_close_a'
    and CI.decide_session('20261116', '20261116', '20261116', '16:30', _L)['status']
    == 'session_close_h')
V['session_date_regression_stops_the_loop'] = (              # 较早者规则把 session_date 推到台账已记日期之前：必须停，不能倒着写
    CI.decide_session('20261117', '20261113', '20261117', '09:40',
                      {'stamp_disagreement': 0, 'session_date': '20261116'})['reason']
    == 'date_regression')
V['weekend_shortcut_is_not_a_request'] = (
    CI.decide_session(None, None, '20261114', '10:00', _L, weekend=True)['reason']
    == 'weekend')

# ============ 判据 5/6/10 + §7 阈值先写死 ============
_C = CI.CAPS['ramp']
V['caps_are_the_spec_numbers'] = (
    _C['cadence_s'] == 3600 and _C['per_site'] == 8 and _C['total'] == 16
    and CI.CAPS['full']['cadence_s'] == 300 and CI.CAPS['full']['per_site'] == 80
    and CI.CAPS['full']['total'] == 160 and CI.FUSE_STREAK == 3
    and CI.RETIRE_AFTER_DAYS == 2 and CI.PROCESS_CAP_S == 7 * 3600)
_L6 = {'ticks': 1, 'last_tick_ts': 1000.0, 'cadence_s': 3600, 'calls_by_site': {},
       'ok_by_site': {}, 'consecutive_fuse_by_site': {}, 'fuse_days_by_site': {},
       'fuse_last_date_by_site': {},
       'stamp_disagreement': 0, 'stop_reason': None, 'retired_sites': []}
V['cadence_floor_blocks_early_tick'] = (
    CI.tick_plan(_L6, _C, 1000.0 + 3600 * 0.79, 0.0)['allow'] is False)
V['cadence_floor_allows_after_it'] = (
    CI.tick_plan(_L6, _C, 1000.0 + 3600 * 0.81, 0.0)['allow'] is True)
V['per_site_cap_blocks_before_the_call'] = (
    CI.tick_plan(dict(_L6, last_tick_ts=0.0, calls_by_site={'tencent': _C['per_site'],
                       'sina': 0}), _C, 9e9, 0.0)['allow'] is False)
V['total_cap_blocks_before_the_call'] = (
    CI.tick_plan(dict(_L6, last_tick_ts=0.0, calls_by_site={'tencent': 8, 'sina': 8}),
                 _C, 9e9, 0.0)['reason'] == 'total_cap')
V['process_cap_exits'] = (
    CI.tick_plan(dict(_L6, last_tick_ts=0.0), _C, 10.0 + CI.PROCESS_CAP_S + 1, 10.0)
    ['reason'] == 'process_cap')
_f = {'ticks': 0, 'last_tick_ts': None, 'cadence_s': 3600, 'calls_by_site': {},
      'ok_by_site': {}, 'consecutive_fuse_by_site': {}, 'fuse_days_by_site': {},
      'fuse_last_date_by_site': {'tencent': None, 'sina': None},   # record_site_result 会写这里，
      'stamp_disagreement': 0, 'stop_reason': None, 'retired_sites': []}   # date 缺失时记 None 即可
CI.record_tick(_f, 1.0)
_seq = [CI.record_site_result(_f, 'tencent', False) for _ in range(3)]
V['fuse_stops_same_day'] = (
    _seq[2] == 'fuse' and _f['stop_reason'] == 'fuse:tencent'
    and CI.tick_plan(_f, _C, 9e9, 0.0)['allow'] is False)
V['fuse_freezes_ok_count'] = (_f['ok_by_site']['tencent'] == 0)
# Ruling 26 carry：台账读不动时 stop_reason='ledger_unreadable'，tick_plan 必须放行 allow=False。
# 这条钉的是"任何非空 stop_reason 都拦"——具体字符串由 Task 4 的 unreadable_ledger 判据钉，这里不重复。
# 删掉 plan:967-970 的 `if ledger.get('stop_reason'):` 整段，这条会红；只改 fuse 分支不会红（fuse 由另一条钉）。
V['tick_plan_blocks_on_any_stop_reason'] = (
    CI.tick_plan(dict(_f, stop_reason='ledger_unreadable'), _C, 9e9, 0.0)['allow'] is False
    and CI.tick_plan(dict(_f, stop_reason='ledger_unreadable'), _C, 9e9, 0.0)['reason']
    == 'ledger_unreadable')
V['two_fuse_days_retire_the_site'] = (
    CI.apply_retirement(dict(_f, fuse_days_by_site={'tencent': 2}, retired_sites=[]),
                        'tencent')['retired_sites'] == ['tencent'])
V['both_sites_fused_shuts_the_channel'] = (   # I-1 修复后：拦截从 retired_sites 派生，stop_reason 不参与
    CI.tick_plan(dict(_f, stop_reason=None, retired_sites=['tencent', 'sina']),
                 _C, 9e9, 0.0)['reason'] == 'all_sites_dead')

# ---- 终审 I-1 修复：退役与熔断链跨日（spec §7.1，用户确认"空档日不断链"）----
# 修复前 load_ledger 换日整体丢弃，fuse_days 每天从 0 起、RETIRE_AFTER_DAYS=2 不可达。
_led_fe = {'date': '20261116', 'calls_by_site': {}, 'ok_by_site': {},
           'consecutive_fuse_by_site': {}, 'fuse_days_by_site': {},
           'fuse_last_date_by_site': {}, 'stop_reason': None, 'retired_sites': []}
for _ in range(3):
    CI.record_site_result(_led_fe, 'tencent', False)
V['fuse_event_dates_the_streak_for_the_rollover'] = (
    _led_fe['fuse_days_by_site'] == {'tencent': 1}
    and _led_fe['fuse_last_date_by_site'] == {'tencent': '20261116'})
V['roll_keeps_adjacent_streak_and_zeroes_stale'] = (
    CI.roll_ledger({'date': '20261116',
                    'fuse_days_by_site': {'tencent': 1, 'sina': 2},
                    'fuse_last_date_by_site': {'tencent': '20261116', 'sina': '20261113'},
                    'retired_sites': [], 'calls_by_site': {'sina': 80}, 'ticks': 7},
                   '20261117') == {
        'date': '20261117', 'fuse_days_by_site': {'tencent': 1},
        'fuse_last_date_by_site': {'tencent': '20261116', 'sina': '20261113'},
        'retired_sites': []}                                   # sina 熔断日之后有干净尝试日→清零
    and CI.roll_ledger({'date': '20261120',                        # 周五熔断，中间是周末空档
                        'fuse_days_by_site': {'tencent': 1},
                        'fuse_last_date_by_site': {'tencent': '20261120'},
                        'retired_sites': ['tencent']},
                       '20261123')['fuse_days_by_site'] == {'tencent': 1})   # §7.1-2 不断链
_T11 = tempfile.mkdtemp(prefix='v28retire')


def _v28_led_file(led0, name):
    p = os.path.join(_T11, name)
    with open(p, 'w', encoding='utf-8') as fh:
        json.dump(led0, fh)
    return p


# 昨日台账：tencent 已退役（连续 2 日熔断达成），另一站次日须继续
_Y1 = {'date': '20261116', 'ticks': 3, 'last_tick_ts': 1.0, 'cadence_s': 3600,
       'calls_by_site': {'tencent': 8}, 'ok_by_site': {'sina': 3},
       'consecutive_fuse_by_site': {},
       'fuse_days_by_site': {'tencent': 2},
       'fuse_last_date_by_site': {'tencent': '20261116'},
       'retired_sites': ['tencent'], 'stamp_disagreement': 0,
       'session_date': '20261116', 'stop_reason': None, 'non_trading': False,
       'started_at': 0.0, 'as_of': '2026-11-16 15:00:00', 'skipped_ticks': 0}
_l2 = CI.load_ledger('20261117', _C, path=_v28_led_file(_Y1, 'y1.json'))
V['single_retired_site_continues_next_day'] = (
    _l2['retired_sites'] == ['tencent'] and _l2['stop_reason'] is None
    and _l2['fuse_days_by_site'] == {'tencent': 2} and _l2['ticks'] == 0
    and CI.tick_plan(_l2, _C, 9e9, 0.0)['allow'] is True)
_l3 = CI.load_ledger('20261117', _C, path=_v28_led_file(
    dict(_Y1, retired_sites=['tencent', 'sina']), 'y2.json'))
V['both_retired_stay_blocked_after_reload'] = (
    _l3['stop_reason'] is None                                       # stop_reason 没跨日
    and CI.tick_plan(_l3, _C, 9e9, 0.0)['reason'] == 'all_sites_dead')   # 仍拦：派生自 retired_sites
V['second_retirement_writes_all_sites_dead_terminal'] = (
    CI.apply_retirement(dict(_Y1, retired_sites=['tencent'],
                             fuse_days_by_site={'tencent': 2, 'sina': 2},
                             stop_reason='fuse:sina'), 'sina')['stop_reason']
    == 'all_sites_dead')
# 退役站"不呼叫"而非"呼叫了不计"：API_LOG 是进程内列表，退役前的旧 tag 必须被 skip 掉
_Y3 = dict(_Y1, calls_by_site={}, ok_by_site={}, last_tick_ts=None,
           consecutive_fuse_by_site={})
_f3 = _v28_led_file(_Y3, 'y3.json')
# 场景还原：API_LOG 是进程内列表，退役前该站当天必然已有呼叫记录。不种这条，
# "记录循环不 skip 退役站"的变异体不会被本判据抓到（M5 变异实证，终审 I-1 轮）。
_seed6 = {'tag': CI.TX_TAG, 'site': 'tencent', 'failure': 'transport', 'v28i1_seed': True}
CI.DC.API_LOG.append(_seed6)
try:
    _row6 = CI.capture_tick(tier='ramp', now=dt.datetime(2026, 11, 16, 10, 0),
                            led_path=_f3, frames_path=os.path.join(_T11, 'f6.jsonl'))
finally:
    CI.DC.API_LOG.remove(_seed6)
with open(_f3, encoding='utf-8') as _fh:
    _led6 = json.load(_fh)
V['retired_site_is_never_called'] = (
    _led6['calls_by_site'] == {'sina': 1}
    and 'tencent' not in _led6['consecutive_fuse_by_site']
    and all(f['site'] != 'tencent' for f in _row6['failures'])
    and CI.tick_plan(dict(_led6, calls_by_site={'tencent': 8, 'sina': 1}),
                     _C, 9e9, 0.0)['allow'] is True)   # 退役站当日残量到 cap 也不拦另一站
_L6B = dict(_f, skipped_ticks=0, calls_by_site={}, ok_by_site={},          # dict() 是浅拷贝：内层容器不给新的
            consecutive_fuse_by_site={}, fuse_days_by_site={},             # 就会把上面 _seq 的 3 次失败算进本帧
            fuse_last_date_by_site={},                                     # record_site_result 现在写这里，
            stop_reason=None, retired_sites=[])                           # 本帧要的是一份干净的计数器，不是 _seq 的残局
for _site in ('tencent', 'sina'):
    CI.record_site_result(_L6B, _site, False)
V['failed_call_is_not_a_missing_frame'] = (
    _L6B['skipped_ticks'] == 0 and _L6B['calls_by_site'] == {'tencent': 1, 'sina': 1}
    and CI.SKIPPED_STATUSES == ('degraded', 'stamp_unparsable'))
_L6C = dict(_f, started_at=0.0, ticks=1)
V['frame_slots_lost_while_dead_are_counted_once'] = (
    CI.missing_frames(_L6C, _C, 3600 * 3.2) == 2
    and CI.missing_frames(_L6C, _C, 3600 * 1.005) == 0
    and CI.missing_frames(dict(_f, started_at=None), _C, 3600 * 5) == 0)

# ============ 判据 11/12：带锚必须是派生值 ============
with open(os.path.join(os.path.dirname(CI.__file__),
                       'collector_intraday_v28.py'), encoding='utf-8') as _fh:
    _SRC = _fh.read()
_BLOCK = re.compile(r'^\s*(BAND_POLICY|CAPS)\s*=\s*\{.*?^\}', re.S | re.M)
_NO_CONST = re.compile(r'^[A-Z][A-Z0-9_]*\s*=')
_STR = re.compile(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'|"(?:[^"\\\n]|\\.)*"'
                  r"|'(?:[^'\\\n]|\\.)*'")
_FMT_SPEC = re.compile(r'\d+[f%]')      # 格式说明符里的 .2f / .1% 不算"写死的数字"


def _typed_price_literals(src):
    body = _BLOCK.sub('', src)
    # 先摘掉字符串字面量与 docstring：判据 11 禁的是"把价格写成数字参与比较/打印"，
    # 而 'hk01088'、'%.4f' 这类串里的数字不是价格字面量（真被写死成价格的东西，
    # 由 window_is_read_verbatim_not_typed 在原始源码上做子串黑名单兜住）。
    body = _STR.sub('""', body)
    bad = []
    for line in body.split('\n'):
        if _NO_CONST.match(line) or line.strip().startswith('#'):
            continue
        for tok in re.findall(r'(?<![\w.])(\d+(?:\.\d+)?(?:e-?\d+)?)(?![\w.])', line):
            try:
                val = float(tok)
            except ValueError:
                continue
            if val >= 50 and tok not in ('100', '1e8', '1e4'):
                bad.append((tok, line.strip()[:70]))
    return bad


V['trigger_bands_derived_not_typed'] = (_typed_price_literals(_SRC) == [])
V['window_is_read_verbatim_not_typed'] = (
    all(tok not in _SRC for tok in ('243', '247', '1.247', '42.0', '42.88',
                                    '377.6', '550', '448.0')))
# 终审 #16（变异实证）：remove+rename 突变体下 ledger_atomic_roundtrip 仍全绿——行为判据抓不到
# "dump 成功后、rename 之前目标文件不存在"的窗口（Windows 上 os.rename 目标存在即抛 FileExistsError）。
# 这条在源码面钉住 write_ledger 用 os.replace，且该函数体内不得出现 remove/rename。
_V28_WL_SRC = _SRC[_SRC.index('def write_ledger'):_SRC.index('def frame_path')]
V['ledger_atomic_write_is_replace_not_remove_rename'] = (
    'os.replace(' in _V28_WL_SRC
    and 'os.remove(' not in _V28_WL_SRC and 'os.rename(' not in _V28_WL_SRC)
with open(CI.DEEP_OUT, encoding='utf-8') as _fh:
    _D = json.load(_fh)
with open(CI.METRICS_OUT, encoding='utf-8') as _fh:
    _M = json.load(_fh)
_B = CI.derive_bands(_D, _M)
V['bands_are_keyed_by_named_group'] = (
    set(_B['bands']) == {'hk01088#年带', 'hk00700#PE档', 'hk00700#右侧带', 'hk00700#失效位',
                         'sz300308#σ门', 'sz300308#成本门', 'sz300308#资金门',
                         'sz300308#失效位'})
V['band_window_equals_runtime_window'] = (
    _B['window'] == _D['year_price_history']['window'])
V['shenhua_six_anchors_are_derived'] = (
    set(_B['bands']['hk01088#年带']['anchors']) >=
    {'ma20', 'ma120', 'p50', 'parity_40', 'dy_target'})
V['ma250_presence_follows_measured_n'] = (
    ('ma250' in _B['bands']['hk01088#年带']['anchors'])
    == (len(_D['year_price_history']['series']['中国神华H(01088.HK)']['daily']) >= CI.MA_LONG))
_COORD_GROUPS = {'hk00700#失效位', 'sz300308#σ门', 'sz300308#成本门', 'sz300308#资金门',
                 'sz300308#失效位'}
V['bands_and_coords_follow_their_own_rule'] = (
    all(_B['bands'][k]['spread'] is None and _B['bands'][k]['converged'] is None
        for k in _COORD_GROUPS)
    and all(b['converged'] == (b['spread'] <= CI.BAND_POLICY['CONVERGE_MAX_SPREAD'])
            for k, b in _B['bands'].items()
            if k not in _COORD_GROUPS and b['spread'] is not None))
V['no_signal_keys_in_bands'] = (            # 判据 8 对 band_anchors 不豁免
    not (CI._keys_of(_B['bands']) & {'signal', 'weight', 'score', 'adj',
                                     'ratchet', 'sigma_target'}))
V['template_has_no_digits'] = (
    not re.search(r'\d', _FMT_SPEC.sub('', CI.TPL_BAND_IN + CI.TPL_BAND_OUT + CI.TPL_COORDS)))
V['format_band_survives_a_missing_price'] = (
    '缺失' in CI.format_band('hk01088#年带', {'price': None, 'lo': 1.0, 'hi': 1.01,
                                            'anchors': {'a': 1.0, 'b': 1.01},
                                            'spread': 0.01, 'converged': True, 'notes': []}))
# 终审 #24：判据 11 的"字符串剥离 + ≥50 阈值"给写死价格留了假绿通道（41.5 这类锚既 <50
# 又可藏进注记）。这条在行为面钉"带锚是派生值"：扰动神华H收盘 ×1.5，H 端派生锚必须随动，
# A 端/FX 派生的锚（parity_40/dy_target）不得被污染，窗口不得被改写。
_D15 = copy.deepcopy(_D)
for _r15 in _D15['year_price_history']['series']['中国神华H(01088.HK)']['daily']:
    if _r15.get('close'):
        _r15['close'] = _r15['close'] * 1.5
_B15 = CI.derive_bands(_D15, _M)
_A0 = _B['bands']['hk01088#年带']['anchors']
_A15 = _B15['bands']['hk01088#年带']['anchors']
V['band_anchors_follow_perturbed_input'] = (
    _A0['ma20'] is not None and _A0['p50'] is not None
    and abs(_A15['ma20'] - _A0['ma20'] * 1.5) < 1e-6
    and abs(_A15['p50'] - _A0['p50'] * 1.5) < 1e-6
    and (_A0['ma120'] is None or abs(_A15['ma120'] - _A0['ma120'] * 1.5) < 1e-6)
    and (_A0.get('ma250') is None or abs(_A15['ma250'] - _A0['ma250'] * 1.5) < 1e-6)
    and abs(_A15['parity_40'] - _A0['parity_40']) < 1e-9
    and abs(_A15['dy_target'] - _A0['dy_target']) < 1e-9
    and _B15['window'] == _B['window'])

# ============ 判据 1/2/3/4：隔离由 grep 与哈希证明 ============
_EX = ['analyze_v27.py', 'audit_unavailable_claims_v29.py', 'test_chinabond_anchor_v210.py',
       'test_unavailable_claims_v29.py', 'test_daily_guard_v27.py',
       'generate_ah_share_data_report_v7.py', 'generate_spring_festival_strategy_v7.py',
       'generate_coverage_audit_v27.py', 'collector_daily_v27.py', 'finance_deep_collector_v27.py']
_SIDE_TOKENS = ['collector_intraday_v28', 'data/intraday', 'intraday_ledger',
                'band_anchors', 'quote_stamp', 'unfilled_codes']
_HERE = os.path.dirname(CI.__file__)
_hits = []
for _f_ex in _EX:
    with open(os.path.join(_HERE, _f_ex), encoding='utf-8') as _fh:
        _src_ex = _fh.read()
    _hits += [(_f_ex, tok) for tok in _SIDE_TOKENS if tok in _src_ex]
V['daily_chain_never_reads_intraday'] = (_hits == [])
_T8 = tempfile.mkdtemp(prefix='v28tick')
_L8 = os.path.join(_T8, 'led.json')
_F8 = os.path.join(_T8, 'f.jsonl')


def _side_state():
    """旁路自己那两处落盘点的快照：台账内容 + 帧目录清单 + 每个帧文件的大小/时间。"""
    st = {CI.LEDGER_PATH: (os.path.getsize(CI.LEDGER_PATH), os.path.getmtime(CI.LEDGER_PATH))
          if os.path.exists(CI.LEDGER_PATH) else None}
    if os.path.isdir(CI.FRAME_DIR):
        st[CI.FRAME_DIR] = sorted(os.listdir(CI.FRAME_DIR))
        for fn in st[CI.FRAME_DIR]:
            p = os.path.join(CI.FRAME_DIR, fn)
            st[p] = (os.path.getsize(p), os.path.getmtime(p))
    return st


def _clv():
    """判据 3 的量具：日更指标里 call_ledger_v27 的三项计数。键名逐字取 `analyze_v27.py:58-61`
    实测的 `total/ok/committed`（spec §10 判据 3 写的 `total_calls` 是口径名，仓库里没这个键）。"""
    with open(CI.METRICS_OUT, encoding='utf-8') as fh:
        m = json.load(fh).get('call_ledger_v27') or {}
    return {k: m.get(k) for k in ('total', 'ok', 'committed')}


_before = CI.selfcheck_artifacts()
_clv_before = _clv()
_pre_side = _side_state()
_row = CI.capture_tick(tier='ramp', now=dt.datetime(2026, 11, 16, 10, 0),
                       led_path=_L8, frames_path=_F8)
_after = CI.selfcheck_artifacts()
V['daily_artifacts_untouched'] = (
    _before == _after and len(_before) == 8
    and all(isinstance(h, list) and len(h) == 3 for h in _before.values()))
V['call_ledger_not_polluted'] = (
    _clv_before == _clv() and _clv_before['total'] is not None)
V['verifier_run_writes_only_tempfiles'] = (
    os.path.exists(_L8) and os.path.exists(_F8) and _pre_side == _side_state())
V['shimmed_run_makes_no_disk_change'] = (_after == CI.selfcheck_artifacts())
V['shimmed_run_is_an_honest_empty_frame'] = (
    _row['status'] == 'stamp_unparsable'
    and [f['failure'] for f in _row['failures']] == ['transport', 'transport']
    and _row['symbols'] == {} and _row['session_date'] is None
    and _row['calls'] == 2 and _row['ok'] == 0 and _row['seq'] == 1)
_REQ8 = sorted({c for _, c in _SY['tx']} | {c for _, c in _SY['sina']})
V['requested_but_absent_codes_are_registered'] = (          # 前置修正 H 的证法：被静默丢弃的标的必须现身在这里
    _row['unfilled_codes'] == _REQ8 and _row['symbols'] == {})
with open(_L8, encoding='utf-8') as _fh:
    _led8 = json.load(_fh)
V['shimmed_unparsable_frame_is_registered_as_skipped'] = (_led8['skipped_ticks'] == 1)
_sites = {str(e.get('url', '')) for e in CI.DC.API_LOG}
V['push2_never_called'] = (
    not any(('push2' in u) or ('eastmoney' in u) for u in _sites))
V['only_two_sites_are_touched'] = (
    {e.get('site') for e in CI.DC.API_LOG} <= {'tencent', 'sina'})
V['transport_is_not_retried'] = (
    sum(1 for e in CI.DC.API_LOG if e.get('url', '').startswith(CI.TX_URL)) <= 1)
V['row_schema_is_the_spec_one'] = (
    {'ts_local', 'session_date', 'src_checked', 'seq', 'fx_hkd_cny', 'symbols',
     'calls', 'ok', 'failures', 'status', 'stamp_disagreement', 'band_anchors',
     'unfilled_codes', 'unfilled_fields', 'date8'} <= set(_row))
V['band_anchor_keys_are_the_allowed_five'] = (
    len(_row['band_anchors']) == 8
    and all(set(b) == set(CI.BAND_ROW_KEYS) for b in _row['band_anchors'].values()))
V['no_signal_emitted'] = (
    not (CI._keys_of(_row) & {'signal', 'weight', 'score', 'adj', 'ratchet', 'sigma_target'}))

# ============ 判据 U：循环时序（注入时钟与 sleep，不真等）============
# 每个用例一套 led_path/frames_path：共用台账会把上一个用例写下的 stop_reason /
# last_tick_ts 带进下一个，判据就变成"顺序依赖"而不是"循环的算术"。
_T9 = tempfile.mkdtemp(prefix='v28loop')
_pre_real_led = (os.path.exists(CI.LEDGER_PATH),
                 os.path.getsize(CI.LEDGER_PATH) if os.path.exists(CI.LEDGER_PATH) else -1,
                 os.stat(CI.LEDGER_PATH).st_mtime if os.path.exists(CI.LEDGER_PATH) else -1)


def _L9(name):
    return os.path.join(_T9, 'led_' + name + '.json'), os.path.join(_T9, 'f_' + name + '.jsonl')


class _Fake:
    def __init__(self):
        self.now = dt.datetime(2026, 11, 16, 9, 25)
        self.slept = []
        self.calls = 0
    def clock(self):
        return self.now
    def sleep(self, s):
        self.slept.append(s)
        self.now = self.now + dt.timedelta(seconds=s)
        self.calls += 1


_L9a, _F9a = _L9('a')
_f = _Fake()
_rc = CI.run_loop(tier='ramp', sleep=_f.sleep, clock=_f.clock, max_ticks=3,
                  led_path=_L9a, frames_path=_F9a,
                  tick_fn=lambda **k: {'status': 'ok', 'session_date': '20261116',
                                       'band_anchors': {}, 'unfilled_codes': [],
                                       'stamp_raw': {}, 'src_checked': 'ok', 'seq': 1})
V['loop_does_the_arithmetic_of_the_day'] = (_rc == 0 and _f.calls == 2)
V['loop_sleeps_the_cadence_not_the_clock_drift'] = (
    all(s >= CI.CAPS['ramp']['cadence_s'] * 0.8 for s in _f.slept))
_L9b, _F9b = _L9('b')
_f2 = _Fake()
_f2.now = dt.datetime(2026, 11, 14, 10, 0)                       # 周六
_rc2 = CI.run_loop(tier='ramp', sleep=_f2.sleep, clock=_f2.clock, max_ticks=99,
                   led_path=_L9b, frames_path=_F9b,
                   tick_fn=lambda **k: {'status': 'non_trading_holiday',
                                        'session_date': None, 'band_anchors': {},
                                        'unfilled_codes': [], 'stamp_raw': {},
                                        'src_checked': 'weekend', 'seq': 1})
with open(_L9b, encoding='utf-8') as _fh:
    _led9b = json.load(_fh)
V['weekend_exits_without_a_tick'] = (
    _rc2 == 0 and _f2.calls == 0 and not os.path.exists(_F9b)
    and _led9b['stop_reason'] == 'weekend')
_L9c, _F9c = _L9('c')
_f3 = _Fake()
_rc3 = CI.run_loop(tier='ramp', sleep=_f3.sleep, clock=_f3.clock, max_ticks=99,
                   led_path=_L9c, frames_path=_F9c,
                   tick_fn=lambda **k: {'status': 'session_close_h', 'session_date': '20261116',
                                        'band_anchors': {}, 'unfilled_codes': [],
                                        'stamp_raw': {}, 'src_checked': 'session_close_h',
                                        'seq': 1})
V['close_of_both_sessions_exits'] = (_rc3 == 0 and _f3.calls == 0)
_L9d, _F9d = _L9('d')
_f4 = _Fake()
_rc4 = CI.run_loop(tier='ramp', sleep=_f4.sleep, clock=_f4.clock, max_ticks=99,
                   led_path=_L9d, frames_path=_F9d,
                   tick_fn=lambda **k: {'status': 'ok', 'session_date': '20261116',
                                        'band_anchors': {}, 'unfilled_codes': [],
                                        'stamp_raw': {}, 'src_checked': 'ok', 'seq': 1,
                                        'stop_reason': 'compliance_block'})
V['compliance_block_hard_stops'] = (_rc4 == 2 and _f4.calls == 0)
_L9e, _F9e = _L9('e')
_f5 = _Fake()
_empty_band_row = {'status': 'ok', 'session_date': '20261116',
                   'band_anchors': {'资金门': {'price': None, 'lo': None, 'hi': None,
                                               'anchors': {'flow_last5_yi': None},
                                               'spread': None, 'converged': False}},
                   'band_notes': {'资金门': ['flow_history 无通信设备条目，本组不可判']},
                   'unfilled_codes': [], 'stamp_raw': {}, 'src_checked': 'ok', 'seq': 1}
_rc5 = CI.run_loop(tier='ramp', sleep=_f5.sleep, clock=_f5.clock, max_ticks=1,
                   led_path=_L9e, frames_path=_F9e,
                   tick_fn=lambda **k: dict(_empty_band_row))
V['loop_survives_an_all_empty_anchor_group'] = (_rc5 == 0)
_L9f, _F9f = _L9('f')
CI.write_ledger({'date': '20261116', 'ticks': 1, 'stop_reason': 'session_close_h'}, _L9f)
_f6 = _Fake()
_f6.now = dt.datetime(2026, 11, 16, 10, 0)
def _spin_guard(s):
    _f6.sleep(s)
    if len(_f6.slept) > 3:
        raise RuntimeError('hot-spin: terminal stop_reason must exit, not sleep(0)')
def _must_not_tick(**k):
    raise AssertionError('tick must not run after a terminal stop_reason')
_rc6 = CI.run_loop(tier='ramp', sleep=_spin_guard, clock=_f6.clock, max_ticks=99,
                   led_path=_L9f, frames_path=_F9f, tick_fn=_must_not_tick)
V['restart_after_terminal_status_exits'] = (_rc6 == 0 and _f6.calls == 0)
_L9g, _F9g = _L9('g')
_f7 = _Fake()
def _tick_writes_ledger_then_closes(**k):
    CI.write_ledger({'date': '20261116', 'ticks': 7, 'last_tick_ts': 1.0,
                     'calls_by_site': {'tencent': 1, 'sina': 1}}, _L9g)
    return {'status': 'session_close_h', 'session_date': '20261116',
            'band_anchors': {}, 'unfilled_codes': [], 'stamp_raw': {},
            'src_checked': 'session_close_h', 'seq': 7}
_rc7 = CI.run_loop(tier='ramp', sleep=_f7.sleep, clock=_f7.clock, max_ticks=99,
                   led_path=_L9g, frames_path=_F9g, tick_fn=_tick_writes_ledger_then_closes)
with open(_L9g, encoding='utf-8') as _fh:
    _led_after = json.load(_fh)
V['loop_reloads_ledger_after_tick'] = (
    _rc7 == 0 and _led_after.get('stop_reason') == 'session_close_h'
    and _led_after.get('ticks') == 7)
_post_real_led = (os.path.exists(CI.LEDGER_PATH),
                  os.path.getsize(CI.LEDGER_PATH) if os.path.exists(CI.LEDGER_PATH) else -1,
                  os.stat(CI.LEDGER_PATH).st_mtime if os.path.exists(CI.LEDGER_PATH) else -1)
V['loop_never_touches_the_real_ledger'] = (_pre_real_led == _post_real_led)

_ROWS = []
if os.path.isdir(CI.FRAME_DIR):
    for fn in sorted(os.listdir(CI.FRAME_DIR)):
        if fn.endswith('.jsonl'):
            with open(os.path.join(CI.FRAME_DIR, fn), encoding='utf-8') as _fh:
                _ROWS += [json.loads(l) for l in _fh if l.strip()]
_last = _ROWS[-1] if _ROWS else {}
V['gbk_ok_and_symbols_complete'] = (
    len(_ROWS) > 0
    and sum(1 for c, r in (_last.get('symbols') or {}).items()
            if c.startswith(('sh', 'sz', 'hk'))) >= 1
    and _last.get('unfilled_codes') == []
    and all((r.get('last') or 0) > 0 for r in (_last.get('symbols') or {}).values()))
V['online_frame_stamp_matches_filename'] = (
    all(r['session_date'] == r['date8'] or r.get('status') in
        ('non_trading_holiday', 'stamp_unparsable')
        for r in _ROWS if r.get('date8')))


def _ts_of(r):
    return dt.datetime.strptime(r['ts_local'], '%Y-%m-%d %H:%M:%S').timestamp()


_by_day = {}
for _r in _ROWS:
    if _r.get('ts_local') and _r.get('date8') and not _r.get('cadence_forced'):
        _by_day.setdefault(_r['date8'], []).append(_ts_of(_r))
_gaps = [b - a for _seq in _by_day.values() for a, b in zip(_seq, _seq[1:])]
V['online_cadence_floor_respected'] = (
    len(_gaps) == 0 or all(g >= CI.CAPS['ramp']['cadence_s'] * 0.8 for g in _gaps))
V['forced_frames_are_marked_and_excluded'] = (
    all('cadence_forced' in r and r.get('ts_local') and r.get('date8') for r in _ROWS)
    and sum(len(_v) for _v in _by_day.values())
    == sum(1 for r in _ROWS if not r['cadence_forced']))

# ---- Ruling 37 注入判据：取数后任何异常都不得丢预算记账（task-8-review I3）----
# 灰度期最重约束是合规面：calls_by_site 丢记账 = 重试可突破 per_site=8/total=16。
# socket shim 下 capture_tick 走完整路径（判据 8 已证），在 append_frame 注入 OSError，
# 断言异常之后台账仍记下了两站各 1 次调用。补丁前此判据必红（异常直接穿透，台账不落盘）。
_T10F = tempfile.mkdtemp(prefix='v28finally')
_L10F = os.path.join(_T10F, 'led.json')
_F10F = os.path.join(_T10F, 'f.jsonl')
_orig_append = CI.append_frame


def _append_boom(row, path=None):
    raise OSError('injected: frame disk full')


CI.append_frame = _append_boom
try:
    try:
        CI.capture_tick(tier='ramp', now=dt.datetime(2026, 11, 16, 10, 0),
                        led_path=_L10F, frames_path=_F10F)
    except OSError:
        pass
finally:
    CI.append_frame = _orig_append
if os.path.exists(_L10F):
    with open(_L10F, encoding='utf-8') as _fh:
        _led_f = json.load(_fh)
V['ledger_written_even_if_frame_append_fails'] = (
    os.path.exists(_L10F)
    and _led_f['calls_by_site'] == {'tencent': 1, 'sina': 1})

# ---- 终审 I-2：collector 里 disagreement→台账 stamp_disagreement 的递增落点原本无判据----
# 该计数是 §13 升第 2 步满速的前置尺子（累计非零不许升速），删掉递增语句此前全绿。
# 注入法：monkeypatch decide_session 把 disagreement 翻 True，垫片帧走完整 capture_tick，
# 断言台账与帧行同时 +1（读的是台账落盘值，不是内存字典）。
_T10H = tempfile.mkdtemp(prefix='v28disagree')
_L10H = os.path.join(_T10H, 'led.json')
_F10H = os.path.join(_T10H, 'f.jsonl')
_orig_decide = CI.decide_session


def _decide_disagrees(_tx, _sina, _today, _hhmm, _led, weekend=False):
    _d = _orig_decide(_tx, _sina, _today, _hhmm, _led, weekend)
    _d['disagreement'] = True
    return _d


CI.decide_session = _decide_disagrees
try:
    _row_h = CI.capture_tick(tier='ramp', now=dt.datetime(2026, 11, 16, 10, 0),
                             led_path=_L10H, frames_path=_F10H)
finally:
    CI.decide_session = _orig_decide
with open(_L10H, encoding='utf-8') as _fh:
    _led_h = json.load(_fh)
V['stamp_disagreement_increment_is_pinned'] = (
    _row_h['stamp_disagreement'] == 1 and _led_h['stamp_disagreement'] == 1)

EXPECTED_JUDGEMENTS = 103     # 97（终审修复派发终态）+ I-1 退役跨日修复追加 6 条：
                              # 熔断日戳记 / roll 结转两分支 / 单退役续跑 / 双退役隔日仍拦 / 终态写入 / 退役不呼叫
                              # 计数历史：84→87（Ruling 35）→92→93（Ruling 37/38）→97（终审）→103（I-1）
V['verifier_judgement_count_pinned'] = (len(V) + 1 == EXPECTED_JUDGEMENTS)   # +1：本条此刻还没进 V——
                                                           # 写成 len(V) == 92 就永远差一条，判据自己红给自己

n_ok = sum(1 for x in V.values() if x is True)
print('\nv2.8 旁路确定性验证器:', json.dumps(V, ensure_ascii=False))
print(f'[{n_ok}/{len(V)}] 通过；'
      f'{"旁隔离成立：链路不读旁路，带锚是派生值" if n_ok == len(V) else "棘轮不放行——旁路补丁回滚并复查"}')
sys.exit(0 if n_ok == len(V) else 1)
