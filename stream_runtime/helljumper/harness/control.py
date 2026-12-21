"""Couple an asynchronous visual observer to a slower, single-flight planner."""

from dataclasses import dataclass

from PIL import Image, ImageChops


@dataclass(frozen=True)
class Snapshot:
    number: int
    ms: int
    pixels: Image.Image
    changed_ns: int = 0
    status: str = ""


def wait_preview(image):
    return image.resize((160, 90), Image.Resampling.BOX)


def visible_change(before, after):
    """Wake on a page change or a compact update such as a newly enabled button."""
    r, g, b = ImageChops.difference(before, after).split()
    diff = ImageChops.lighter(r, ImageChops.lighter(g, b))
    mask = diff.point(lambda value: 255 if value >= 32 else 0)
    if mask.histogram()[255] >= 144:
        return True
    return mask.resize((16, 9), Image.Resampling.BOX).getextrema()[1] >= 102


def observation_current(number, frames, target):
    original = next((image for n, image in reversed(frames) if n == number), None)
    return original is not None and not visible_change(original, wait_preview(target))


def consistent(before, after, command):
    # Ignore minor animation but never blindly attach a slow decision to a newer frame.
    if before.size != after.size:
        return False
    delta = ImageChops.difference(before, after)
    r, g, b = delta.split()
    peak = ImageChops.lighter(r, ImageChops.lighter(g, b))

    def changed(region, ratio):
        return sum(region.histogram()[25:]) > ratio * region.width * region.height

    # A photo or animation elsewhere on the page can finish loading during
    # planning. Only a single click can use the local context exception.
    global_change = changed(peak, 0.012)
    if global_change and (command.action != "CLICK" or changed(peak, 0.20)):
        return False
    if command.action in ("CLICK", "RIGHT_CLICK", "DOUBLE_CLICK", "DRAG"):
        nums = command.args.split()
        if len(nums) != (4 if command.action == "DRAG" else 2):
            return False
        if any(
            not v.isascii() or not v.isdigit() or len(v) > 4 or int(v) > 1000
            for v in nums
        ):
            return False
        w, h = before.size
        for x, y in zip(nums[::2], nums[1::2]):
            x = round(int(x) * (w - 1) / 1000)
            y = round(int(y) * (h - 1) / 1000)
            if global_change:
                # Require the surrounding quarter-width, quarter-height patch
                # to stay stable as well as the small hit region below.
                dx, dy = max(64, w // 8), max(48, h // 8)
                nearby = peak.crop(
                    (max(0, x - dx), max(0, y - dy), min(w, x + dx), min(h, y + dy))
                )
                if changed(nearby, 0.005):
                    return False
            if changed(
                peak.crop(
                    (max(x - 32, 0), max(y - 24, 0), min(w, x + 32), min(h, y + 24))
                ),
                0.02,
            ):
                return False
    return True
