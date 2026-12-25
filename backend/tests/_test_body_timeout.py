# -*- coding: utf-8 -*-
"""上游正文响应超时：全局 + effort / model / model|effort 覆盖与优先级。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
import wb_settings as S  # noqa: E402

PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  [PASS] ' + label)
    else:
        FAIL += 1
        print('  [FAIL] ' + label + ('  ' + str(extra) if extra else ''))


d = tempfile.mkdtemp(prefix='wb-body-timeout-')
check('默认 300', S.body_timeout_seconds(d) == 300, S.body_timeout_seconds(d))
S.set_upstream_config(d, {'body_timeout_seconds': 300,
                          'body_timeout_by_effort': {'high': 420},
                          'body_timeout_by_model': {'hy4flash-free': 180},
                          'body_timeout_by_model_effort': {'hy4flash-free|max': 600}})

check('全局 300', S.body_timeout_seconds(d) == 300)
check('effort high -> 420', S.body_timeout_seconds(d, 'other', 'high') == 420)
check('model -> 180', S.body_timeout_seconds(d, 'hy4flash-free', 'low') == 180)
check('model|max -> 600', S.body_timeout_seconds(d, 'hy4flash-free', 'max') == 600)
check('大小写不敏感', S.body_timeout_seconds(d, 'HY4FLASH-FREE', 'MAX') == 600)
check('-sg 后缀回退 model 表',
      S.body_timeout_seconds(d, 'hy4flash-free-sg', 'low') == 180)

try:
    S.validate_upstream_patch({'body_timeout_by_model': {'x': 0}})
    check('拒绝 0 秒', False)
except ValueError:
    check('拒绝 0 秒', True)
try:
    S.validate_upstream_patch({'body_timeout_by_model_effort': {'x': '10'}})
    check('拒绝字符串秒数', False)
except ValueError:
    check('拒绝字符串秒数', True)

# 空表要能清空旧覆盖（整表替换，不是深度合并）
S.set_upstream_config(d, {'body_timeout_by_effort': {},
                          'body_timeout_by_model': {},
                          'body_timeout_by_model_effort': {}})
check('清空后 effort 回全局', S.body_timeout_seconds(d, 'other', 'high') == 300)
check('清空后 model 回全局', S.body_timeout_seconds(d, 'hy4flash-free', 'low') == 300)

# 大小写变体重复键必须被拒绝（否则 Go unambiguousJSON 判整份 settings.json 歧义 -> Store(nil) 全站 503）
for field, bad in [
    ('body_timeout_by_model', {'GLM-5.4': 600, 'glm-5.4': 300}),
    ('body_timeout_by_model_effort', {'GLM-5.4|high': 600, 'glm-5.4|HIGH': 300}),
    ('body_timeout_by_effort', {'high': 600, 'HIGH': 300}),
]:
    try:
        S.validate_upstream_patch({field: bad})
        check('%s 拒绝大小写重复键' % field, False)
    except ValueError:
        check('%s 拒绝大小写重复键' % field, True)

# 单个含大写字母的模型键仍按原大小写保留并正常读写（Python 与 Go 都大小写不敏感读取，且不触发歧义）
d_case = tempfile.mkdtemp(prefix='wb-body-timeout-case-')
S.set_upstream_config(d_case, S.validate_upstream_patch({'body_timeout_by_model': {'GLM-5.4': 600}}))
stored_map = (S.load(d_case).get('upstream') or {}).get('body_timeout_by_model') or {}
check('单个大小写非重复键原样保存且读取正常',
      stored_map.get('GLM-5.4') == 600 and S.body_timeout_seconds(d_case, model='glm-5.4') == 600)

# 存量 settings.json 已有大小写重复键（升级前写入/手改）时，部分 upstream 补丁也必须返回干净 400，
# 不能在 set_upstream_config 二次校验时让 ValueError 逃出 handler 导致断连。
import json
import wb_management_settings as M


class _FakeApp(object):
    def __init__(self, directory):
        self.ACCOUNTS_DIR = directory

    def _panel_upstream_config(self, directory):
        return {'body_timeout_seconds': S.body_timeout_seconds(directory)}

    def _panel_device_token_status(self, directory):
        return {}


class _FakeHandler(object):
    def __init__(self):
        self.errors = []

    def _error(self, status, msg, kind):
        self.errors.append((status, msg, kind))
        return ('ERR', status, msg)


d_dirty = tempfile.mkdtemp(prefix='wb-body-timeout-dirty-')
dirty_settings = {'upstream': {'body_timeout_by_model': {'glm-5.4': 30, 'GLM-5.4': 60}}}
with open(os.path.join(d_dirty, 'settings.json'), 'w', encoding='utf-8') as fh:
    json.dump(dirty_settings, fh)
h = _FakeHandler()
reply = {}
res = M._upstreams_and_media(_FakeApp(d_dirty), h, {'upstream': {'body_timeout_seconds': 45}}, reply)
check('存量大小写冲突表遇部分补丁返回干净 400 而非抛异常断连',
      isinstance(res, tuple) and res[0] == 'ERR' and res[1] == 400 and len(h.errors) == 1, repr(res))
with open(os.path.join(d_dirty, 'settings.json'), encoding='utf-8') as fh:
    after_dirty = json.load(fh)
check('返回 400 后磁盘 settings.json 未被写脏',
      after_dirty.get('upstream', {}).get('body_timeout_by_model') == {'glm-5.4': 30, 'GLM-5.4': 60})

print('PASS=%d FAIL=%d' % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
