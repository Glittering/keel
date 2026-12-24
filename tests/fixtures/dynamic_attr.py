class Box:
    def __init__(self, value):
        self.value = value


def total(items):
    acc = 0.0
    for item in items:
        acc += item.value * 2.0
    return acc
