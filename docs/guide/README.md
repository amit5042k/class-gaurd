# How the guide is made

`docs/ClassGuard_App_Guide.pdf` is built from `guide.html`. The camera pictures are drawn
(`scenes.py`, no real people) and shown by the real app (`screens.py`, invented names).

```bash
OUT=/tmp/guide; mkdir -p $OUT/scenes $OUT/screens
python docs/guide/scenes.py $OUT/scenes && node docs/guide/build.js png $OUT/scenes
python docs/guide/fisheye.py $OUT/scenes $OUT/screens
faketime -f '@2026-12-24 10:24:20' env QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=2 \
    python docs/guide/screens.py $OUT/scenes $OUT/screens          # also starts phone.js
# the same line once more with --hindi gives hindi.png (needs a Devanagari font)
python docs/guide/crops.py $OUT/screens
npm install --prefix $OUT @fontsource/inter@5.1.0        # .woff2: Chromium embeds .otf badly
node docs/guide/build.js pdf docs/guide/guide.html $OUT docs/ClassGuard_App_Guide.pdf
```

Needs the app's Python packages, `faketime`, and Node with Playwright.
