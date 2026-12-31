"""Draw original football diagrams from a small, normalised scene description."""

import math

from PIL import Image, ImageDraw

from .core import RENDER_HEIGHT, RENDER_WIDTH, required


FRAME = (112, 375, 893, 1275)
TEAMS = {"a": "#A8CBFF", "b": "#FFD078"}
ARROWS = {"pass": "#F3FFF9", "run": "#A8CBFF", "press": "#FFD078"}
BACKGROUND = "#0C1727"


def coordinate(point):
    required(isinstance(point, list) and len(point) == 2 and all(
        type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100 for value in point
    ), "pitch", "Pitch coordinates need two numbers between 0 and 100")
    x1, y1, x2, y2 = FRAME
    return (round(x1 + point[0] * (x2 - x1) / 100), round(y1 + point[1] * (y2 - y1) / 100))


def text_fit(draw, label, font, size, width, *, bold=False):
    face = font(size, bold)
    while draw.textlength(label, font=face) > width and size > 12:
        size -= 1
        face = font(size, bold)
    return face


def markings(draw):
    x1, y1, x2, y2 = FRAME
    draw.rectangle(FRAME, fill="#164939")
    for i in range(0, 8, 2):
        top = y1 + (y2 - y1) * i // 8
        bottom = y1 + (y2 - y1) * (i + 1) // 8
        draw.rectangle((x1, top, x2, bottom), fill="#184E3E")
    line = "#71998A"
    cx, cy = coordinate([50, 50])
    draw.rectangle(FRAME, outline=line, width=3)
    draw.line((x1, cy, x2, cy), fill=line, width=3)
    draw.ellipse((cx - 71, cy - 71, cx + 71, cy + 71), outline=line, width=3)
    draw.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=line)
    for low, high, goal in ((0, 18, -1), (82, 100, 1)):
        start_y, end_y = coordinate([0, low])[1], coordinate([0, high])[1]
        draw.rectangle((coordinate([22, 0])[0], start_y, coordinate([78, 0])[0], end_y),
                       outline=line, width=3)
        edge = start_y if goal < 0 else end_y
        six = coordinate([0, 6 if goal < 0 else 94])[1]
        draw.rectangle((coordinate([37, 0])[0], min(edge, six), coordinate([63, 0])[0], max(edge, six)),
                       outline=line, width=3)
        draw.rectangle((cx - 73, min(edge, edge + 15 * goal), cx + 73, max(edge, edge + 15 * goal)),
                       outline="#A4C1B6", width=3)
        spot_y = coordinate([50, 12 if goal < 0 else 88])[1]
        draw.ellipse((cx - 4, spot_y - 4, cx + 4, spot_y + 4), fill=line)


def dashed(draw, start, end, colour, width, dash=17, gap=11):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if not length:
        return
    for offset in range(0, math.ceil(length), dash + gap):
        limit = min(offset + dash, length)
        draw.line((start[0] + offset * dx / length, start[1] + offset * dy / length,
                   start[0] + limit * dx / length, start[1] + limit * dy / length),
                  fill=colour, width=width)


def draw_arrow(draw, arrow):
    start, end = coordinate(arrow["from"]), coordinate(arrow["to"])
    kind = arrow["kind"]
    required(kind in ARROWS, "pitch", "An arrow must label a pass, run or press")
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    if length < 58:
        return None
    ux, uy = dx / length, dy / length
    tip = (end[0] - ux * 30, end[1] - uy * 30)
    tail = (start[0] + ux * 29, start[1] + uy * 29)
    base = (tip[0] - ux * 24, tip[1] - uy * 24)
    if kind == "pass":
        draw.line((tail, base), fill=ARROWS[kind], width=8)
    else:
        dashed(draw, tail, base, ARROWS[kind], 7)
    draw.polygon([tip, (base[0] - uy * 13, base[1] + ux * 13),
                  (base[0] + uy * 13, base[1] - ux * 13)], fill=ARROWS[kind])
    return [tail, tip] if kind == "pass" else None


