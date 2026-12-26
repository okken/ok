import functools
import inspect

from ok.execute import _required_args


def _slow(func):
    return [
        p.name
        for p in inspect.signature(func).parameters.values()
        if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY) and p.default is p.empty
    ]


def _wrap(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        return f(*args, **kwargs)

    return wrapper


def test_required_args_match_inspect_signature():
    def plain(a, b): pass
    def none(): pass
    def defaults(a, b=1, c=2): pass
    def kwonly(a, *, b, c=3): pass
    def posonly(a, /, b, c=1): pass
    def star(a, *args, b, **kwargs): pass
    async def coro(a, tmp_path): pass
    def locals_too(a):
        x = 1
        return x

    cases = [plain, none, defaults, kwonly, posonly, star, coro, locals_too, _wrap(defaults), lambda a, b=2: None]
    for func in cases:
        assert _required_args(func) == _slow(func), func
