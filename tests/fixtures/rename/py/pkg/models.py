class Foo:
    def __init__(self, size):
        self.size = size

    def save(self):
        return self.size

    def again(self):
        return self.save()


def foo():
    return Foo(1)


class FooBar(Foo):
    pass


def run(x):
    return x.save()
