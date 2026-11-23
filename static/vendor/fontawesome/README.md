# Font Awesome for the native player

Served locally so the installed Native player still has its icons with no
network. The Winamp page and the main app keep loading the same version from
cdnjs; only `player2.html` uses this copy.

- `css/all.min.css`: Font Awesome Free 6.7.2, unchanged from
  `https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.7.2/css/all.min.css`.
  SHA-512 verified against the SRI hash the page used before:
  `sha512-Evv84Mr4kqVGRNSgIGL/F/aIDqQb7xQ2vcrdIwxfjThSH8CSR7PBEakCr51Ck+w+/U6swU2Im1vVX0SVk9ABhg==`
- `webfonts/fa-solid-900.woff2`: the matching solid webfont from the same release.

Only the solid style is used (`fa-solid`), so only its WOFF2 is here. The
stylesheet still names the brands, regular, and v4 fonts and the TTF fallbacks;
a browser fetches a font face only for glyphs on the page, and every browser
that runs the player reads WOFF2, so those files are never asked for. The
service worker's precache list leaves out anything the stylesheet names that is
not on disk.

Licence: icons CC BY 4.0, fonts SIL OFL 1.1, code MIT; see `LICENSE.txt`.

To update, fetch the new `css/all.min.css` and `webfonts/fa-solid-900.woff2`
from the same cdnjs path, check the CSS against cdnjs's published SRI hash, and
bump the version in `static/player.html` and `static/index.html` to match if
they should move too.
