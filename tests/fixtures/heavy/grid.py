def fill(w, h):
    grid = [[0] * w for _ in range(h)]
    for y in range(h):
        for x in range(w):
            grid[y][x] = (x * y) % 7
    return grid
