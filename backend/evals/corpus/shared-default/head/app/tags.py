def norm(tag):
    return tag.lower()


def collect(tag, seen=[]):
    seen.append(norm(tag))
    return seen
