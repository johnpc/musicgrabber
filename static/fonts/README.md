# Self-hosted fonts

Served from here so nothing calls out to a font CDN and the installed Native
player keeps its type with no network. `style.css` declares them all.

- `elms-sans-*`: Elms Sans, the default UI font.
- `suse-mono-*`: SUSE Mono, for IDs, paths, and times.

The two optional reading fonts, picked in Settings, System, Appearance, are
unchanged copies of the woff2 files that fontsource publishes on npm:

- `atkinson-hyperlegible-next-wght-latin.woff2` and
  `atkinson-hyperlegible-next-wght-latin-ext.woff2`: Atkinson Hyperlegible
  Next, variable weight 200 to 800, from `@fontsource-variable/atkinson-hyperlegible-next`
  5.3.0 (`files/atkinson-hyperlegible-next-latin-wght-normal.woff2` and
  `files/atkinson-hyperlegible-next-latin-ext-wght-normal.woff2`).
  SIL Open Font License 1.1, see `OFL-atkinson-hyperlegible-next.txt`.
- `opendyslexic-400-latin.woff2` and `opendyslexic-700-latin.woff2`:
  OpenDyslexic regular and bold, from `@fontsource/opendyslexic` 5.3.0
  (`files/opendyslexic-latin-400-normal.woff2` and
  `files/opendyslexic-latin-700-normal.woff2`). SIL Open Font License 1.1,
  with Reserved Font Name OpenDyslexic, see `OFL-opendyslexic.txt`.

The licence files are the `LICENSE` from each package, as published.
