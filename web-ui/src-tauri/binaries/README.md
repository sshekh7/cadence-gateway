# Sidecar binaries

Place the PyInstaller-packaged `cadence-gateway` executable here, named with the
Tauri target-triple suffix (declared in `tauri.conf.json` → `bundle.externalBin`):

| Platform            | File                                            |
| ------------------- | ----------------------------------------------- |
| Windows x64         | `cadence-gateway-x86_64-pc-windows-msvc.exe`    |
| macOS arm64         | `cadence-gateway-aarch64-apple-darwin`          |
| Linux x64           | `cadence-gateway-x86_64-unknown-linux-gnu`      |

Example build (from the repository root, inside the venv):

```
pyinstaller --noconfirm --onefile --name cadence-gateway \
  --paths .. --collect-all cadence_gateway ..\cadence_gateway\__main__.py
```

Then copy/rename the dist output into this directory with the triple suffix.
`cargo tauri build` bundles whatever triples exist; missing triples are simply
skipped for that platform.