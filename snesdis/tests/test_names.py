"""Every global name a module of the package uses is defined in it: a missing import shows only when the line runs."""
import builtins
import dis
import os
import types
import unittest

PACKAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def codes(c):
    yield c
    for k in c.co_consts:
        if isinstance(k, types.CodeType):
            yield from codes(k)


class Names(unittest.TestCase):
    def test_no_undefined_global(self):
        missing = []
        for top, _, files in os.walk(PACKAGE):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(top, fn)
                with open(path, encoding="utf-8") as f:
                    module = compile(f.read(), path, "exec")
                used, known = {}, set(dir(builtins)) | {"__file__"}
                for c in codes(module):
                    for i in dis.get_instructions(c):
                        if i.opname == "STORE_GLOBAL" or (i.opname == "STORE_NAME" and c is module):
                            known.add(i.argval)
                        elif i.opname == "LOAD_GLOBAL" or (i.opname == "LOAD_NAME" and c is module):
                            used.setdefault(i.argval, c.co_firstlineno)
                missing += ["%s:%d %s" % (os.path.relpath(path, PACKAGE), n, name) for name, n in used.items() if name not in known]
        self.assertEqual(missing, [])
