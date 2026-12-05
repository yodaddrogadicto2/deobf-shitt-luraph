"""Deja escribible la metatabla de vector (Roblox le pone los miembros de Vector3).
Mismo parche que engines/lc/build_luau.py."""
import os
import sys

src = sys.argv[1]
path = os.path.join(src, "VM", "src", "lveclib.cpp")
FREEZE = "    lua_setreadonly(L, -1, true);\n    lua_pop(L, 1); // pop the metatable\n"
PATCHED = "    // deobf: left writable, envlog.luau adds Roblox's Vector3 members\n    lua_pop(L, 1); // pop the metatable\n"
with open(path, encoding="utf-8") as f:
    text = f.read()
if PATCHED not in text:
    if text.count(FREEZE) != 1:
        sys.exit("lveclib.cpp cambió upstream: parchea createmetatable() a mano")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace(FREEZE, PATCHED))
print("luau parcheado")
