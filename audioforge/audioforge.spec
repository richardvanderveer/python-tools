# -*- mode: python ; coding: utf-8 -*-
# AudioForge 3.1.2 – meegebundeld: tkdnd (drag-drop), onnxruntime-runtime + Silero-spraakmodel
# (stiltes zoeken) en het icoon. Lokaal: AudioForge.spec; in de monorepo: audioforge.spec.
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs

dnd_datas, dnd_binaries, dnd_hidden = collect_all('tkinterdnd2')
# Alleen de runtime-bibliotheken van onnxruntime: collect_all zou via onnxruntime.transformers/
# tools ook torch, transformers, scipy enz. meenemen als die op de pc staan (exe 300+ MB).
ort_binaries = collect_dynamic_libs('onnxruntime')

a = Analysis(
    ['audio_converter.py'],
    pathex=[],
    binaries=dnd_binaries + ort_binaries,
    datas=dnd_datas + [('audioconvert.ico', '.'), ('silero_vad_v6.onnx', '.')],
    hiddenimports=dnd_hidden + ['tkinterdnd2', 'onnxruntime', 'onnxruntime.capi._pybind_state'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['torch', 'torchvision', 'torchaudio', 'torchgen', 'transformers', 'sympy', 'scipy',
              'onnx', 'onnxruntime.transformers', 'onnxruntime.tools', 'onnxruntime.quantization',
              'tensorflow', 'pandas', 'matplotlib', 'IPython'],   # nooit gebruikt door AudioForge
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
    name='AudioForge',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=['onnxruntime.dll', 'onnxruntime_providers_shared.dll',
                 'onnxruntime_pybind11_state.pyd', 'vcruntime140.dll', 'msvcp140.dll'],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['audioconvert.ico'],
)
