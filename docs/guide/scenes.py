"""Draws the school scenes shown as camera pictures in the guide (no real people).

    python docs/guide/scenes.py <out dir>      writes *.svg and faces.json

faces.json: where the faces are (fractions of the picture) and their expression,
so that screens.py can hand them to the app as if its AI had found them.
"""
import json
import os
import random
import sys

W, H = 1280, 720
SKIN = ["#8d5a3b", "#a86f4a", "#c58a62", "#7a4b30", "#b97c55", "#d19a72"]
HAIR = ["#1b1512", "#241b17", "#2e221c", "#15110f"]


def mix(color, other, t):
    a = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(other[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def rect(x, y, w, h, fill, rx=0, extra=""):
    return f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx}" fill="{fill}" {extra}/>'


def poly(points, fill, extra=""):
    return f'<polygon points="{" ".join(f"{x:.1f},{y:.1f}" for x, y in points)}" fill="{fill}" {extra}/>'


def path(d, fill="none", stroke="none", width=1, extra=""):
    return (f'<path d="{d}" fill="{fill}" stroke="{stroke}" stroke-width="{width:.1f}" '
            f'stroke-linecap="round" stroke-linejoin="round" {extra}/>')


def ellipse(x, y, rx, ry, fill, extra=""):
    return f'<ellipse cx="{x:.1f}" cy="{y:.1f}" rx="{rx:.1f}" ry="{ry:.1f}" fill="{fill}" {extra}/>'


def text(x, y, s, size, fill="#ffffff", anchor="start", weight=600, extra=""):
    return (f'<text x="{x}" y="{y}" font-family="Inter, sans-serif" font-size="{size}" '
            f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}" {extra}>{s}</text>')


class Scene:
    def __init__(self, name, seed=1):
        self.name, self.out, self.faces, self.rnd = name, [], [], random.Random(seed)

    def add(self, *parts):
        self.out += parts

    # ------------------------------------------------------------- people
    def head(self, x, y, r, mood="neutral", girl=False, skin=None, hair=None, note=True, turban=None):
        """Head with its centre at x, y and half its width r."""
        skin = skin or self.rnd.choice(SKIN)
        hair = hair or self.rnd.choice(HAIR)
        dark = mix(skin, "#000000", .28)
        if girl:                                     # hair behind the head, plaits
            self.add(ellipse(x, y - r * .05, r * 1.16, r * 1.3, hair))
            for s in (-1, 1):
                self.add(path(f"M{x + s * r * .98:.1f} {y + r * .3:.1f} q{s * r * .34:.1f} {r * .7:.1f} {s * r * .06:.1f} {r * 1.45:.1f}",
                              stroke=hair, width=r * .36))
                self.add(ellipse(x + s * r * 1.06, y + r * 1.72, r * .17, r * .13, "#e7e9f2"))
        self.add(rect(x - r * .3, y + r * .8, r * .6, r * .62, mix(skin, "#000000", .14), r * .2))
        for s in (-1, 1):
            self.add(ellipse(x + s * r * .98, y + r * .08, r * .17, r * .24, mix(skin, "#000000", .1)))
        self.add(ellipse(x, y, r, r * 1.2, skin))
        if turban:
            self.add(path(f"M{x - r * 1.08:.1f} {y - r * .32:.1f} Q{x - r * 1.05:.1f} {y - r * 1.75:.1f} {x:.1f} {y - r * 1.78:.1f} "
                          f"Q{x + r * 1.05:.1f} {y - r * 1.75:.1f} {x + r * 1.08:.1f} {y - r * .32:.1f} Q{x:.1f} {y - r * 1.12:.1f} {x - r * 1.08:.1f} {y - r * .32:.1f}Z", turban))
            for k in (.28, .62):
                self.add(path(f"M{x - r * (1.02 - k * .5):.1f} {y - r * (.62 + k):.1f} Q{x:.1f} {y - r * (.98 + k * .9):.1f} {x + r * (.96 - k * .3):.1f} {y - r * (.5 + k * .7):.1f}",
                              stroke=mix(turban, "#000000", .22), width=r * .06))
        elif girl:
            self.add(path(f"M{x - r * 1.03:.1f} {y - r * .1:.1f} Q{x - r * .95:.1f} {y - r * 1.32:.1f} {x:.1f} {y - r * 1.3:.1f} "
                          f"Q{x + r * .95:.1f} {y - r * 1.32:.1f} {x + r * 1.03:.1f} {y - r * .1:.1f} Q{x + r * .72:.1f} {y - r * .8:.1f} {x:.1f} {y - r * .86:.1f} "
                          f"Q{x - r * .72:.1f} {y - r * .8:.1f} {x - r * 1.03:.1f} {y - r * .1:.1f}Z", hair))
        else:
            self.add(path(f"M{x - r * 1.04:.1f} {y - r * .12:.1f} Q{x - r * 1.16:.1f} {y - r * 1.36:.1f} {x:.1f} {y - r * 1.42:.1f} "
                          f"Q{x + r * 1.16:.1f} {y - r * 1.36:.1f} {x + r * 1.04:.1f} {y - r * .12:.1f} Q{x + r * .86:.1f} {y - r * .7:.1f} {x + r * .3:.1f} {y - r * .74:.1f} "
                          f"Q{x - r * .3:.1f} {y - r * .98:.1f} {x - r * .78:.1f} {y - r * .62:.1f} Q{x - r * .98:.1f} {y - r * .45:.1f} {x - r * 1.04:.1f} {y - r * .12:.1f}Z", hair))
        lift = {"happy": -.05, "surprise": -.14}.get(mood, 0)
        for s in (-1, 1):
            ex, ey = x + s * r * .4, y - r * .02
            if mood == "happy":
                self.add(path(f"M{ex - r * .17:.1f} {ey + r * .05:.1f} q{r * .17:.1f} {-r * .2:.1f} {r * .34:.1f} 0", stroke="#17120f", width=r * .09))
            else:
                self.add(ellipse(ex, ey, r * .17, r * (.21 if mood == "surprise" else .15), "#ffffff"), ellipse(ex, ey + r * .01, r * .095, r * .115, "#17120f"))
            tilt = {"sad": s * -.12, "angry": s * .16}.get(mood, 0) * r
            by = ey - r * (.36 - lift)
            self.add(path(f"M{ex - r * .22:.1f} {by - (tilt if s > 0 else -tilt) * -s * .0 + (tilt if s < 0 else -tilt) * (1 if s < 0 else 1) * .5:.1f} "
                          f"L{ex + r * .22:.1f} {by + (-tilt if s < 0 else tilt) * .5:.1f}", stroke=mix(hair, "#000000", .1), width=r * .1))
        self.add(path(f"M{x - r * .04:.1f} {y + r * .12:.1f} q{-r * .12:.1f} {r * .24:.1f} {r * .08:.1f} {r * .26:.1f}", stroke=dark, width=r * .06))
        my = y + r * .66
        if mood == "happy":
            self.add(path(f"M{x - r * .4:.1f} {my - r * .08:.1f} Q{x:.1f} {my + r * .46:.1f} {x + r * .4:.1f} {my - r * .08:.1f} Q{x:.1f} {my + r * .06:.1f} {x - r * .4:.1f} {my - r * .08:.1f}Z", "#ffffff", "#5b1f1f", r * .05))
        elif mood == "surprise":
            self.add(ellipse(x, my + r * .02, r * .15, r * .2, "#5b1f1f"))
        elif mood in ("sad", "angry", "fear"):
            self.add(path(f"M{x - r * .28:.1f} {my + r * .14:.1f} Q{x:.1f} {my - r * .16:.1f} {x + r * .28:.1f} {my + r * .14:.1f}", stroke="#5b1f1f", width=r * .09))
        else:
            self.add(path(f"M{x - r * .24:.1f} {my:.1f} Q{x:.1f} {my + r * .06:.1f} {x + r * .24:.1f} {my:.1f}", stroke="#5b1f1f", width=r * .08))
        if note:
            self.faces.append({"box": [(x - r * 1.15) / W, (y - r * 1.12) / H, (x + r * 1.15) / W, (y + r * 1.18) / H],
                               "emotion": mood})

    def seated(self, x, y, r, mood="neutral", girl=False, desk="#b98352", shirt="#e9eef8", sweater="#7c2437", turban=None):
        """A pupil behind a desk; x, y: centre of the head."""
        top = y + r * 1.28
        self.add(path(f"M{x - r * 1.95:.1f} {top + r * 2.3:.1f} Q{x - r * 1.95:.1f} {top + r * .28:.1f} {x - r * .75:.1f} {top + r * .06:.1f} "
                      f"L{x + r * .75:.1f} {top + r * .06:.1f} Q{x + r * 1.95:.1f} {top + r * .28:.1f} {x + r * 1.95:.1f} {top + r * 2.3:.1f}Z", sweater))
        self.add(poly([(x - r * .62, top + r * .04), (x + r * .62, top + r * .04), (x, top + r * 1.0)], shirt),
                 poly([(x - r * .12, top + r * .3), (x + r * .12, top + r * .3), (x + r * .2, top + r * 1.1), (x, top + r * 1.36), (x - r * .2, top + r * 1.1)], "#1f3a6e"))
        self.head(x, y, r, mood, girl, turban=turban)
        dy = top + r * 1.75
        self.add(rect(x - r * 2.55, dy + r * .36, r * 5.1, r * 1.7, mix(desk, "#000000", .3), 3),
                 poly([(x - r * 2.35, dy), (x + r * 2.35, dy), (x + r * 2.65, dy + r * .42), (x - r * 2.65, dy + r * .42)], desk))
        self.add(poly([(x - r * .95, dy + r * .06), (x - r * .02, dy + r * .1), (x - r * .02, dy + r * .34), (x - r * 1.1, dy + r * .3)], "#fbfbf7"),
                 poly([(x + r * .95, dy + r * .06), (x + r * .02, dy + r * .1), (x + r * .02, dy + r * .34), (x + r * 1.1, dy + r * .3)], "#eef0ea"))

    def standing(self, x, foot, h, mood="neutral", girl=False, top="#e9eef8", legs="#2b3a5c", bag=None, cap=None, note=True, skin=None, turban=None, tie=True):
        """A person on their feet; h: height."""
        r = h * .072
        hy = foot - h + r * 1.4
        skin = skin or self.rnd.choice(SKIN)
        self.add(ellipse(x, foot, h * .16, h * .025, "#000000", 'opacity=".18"'))
        for s in (-1, 1):
            self.add(rect(x + s * h * .045 - h * .035, foot - h * .46, h * .07, h * .44, legs, h * .02),
                     rect(x + s * h * .05 - h * .045, foot - h * .035, h * .09, h * .035, "#1a1a1f", h * .015))
        if girl:
            self.add(poly([(x - h * .085, foot - h * .5), (x + h * .085, foot - h * .5), (x + h * .13, foot - h * .25), (x - h * .13, foot - h * .25)], legs))
        if bag:
            self.add(rect(x - h * .15, foot - h * .8, h * .3, h * .3, bag, h * .05))
        for s in (-1, 1):
            self.add(path(f"M{x + s * h * .1:.1f} {foot - h * .76:.1f} q{s * h * .055:.1f} {h * .14:.1f} {s * h * .03:.1f} {h * .29:.1f}", stroke=mix(top, "#000000", .08), width=h * .055),
                     ellipse(x + s * h * .13, foot - h * .455, h * .026, h * .03, skin))
        self.add(rect(x - h * .11, foot - h * .815, h * .22, h * .37, top, h * .05))
        if tie:
            self.add(poly([(x - h * .012, foot - h * .8), (x + h * .012, foot - h * .8), (x + h * .02, foot - h * .64), (x, foot - h * .61), (x - h * .02, foot - h * .64)], "#1f3a6e"))
        if bag:
            for s in (-1, 1):
                self.add(path(f"M{x + s * h * .06:.1f} {foot - h * .81:.1f} l{s * h * .012:.1f} {h * .2:.1f}", stroke=mix(bag, "#000000", .25), width=h * .02))
        self.head(x, hy, r, mood, girl, skin, note=note, turban=turban)
        if cap:
            self.add(path(f"M{x - r * 1.1:.1f} {hy - r * .5:.1f} Q{x - r * 1.0:.1f} {hy - r * 1.6:.1f} {x:.1f} {hy - r * 1.55:.1f} Q{x + r * 1.0:.1f} {hy - r * 1.6:.1f} {x + r * 1.1:.1f} {hy - r * .5:.1f}Z", cap),
                     rect(x - r * 1.35, hy - r * .62, r * 2.7, r * .22, mix(cap, "#000000", .35), r * .1))

    # ------------------------------------------------------------- picture
    def svg(self, label, clock) -> str:
        osd = "".join([
            text(24, 44, clock, 27, "#ffffff", extra='stroke="#000000" stroke-width="5" paint-order="stroke" letter-spacing="1"'),
            text(W - 24, H - 24, label, 27, "#ffffff", "end", extra='stroke="#000000" stroke-width="5" paint-order="stroke"')])
        shade = ('<defs><radialGradient id="v" cx="50%" cy="46%" r="75%"><stop offset="62%" stop-color="#000" stop-opacity="0"/>'
                 '<stop offset="100%" stop-color="#000" stop-opacity=".34"/></radialGradient></defs>')
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">{shade}'
                + "".join(self.out) + f'<rect width="{W}" height="{H}" fill="url(#v)"/>{osd}</svg>')


