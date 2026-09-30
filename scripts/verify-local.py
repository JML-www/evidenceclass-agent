# -*- coding: utf-8 -*-
"""在独立端口用**当前源码**起一个 API，再用浏览器把完整链路走一遍。

为什么需要它：正在运行的 8000 可能是修改前启动的旧进程，验证不了新代码。
这里另起 8010（同一份 .env.local，但换独立 SQLite 文件，不动用户数据），
跑完自动关闭。结果同时出现在终端和 runs/ui-walkthrough/report.txt。

用法（项目根目录）：
    .venv\Scripts\python.exe scripts\verify-local.py

判定标准：步骤全部 OK、控制台错误 0、4xx/5xx 为 0。
"""
import io
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import string
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = r'E:\biomedicine\基于大语言模型的课堂学习行为检测赋能平台-王子豪\evidenceclass-agent'
WEB = os.path.join(ROOT, 'apps', 'web')
PY = os.path.join(ROOT, '.venv', 'Scripts', 'python.exe')
PY_WB = r'C:\Users\王子豪\.workbuddy\binaries\python\versions\3.13.12\python.exe'
PORT = 8010
BASE = 'http://127.0.0.1:%d' % PORT
# 每轮用一个新的库文件，并且**不删除任何文件**：沙箱对删除有批量保护，
# 连单删一个 sqlite 文件都会被判为「批量操作」而让整个脚本中止（踩过一次）。
# 这些库都落在 runs/ui-walkthrough/ 下，体积很小，可以随时手工清理。
OUT_DIR = os.path.join(ROOT, 'runs', 'ui-walkthrough')
os.makedirs(OUT_DIR, exist_ok=True)
TMP_DB = os.path.join(OUT_DIR, 'verify-%s.db' % time.strftime('%Y%m%d-%H%M%S'))

# 走查用哪种素材。--video 会先用 ffmpeg 合成一段测试视频，目的是验证
# 「多帧 → 每条证据带不同时间点 → 播放器定位」这条视频专属链路。
MEDIA_MODE = 'video' if '--video' in sys.argv else 'image'
SAMPLE_MEDIA = None
FFMPEG = os.path.join(ROOT, '.media-runtime', 'bin',
                      'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg')


def make_sample_video() -> str:
    """合成一段短测试视频（纯合成图案，不含任何真实课堂画面）。"""

    target = os.path.join(OUT_DIR, 'sample.mp4')
    subprocess.run(
        [FFMPEG, '-nostdin', '-v', 'error', '-f', 'lavfi',
         '-i', 'testsrc=duration=24:size=320x240:rate=5',
         '-pix_fmt', 'yuv420p', '-y', target],
        check=True, capture_output=True, timeout=180)
    return target

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def log(text=''):
    print(text, flush=True)


def port_open(port):
    sock = socket.socket()
    sock.settimeout(0.5)
    ok = sock.connect_ex(('127.0.0.1', port)) == 0
    sock.close()
    return ok


def child_env():
    """载入 .env.local，并覆盖成隔离的验证用配置。"""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith('HTTP_') and k.upper() not in ('ALL_PROXY',)}
    env['NO_PROXY'] = '127.0.0.1,localhost'
    env['no_proxy'] = '127.0.0.1,localhost'

    env_file = os.path.join(ROOT, '.env.local')
    loaded = 0
    for line in io.open(env_file, encoding='utf-8').read().splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key, value = key.strip(), value.strip()
        if len(value) > 1 and value[0] == value[-1] == '"':
            value = value[1:-1]
        env[key] = value
        loaded += 1
    log('  已载入 .env.local：%d 项' % loaded)

    env['EVIDENCECLASS_WORKER_MODE'] = 'inline'
    env['EVIDENCECLASS_OBJECT_STORE'] = 'memory'
    env['EVIDENCECLASS_CREATE_SCHEMA'] = '1'
    env['DATABASE_URL'] = 'sqlite:///' + TMP_DB.replace('\\', '/')
    env['EVIDENCECLASS_CORS_ORIGINS'] = BASE + ',http://127.0.0.1:5173'
    env['FUNASR_BASE_URL'] = ''   # 验证用：不依赖语音服务，先跑通画面链路
    return env


