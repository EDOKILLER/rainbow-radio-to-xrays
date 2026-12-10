# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.hooks import copy_metadata

datas = [('arcobaleno.png', '.')]
binaries = []
hiddenimports = ['motore_arcobaleno', 'alta_risoluzione', 'PIL._tkinter_finder', 'PIL.ImageTk', 'scipy.ndimage']
datas += collect_data_files('astropy_iers_data')
datas += copy_metadata('astropy')
datas += copy_metadata('numpy')
datas += copy_metadata('scipy')
datas += copy_metadata('pyerfa')
datas += copy_metadata('astropy-iers-data')
datas += copy_metadata('packaging')
datas += copy_metadata('pyyaml')
datas += copy_metadata('pillow')
tmp_ret = collect_all('astropy')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('erfa')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['arcobaleno.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['sklearn', 'IPython', 'pandas', 'matplotlib'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Arcobaleno',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
