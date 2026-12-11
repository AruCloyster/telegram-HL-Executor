# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

collected_datas = []
collected_binaries = []
collected_hidden = [
    'app',
    'web_app',
    'config_store',
    'executor_engine',
    'hl_client',
    'login_telegram',
    'models',
    'signal_parser',
    'sizing',
    'telegram_auth',
    'telegram_listener',
    'eth_hash.backends.pycryptodome',
]

for pkg in (
    'hyperliquid',
    'eth_account',
    'eth_hash',
    'eth_utils',
    'eth_keys',
    'telethon',
    'certifi',
    'msgpack',
):
    try:
        d, b, h = collect_all(pkg)
        collected_datas += d
        collected_binaries += b
        collected_hidden += h
    except Exception:
        pass

a = Analysis(
    ['app.py'],
    pathex=[],
    binaries=collected_binaries,
    datas=collected_datas,
    hiddenimports=list(dict.fromkeys(collected_hidden)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter'],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='TelegramHLExecutor',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
)
