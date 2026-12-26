from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
LOGO_PNG = ROOT / "assets" / "nexora-logo.png"
OUT = ROOT / "assets" / "nexora.ico"
SIZE = 512


def _gradient(size, start, end):
    image = Image.new("RGBA", size)
    pixels = image.load()
    width, height = size
    for y in range(height):
        t = y / max(1, height - 1)
        color = tuple(round(start[i] * (1 - t) + end[i] * t) for i in range(4))
        for x in range(width):
            pixels[x, y] = color
    return image


def _polygon_gradient(base, points, start, end):
    mask = Image.new("L", base.size, 0)
    ImageDraw.Draw(mask).polygon(points, fill=255)
    layer = _gradient(base.size, start, end)
    base.alpha_composite(Image.composite(layer, Image.new("RGBA", base.size), mask))


def build_logo():
    base = _gradient((SIZE, SIZE), (14, 17, 24, 255), (4, 6, 10, 255))
    draw = ImageDraw.Draw(base)

    # Same black-and-gold Nexora monogram is used for the in-app logo,
    # the executable resource icon, the installer and desktop shortcuts.
    draw.rounded_rectangle((14, 14, 498, 498), radius=112,
                           fill=(8, 11, 17, 255), outline=(105, 78, 28, 255), width=7)
    draw.rounded_rectangle((29, 29, 483, 483), radius=97,
                           outline=(226, 180, 67, 230), width=4)

    shield = [(256, 58), (408, 128), (408, 320), (256, 450), (104, 320), (104, 128)]
    draw.polygon(shield, fill=(13, 19, 29, 255), outline=(193, 145, 47, 255))
    draw.line([(119, 137), (256, 75), (393, 137)], fill=(255, 222, 139, 170), width=3)
    draw.line([(119, 314), (256, 432), (393, 314)], fill=(54, 166, 191, 110), width=3)

    # A crisp geometric N with a metallic gold highlight.
    n_shape = [
        (142, 356), (142, 170), (194, 143), (321, 294),
        (321, 151), (372, 126), (372, 340), (321, 367),
        (194, 216), (194, 331)
    ]
    _polygon_gradient(base, n_shape, (255, 231, 160, 255), (178, 117, 29, 255))

    draw = ImageDraw.Draw(base)
    draw.line([(155, 181), (155, 338)], fill=(255, 250, 221, 210), width=5)
    draw.line([(203, 160), (311, 287)], fill=(255, 246, 205, 190), width=4)
    draw.line([(333, 165), (333, 345)], fill=(255, 222, 133, 170), width=3)
    draw.ellipse((230, 78, 282, 130), fill=(255, 213, 108, 26))
    glow = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((105, 90, 407, 420), fill=(227, 169, 55, 24))
    base = Image.alpha_composite(base, glow.filter(ImageFilter.GaussianBlur(38)))
    return base


def main():
    LOGO_PNG.parent.mkdir(parents=True, exist_ok=True)
    logo = build_logo()
    logo.save(LOGO_PNG, format="PNG", optimize=True)
    logo.save(OUT, format="ICO",
              sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                     (64, 64), (128, 128), (256, 256)])
    print(f"Generated matching app and Windows icons: {LOGO_PNG} and {OUT}")


if __name__ == "__main__":
    main()
