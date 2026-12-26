# Milkdrop presets

The two dozen Milkdrop presets Winamp offers, in place of the 107 that come with
Webamp. Each file is one preset's `butterchurnPresetObject`, copied unchanged from
the vendored bundle (`static/vendor/webamp/webamp.butterchurn-bundle.min.mjs`, which
carries them from the `butterchurn-presets` package). The authors are in each name;
Webamp's licence is in `static/vendor/webamp/LICENSE.txt`.

The line-up lives in `MILKDROP_PRESETS` in `static/js/player.js`: a display name and
a file name here. To swap one, list the bundle's presets in a browser that has
loaded the bundle:

```js
const { default: Webamp } = await import('/static/vendor/webamp/webamp.butterchurn-bundle.min.mjs');
const all = await new Webamp({}).options.requireButterchurnPresets();
all.map(p => p.name);
```

then save the one you want with `JSON.stringify(preset.butterchurnPresetObject)` to a
file here, and add a line to `MILKDROP_PRESETS`. `tests/test_winamp_presets.py` checks
the list and the files agree.
