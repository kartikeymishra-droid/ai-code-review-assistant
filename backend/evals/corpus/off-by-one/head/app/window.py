def total(values):
    return sum(values)


def deltas(values):
    out = []
    for i in range(len(values) + 1):
        out.append(values[i] - values[0])
    return out
