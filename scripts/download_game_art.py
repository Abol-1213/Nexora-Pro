#!/usr/bin/env python3
"""Download and package authentic, offline game key art for the Windows release."""
from __future__ import annotations

import io
import logging
import math
import urllib.request
import zipfile
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
ASSET_DIR = ROOT / "assets"

GAME_ART_URLS = {
    # Steam library hero artwork for the current Counter-Strike 2 app.
    "cs2": "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/730/library_hero.jpg",
    # Current Call of Duty app art from Steam's library asset CDN.
    "cod": "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/1938090/41805185a8493af69518e83d0dbb819e1de328d5/library_hero.jpg",
}
VALORANT_OFFICIAL_MEDIA_ZIP = (
    "https://cmsassets.rgpub.io/sanity/files/dsfx7636/news_live/"
    "a25cf83d8830ef2fc44283ec2d071de06171d9ad.zip"
)
VALORANT_FALLBACK_IMAGE = (
    "https://cdn.bynogame.com/contentEditor/undefined-1651217723522.jpeg"
)
MAX_DOWNLOAD_BYTES = 180 * 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
VALORANT_BANNER_SIZE = (2400, 540)
VALORANT_BANNER_RATIO = VALORANT_BANNER_SIZE[0] / VALORANT_BANNER_SIZE[1]


def fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 Chrome/131 Safari/537.36",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status} while downloading {url}")
        data = response.read(MAX_DOWNLOAD_BYTES + 1)
    if not data or len(data) > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"Downloaded file is empty or too large: {url}")
    return data


def image_dimensions(data: bytes):
    with Image.open(io.BytesIO(data)) as image:
        image.verify()
    with Image.open(io.BytesIO(data)) as image:
        return image.size


def select_best_valorant_image(zip_data: bytes) -> tuple[bytes, str]:
    """Prefer Riot artwork composed for a wide game banner instead of the largest 16:9 wallpaper."""
    candidates = []
    with zipfile.ZipFile(io.BytesIO(zip_data)) as archive:
        for info in archive.infolist():
            suffix = Path(info.filename).suffix.lower()
            name = Path(info.filename).name.lower()
            if suffix not in IMAGE_EXTENSIONS or info.file_size > 45 * 1024 * 1024:
                continue
            if any(word in name for word in ("logo", "icon", "overlay", "portrait", "thumbnail")):
                continue
            try:
                raw = archive.read(info)
                width, height = image_dimensions(raw)
            except Exception:
                continue
            ratio = width / max(1, height)
            if width < 1000 or height < 350 or not 1.35 <= ratio <= 6.5:
                continue
            keyword_bonus = 1.5 if any(
                word in name for word in ("wallpaper", "desktop", "landscape", "keyart", "banner", "header")
            ) else 1.0
            aspect_fit = math.exp(-4.0 * abs(math.log(ratio / VALORANT_BANNER_RATIO)))
            score = width * height * keyword_bonus * aspect_fit
            candidates.append((score, raw, info.filename, width, height))
    if not candidates:
        raise RuntimeError("Riot's official media archive contained no suitable landscape wallpaper")
    candidates.sort(key=lambda item: item[0], reverse=True)
    best = candidates[0]
    print(f"Selected official VALORANT banner art: {best[2]} ({best[3]}x{best[4]}, ratio {best[3] / best[4]:.2f})")
    return best[1], best[2]


def save_valorant_banner(data: bytes, destination: Path):
    """Pre-crop official art to the unchanged 2400x540 hero aspect ratio."""
    with Image.open(io.BytesIO(data)) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
        if image.width < 256 or image.height < 256:
            raise RuntimeError(f"VALORANT artwork is too small: {image.width}x{image.height}")
        banner = ImageOps.fit(
            image,
            VALORANT_BANNER_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.23),
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        banner.save(destination, format="JPEG", quality=94, optimize=True, progressive=True)
        print(f"Packaged VALORANT hero banner: {banner.width}x{banner.height}")


def meets_minimum_dimensions(width: int, height: int, minimum_width: int, minimum_height: int) -> bool:
    return width >= minimum_width and height >= minimum_height


def save_jpeg(
    data: bytes,
    destination: Path,
    minimum_width: int = 256,
    minimum_height: int = 256,
):
    with Image.open(io.BytesIO(data)) as opened:
        image = ImageOps.exif_transpose(opened)
        if not meets_minimum_dimensions(image.width, image.height, minimum_width, minimum_height):
            raise RuntimeError(
                f"Artwork is too small ({image.width}x{image.height}): {destination.name}"
            )
        if image.mode in ("RGBA", "LA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (8, 10, 15, 255))
            background.alpha_composite(rgba)
            image = background.convert("RGB")
        else:
            image = image.convert("RGB")
        image.thumbnail((2400, 1600), Image.Resampling.LANCZOS)
        destination.parent.mkdir(parents=True, exist_ok=True)
        image.save(destination, format="JPEG", quality=94, optimize=True, progressive=True)
        print(f"Packaged {destination.name}: {image.width}x{image.height}")


def main():
    ASSET_DIR.mkdir(parents=True, exist_ok=True)

    for game, url in GAME_ART_URLS.items():
        data = fetch_bytes(url)
        # Steam Library Heroes are intentionally panoramic (about 1000x200).
        save_jpeg(data, ASSET_DIR / f"{game}.jpg", minimum_width=800, minimum_height=150)

    try:
        riot_zip = fetch_bytes(VALORANT_OFFICIAL_MEDIA_ZIP)
        valorant_data, _ = select_best_valorant_image(riot_zip)
    except Exception as exc:
        logging.warning("Official VALORANT media download failed; using verified agent artwork fallback: %s", exc)
        valorant_data = fetch_bytes(VALORANT_FALLBACK_IMAGE)
    save_valorant_banner(valorant_data, ASSET_DIR / "valorant.jpg")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    main()
