# Build with: pyinstaller backend/pyinstaller.spec
block_cipher = None

a = Analysis(
    ["app/serve.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=["uvicorn", "uvicorn.lifespan.on", "uvicorn.protocols.http.h11_impl"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="readqraft-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    # UPX is not installed on the CI runners (so this was a silent no-op) and
    # breaks macOS arm64 code signing when it is present.
    upx=False,
    # Kept windowless: the launcher captures the sidecar's stdio to
    # <userData>/logs/backend.log and shows the tail in its error dialog.
    console=False,
)
