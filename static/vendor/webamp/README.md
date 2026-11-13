# Webamp, vendored

`webamp.butterchurn-bundle.min.mjs` is `built/webamp.butterchurn-bundle.min.mjs` from the
`webamp` npm package, version 2.3.1, byte for byte. It is the `webamp/butterchurn` entry
point: Webamp plus the Milkdrop visualiser (Butterchurn) and its default presets, as one
self-contained ES module that fetches nothing from elsewhere.

- Source: https://github.com/captbaritone/webamp (MIT, see `LICENSE.txt`)
- Tarball integrity (npm `dist.integrity`):
  `sha512-u2NpSKYsUfDKltcvteF3vDbAzp+kDiymr5Sn0Vgfl+Uk9Kvd4GmuaF3stOxKNLbDH+RkJ2YZfus7O3W2axq4Qg==`
- Bundle sha256: `679e18bd04b837e0fb420bf08a7d194d502b26c894a4e282d26a491bf7509105`

It lives here rather than on a CDN because the CSP only allows the app's own scripts and
there is no build step. To upgrade: `npm pack webamp@<version>`, check the tarball against
`npm view webamp@<version> dist.integrity`, copy the same file over, update the version in
this file and in `static/js/player.js`, and play something with Milkdrop open.

Milkdrop compiles its presets to WebAssembly, which is why the player page's CSP carries
`'wasm-unsafe-eval'` (see `routes/player.py`).
