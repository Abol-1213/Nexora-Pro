from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "assets" / "nexora.ico"
SIZE = 512
base = Image.new("RGBA", (SIZE, SIZE), (7, 8, 12, 255))
draw = ImageDraw.Draw(base)
# Layered black/gold rounded-square mark with a subtle metallic frame.
draw.rounded_rectangle((18, 18, 494, 494), radius=104, fill=(10, 11, 15, 255), outline=(104, 76, 19, 255), width=8)
draw.rounded_rectangle((32, 32, 480, 480), radius=88, outline=(238, 184, 42, 220), width=5)
# Soft gold halo behind the monogram.
glow = Image.new("RGBA", base.size, (0, 0, 0, 0))
gd = ImageDraw.Draw(glow)
gd.ellipse((92, 82, 420, 410), fill=(246, 184, 35, 75))
glow = glow.filter(ImageFilter.GaussianBlur(38))
base = Image.alpha_composite(base, glow)
draw = ImageDraw.Draw(base)
# Crown.
gold = (255, 207, 72, 255)
draw.polygon([(158, 158), (190, 94), (235, 144), (280, 82), (326, 144), (370, 98), (390, 164)], fill=gold)
draw.rounded_rectangle((158, 160, 390, 190), radius=8, fill=(219, 157, 28, 255))
# Bold geometric N.
draw.polygon([(128, 370), (128, 222), (187, 222), (320, 340), (320, 222), (382, 222), (382, 370), (323, 370), (190, 254), (190, 370)], fill=(255, 213, 91, 255))
# Metallic highlight on the left stroke.
draw.line([(145, 236), (145, 350)], fill=(255, 244, 190, 190), width=5)
base.save(OUT, format="ICO", sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])
print(f"Generated {OUT}")
