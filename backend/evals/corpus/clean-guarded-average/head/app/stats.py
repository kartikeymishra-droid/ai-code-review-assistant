def total(xs):
    return sum(xs)


def mean_latency(samples):
    if not samples:
        return 0.0
    return sum(samples) / len(samples)