def window(s, x, y, w, h, sky="#bfe0f5"):
    s.add(rect(x - 8, y - 8, w + 16, h + 16, "#f4f1ea", 4), rect(x, y, w, h, sky), rect(x, y + h * .6, w, h * .4, "#a9cf9a"),
          rect(x + w / 2 - 4, y, 8, h, "#f4f1ea"), rect(x, y + h * .5 - 4, w, 8, "#f4f1ea"))


def tree(s, x, y, k, color="#3f8f4e"):
    s.add(rect(x - 9 * k, y - 60 * k, 18 * k, 62 * k, "#7a5334"), ellipse(x, y - 100 * k, 58 * k, 56 * k, color),
          ellipse(x - 34 * k, y - 76 * k, 38 * k, 36 * k, mix(color, "#000000", .1)), ellipse(x + 34 * k, y - 80 * k, 38 * k, 36 * k, mix(color, "#ffffff", .1)))


def classroom(name, seed, wall, moods, sweater, sign):
    s = Scene(name, seed)
    s.add(rect(0, 0, W, 470, wall), rect(0, 0, W, 34, mix(wall, "#ffffff", .5)), rect(0, 440, W, 280, "#c9b79c"), rect(0, 432, W, 12, mix(wall, "#000000", .25)))
    for i in range(9):
        s.add(path(f"M{i * 170 - 60} 720 L{i * 126 + 134} 444", stroke="#b8a488", width=2))
    window(s, 46, 86, 168, 150)
    window(s, 1066, 86, 168, 150)
    s.add(rect(300, 74, 350, 164, "#8a5a34", 6), rect(311, 85, 328, 142, "#d9b380"))
    for i, c in enumerate(["#f4f0e4", "#f7d774", "#9fd0e8", "#f2a9a0", "#bfe3b4", "#f4f0e4", "#d5c2ee", "#f7d774"]):
        s.add(rect(326 + (i % 4) * 78, 98 + (i // 4) * 62, 62, 48, c, 2, f'transform="rotate({(-3, 2, -1, 3)[i % 4]} {357 + (i % 4) * 78} {122 + (i // 4) * 62})"'))
    s.add(ellipse(730, 118, 38, 38, "#ffffff", 'stroke="#33333f" stroke-width="6"'), path("M730 118 L730 94 M730 118 L748 128", stroke="#33333f", width=5))
    s.add(rect(812, 72, 170, 368, "#7d5a3c", 3), rect(822, 82, 150, 358, "#94704e"), ellipse(954, 268, 6, 6, "#e8d9a0"),
          rect(842, 108, 110, 40, "#1f3a6e", 4), text(897, 136, sign, 22, "#ffffff", "middle"))
    rows = [(302, 27, [178, 408, 638, 868, 1098]), (398, 36, [118, 378, 638, 898, 1162]), (524, 49, [250, 640, 1030])]
    k = 0
    for y, r, xs in rows:
        for x in xs:
            girl = (k * 7 + seed) % 5 in (0, 2)
            s.seated(x + s.rnd.uniform(-8, 8), y + s.rnd.uniform(-5, 5), r, moods[k % len(moods)], girl, sweater=sweater,
                     turban=None if girl or (k + seed) % 6 != 1 else s.rnd.choice(["#23407a", "#7c2437", "#1b1b22"]))
            k += 1
    return s


def car(s, x, y, k, color, plate):
    """A car from the front; x, y: middle of its wheels' line."""
    d = mix(color, "#000000", .3)
    s.add(ellipse(x, y + 4 * k, 150 * k, 16 * k, "#000000", 'opacity=".25"'))
    for side in (-1, 1):
        s.add(rect(x + side * 108 * k - 22 * k, y - 46 * k, 44 * k, 50 * k, "#1c1f26", 8 * k))
    s.add(poly([(x - 92 * k, y - 118 * k), (x - 66 * k, y - 188 * k), (x + 66 * k, y - 188 * k), (x + 92 * k, y - 118 * k)], color),
          poly([(x - 80 * k, y - 120 * k), (x - 59 * k, y - 178 * k), (x + 59 * k, y - 178 * k), (x + 80 * k, y - 120 * k)], "#2c4356"),
          poly([(x - 60 * k, y - 126 * k), (x - 44 * k, y - 172 * k), (x - 14 * k, y - 172 * k), (x - 34 * k, y - 126 * k)], "#48657c"))
    s.add(rect(x - 128 * k, y - 122 * k, 256 * k, 98 * k, color, 22 * k), rect(x - 74 * k, y - 92 * k, 148 * k, 26 * k, d, 6 * k), rect(x - 132 * k, y - 46 * k, 264 * k, 26 * k, d, 10 * k))
    for side in (-1, 1):
        s.add(ellipse(x + side * 102 * k, y - 84 * k, 20 * k, 13 * k, "#fdf6d8"))
    s.add(rect(x - 62 * k, y - 60 * k, 124 * k, 30 * k, "#fbfbf6", 3 * k, 'stroke="#1c1f26" stroke-width="2"'),
          text(x, y - 39 * k, plate, 17.5 * k, "#15171c", "middle", 800))


def gate(cars=False):
    s = Scene("gate_car" if cars else "gate", 4)
    s.add(rect(0, 0, W, 430, "#bfe0f5"), ellipse(300, 96, 90, 26, "#ffffff", 'opacity=".9"'), ellipse(370, 82, 70, 28, "#ffffff", 'opacity=".9"'), ellipse(980, 120, 100, 26, "#ffffff", 'opacity=".85"'))
    s.add(rect(330, 150, 620, 260, "#e8c79a"), rect(330, 136, 620, 22, "#a34a3a"), rect(560, 96, 160, 60, "#e8c79a"), poly([(545, 98), (640, 52), (735, 98)], "#a34a3a"), text(640, 134, "SCHOOL", 30, "#7a2e22", "middle", 800))
    for i in range(7):
        for j in range(2):
            if not (i == 3 and j == 1):
                s.add(rect(366 + i * 82, 182 + j * 104, 50, 62, "#8fb8cf", 3), rect(389 + i * 82, 182 + j * 104, 4, 62, "#e8dcc6"))
    s.add(rect(608, 306, 64, 104, "#7d5a3c", 3))
    tree(s, 205, 420, 1.35)
    tree(s, 1085, 420, 1.45, "#4a9a55")
    s.add(rect(0, 402, W, 318, "#9aa0a6"), poly([(470, 402), (810, 402), (1180, 720), (100, 720)], "#c9cdd1"), rect(0, 396, W, 10, "#7fae6b"))
    s.add(rect(0, 330, 300, 150, "#d8b48a"), rect(0, 320, 300, 14, "#b98a5c"), rect(980, 330, 300, 150, "#d8b48a"), rect(980, 320, 300, 14, "#b98a5c"))
    for x in (292, 936):
        s.add(rect(x, 210, 54, 290, "#b5543f", 3), rect(x - 8, 194, 70, 20, "#8a3a2a", 3), ellipse(x + 27, 180, 15, 15, "#f6e3a1"))
    for side, x0 in ((1, 346), (-1, 936)):
        for i in range(6):
            x = x0 + side * i * 15
            s.add(rect(x - 3, 268 + i * 6, 6, 226 - i * 4, "#39424e"))
        s.add(path(f"M{x0} 300 L{x0 + side * 78} 326 M{x0} 440 L{x0 + side * 78} 452", stroke="#39424e", width=6))
    s.standing(868, 640, 330, "neutral", False, "#56708f", "#2c3b50", cap="#2c3b50", skin=SKIN[1], tie=False)
    if cars:
        car(s, 540, 640, 1.35, "#3c78b4", "PB10AB1234")
        return s
    s.standing(430, 668, 300, "happy", True, bag="#d24b6a")
    s.standing(560, 650, 286, "neutral", False, bag="#2f6fd6", turban="#23407a")
    s.standing(676, 560, 214, "happy", False, bag="#2a9d6f")
    return s


def corridor(fall=False):
    s = Scene("corridor_fall" if fall else "corridor", 6)
    s.add(rect(0, 0, W, H, "#e9dfcb"), poly([(0, 0), (W, 0), (780, 220), (500, 220)], "#f6f2e8"), poly([(0, H), (W, H), (780, 470), (500, 470)], "#c7bda9"),
          poly([(0, 0), (500, 220), (500, 470), (0, H)], "#d9cbb0"), poly([(W, 0), (780, 220), (780, 470), (W, H)], "#e2d5bc"), rect(500, 220, 280, 250, "#f1e9d8"))
    for t in (.12, .3, .5, .72):
        y = 470 + (H - 470) * t
        s.add(path(f"M{500 - 500 * t} {y} L{780 + 500 * t} {y}", stroke="#b1a68f", width=2))
    for x in (200, 420, 640, 860, 1080):
        s.add(path(f"M{x} 720 L{500 + x * 280 / 1280} 470", stroke="#b1a68f", width=2))
    for t in (.15, .45, .8):
        w = 60 + 170 * t
        s.add(poly([(640 - w, 220 - 200 * t), (640 + w, 220 - 200 * t), (640 + w * 1.2, 200 - 210 * t), (640 - w * 1.2, 200 - 210 * t)], "#ffffff", 'opacity=".9"'))
    for (x1, x2, top1, top2, b1, b2, label) in ((60, 230, 178, 220, 700, 612, "5 A"), (330, 430, 246, 270, 556, 506, "5 B")):
        s.add(poly([(x1, top1), (x2, top2), (x2, b2), (x1, b1)], "#80603f"), poly([(x1 + 12, top1 + 18), (x2 - 10, top2 + 12), (x2 - 10, b2 - 2), (x1 + 12, b1 - 4)], "#9b7850"))
        s.add(rect((x1 + x2) / 2 - 26, top2 + 26, 52, 26, "#1f3a6e", 3), text((x1 + x2) / 2, top2 + 46, label, 19, "#ffffff", "middle"))
    s.add(poly([(1046, 208), (1222, 158), (1222, 706), (1046, 618)], "#5d6672"), poly([(1060, 222), (1208, 182), (1208, 690), (1060, 612)], "#778291"),
          poly([(1100, 300), (1134, 240), (1168, 300)], "#f7c948", 'stroke="#22262c" stroke-width="5"'), path("M1137 256 l-10 20 h13 l-9 18", stroke="#22262c", width=5),
          rect(1082, 322, 104, 48, "#c0392b", 4), text(1134, 344, "ELECTRICAL", 15, "#ffffff", "middle", 700), text(1134, 362, "NO ENTRY", 15, "#ffffff", "middle", 800))
    s.add(rect(560, 270, 90, 66, "#b98a5c", 3), rect(567, 277, 76, 52, "#7fb58a"), rect(690, 290, 60, 180, "#8fb8cf", 3))
    if fall:
        n = len(s.out)
        s.standing(640, 640, 330, "neutral", False, note=False)
        del s.out[n]                                     # the shadow under the feet
        s.out[n:] = ['<g transform="translate(330 1290) rotate(-90)">', *s.out[n:], "</g>"]
        return s
    s.standing(520, 640, 330, "neutral", True, bag="#8a4bd0")
    s.standing(960, 662, 336, "neutral", False, "#e9eef8", "#2b3a5c", bag="#2a9d6f")
    return s


def playground():
    s = Scene("playground", 9)
    s.add(rect(0, 0, W, 300, "#aed9f4"), ellipse(1080, 90, 46, 46, "#ffe9a8"), ellipse(420, 90, 110, 26, "#ffffff", 'opacity=".9"'), rect(0, 292, W, 428, "#7fb765"))
    for i in range(6):
        s.add(poly([(i * 256 - 200, 720), (i * 256 - 72, 720), (i * 140 + 292, 300), (i * 140 + 222, 300)], "#76ae5d"))
    s.add(rect(0, 232, W, 66, "#d8b48a"), rect(0, 224, W, 10, "#b98a5c"))
    for x, k in ((90, 1.3), (330, 1.0), (800, 1.05), (1190, 1.35)):
        tree(s, x, 300, k, s.rnd.choice(["#3f8f4e", "#4a9a55"]))
    s.add(ellipse(640, 540, 520, 130, "none", 'stroke="#f2f7ee" stroke-width="7"'), path("M640 410 V670", stroke="#f2f7ee", width=6))
    s.add(path("M930 452 V330 H1110 V452", stroke="#ffffff", width=9))
    for i in range(1, 7):
        s.add(path(f"M{930 + i * 26} 334 V450 M932 {330 + i * 18} H1108", stroke="#ffffff", width=1.4, extra='opacity=".7"'))
    for x, y, h, m, g, c in ((300, 610, 250, "happy", False, "#e4573d"), (520, 660, 266, "happy", True, "#e4573d"), (770, 600, 238, "neutral", False, "#2f6fd6"), (930, 650, 260, "happy", False, "#2f6fd6"), (1130, 590, 226, "neutral", True, "#2f6fd6")):
        s.standing(x, y, h, m, g, c, "#f4f4f4", tie=False)
    s.add(ellipse(640, 664, 22, 22, "#ffffff", 'stroke="#22262c" stroke-width="4"'), poly([(640, 652), (651, 660), (647, 673), (633, 673), (629, 660)], "#22262c"))
    return s


def buses():
    s = Scene("buses", 12)
    s.add(rect(0, 0, W, 300, "#c4e1f2"), rect(0, 280, W, 440, "#8b9198"), rect(0, 214, W, 76, "#d8b48a"), rect(0, 206, W, 10, "#b98a5c"))
    tree(s, 150, 290, 1.1)
    tree(s, 1130, 290, 1.25, "#4a9a55")
    for i in range(5):
        s.add(poly([(i * 300 - 20, 720), (i * 300 + 0, 720), (i * 226 + 182, 330), (i * 226 + 172, 330)], "#f2f2ee"))
    for x, k in ((70, 1.0), (470, 1.0), (870, 1.0)):
        y = 246
        s.add(ellipse(x + 170, y + 306, 190, 18, "#000000", 'opacity=".22"'), rect(x, y, 340, 270, "#f4b92c", 22), rect(x + 14, y + 52, 312, 104, "#36506b", 10),
              poly([(x + 20, y + 58), (x + 130, y + 58), (x + 70, y + 150), (x + 20, y + 150)], "#6b8aa8"), rect(x, y + 172, 340, 12, "#2a2a2e"),
              rect(x + 60, y + 14, 220, 32, "#2a2a2e", 6), text(x + 170, y + 38, "SCHOOL BUS", 24, "#f4b92c", "middle", 800),
              rect(x + 22, y + 200, 52, 32, "#fff6d6", 8), rect(x + 266, y + 200, 52, 32, "#fff6d6", 8), rect(x + 104, y + 196, 132, 44, "#2a2a2e", 6),
              rect(x + 16, y + 262, 60, 44, "#1c1c20", 10), rect(x + 264, y + 262, 60, 44, "#1c1c20", 10), rect(x + 130, y + 246, 80, 22, "#ffffff", 3), text(x + 170, y + 264, f"BUS {int(x / 400) + 1}", 17, "#2a2a2e", "middle", 700))
    s.standing(640, 690, 270, "neutral", False, "#c9b88a", "#4a4636", skin=SKIN[3], tie=False)
    return s


def library():
    s = Scene("library", 15)
    s.add(rect(0, 0, W, 470, "#efe3cd"), rect(0, 446, W, 274, "#b58d63"))
    for i in range(9):
        s.add(path(f"M{i * 160} 720 L{i * 120 + 160} 450", stroke="#a57e55", width=2))
    colors = ["#c0392b", "#2f6fd6", "#27ae60", "#f39c12", "#8e44ad", "#16a085", "#d35400", "#34495e", "#e8e2d0"]
    for sx in (40, 350, 660, 970):
        s.add(rect(sx, 60, 270, 390, "#7d5a3c", 4))
        for row in range(5):
            y = 72 + row * 75
            s.add(rect(sx + 10, y, 250, 66, "#5f432b"))
            x = sx + 14
            while x < sx + 244:
                w, h = s.rnd.randint(9, 19), s.rnd.randint(42, 60)
                s.add(rect(x, y + 66 - h, w, h, s.rnd.choice(colors), 1))
                x += w + 1
    s.add(rect(520, 18, 240, 36, "#1f3a6e", 5), text(640, 44, "LIBRARY", 25, "#ffffff", "middle", 800, 'letter-spacing="4"'))
    for x, y, r, m, g in ((300, 392, 40, "neutral", True), (640, 402, 41, "neutral", False), (970, 394, 40, "happy", True)):
        s.seated(x, y, r, m, g, desk="#8f6238", sweater="#235a52")
    s.standing(1180, 700, 330, "neutral", True, "#c98b3a", "#5b3a6b", tie=False)
    return s


def lab():
    s = Scene("lab", 18)
    s.add(rect(0, 0, W, 460, "#d9e4ea"), rect(0, 440, W, 280, "#9fb0b8"), rect(0, 434, W, 10, "#8ea2ac"), rect(430, 60, 420, 200, "#ffffff", 6, 'stroke="#8ea2ac" stroke-width="8"'),
          text(640, 150, "Computer Lab", 40, "#1f3a6e", "middle", 700), text(640, 200, "Please log out when you leave", 22, "#5b6b75", "middle", 500))
    window(s, 80, 80, 210, 150)
    window(s, 990, 80, 210, 150)
    for y, r, xs in ((330, 32, (190, 490, 790, 1090)), (486, 45, (300, 680, 1060))):
        for i, x in enumerate(xs):
            s.seated(x, y, r, ("neutral", "happy", "neutral", "surprise")[(i + r) % 4], (i + r) % 3 == 0, desk="#c9d3d8", sweater="#2b4a7a")
            mx, my = x + r * 1.75, y + r * 1.55
            s.add(rect(mx - r * .85, my, r * 1.7, r * 1.25, "#22262c", 4), rect(mx - r * .1, my + r * 1.25, r * .2, r * .3, "#22262c"), rect(mx - r * .4, my + r * 1.5, r * .8, r * .1, "#22262c"))
    return s


def portrait(name, seed, mood, girl, bg, turban=None):
    s = Scene(name, seed)
    s.add(rect(0, 0, W, H, bg))
    s.seated(640, 300, 150, mood, girl, desk=bg, sweater="#7c2437", turban=turban)
    return s


def main(out):
    os.makedirs(out, exist_ok=True)
    day = "24-12-2026 Thu "
    calm = ["happy", "neutral", "happy", "neutral", "happy", "happy", "neutral", "sad", "happy", "neutral", "happy", "happy", "neutral"]
    upset = ["sad", "neutral", "angry", "sad", "neutral", "sad", "neutral", "angry", "happy", "sad", "sad", "neutral", "angry"]
    scenes = [
        (classroom("class5a", 2, "#efe6d2", calm, "#7c2437", "5 A"), "Class 5A", day + "10:24:16"),
        (classroom("class5b", 5, "#dfe9e4", upset, "#235a52", "5 B"), "Class 5B", day + "10:24:16"),
        (gate(), "Main gate", day + "08:46:03"), (corridor(), "Corridor 1", day + "10:24:16"),
        (playground(), "Playground", day + "10:24:16"), (buses(), "Bus parking", day + "10:24:16"),
        (gate(True), "Main gate", day + "08:02:47"), (corridor(True), "Corridor 1", day + "10:21:35"),
        (library(), "Library", day + "10:24:16"), (lab(), "Computer lab", day + "10:24:16")]
    faces = {}
    for s, label, clock in scenes:
        with open(os.path.join(out, s.name + ".svg"), "w", encoding="utf-8") as f:
            f.write(s.svg(label, clock))
        faces[s.name] = s.faces
    for name, seed, mood, girl, bg, turban in (("riya", 21, "happy", True, "#8fb4d6", None), ("arjun", 22, "neutral", False, "#9cc3a5", None),
                                              ("gurleen", 23, "happy", True, "#d6b98f", None), ("harpreet", 24, "neutral", False, "#c3a5c9", "#23407a")):
        s = portrait(name, seed, mood, girl, bg, turban)
        with open(os.path.join(out, name + ".svg"), "w", encoding="utf-8") as f:
            f.write(s.svg("", ""))
        faces[name] = s.faces
    with open(os.path.join(out, "faces.json"), "w", encoding="utf-8") as f:
        json.dump(faces, f)
    print("drew", len(faces), "pictures in", out)


if __name__ == "__main__":
    main(sys.argv[1])
