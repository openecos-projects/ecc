"""Extract the first valid orthogonal wire direction per layer."""

from pathlib import Path


def layer_directions(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    directions: dict[str, str] = {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            parts = line.split()
            if len(parts) < 10 or parts[0] != "wire":
                continue
            layer = parts[9]
            if layer in directions:
                continue
            try:
                x1, y1, x2, y2 = (float(parts[index]) for index in (1, 2, 3, 4))
            except ValueError:
                continue
            if x1 == x2 and y1 != y2:
                directions[layer] = "vertical"
            elif y1 == y2 and x1 != x2:
                directions[layer] = "horizontal"
    return directions