def draw_scene(beat, number, count, format_name, font):
    scene = beat["pitch"]
    players = scene.get("players")
    arrows = scene.get("arrows", [])
    required(isinstance(players, list) and 2 <= len(players) <= 19 and
             isinstance(arrows, list) and len(arrows) <= 7,
             "pitch", "A diagram needs 2–19 players and up to seven arrows")
    marks = [coordinate(player["at"]) for player in players]
    required(len(set(marks)) == len(marks), "pitch", "Two player markers share one position")
    image = Image.new("RGB", (RENDER_WIDTH, RENDER_HEIGHT), BACKGROUND)
    draw = ImageDraw.Draw(image)
    label = "REF CALL" if format_name == "ref_call" else "TACTICS"
    accent = "#FFDB86" if format_name == "ref_call" else "#AAF4D3"
    draw.rounded_rectangle((108, 105, 340, 154), radius=23, fill=accent)
    draw.text((129, 112), label, font=font(28, True), fill=BACKGROUND)
    heading = beat["heading"]
    draw.text((108, 184), heading, font=text_fit(draw, heading, font, 68, 776, bold=True), fill="#F2FAFF")
    pitch_label = scene.get("orientation", "ATTACK ↑")
    required(pitch_label in ("ATTACK ↑", "ATTACK ↓"), "pitch", "Invalid attack direction")
    draw.text((108, 297), pitch_label, font=font(30, True), fill=accent)
    draw.text((889, 298), f"{number + 1:02} / {count:02}", anchor="ra",
              font=font(28, True), fill="#B9CBE0")
    markings(draw)

    if "zone" in scene:
        zone = scene["zone"]
        corner1, corner2 = coordinate(zone["from"]), coordinate(zone["to"])
        required(corner1[0] < corner2[0] and corner1[1] < corner2[1] and
                 len(zone.get("label", "")) <= 20, "pitch", "Invalid highlighted area")
        overlay = Image.new("RGBA", image.size)
        ImageDraw.Draw(overlay).rounded_rectangle((*corner1, *corner2), radius=13,
                                                 fill=(161, 240, 188, 37), outline=(172, 242, 198, 210), width=3)
        image.paste(overlay, mask=overlay.getchannel("A"))
        if zone.get("label"):
            draw.text((corner1[0] + 12, corner1[1] + 6), zone["label"], font=font(22, True),
                      fill="#E2FFF0")

    if "line" in scene:
        line = scene["line"]
        start, end = coordinate([1, line["y"]]), coordinate([99, line["y"]])
        text = line["label"]
        required(isinstance(text, str) and 1 <= len(text) <= 30, "pitch", "Offside line label is too long")
        dashed(draw, start, end, "#FFDB86", 5)
        draw.rounded_rectangle((start[0] + 5, start[1] - 42, start[0] + 365, start[1] - 7),
                               radius=10, fill=BACKGROUND)
        draw.text((start[0] + 15, start[1] - 40), text,
                  font=text_fit(draw, text, font, 24, 330, bold=True), fill="#FFDB86")

    motion = None
    for arrow in arrows:
        route = draw_arrow(draw, arrow)
        if motion is None and arrow["kind"] == "pass":
            motion = route

    for player, (x, y) in zip(players, marks, strict=True):
        team, token = player["team"], player["label"]
        required(team in TEAMS and isinstance(token, str) and 1 <= len(token) <= 3,
                 "pitch", "Each player needs a known team and a short label")
        if player.get("focus"):
            draw.ellipse((x - 35, y - 35, x + 35, y + 35), outline="#F2FAFF", width=3)
        draw.ellipse((x - 28, y - 28, x + 28, y + 28), fill=TEAMS[team], outline=BACKGROUND, width=3)
        draw.text((x, y), token, font=font(23 if len(token) < 3 else 18, True),
                  anchor="mm", fill=BACKGROUND)

    x, y = coordinate(scene["ball"])
    draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill="#F2FAFF", outline=BACKGROUND, width=3)
    bar_y = 1307
    for x, colour, desc in ((112, TEAMS["a"], "Blue"), (286, TEAMS["b"], "Gold")):
        draw.ellipse((x, bar_y + 7, x + 19, bar_y + 26), fill=colour)
        draw.text((x + 30, bar_y), desc, font=font(24, True), fill="#C3D4E3")
    if arrows:
        draw.line((473, bar_y + 17, 513, bar_y + 17), fill=ARROWS["pass"], width=4)
        draw.text((527, bar_y), "Pass", font=font(24, True), fill="#C3D4E3")
        dashed(draw, (658, bar_y + 17), (704, bar_y + 17), ARROWS["run"], 4, 9, 6)
        draw.text((719, bar_y), "Movement", font=font(24, True), fill="#C3D4E3")
    detail = beat["detail"]
    draw.text((112, 1365), detail, font=text_fit(draw, detail, font, 38, 778, bold=True),
              fill=accent)
    return image, motion


def ball_overlay(path):
    image = Image.new("RGBA", (42, 42))
    draw = ImageDraw.Draw(image)
    draw.ellipse((1, 1, 41, 41), fill="#FFDB86", outline=BACKGROUND, width=4)
    draw.ellipse((10, 10, 32, 32), fill="#FAFFF6")
    image.save(path)
