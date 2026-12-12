# Ray v2

The [offline preview](../README.md#render-this-preview-offline) uses the compiled
renderer in the Python package. No JavaScript build is needed for that command.

The [program entry point](src/program.ts) drives the [rig](src/rig.ts) and
[physics](src/physics.ts). The [layer metadata](../src/ravora/web/live/ray-v2/assets/parts_meta.json)
describes the [27 PNG layers](../src/ravora/web/live/ray-v2/assets/parts).
The loopback server verifies the manifest digest and each asset before serving
the model. A changed layer or script fails the check until its hash and the
manifest digest are updated together.

## Verify the browser bundle

With Node.js 22 and npm 10, run the following in this directory.

```bash
npm ci
npm run build
cmp dist/ray-v2.js ../src/ravora/web/live/ray-v2/ray-v2.js
```

The build writes to `dist/` and leaves the packaged files untouched.
The [manifest](../src/ravora/web/live/ray-v2/manifest.json) covers the script,
metadata and PNGs. The pins are in the [preview](../src/ravora/ray_preview.py)
and the [example studio configuration](../examples/studio-nvenc.toml).

See [NOTICE](../NOTICE.md) for the artwork and third-party components.
