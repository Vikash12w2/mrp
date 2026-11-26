from .model import cheb


def listeners(source, workers, radios, radius, hops):
    frontier = {source}
    seen = set(frontier)
    for _ in range(hops):
        frontier = {cell for cell in workers if cell not in seen
                    and any(cheb(cell, p) <= radius for p in frontier)}
        seen.update(frontier)
    return [r for r, pos in radios.items() if any(cheb(pos, c) <= radius for c in seen)]
