"""Independent geometric checks for one paired-layer planning instance."""

import math


def require(test, message):
    if not test:
        raise ValueError(message)


def ids(items, n, label):
    require(type(items) is list and 1 <= len(items) <= n, f"{label}: wrong size")
    require(
        all(type(x) is int and 0 <= x < n for x in items), f"{label}: invalid address"
    )
    require(len(items) == len(set(items)), f"{label}: a tile was visited twice")
    return items


def coords(i, width):
    q, x = divmod(i, width)
    side, y = divmod(q, width)
    return x, y, side


def metric(a, b):
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + 9 * (a[2] - b[2]) ** 2)


def separation(a, b):
    if not a.difference(b):
        return 0.0
    return max(min(metric(p, q) for q in b) for p in a - b)


def score_case(board, solution):
    require(
        type(solution) is dict and set(solution) == {"sites", "signal", "return"},
        "expected sites, signal and return",
    )
    m = board["modules"]
    width = board["width"]
    pitch = board["pitch_mm"]
    n = width * width * 2
    sites = solution["sites"]
    require(
        type(sites) is list and len(sites) == len(m), "one site per driver required"
    )
    occupied = set(board["locked"])
    starts = []
    for chip, site in zip(m, sites, strict=True):
        require(type(site) is int and 0 <= site < len(chip["sites"]), "unknown site")
        spec = chip["sites"][site]
        footprint = set(spec["body"] + spec["pins"])
        require(
            not occupied.intersection(footprint),
            "driver footprint overlaps a fixed feature or driver",
        )
        occupied.update(footprint)
        starts.extend(spec["pins"])
    links = board["links"]
    for k in ["signal", "return"]:
        require(
            type(solution[k]) is list and len(solution[k]) == len(links),
            f"{k}: wrong route count",
        )
    ends = {"signal": "sink", "return": "source"}
    endpoints = {k: set(starts) | {link[t] for link in links} for k, t in ends.items()}
    rows = []
    pads = {link["sink"] for link in links}
    used = {k: (occupied - pads - set(starts)).union(board[k + "_block"]) for k in ends}
    for j, (pin, link) in enumerate(zip(starts, links, strict=True)):
        routes = []
        lengths = []
        vias = []
        for k in ("signal", "return"):
            name = f"{link['name']} {k}"
            path = ids(solution[k][j], n, name)
            require(
                path[0] == pin and path[-1] == link[ends[k]], f"{name}: wrong pad pair"
            )
            require(
                not used[k].intersection(path), f"{name}: keepout or copper collision"
            )
            # Terminal pads are private, including pads on links seen later.
            require(
                not endpoints[k].intersection(path[1:-1]), f"{name}: foreign terminal"
            )
            used[k].update(path)
            line = [coords(i, width) for i in path]
            nv = 0
            for (x, y, z), (a, b, c) in zip(line, line[1:]):
                require(
                    abs(x - a) + abs(y - b) + abs(z - c) == 1,
                    f"{name}: non-adjacent tiles",
                )
                nv += int(z != c)
            lengths.append((len(line) - 1 - nv) * pitch)
            vias.append(nv)
            routes.append(set(line))
        a, b = routes
        d = (
            metric((*coords(pin, width)[:2], 0), (*coords(link["sink"], width)[:2], 0))
            * pitch
        )
        gap = max(separation(a, b), separation(b, a)) * pitch
        l = sum(lengths) * 0.5
        v = sum(vias) * 0.5
        cost = (d / 15 + l / 22.5 + gap / 1.2 + v / 2) / 4
        rows.append(
            dict(
                link=link["name"],
                net=link["return_net"],
                span_mm=d,
                trace_mm=lengths[0],
                return_mm=lengths[1],
                vias=vias,
                gap_mm=gap,
                loss=cost,
            )
        )
    costs = [x["loss"] for x in rows]
    avg = math.fsum(costs) / len(costs)
    worst = max(costs)
    loss = 0.6 * worst + 0.4 * avg
    return dict(
        case=board["name"],
        combined_score=1 / (1 + loss),
        worst=worst,
        mean=avg,
        loss=loss,
        routes=rows,
    )