# ---------------------------------------------------------------- 1 起服务
log('=' * 62)
log('  用当前源码起独立实例（端口 %d）' % PORT)
log('=' * 62)

if port_open(PORT):
    log('  端口 %d 已被占用，先结束它' % PORT)

log('  验证数据库: %s' % os.path.basename(TMP_DB))

if MEDIA_MODE == 'video':
    if not os.path.exists(FFMPEG):
        log('  找不到 ffmpeg（%s），无法做视频走查' % FFMPEG)
        sys.exit(1)
    SAMPLE_MEDIA = make_sample_video()
    log('  已合成测试视频: %s (%.1f KB)'
        % (os.path.basename(SAMPLE_MEDIA), os.path.getsize(SAMPLE_MEDIA) / 1024))
log('  素材模式: %s' % MEDIA_MODE)

env = child_env()
api = subprocess.Popen(
    [PY, '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1', '--port', str(PORT)],
    cwd=ROOT, env=env,
    stdout=io.open(os.path.join(ROOT, 'runs', '_fresh-api.log'), 'w', encoding='utf-8'),
    stderr=subprocess.STDOUT,
    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))

ready = False
for _ in range(50):
    if port_open(PORT):
        try:
            with OPENER.open(BASE + '/health/ready', timeout=4) as response:
                if response.status == 200:
                    ready = True
                    break
        except Exception:
            pass
    time.sleep(1.5)

log('  服务就绪: %s' % ready)
if not ready:
    api.terminate()
    sys.exit(1)

# 关键校验：新代码里的上传接口必须在
with OPENER.open(BASE + '/openapi.json', timeout=10) as response:
    spec = json.load(response)
paths = spec.get('paths', {})
has_blob = any('blob' in p for p in paths)
log('  路由总数: %d | 含上传写入接口: %s' % (len(paths), has_blob))
if not has_blob:
    log('  !! 当前源码里没有上传写入接口，验证无意义')
    api.terminate()
    sys.exit(1)

# ---------------------------------------------------------------- 2 浏览器走查
log()
log('=' * 62)
log('  浏览器完整链路走查')
log('=' * 62)

walk_env = dict(env)
walk_env['EC_TARGET'] = BASE
walk_env['EC_MEDIA_MODE'] = MEDIA_MODE
if SAMPLE_MEDIA:
    walk_env['EC_SAMPLE_MEDIA'] = SAMPLE_MEDIA
walk = subprocess.run(
    [PY_WB, '-u', os.path.join('scripts', 'ui-walkthrough.py')],
    cwd=ROOT, env=walk_env, capture_output=True, text=True,
    encoding='utf-8', errors='replace', timeout=1800)
log(walk.stdout or '')
if walk.stderr:
    log('--- 走查 STDERR ---')
    log(walk.stderr[:1500])

# ---------------------------------------------------------------- 3 收尾
log()
log('=' * 62)
log('  关闭验证实例')
log('=' * 62)
api.terminate()
try:
    api.wait(timeout=15)
except Exception:
    api.kill()
log('  已关闭')

# 收尾：把 SQLite 的 WAL 合并回主库。进程被结束时会留下上百 KB 的
# .db-wal / .db-shm，每跑一轮就攒一份；这里做一次 checkpoint 让它们归零。
try:
    connection = sqlite3.connect(TMP_DB)
    connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    connection.close()
    log('  已合并验证数据库的 WAL')
except Exception as error:  # noqa: BLE001
    log('  WAL 合并跳过：%s' % error)

report = os.path.join(ROOT, 'runs', 'ui-walkthrough', 'report.txt')
if os.path.exists(report):
    log()
    log('=' * 62)
    log('  走查报告（%s）' % report)
    log('=' * 62)
    log(io.open(report, encoding='utf-8').read())
