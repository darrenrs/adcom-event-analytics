"""Event and player icons with their names, made from the asset server's files.

The game's files are large, so all icons are put into two small pictures.
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable
from typing import Any

from PIL import Image

from adcom_analytics.event_files import avatar_number
from adcom_archive.asset_server import AssetServer, AssetServerError


# Icons are shown at 22 pixels, and need twice that on sharp screens
ICON_SIZE = 44
PLAYER_ICON_COLUMNS = 12
FAVICON_SIZE = 96

# The game has no text for these. Most were named by looking at the picture
_NAMES = {
    "AV0069": "Grey Cat",
    "AV0071": "Karl Mash",
    "AV0080": "Blue Frosty",
    "AV0081": "Winter (female)",
    "AV0082": "Winter (male)",
    "AV0085": "Pride",
    "AV0091": "Scientist",
    "AV0092": "Evil Science Cat",
    "AV0104": "Cap Spy",
    "AV0107": "Jack Frost",
    "AV0108": "New Year's (male)",
    "AV0109": "New Year's (female)",
    "AV0113": "Mini C&C General",
    "AV0115": "Winter Games (male)",
    "AV0116": "Winter Games (female)",
    "AV0119": "Avatar Mash",
    "AV0120": "K-pop Group",
    "AV0126": "D. Crude",
    "AV0128": "Purrspector Percy",
    "AV0129": "World Cup (female)",
    "AV0130": "World Cup (male)",
    "AV0142": "I Am Potato (10 years)",
    "AV0143": "Capybara (10 years)",
    "AV0144": "Karl (10 years)",
    "AV0145": "Baby Stumpy",
    "AV0147": "Frank 'n' Jolene",
}
# These have a name in the game's text, under a key that their files do not mention
_TEXT_KEYS = {
    "firehorse-n": "lunaravatar.name",
    "rosa-f": "iwd.avatar.name",
    "coachk-m": "minisports.avatar.name",
    "leadersfirstspud-n": "mayavatar1.name",
    "generalspudnik-n": "mayavatar3.name",
    "plumbermania-m": "plumbermania.avatar.name",
    "iampotato-n": "iampotato.avatar.name",
    "10yr-n-iampotato": "iampotato.avatar.name",
    "evergreen-n-missing-avatar": "aprilfools.avatar.name",
}
_FILE_NAME_FILLER = set(
    "evergreen lte animal exclusive community sale f m n".split()
)


def build_icons(assets: AssetServer) -> tuple[dict[str, Any], bytes, bytes]:
    """Returns the names, the picture of event icons, and that of player icons."""

    text = dict(
        line.split("=", 1)
        for line in assets.file("localization.txt").decode("utf-8").splitlines()
        if "=" in line
    )
    folders = assets.event_themes()
    themes = sorted(folders)
    theme_names = {theme: text.get(f"lte.{theme}.name", theme) for theme in themes}
    avatars = sorted(
        (a for a in assets.json("common.json")["Avatars"] if avatar_number(a["ID"])),
        key=lambda avatar: avatar["ID"],
    )
    researchers = {
        key.split(".")[1].upper(): name
        for key, name in text.items()
        if re.fullmatch(r"researcher\.\w+\.name", key)
    }
    names = {
        "events": [[theme, theme_names[theme]] for theme in themes],
        "players": [
            [avatar_number(a["ID"]), _player_icon_name(a, text, researchers, theme_names)]
            for a in avatars
        ],
        "playerColumns": PLAYER_ICON_COLUMNS,
    }
    return (
        names,
        _sheet(
            [f"{folders[theme]}/icon.png" for theme in themes],
            len(themes),
            82,
            assets.file,
        ),
        _sheet(
            [f"avatars/{avatar['VisualKey']}.png" for avatar in avatars],
            PLAYER_ICON_COLUMNS,
            78,
            assets.file,
        ),
    )


def build_favicon(assets: AssetServer) -> bytes | None:
    """The game's golden podium, in the middle of a square."""

    size = FAVICON_SIZE
    try:
        picture = assets.file("common/leaderboard/leaderboard-segment.png")
        podium = Image.open(io.BytesIO(picture)).convert("RGBA")
    except (AssetServerError, OSError):
        return None
    podium.thumbnail((size, size), Image.Resampling.LANCZOS)
    square = Image.new("RGBA", (size, size))
    square.paste(podium, ((size - podium.width) // 2, (size - podium.height) // 2))
    output = io.BytesIO()
    square.save(output, "PNG", optimize=True)
    return output.getvalue()


def _player_icon_name(
    avatar: dict[str, Any],
    text: dict[str, str],
    researchers: dict[str, str],
    theme_names: dict[str, str],
) -> str:
    if avatar["ID"] in _NAMES:
        return _NAMES[avatar["ID"]]
    file_name = avatar["VisualKey"].replace("avatar-static-", "")
    if _TEXT_KEYS.get(file_name) in text:
        return text[_TEXT_KEYS[file_name]]
    researcher = re.search(r"[A-Za-z]{2,3}\d{3,4}$", file_name)
    if researcher and researcher[0].upper() in researchers:
        return researchers[researcher[0].upper()]
    unlock = avatar.get("UnlockLocation", {})
    if unlock.get("Type") == "Rank" and (researcher or "Rank-" in file_name):
        return f"Motherland rank {unlock['Rank']}"
    gender = re.search(r"(?:^|-)(female|male)$", file_name)
    if gender and unlock.get("ThemeId") in theme_names:
        return f"{theme_names[unlock['ThemeId']]} ({gender[1]})"
    words = re.split("[-_]", file_name)
    return " ".join(w for w in words if w.lower() not in _FILE_NAME_FILLER).capitalize()


def _sheet(
    paths: list[str], columns: int, quality: int, read: Callable[[str], bytes]
) -> bytes:
    size = ICON_SIZE
    sheet = Image.new(
        "RGBA", (size * max(1, columns), size * max(1, -(-len(paths) // columns)))
    )
    for index, path in enumerate(paths):
        try:
            icon = Image.open(io.BytesIO(read(path))).convert("RGBA")
        except (AssetServerError, OSError):
            continue  # The name still shows
        icon.thumbnail((size, size))
        sheet.paste(
            icon,
            (
                index % columns * size + (size - icon.width) // 2,
                index // columns * size + (size - icon.height) // 2,
            ),
        )
    output = io.BytesIO()
    sheet.save(output, "WEBP", quality=quality)
    return output.getvalue()
