# Butterchurn for the native player

Standalone Milkdrop, served locally and loaded only when Milkdrop is selected.
These are the same versions used by Webamp 2.3.1.

- `butterchurn@3.0.0-beta.5`, npm SHA-512 integrity verified: `sha512-BStK4OAbBb9Pvt8PuQlS4WVmYBwU1KuDMRHF1V89QjoIFauAqq7tpV4EpYXj7K563r5daLrMX+2y5DBhZZ9Xig==`
- `butterchurn-presets@3.0.0-beta.4`, npm SHA-512 integrity verified: `sha512-TbQLUPvGOYMZAtWKoCmBtludh9aQZ6NaMGQU4lvPeadBPy3Du3yNmwBjlTMLP5c5mRWElxQPjTL1PtR7FZK3OQ==`

Source: https://github.com/jberg/butterchurn and https://github.com/jberg/butterchurn-presets (MIT, licences alongside).

`butterchurn.min.mjs` is the published `dist/butterchurn.min.js`, unchanged.
`presets.mjs` is the published `dist/base.min.js` wrapped with local CommonJS exports
and an ES module export of `module.exports.default`. This keeps its UMD global off the page.

To update, fetch the pinned npm tarballs, verify each against `dist.integrity`,
copy the browser bundles and licences, and reapply the preset wrapper. Test
Milkdrop under the player CSP: presets must compile to WebAssembly, never JavaScript eval.
